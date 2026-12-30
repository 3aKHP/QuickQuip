"""内联媒体载荷收口（issue #228）。

单请求内联图片在序列化前统一过 guard：GIF 魔数嗅探后取首帧转 PNG、
MIME 归一、按内容哈希去重、请求级解码字节总量预算、超限媒体降采样
重编码适配。三家协议的消息图、工具结果图与 MCP 工具图全部经由
``BaseProviderClient._prepare_image_inputs`` 到达这里，改一处全覆盖。

GIF 首帧化的外部依据：Gemini API 拒收 ``image/gif``，OpenAI 仅接受非动图
GIF，Claude/Azure 官方口径为「仅处理首帧」，Kimi 对动图按视频解码计费——
首帧化与最严格 provider 的内部行为一致，无能力损失。
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError, features

from quickquip.common.animated_media import (
    MEDIA_GUARD_BUDGET,
    AnimatedMediaError,
    extract_first_frame_png,
    is_animated_image_bytes,
    render_animated_collage,
    scan_animated_header,
)
from quickquip.common.image_safety import (
    DEFAULT_ALLOWED_IMAGE_MIMES,
    DEFAULT_MAX_IMAGE_BYTES,
    ImageValidationError,
    inspect_image_bytes,
)

logger = logging.getLogger(__name__)

# 单图解码字节上限：URL 图在下载层即按此拒绝（保护内存与下载带宽）；
# 内联/MCP/GIF 转码路径到达这里的超限媒体先降采样重编码到该上限内，
# 压缩未达标才丢弃。
MAX_IMAGE_BYTES = DEFAULT_MAX_IMAGE_BYTES

# 魔数嗅探优先于声明的 media_type：QQ CDN 的 content-type 不可信，
# 且 MIME 白名单本身含 image/gif 与动态 image/webp（动图必须静态化）。
_STILL_IMAGE_MIMES = DEFAULT_ALLOWED_IMAGE_MIMES - frozenset({"image/gif"})
_COLLAGE_MIN_FRAMES = 3
_COLLAGE_MIN_LONG_EDGE = 64

# 转码结果内容寻址缓存：工具循环逐轮重建请求会对同一批图片反复过 guard，
# 以 (原始字节哈希, 模式) 为键复用转码结果，避免逐轮重复 Pillow 解码。
# 模式区分 "collage" 与 "first_frame"，支持配置热切换。
_TRANSCODE_CACHE_MAX = 32
_TranscodeCacheKey = tuple[str, str]
_transcode_cache: OrderedDict[_TranscodeCacheKey, tuple[bytes, str]] = OrderedDict()

# 超限适配（降采样重编码）：原始尺寸优先、长边阶梯次之，两档 JPEG 质量
# 逐级尝试，命中目标额度即停——照片与截图在第一档通常已达标，保真损耗
# 最小。压缩结果按（原始字节哈希, 目标额度）缓存：额度随请求组装变化，
# 键必须含目标额度才不影响 GIF 转码缓存的「与预算无关」假设。
_COMPRESS_QUALITY_STEPS = (85, 70)
_COMPRESS_LONG_EDGE_STEPS = (2560, 2048, 1600, 1280, 1024, 768)
_COMPRESS_TARGET_FLOOR_BYTES = 96 * 1024
_COMPRESS_CACHE_MAX = 32
_CompressCacheKey = tuple[str, int, tuple[int, ...], bool]
_compress_cache: OrderedDict[_CompressCacheKey, tuple[bytes, str]] = OrderedDict()

# guard 主体经 asyncio.to_thread 下沉到工作线程执行（Pillow 解码/重编码
# 病态路径可达秒级，不能占住事件循环）；两个模块级 LRU 的复合操作
# （写入 + move_to_end + 淘汰）非原子，跨线程并发须持锁。
_CACHE_LOCK = threading.Lock()


@dataclass(slots=True)
class GuardedMedia:
    label: str
    data: bytes
    media_type: str
    content_hash: str


def _cache_get(key: _TranscodeCacheKey) -> tuple[bytes, str] | None:
    with _CACHE_LOCK:
        hit = _transcode_cache.get(key)
        if hit is not None:
            _transcode_cache.move_to_end(key)
        return hit


def _cache_put(key: _TranscodeCacheKey, value: tuple[bytes, str]) -> None:
    with _CACHE_LOCK:
        _transcode_cache[key] = value
        _transcode_cache.move_to_end(key)
        while len(_transcode_cache) > _TRANSCODE_CACHE_MAX:
            _transcode_cache.popitem(last=False)


def _gif_first_frame_png(raw: bytes) -> bytes | None:
    return extract_first_frame_png(raw)


def _transcode_animated_first_frame(raw: bytes) -> tuple[bytes, str] | None:
    key: _TranscodeCacheKey = (hashlib.sha256(raw).hexdigest(), "first_frame")
    cached = _cache_get(key)
    if cached is not None:
        return cached
    png = _gif_first_frame_png(raw)
    if png is None:
        logger.warning("media_guard: 动图首帧提取失败，跳过该图")
        return None
    result = (png, "image/png")
    _cache_put(key, result)
    return result


def _transcode_animated(
    raw: bytes,
    *,
    collage_enabled: bool,
    remaining_bytes: int | None,
) -> tuple[bytes, str] | None:
    raw_hash = hashlib.sha256(raw).hexdigest()
    if collage_enabled:
        collage_key: _TranscodeCacheKey = (raw_hash, "collage")
        cached_collage = _cache_get(collage_key)
        if cached_collage is not None:
            if remaining_bytes is None or len(cached_collage[0]) <= remaining_bytes:
                return cached_collage
            fallback = _transcode_animated_first_frame(raw)
            if fallback is not None and len(fallback[0]) < len(cached_collage[0]):
                return fallback
            return cached_collage
        try:
            header = scan_animated_header(raw, budget=MEDIA_GUARD_BUDGET)
            if (
                header.frame_count >= _COLLAGE_MIN_FRAMES
                and max(header.width, header.height) >= _COLLAGE_MIN_LONG_EDGE
            ):
                collage = render_animated_collage(raw, budget=MEDIA_GUARD_BUDGET)
                result = (collage.jpeg_bytes, "image/jpeg")
                _cache_put(collage_key, result)
                if remaining_bytes is None or len(result[0]) <= remaining_bytes:
                    return result
                fallback = _transcode_animated_first_frame(raw)
                if fallback is not None and len(fallback[0]) < len(result[0]):
                    return fallback
                return result
        except AnimatedMediaError as exc:
            logger.debug("media_guard: 动图拼图回退首帧：%s", exc)
    return _transcode_animated_first_frame(raw)


def _sniff_media_type(raw: bytes) -> str | None:
    try:
        verified = inspect_image_bytes(
            raw, allowed_mimes=_STILL_IMAGE_MIMES, max_bytes=None, verify=True
        )
        return verified.mime_type
    except ImageValidationError:
        return None


def _compress_cache_get(key: _CompressCacheKey) -> tuple[bytes, str] | None:
    with _CACHE_LOCK:
        hit = _compress_cache.get(key)
        if hit is not None:
            _compress_cache.move_to_end(key)
        return hit


def _compress_cache_put(key: _CompressCacheKey, value: tuple[bytes, str]) -> None:
    with _CACHE_LOCK:
        _compress_cache[key] = value
        _compress_cache.move_to_end(key)
        while len(_compress_cache) > _COMPRESS_CACHE_MAX:
            _compress_cache.popitem(last=False)


def _encode_ladder(
    base: Image.Image,
    target_bytes: int,
    *,
    fmt: str,
    mime: str,
    quality_steps: tuple[int, ...],
    save_kwargs: dict[str, int] | None = None,
) -> tuple[bytes, str] | None:
    long_edge = max(base.size)
    extra = save_kwargs or {}
    for edge in (None, *_COMPRESS_LONG_EDGE_STEPS):
        if edge is not None and edge >= long_edge:
            continue
        if edge is None:
            frame = base
        else:
            # 极端长宽比下短边按比例会取整到 0，钳制为 1 保住有效位图。
            scale = edge / long_edge
            frame = base.resize(
                (
                    max(1, round(base.width * scale)),
                    max(1, round(base.height * scale)),
                ),
                Image.Resampling.LANCZOS,
            )
        for quality in quality_steps:
            buf = BytesIO()
            frame.save(buf, format=fmt, quality=quality, **extra)
            if buf.tell() <= target_bytes:
                return buf.getvalue(), mime
    return None


def _compress_bytes(
    raw: bytes,
    media_type: str,
    target_bytes: int,
    *,
    quality_steps: tuple[int, ...] = _COMPRESS_QUALITY_STEPS,
    preserve_alpha_webp: bool = False,
) -> tuple[bytes, str] | None:
    """把超限媒体压进目标额度；无法达成时返回 ``None``。

    EXIF 方向先校正（手机照片普遍依赖 EXIF 旋转）。当 ``preserve_alpha_webp``
    为真且图像存在实际半透明/透明像素（alpha 最小值 < 255）且运行环境支持
    WebP 时，优先输出 WebP 保留透明通道；其余情形将透明通道平铺到白底并
    编码为 JPEG。解码、缩放与重编码全程在同一异常口径内：任一环节失败按
    「压缩未达标」走丢弃，不得让单张病态图（如极端长宽比）炸掉整次请求。
    """
    try:
        inspect_image_bytes(raw, max_bytes=None, verify=False)
        with Image.open(BytesIO(raw)) as img:
            img.load()
            has_alpha = img.mode in ("RGBA", "LA") or img.info.get("transparency") is not None
            base = ImageOps.exif_transpose(img).convert("RGBA" if has_alpha else "RGB")
        if (
            preserve_alpha_webp
            and base.mode == "RGBA"
            and base.getchannel("A").getextrema()[0] < 255
            and features.check("webp")
        ):
            webp_result = _encode_ladder(
                base,
                target_bytes,
                fmt="WEBP",
                mime="image/webp",
                quality_steps=quality_steps,
                save_kwargs={"method": 4},
            )
            if webp_result is not None:
                return webp_result
        if base.mode == "RGBA":
            background = Image.new("RGB", base.size, (255, 255, 255))
            background.paste(base, mask=base.getchannel("A"))
            base = background
        return _encode_ladder(
            base,
            target_bytes,
            fmt="JPEG",
            mime="image/jpeg",
            quality_steps=quality_steps,
        )
    except (
        ImageValidationError,
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
    ) as exc:
        logger.warning(
            "media_guard: 超限媒体降采样重编码失败，放弃压缩（declared=%r, %d bytes）：%s",
            media_type,
            len(raw),
            exc,
        )
        return None


def compress_image_to_fit(
    raw: bytes,
    media_type: str,
    target_bytes: int,
    *,
    quality_steps: tuple[int, ...] = _COMPRESS_QUALITY_STEPS,
    preserve_alpha_webp: bool = False,
) -> tuple[bytes, str] | None:
    """缓存版超限图片压缩入口；额度低于压缩下限时直接放弃。

    Pillow 编解码在病态大图上可能耗秒级，事件循环调用方应经
    ``asyncio.to_thread`` 在工作线程执行本函数。
    """
    if target_bytes < _COMPRESS_TARGET_FLOOR_BYTES:
        return None
    normalized_steps = tuple(quality_steps)
    if not normalized_steps:
        return None
    key: _CompressCacheKey = (
        hashlib.sha256(raw).hexdigest(),
        target_bytes,
        normalized_steps,
        bool(preserve_alpha_webp),
    )
    cached = _compress_cache_get(key)
    if cached is not None:
        return cached
    if normalized_steps == _COMPRESS_QUALITY_STEPS and not preserve_alpha_webp:
        result = _compress_bytes(raw, media_type, target_bytes)
    else:
        result = _compress_bytes(
            raw,
            media_type,
            target_bytes,
            quality_steps=normalized_steps,
            preserve_alpha_webp=preserve_alpha_webp,
        )
    if result is not None:
        _compress_cache_put(key, result)
    return result


def _compress_to_fit(raw: bytes, media_type: str, target_bytes: int) -> tuple[bytes, str] | None:
    """内部输入侧超限适配别名，兼容既有调用与单测。"""
    return compress_image_to_fit(raw, media_type, target_bytes)


def _normalize(
    label: str,
    raw: bytes,
    declared: str,
    *,
    animated_collage_enabled: bool = True,
    remaining_bytes: int | None = None,
) -> tuple[bytes, str] | None:
    """单图归一：GIF/动态 WebP 静态化；声明缺失/异常时按实际字节嗅探补全。"""
    if not raw:
        logger.warning("media_guard: 跳过空数据的内联媒体 %s（declared=%r）", label, declared)
        return None
    if is_animated_image_bytes(raw):
        return _transcode_animated(
            raw,
            collage_enabled=animated_collage_enabled,
            remaining_bytes=remaining_bytes,
        )
    sniffed = _sniff_media_type(raw)
    if sniffed is None:
        logger.warning(
            "media_guard: 跳过无法识别的内联媒体 %s（declared=%r, %d bytes）",
            label,
            declared,
            len(raw),
        )
        return None
    return raw, sniffed


@dataclass
class InlineMediaBudget:
    """一次请求组装的媒体预算，按优先级接收多批候选。

    由请求组装函数创建并显式传递；跨消息共享去重和前缀止停状态。
    max_total_bytes <= 0 表示不限字节，内容去重和单图限制持续生效。
    """

    max_total_bytes: int
    animated_collage_enabled: bool = True
    total: int = field(default=0, init=False)
    exhausted: bool = field(default=False, init=False)
    _seen: set[str] = field(default_factory=set, init=False, repr=False)
    _seen_raw: set[str] = field(default_factory=set, init=False, repr=False)

    def guard(
        self, candidates: list[tuple[str, bytes, str]]
    ) -> tuple[list[GuardedMedia], list[str]]:
        kept: list[GuardedMedia] = []
        dropped: list[str] = []
        for index, (label, raw, declared) in enumerate(candidates):
            if self.exhausted:
                dropped.extend(item[0] for item in candidates[index:])
                break
            raw_hash = hashlib.sha256(raw).hexdigest() if raw else ""
            if raw_hash and raw_hash in self._seen_raw:
                logger.info("media_guard: 去重内联媒体 %s（原始字节同内容已保留）", label)
                dropped.append(label)
                continue
            remaining = (
                max(0, self.max_total_bytes - self.total)
                if self.max_total_bytes > 0
                else None
            )
            normalized = _normalize(
                label,
                raw,
                declared,
                animated_collage_enabled=self.animated_collage_enabled,
                remaining_bytes=remaining,
            )
            if normalized is None:
                dropped.append(label)
                continue
            data, media_type = normalized
            # 超限先压缩再丢弃：大尺寸截图/扫描件降采样重编码后常规额度即可
            # 容纳；静默丢弃会让模型对着「[附图 N 张]」标记盲猜（2026-09 生产事故）。
            if len(data) > MAX_IMAGE_BYTES:
                fitted = _compress_to_fit(data, media_type, MAX_IMAGE_BYTES)
                if fitted is None:
                    logger.warning(
                        "media_guard: 跳过超限内联媒体 %s（%d bytes > 单图上限 %d，压缩未达标）",
                        label,
                        len(data),
                        MAX_IMAGE_BYTES,
                    )
                    dropped.append(label)
                    continue
                data, media_type = fitted
            if self.max_total_bytes > 0 and self.total + len(data) > self.max_total_bytes:
                fitted = _compress_to_fit(data, media_type, self.max_total_bytes - self.total)
                if fitted is None:
                    logger.warning(
                        "media_guard: 内联媒体超预算，丢弃 %s 及后续低优先级图片"
                        "（%d bytes，已保留 %d/%d bytes）",
                        label,
                        len(data),
                        self.total,
                        self.max_total_bytes,
                    )
                    self.exhausted = True
                    dropped.extend(item[0] for item in candidates[index:])
                    break
                data, media_type = fitted
            content_hash = hashlib.sha256(data).hexdigest()
            if content_hash in self._seen:
                logger.info("media_guard: 去重内联媒体 %s（同内容已保留）", label)
                dropped.append(label)
                continue
            self._seen.add(content_hash)
            if raw_hash:
                self._seen_raw.add(raw_hash)
            self.total += len(data)
            kept.append(
                GuardedMedia(
                    label=label, data=data, media_type=media_type, content_hash=content_hash
                )
            )
        return kept, dropped


def guard_inline_media(
    candidates: list[tuple[str, bytes, str]],
    max_total_bytes: int,
    *,
    animated_collage_enabled: bool = True,
) -> tuple[list[GuardedMedia], list[str]]:
    """归一、去重并限制一批媒体；多批请求通过 InlineMediaBudget 共享额度。"""
    return InlineMediaBudget(
        max_total_bytes,
        animated_collage_enabled=animated_collage_enabled,
    ).guard(candidates)
