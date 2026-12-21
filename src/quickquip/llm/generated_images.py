"""模型产出图片（generated images）的收集与投递准备（协议中立）。

`LLMResponse.generated_images`（Responses 内置 image_generation 条目 /
Gemini inlineData parts 提取）在各协议适配器归一后，由工具循环在每轮
响应到达时收进 `ToolExecutionContext.outbound_images`——与 draw_svg 等
工具路径的外发图片同通道、同上限（MAX_OUTBOUND_TOOL_IMAGES）、同
"后续调用失败不丢弃已产出图片"语义。

单图外发字节上限独立为 MAX_GENERATED_IMAGE_BYTES（8 MiB）：常见高清生图
PNG 可直接零损耗透传；超限时经 `asyncio.to_thread` 下沉工作线程自动重编码
压缩至上限内（保留真实透明通道时优先 WebP，其余走高质量 JPEG），仅在压缩
仍无法达标时丢弃并记录丢弃原因。限流与 generation/svg.py 的 svg_render 同
风格自持实例：模型生图是 API 侧成本，防 prompt injection 或模型自发刷图。
"""
from __future__ import annotations

import asyncio
import logging

from quickquip.common.rate_limit import KeyedRateLimiter
from quickquip.llm.provider import LLMResponse
from quickquip.llm.provider.media_guard import compress_image_to_fit
from quickquip.llm.tools import (
    MAX_OUTBOUND_TOOL_IMAGES,
    LLMInlineImage,
    ToolExecutionContext,
)

logger = logging.getLogger(__name__)

# 模型产出图片的独立单图字节上限（与 draw_svg 的 MAX_OUTPUT_PNG_BYTES 解耦）：
# 8 MiB 允许常见高分辨率模型生图 PNG 零损耗透传，超限时自动在工作线程
# 压缩至该上限以内，仍无法压进上限才丢弃。
MAX_GENERATED_IMAGE_BYTES = 8 * 1024 * 1024

# 外发给用户的模型生图优先保画质，质量阶梯高于输入侧 media_guard 的 (85, 70)。
_OUTBOUND_COMPRESS_QUALITY_STEPS = (92, 85, 75)

DROP_REASON_OVERSIZE = "oversize"
DROP_REASON_RATE_LIMITED = "rate_limited"
DROP_REASON_OUTBOUND_CAP = "outbound_cap"

# 与 svg_render 对齐（全局 10 次/分钟、单用户 2 次/分钟）：两条画图路径
# 在产品层面平权，限额同风格。仅在事件循环线程调用（限流器非线程安全）。
_GENERATED_IMAGE_RATE_LIMITER = KeyedRateLimiter(
    {"generated_image": {"global_limit": 10, "user_limit": 2, "scope": "global", "window": 60}}
)


def generated_image_allowed(
    user_id: int | str, group_id: int | str | None = None
) -> bool:
    """模型生图限流入口（供测试与观测复用）。"""
    return _GENERATED_IMAGE_RATE_LIMITER.allow(
        "generated_image", user_id, group_id=group_id
    )


async def collect_generated_images(
    response: LLMResponse, context: ToolExecutionContext
) -> int:
    """响应到达点收图：超限先异步压缩适配，仍越限/限流/超上限则丢弃并留痕。"""
    if not response.generated_images:
        return 0
    appended = 0
    for image in response.generated_images:
        if len(context.outbound_images) >= MAX_OUTBOUND_TOOL_IMAGES:
            logger.warning(
                "generated model images dropped (outbound cap %d): provider=%s model=%s",
                MAX_OUTBOUND_TOOL_IMAGES,
                context.provider_id,
                context.model,
            )
            context.generated_image_drops.append(DROP_REASON_OUTBOUND_CAP)
            break
        data = image.data
        media_type = image.media_type
        if len(data) > MAX_GENERATED_IMAGE_BYTES:
            fitted = await asyncio.to_thread(
                compress_image_to_fit,
                data,
                media_type,
                MAX_GENERATED_IMAGE_BYTES,
                quality_steps=_OUTBOUND_COMPRESS_QUALITY_STEPS,
                preserve_alpha_webp=True,
            )
            if fitted is None:
                logger.warning(
                    "generated model image dropped (%d bytes > cap %d, compression failed): "
                    "provider=%s model=%s",
                    len(data),
                    MAX_GENERATED_IMAGE_BYTES,
                    context.provider_id,
                    context.model,
                )
                context.generated_image_drops.append(DROP_REASON_OVERSIZE)
                continue
            compressed_data, compressed_media_type = fitted
            logger.info(
                "generated model image compressed (%d -> %d bytes, %s -> %s): "
                "provider=%s model=%s",
                len(data),
                len(compressed_data),
                media_type or "unknown",
                compressed_media_type,
                context.provider_id,
                context.model,
            )
            data = compressed_data
            media_type = compressed_media_type
        if not generated_image_allowed(context.user_id, context.group_id):
            logger.warning(
                "generated model image rate-limited: provider=%s model=%s user=%s",
                context.provider_id,
                context.model,
                context.user_id,
            )
            context.generated_image_drops.append(DROP_REASON_RATE_LIMITED)
            break
        context.outbound_images.append(
            LLMInlineImage(
                data=data,
                media_type=media_type,
                source_label=image.source,
            )
        )
        appended += 1
    return appended
