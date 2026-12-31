from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from quickquip.llm.surface_plan import SurfacePlan
    from quickquip.llm.skills import LoadedSkill, SkillActivationState


@dataclass(slots=True)
class LLMToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(slots=True)
class LLMToolCall:
    id: str
    name: str
    arguments_json: str


@dataclass(slots=True)
class LLMInlineImage:
    """Validated in-memory image bytes for one provider request only."""

    data: bytes = field(repr=False)
    media_type: str = ""
    source_label: str = ""


@dataclass(slots=True)
class LLMToolOutput:
    """Provider-neutral tool handler output before registry call metadata is added."""

    content: str
    images: list[LLMInlineImage] = field(default_factory=list)
    is_error: bool = False
    search_metadata: dict[str, Any] | None = None


@dataclass(slots=True)
class LLMConversationMessage:
    role: str
    content: str = ""
    image_urls: list[str] = field(default_factory=list)
    inline_images: list[LLMInlineImage] = field(default_factory=list)
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_tool_error: bool = False
    thinking_blocks: list[Any] = field(default_factory=list)
    # 协议原生 assistant 内容块（§7.2 原生路径）：Claude 的有序 content /
    # Gemini 的有序 parts / OpenAI Responses 的有序 output items。设置时
    # 序列化端原样深拷贝使用，不再从 content/tool_calls/thinking_blocks
    # 重建——原生已有正文/calls 时不能追加通用副本。写入方：重放投影
    # （owner 校验后），以及 openai_responses 当前工具循环的当轮续接
    # （tool_loop.py PR-A 契约）。
    native_content: list[Any] | None = None
    # native_content 内密文的生成思考档位（回放投影自 owner.extra["effort"]
    # 投影，仅原生路径消息携带）：per-effort 计量按该消息来源档而非当前
    # 请求档，未标注（None）回落当前档。
    native_effort: str | None = None


@dataclass(slots=True)
class LLMToolResult:
    call_id: str
    name: str
    content: str
    images: list[LLMInlineImage] = field(default_factory=list)
    is_error: bool = False
    search_metadata: dict[str, Any] | None = None


@dataclass(slots=True)
class ToolExecutionContext:
    group_id: int | str
    user_id: int | str
    sender_name: str
    provider_id: str
    model: str
    chat_scope: str | None = None
    chat_type: str = "group"
    sender_role: str = "unknown"
    memory_sources: dict[str, dict[str, str]] = field(default_factory=dict)
    # 请求级群聊历史能力（#72）：HistoryToolState，随本 context 生命周期
    # 存亡；None = 本请求未启用（工具面已过滤，handler 双重校验兜底）。
    # 以 Any 引用避免 llm.tools ↔ llm.history_tools 循环导入。
    history: object | None = None
    # Sticky per-request retention boundary, including replies without an Agent Loop.
    ephemeral_touched: bool = False
    # Request-owned standalone search executor; never shared across sessions.
    web_search: object | None = None
    # Per-request cumulative token budget for query_group_quotes (#343).
    quote_query_tokens_used: int = 0
    skill_activations: SkillActivationState | None = None
    skill_catalog: dict[str, LoadedSkill] | None = None
    surface_plan: SurfacePlan | None = None
    # 工具产出、需要直接发给用户的外发图片（与回喂模型的 images 语义相反）。
    # 每次请求新建的 context 即累加器，service 在工具循环结束后统一收进回复结果。
    outbound_images: list[LLMInlineImage] = field(default_factory=list)
    # 模型产出图片被超限 / 限流 / 数量上限丢弃的原因码记录，供回复收尾区分
    # 「模型未产出正文」与「图片全部被过滤」。
    generated_image_drops: list[str] = field(default_factory=list)
    # 表情包（Stickers）当轮运行态：瞬态媒体引用映射、预留待发气泡与检视计数。
    media_sources: dict[str, Any] = field(default_factory=dict)
    outbound_stickers: list[Any] = field(default_factory=list)
    sticker_inspects_used: int = 0
    # 成员档案（Member Profiles）当轮运行态：单轮最多触发 1 次 Archivist 写入 + Ring-1 可信 QQ。
    archivist_update_used: bool = False
    trusted_qqs: frozenset[str] = field(default_factory=frozenset)
    is_non_vision: bool = False
    trigger_kind: object | None = None
    parent_cancel_check: Callable[[], None] | None = None
    persona_id: str | None = None
    message_id: str | None = None


# 单次回复允许携带的工具外发图片上限，防 prompt injection 驱动的刷图
MAX_OUTBOUND_TOOL_IMAGES = 3


def outbound_images_payload(context: ToolExecutionContext) -> list[str]:
    """把 context 累积的外发图片转成 base64 列表（超上限部分丢弃）。"""
    return [
        base64.b64encode(image.data).decode("ascii")
        for image in context.outbound_images[:MAX_OUTBOUND_TOOL_IMAGES]
    ]


@dataclass(slots=True)
class LLMSceneMessage:
    """A group of consecutive human messages between bot replies.

    Internal intermediate representation used during prompt assembly.
    Each scene becomes a single role="user" message at provider time,
    maintaining user/assistant alternation across all three providers.
    """

    speakers: list[dict[str, str]]
    images: list[str]
    scene_type: str  # "history", "recent", or "current"


SCENE_MARKER_CONTEXT = "【上文】"
SCENE_MARKER_CURRENT = "【当前提问】"
SCENE_MARKER_LIVE = "【现场】"
