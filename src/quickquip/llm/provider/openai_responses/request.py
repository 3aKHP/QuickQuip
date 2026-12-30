"""IR → OpenAI Responses 请求序列化：input items、call_id 记账与档位映射。

移植自 prism-vesicle request.ts 的 HTTP 路径，契约要点：

- ``store: false`` + 每轮全量回放：请求不携带 ``previous_response_id``，
  历史由 input items 数组完整表达（与 QuickQuip 历史投影/冻结契约对齐）。
- 系统提示按配置写入 instructions 或前置 developer 消息；工具结果按
  call_id 关联；工具产出图片不能挂 output item，完整工具批次结束后经
  合成 user 消息统一 flush（对齐 openai.py 现做法）。
- call_id 记账 fail-closed：未声明先输出/重复声明/重复应答/声明无应答
  均抛错——部分执行的批次必然破坏协议配对，超额批次由工具循环整批
  拒绝（tool_loop.py）保证"全有或全无"。
- 当前循环 assistant 的原生 output items（含 reasoning 密文）按原顺序
  原样回放，同一原生批次只序列化一次；通用字段（content/tool_calls/
  thinking_blocks）此时不再二次投影。
- profile.hosted_tools 声明的 hosted 内置工具按 ``HOSTED_TOOL_WIRE``
  追加进 tools 数组；无 function specs 的裸请求也声明（对齐中转注入层
  的 no-tools 分支行为）。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from quickquip.llm.config import ProviderConfig
from quickquip.llm.responses_capabilities import (
    normalize_responses_instructions_placeholder,
)
from quickquip.llm.provider.base import (
    LLMImageInput,
    LLMProviderError,
    LLMRequest,
    TOOL_IMAGE_FLUSH_NOTICE,
)
from quickquip.llm.provider.openai_responses.profiles import (
    REASONING_EFFORT_TIERS,
    ResponsesProfile,
    resolve_profile,
)
from quickquip.llm.provider.openai_responses.response import validate_output_items

# store:false 常量：手动上下文管理，服务端不留响应态，续接上下文由本端
# input items 完整表达。显式请求 reasoning 密文以兼容目标中转的回传。
STORE = False
INCLUDE_ENCRYPTED_REASONING = ("reasoning.encrypted_content",)

# 六档（low/medium/high/xhigh/max/ultra）映射规则集中本处（1.16 决策 3/4）：
# 档位在 profile 词表内恒等发送，超出则降档到该 profile 声明的最高档
# （词表即降档边界，见 profiles.py 的逐 profile 核对注记——openai-public
# 按已核对范围收敛到 xhigh；codex-http-relay 五档恒等，ultra 降档 max，
# 2026-10-03 实测中转网关校验层拒绝 ultra）。
_EFFORT_ORDER = REASONING_EFFORT_TIERS

_TOOL_IMAGE_NOTICE = TOOL_IMAGE_FLUSH_NOTICE

# hosted 内置工具的 wire 声明形状（键 = 工具类型，值 = wire 条目），镜像
# 中转 ensureImageGenerationTool 注入的 imageGenToolArrayJSON。profile 的
# hosted_tools 必须是键集的子集（守护测试断言；失配属静态编程错误，直接
# 索引不做运行时分支）。
HOSTED_TOOL_WIRE: dict[str, dict[str, Any]] = {
    "web_search": {"type": "web_search"},
    "image_generation": {"type": "image_generation", "output_format": "png"},
}


def reasoning_control(
    config: ProviderConfig, profile: ResponsesProfile, *, tier: str | None = None
) -> dict | None:
    """reasoning 档位控制：未配置档位返回 None（不发送字段）。

    档位在 profile 词表内恒等发送；超出词表降档到该 profile 声明的
    最高档（映射规则单点，词表见 profiles.py 的逐 profile 核对注记）。
    ``tier`` 为 scope 覆盖解析后的生效档；None 读 provider 配置档。
    """
    tier = (config.reasoning_effort if tier is None else tier).strip().lower()
    if not tier:
        return None
    if tier not in _EFFORT_ORDER:
        raise LLMProviderError(
            f"未知的 reasoning 档位：{tier!r}（可用：{'/'.join(_EFFORT_ORDER)}）"
        )
    effort = (
        tier
        if tier in profile.wire_efforts
        else max(profile.wire_efforts, key=_EFFORT_ORDER.index)
    )
    return {"effort": effort, "summary": "auto"}


def _append_hosted_tools(
    tools: list[dict[str, Any]], hosted_tools: frozenset[str]
) -> list[dict[str, Any]]:
    """按 profile.hosted_tools 追加 hosted 工具声明（客户端侧去重）。

    wire 形状单源 ``HOSTED_TOOL_WIRE``，``sorted`` 保证追加顺序确定性；
    请求侧已含同型条目时跳过——当前公共 API 的 tools 只能表达 function
    spec，该去重是防未来表达扩展后声明层叠加重复的契约守卫。
    """
    existing = {tool["type"] for tool in tools}
    appended = [
        dict(HOSTED_TOOL_WIRE[tool_type])
        for tool_type in sorted(hosted_tools)
        if tool_type not in existing
    ]
    return [*tools, *appended]


def serialize_responses_tools(
    specs,
    profile: ResponsesProfile,
    *,
    builtin_search: bool,
    allow_hosted_tools: bool,
    image_generation: bool = True,
    wire_model: str = "",
) -> list[dict[str, Any]]:
    """function specs 序列化 + profile.hosted_tools 的 hosted 工具声明。"""
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.input_schema,
            # 保留工具的可选参数，避免上游自动转为严格模式。
            "strict": False,
        }
        for spec in specs
    ]
    if not allow_hosted_tools:
        return tools
    from quickquip.llm.responses_capabilities import (
        RESPONSES_STANDALONE_SEARCH, effective_hosted_tools,
    )
    from quickquip.search.responses_web import TOOL_NAME, namespace_spec

    hosted = effective_hosted_tools(
        profile.hosted_tools, builtin_search=builtin_search, image_generation=image_generation,
    )
    if profile.profile_id in RESPONSES_STANDALONE_SEARCH:
        web_ns = namespace_spec(wire_model=wire_model, profile_id=profile.profile_id)
        tools = [web_ns if spec.name == TOOL_NAME else tool
                 for spec, tool in zip(specs, tools, strict=True)]
    return _append_hosted_tools(tools, hosted)


def build_responses_payload(
    request: LLMRequest,
    config: ProviderConfig,
    *,
    stream: bool,
    prepared_images: list[list[LLMImageInput]],
    instructions_placeholder: str | None = None,
) -> dict[str, Any]:
    if instructions_placeholder is None:
        try:
            instructions_placeholder = normalize_responses_instructions_placeholder(
                config.responses_instructions_placeholder,
                protocol=config.protocol,
            )
        except ValueError as exc:
            raise LLMProviderError(str(exc)) from exc
    profile = resolve_profile(config.responses_profile)
    search_enabled = (request.allow_tool_calls and request.builtin_search
                      and "web_search" in profile.hosted_tools)
    if not search_enabled and any(
        item.get("type") == "web_search_call"
        for message in request.messages for item in (message.native_content or [])
    ):
        raise LLMProviderError("搜索未启用，不能回放原生搜索状态。")
    payload: dict[str, Any] = {
        "model": request.model,
        "input": serialize_input_items(
            request.messages, prepared_images, provider_id=config.id,
            profile_id=(profile.profile_id if request.allow_tool_calls
                        and request.builtin_search else ""),
            allow_plaintext_reasoning=profile.allow_plaintext_reasoning,
        ),
        "store": STORE,
        "stream": stream,
        "include": list(INCLUDE_ENCRYPTED_REASONING),
        "max_output_tokens": request.max_output_tokens,
    }
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.allow_tool_calls and request.builtin_search and "web_search" in profile.hosted_tools:
        payload["include"].append("web_search_call.action.sources")
    if request.system_prompt:
        if config.responses_system_prompt_placement == "developer_input":
            payload["instructions"] = instructions_placeholder
            payload["input"].insert(0, {"role": "developer", "content": request.system_prompt})
        else:
            payload["instructions"] = request.system_prompt
    if request.allow_tool_calls:
        from quickquip.llm.provider.owner import resolve_wire_model

        tools = serialize_responses_tools(
            request.tools, profile, builtin_search=request.builtin_search,
            allow_hosted_tools=request.allow_hosted_tools,
            image_generation=config.responses_image_generation,
            wire_model=resolve_wire_model(config, request.model),
        )
        if tools:
            payload["tools"] = tools
            # tool_choice/parallel 仅在 function specs 存在时发送；裸请求的
            # hosted-only 声明与旧中转注入 no-tools 分支同形（最小形状）。
            if request.tools:
                payload["tool_choice"] = request.tool_choice
                payload["parallel_tool_calls"] = True
    reasoning = reasoning_control(
        config, profile, tier=request.reasoning_effort or None
    )
    if reasoning is not None:
        payload["reasoning"] = reasoning
    if profile.service_tier is not None:
        payload["service_tier"] = profile.service_tier
    return payload


def serialize_input_items(
    messages: list,
    prepared_images: list[list[LLMImageInput]],
    *,
    provider_id: str,
    profile_id: str = "",
    allow_plaintext_reasoning: bool = False,
) -> list[dict[str, Any]]:
    declared: set[str] = set()
    answered: set[str] = set()
    input_items: list[dict[str, Any]] = []
    # function_call_output 不能携带图片：工具结果图片在完整工具批次结束
    # 后合成一条 user 消息统一 flush（批次中途不 flush，保持配对连续）。
    pending_tool_images: list[LLMImageInput] = []

    def _fail(detail: str) -> LLMProviderError:
        return LLMProviderError(f"[{provider_id}] OpenAI Responses 序列化失败：{detail}")

    def _declare(call_id: Any) -> str:
        if not isinstance(call_id, str) or not call_id:
            raise _fail("function call 缺少 call_id。")
        if call_id in declared:
            raise _fail(f"function call_id {call_id} 被重复声明。")
        declared.add(call_id)
        return call_id

    def _flush_tool_images() -> None:
        nonlocal pending_tool_images
        if not pending_tool_images:
            return
        content: list[dict[str, Any]] = []
        for item in pending_tool_images:
            if item.source_url and item.source_url.startswith("sticker:"):
                content.append({"type": "input_text", "text": f"[工具图片：{item.source_url}]"})
            content.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{item.media_type};base64,{item.data_base64}",
                }
            )
        content.append({"type": "input_text", "text": TOOL_IMAGE_FLUSH_NOTICE})
        input_items.append({"role": "user", "content": content})
        pending_tool_images = []

    for message, image_inputs in zip(messages, prepared_images, strict=True):
        if message.role != "tool":
            _flush_tool_images()
        if message.role == "assistant" and message.native_content is not None:
            # native_content 两个写入方在此汇流：当前工具循环的当轮续接
            # （内存直传，同 provider/model）与历史投影的跨轮原生回放
            # （history_projection 已完成 owner 五元组校验与确定性守门）。
            items = validate_output_items(
                message.native_content,
                provider_id=provider_id,
                allow_plaintext_reasoning=allow_plaintext_reasoning,
            )
            for item in items:
                if item.get("type") == "function_call":
                    _declare(item.get("call_id"))
            input_items.extend(_prepare_native_input_item(item) for item in items)
            continue
        if message.role == "tool":
            call_id = message.tool_call_id
            if not isinstance(call_id, str) or not call_id:
                raise _fail("工具输出缺少 call_id。")
            if call_id not in declared:
                raise _fail(f"function 输出没有前置声明的 call_id {call_id}。")
            if call_id in answered:
                raise _fail(f"call_id {call_id} 被重复应答。")
            answered.add(call_id)
            input_items.append(
                {"type": "function_call_output", "call_id": call_id, "output": message.content}
            )
            pending_tool_images.extend(image_inputs)
            continue
        if message.role == "assistant" and message.tool_calls:
            if message.content:
                input_items.append({"role": "assistant", "content": message.content})
            from quickquip.llm.responses_capabilities import RESPONSES_STANDALONE_SEARCH

            for call in message.tool_calls:
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": _declare(call.id),
                        **({"name": "run", "namespace": "web"}
                           if call.name == "web_run"
                           and profile_id in RESPONSES_STANDALONE_SEARCH
                           else {"name": call.name}),
                        "arguments": call.arguments_json or "{}",
                    }
                )
            continue
        if message.role == "user" and image_inputs:
            content: list[dict[str, Any]] = []
            if message.content:
                content.append({"type": "input_text", "text": message.content})
            content.extend(
                {
                    "type": "input_image",
                    "image_url": f"data:{item.media_type};base64,{item.data_base64}",
                }
                for item in image_inputs
            )
            input_items.append({"role": "user", "content": content})
            continue
        input_items.append({"role": message.role, "content": message.content})

    _flush_tool_images()
    unanswered = declared - answered
    if unanswered:
        first = sorted(unanswered)[0]
        raise _fail(f"function call_id {first} 没有对应结果。")
    return input_items


def _prepare_native_input_item(item: dict[str, Any]) -> dict[str, Any]:
    copied = deepcopy(item)
    # Responses API 输入契约中 web_search_call.action 及其可选列表字段均为
    # 可选而非显式 nullable：发送副本省略显式 None，避免上游拒绝 null。
    if copied.get("type") == "web_search_call":
        action = copied.get("action")
        if "action" in copied and action is None:
            del copied["action"]
        elif isinstance(action, dict):
            for key in ("queries", "sources"):
                if key in action and action[key] is None:
                    del action[key]
    return copied
