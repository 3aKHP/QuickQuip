"""
LLM Service — framework-agnostic core.

Moved from ``plugins/llm_runtime.py`` so that the business logic lives
inside ``quickquip/`` with no NoneBot2 dependency.  The NoneBot2 plugin
layer now re-exports from here via ``plugins/llm_runtime.py``.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from copy import deepcopy
from contextlib import ExitStack
import json
from datetime import datetime
import logging
from pathlib import Path
import threading
from time import monotonic
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from quickquip.chat.config import BEIJING_TIMEZONE
from quickquip.common.sensitive_filter import (
    DEFAULT_BLOCK_REPLY,
    SCRUB_PLACEHOLDER,
    SensitiveFilter,
    get_filter as _get_sensitive_filter,
    log_hits as _log_sensitive_hits,
    reload_filter as _reload_sensitive_filter,
)
from quickquip.llm.provider.metrics import provider_request_metrics
from quickquip.llm.provider.scheduler import CallPriority, provider_call_priority
from quickquip.llm.capability_pack import (
    USE_CAPABILITY_TOOL_NAME,
    CapabilityPackConcurrencyPool,
)
from quickquip.llm.subagents import SubAgentRunner

from quickquip.llm.config import (
    DISABLED_PROVIDER_REPLY,
    LLMConfig,
    PersonaConfig,
    ProviderConfig,
    provider_builtin_search_active,
)
from quickquip.llm.responses_capabilities import RESPONSES_STANDALONE_SEARCH
from quickquip.llm.history_projection import HistoryProjectionError
from quickquip.llm.epoch_history import select_history, window_start
from quickquip.llm.history_safety import prepare_safe_history
from quickquip.llm.loop_budget import (
    LoopBudget,
    LoopBudgetExceeded,
    current_loop_budget,
    limit_loop_time,
    loop_budget_scope,
)
from quickquip.llm.request_budget import (
    RequestBudgetExceeded,
    derive_replay_budget,
    enforce_request_budget,
)
from quickquip.llm.agent_records import LoopStatus, TriggerKind
from quickquip.llm.service_parts.agent_runtime import DeliveryAborted, TurnRecorder
from quickquip.llm.service_parts.scope_gate import (
    PASSIVE_TRIGGER_KINDS, PassivePreempted, QueuePatienceExceeded, ScopeGate,
)
from quickquip.llm.store_parts.conversation import MAX_STORED_CONVERSATION_MESSAGES
from quickquip.llm.store_parts.agent_records import (
    AgentStoreError, LoopNotWritable, ScopeGenerationMismatch,
)
from quickquip.llm.identity import (
    IdentityIndex,
    collect_known_participants,
    collect_mention_profiles,
)
from quickquip.common.identity_sources import IdentityRepository, identities
from quickquip.llm.image_preprocessor import ImageDescription, ImagePreprocessor
from quickquip.llm.image_routing import (
    FORWARD_IMAGE_CONTEXT_PREFIX,
    RECENT_IMAGE_CONTEXT_PREFIX,
)
from quickquip.llm.mcp import MCPClientManager
from quickquip.llm.persona_compiler import (
    PersonaV3Compiled,
    compile_persona_v3,
    is_persona_v3,
    should_inject_dialogue_examples,
)
from quickquip.llm.prompting import (
    build_messages,
    build_system_prompt,
    build_turn_envelope_segments,
    merge_image_urls,
)
from quickquip.llm.token_estimate import estimate_tokens
from quickquip.llm.envelope_cache import EnvelopeBreakdownCache
from quickquip.llm.epoch import (
    EpochKey,
    EpochManager,
    EpochParams,
    EpochRead,
    estimate_rows_budget,
)
from quickquip.llm.provider import (
    LLMProviderError,
    LLMRequest,
    build_provider_client,
)
from quickquip.llm.provider.moderation import (
    format_provider_error_reply,
    is_moderation_rejection,
    provider_error_log_detail,
)
from quickquip.llm.provider.owner import build_response_owner, primary_endpoint_url
from quickquip.llm.sanitize import sanitize_error_message
from quickquip.llm.quick_judge import (
    QuickJudgeResult as QuickJudgeResult,  # noqa: F401 — re-exported for callers/tests
    run_quick_judge,
    run_quick_judge_detailed,
)
from quickquip.llm.reply_chain import (
    BUDGET_EXCEEDED_REPLY,
    LLM_RULE_NAME as LLM_RULE_NAME,  # noqa: F401 — re-exported via plugins/llm_runtime
    MAX_QUOTED_MESSAGE_CHARS as MAX_QUOTED_MESSAGE_CHARS,  # noqa: F401 — re-exported via plugins/llm_runtime
    TurnRequestAssembler,
    build_raw_turn_text,
    finalize_reply,
    image_caption_blob,
    normalize_turn_input,
    reply_result,
    resolve_empty_reply_placeholder,
)
from quickquip.llm.reply_types import ChatTurnRequest, ReplyFence, ReplyResult
from quickquip.llm.session import (
    ParentCancelled,
    SessionIdentity,
    SessionInvalidated,
    SessionStoreError,
)
from quickquip.llm.service_parts.constants import (
    MAX_MEMORY_RETRIEVAL_ITEMS as MAX_MEMORY_RETRIEVAL_ITEMS,
    DEFAULT_ENABLED_TOOLS as DEFAULT_ENABLED_TOOLS,  # noqa: F401 — re-exported via plugins/llm_runtime
    MAX_STORED_MEMORY_ITEMS as MAX_STORED_MEMORY_ITEMS,  # noqa: F401 — re-exported via plugins/llm_runtime
    MAX_TRIGGER_CONTEXT_MESSAGES,
    PASSIVE_LOOP_MAX_MODEL_CALLS,
    PASSIVE_LOOP_MAX_PHYSICAL_ATTEMPTS,
    PASSIVE_LOOP_MAX_TOOL_ROUNDS,
    PASSIVE_LOOP_WALL_CLOCK_BUDGET_S,
    PASSIVE_TRIGGER_QUEUE_PATIENCE_S,
    PRIVATE_UNAVAILABLE_TOOLS as PRIVATE_UNAVAILABLE_TOOLS,  # noqa: F401 — re-exported via plugins/llm_runtime
    SEARCH_TOOL_FAILSAFE_MAX_CALLS_PER_ROUND,
    SEARCH_TOOL_FAILSAFE_MAX_ROUNDS,
    SEARCH_TOOL_NAME,
)
from quickquip.llm.service_parts import (
    DrawSvgToolMixin,
    HealthMixin,
    ImagesMixin,
    McpLifecycleMixin,
    ProfileToolMixin,
    QuoteToolMixin,
    ScheduleMessagesToolMixin,
    SingleShotEntriesMixin,
    SkillsToolMixin,
    ScopeMixin,
    StateMixin,
    ToolMixin,
)
from quickquip.llm.usage import (
    envelope_meter,
    epoch_meter,
    epoch_rows_meter,
    media_meter,
    patch_meter,
    usage_scope,
)
from quickquip.llm.settings import ResolvedGroupSettings, resolve_group_settings
from quickquip.llm.store import LLMStore
from quickquip.llm.surface_plan import render_capability_catalog
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.runtime_snapshot import RuntimeSnapshotMixin, chat_model_entry, snapshot_entry
from quickquip.llm.history_tools import HistoryToolState
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tools import (
    LLMConversationMessage,
    LLMToolSpec,
    ToolExecutionContext,
    outbound_images_payload,
)
from quickquip.llm.vocab import VocabIndex
from quickquip.common.paths import (
    LLM_DB_PATH,
    LLM_IDENTITIES_YAML_PATH,
    LLM_VOCAB_YAML_PATH,
)
from quickquip.search.web_search import SearXNGSearchClient, format_search_response  # noqa: F401

if TYPE_CHECKING:
    from quickquip.chat.message_stats import GroupStatsTracker
    from quickquip.chat.rule_switch import GroupRuleSwitch
    from quickquip.common.recent_message_buffer import RecentMessageBuffer



from quickquip.common.paths import LLM_CONFIG_DB_PATH

CONFIG_PATH = LLM_CONFIG_DB_PATH
DB_PATH = LLM_DB_PATH
VOCAB_PATH = LLM_VOCAB_YAML_PATH
IDENTITY_PATH = LLM_IDENTITIES_YAML_PATH
_GROUP_CACHE_MAX = 512


logger = logging.getLogger(__name__)

_PASSIVE_BUDGET_REASON = "passive_budget_exceeded"


class LLMService(
    RuntimeSnapshotMixin,
    ScopeMixin,
    ToolMixin,
    McpLifecycleMixin,
    DrawSvgToolMixin,
    ProfileToolMixin,
    QuoteToolMixin,
    ScheduleMessagesToolMixin,
    SkillsToolMixin,
    SingleShotEntriesMixin,
    ImagesMixin,
    HealthMixin,
    StateMixin,
):
    def __init__(
        self,
        config_path: str | Path = CONFIG_PATH,
        db_path: str | Path = DB_PATH,
        vocab_path: str | Path = VOCAB_PATH,
        identity_path: str | Path = IDENTITY_PATH,
        image_preprocessor: ImagePreprocessor | None = None,
        config: LLMConfig | None = None,
        config_service=None,
    ):
        self.config_path = Path(config_path)
        self.config_dir = config_service.config_dir if config_service is not None else (
            self.config_path.parent.parent if self.config_path.parent.name == "managed"
            else self.config_path.parent.parent / "config"
        )
        self.vocab_path = Path(vocab_path)
        self.identity_path = Path(identity_path)
        self.tool_registry = ToolRegistry()
        self.mcp_manager = MCPClientManager()
        self.image_preprocessor = image_preprocessor
        self.stats_tracker: "GroupStatsTracker | None" = None
        # 逐 Turn 交付出口（§5.1）：由适配层绑定；enabled 且缺失时属编程错误。
        self._delivery_sink = None
        self.rule_switch: "GroupRuleSwitch | None" = None
        self.recent_message_buffer: "RecentMessageBuffer | None" = None
        # #72 群历史查询服务（app 层注入；None = 未绑定，工具不执行）
        self.group_history_service = None
        # #343 群语录存储（app 层注入；None = 未绑定，工具不执行）
        self.group_quote_store = None
        # v1.18 表情包业务服务、撤回校验器与收藏限流器（app 层注入）
        self.sticker_service = None
        self._sticker_recall_checker = None
        self._sticker_collect_rate_limiter = None
        # v1.18 成员档案业务服务、撤回校验器与写入限流器（app 层注入）
        self.profile_service = None
        self._profile_recall_checker = None
        self._profile_write_rate_limiter = None
        # v1.18 薄型 SubAgent 运行器与 auto-dream 后台静默整理服务/调度器
        self.subagent_runner = SubAgentRunner()
        self._auto_dream_service = None
        self._auto_dream_scheduler = None
        self._init_mcp_lifecycle()
        self._session_presets: dict[str, str] = {}
        # 会话纪元锚点表（进程内）：进程重启 = 冷一次缓存，首请求按 CTX 跨度懒初始化
        self._epochs = EpochManager()
        # 最近一封信封的分段分解（进程内旁路，纪元看板实时态数据源）
        self._envelope_cache = EnvelopeBreakdownCache()
        # Slot admission precedes settings resolution and request assembly.
        self._scope_gate = ScopeGate()
        self._capability_pack_pool = CapabilityPackConcurrencyPool()
        self._chat_config_revisions: dict[str, int] = {}
        self._recall_tombstones_lock = threading.Lock()
        self._recall_tombstones: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._init_error: str | None = None

        self._register_builtin_tools()
        self.config_service = config_service
        if config is None:
            if self.config_service is None:
                from quickquip.llm.config_service import ConfigService
                self.config_service = ConfigService(self.config_path)
                from quickquip.common.paths import CONFIG_LLM_TOML
                from quickquip.llm.config_runtime import initialize_for_bot
                initialize_for_bot(
                    self.config_service,
                    CONFIG_LLM_TOML if self.config_path == CONFIG_PATH else None
                )
            from quickquip.llm.config_document import compile_published_document
            published = self.config_service.read("published")
            config = compile_published_document(
                published["document"],
                config_dir=self.config_dir,
                revision=published["revision"],
            )
        if self.config_service is not None:
            self.scope_settings = self.config_service.scope_settings
        else:
            from quickquip.llm.scope_settings import ScopeSettingsRepository
            from quickquip.llm.config_store import ConfigStore
            from quickquip.llm.config_document import empty_document
            scope_path = Path(db_path).with_name("scope_configuration.db")
            if not scope_path.exists():
                ConfigStore(scope_path).create(empty_document())
            self.scope_settings = ScopeSettingsRepository(scope_path)
        self.config = config
        self._init_configuration_leases()
        # skills 需要在 config 就位后做启动注册；空目录时留待每轮构建系统
        # 提示时惰性注册（热部署，无 reload 钩子）。
        self._init_skills()
        self.register_skill_tools()

        self._identity_repository = (
            identities
            if Path(self.identity_path) == identities.path
            else IdentityRepository(self.identity_path)
        )
        try:
            self.store = LLMStore(db_path, identity_repository=self._identity_repository)
        except Exception as exc:
            logger.exception("LLMStore 初始化失败")
            self.store = None  # type: ignore[assignment]
            self._init_error = f"数据库初始化失败：{exc}"

        if self.image_preprocessor is None:
            try:
                self.rebuild_image_preprocessor()
            except Exception:
                logger.exception("image_preprocessor 初始化失败")

        try:
            self.vocab = VocabIndex.from_file(self.vocab_path)
        except Exception as exc:
            logger.exception("vocab 加载失败")
            self.vocab = VocabIndex()
            if not self._init_error:
                self._init_error = f"词表加载失败：{exc}"

        self._group_vocabs: OrderedDict[str, VocabIndex] = OrderedDict()

    def bind_auto_dream(self, service, scheduler=None) -> None:
        """注入后台静默整理服务与调度器（app 层惰性装配）。"""
        self._auto_dream_service = service
        self._auto_dream_scheduler = scheduler

    @property
    def auto_dream_service(self):
        return getattr(self, "_auto_dream_service", None)

    @property
    def auto_dream_scheduler(self):
        return getattr(self, "_auto_dream_scheduler", None)

    async def shutdown(self, *, timeout: float | None = None) -> None:
        started = monotonic()
        dream_scheduler = getattr(self, "_auto_dream_scheduler", None)
        dream_service = getattr(self, "_auto_dream_service", None)
        if dream_scheduler is not None:
            dream_timeout = None if timeout is None else min(timeout, 3.0)
            try:
                await dream_scheduler.shutdown(timeout=dream_timeout)
            except Exception:
                logger.exception("auto_dream_scheduler.shutdown failed")
        elif dream_service is not None:
            dream_timeout = None if timeout is None else min(timeout, 3.0)
            try:
                await dream_service.shutdown(timeout=dream_timeout)
            except Exception:
                logger.exception("auto_dream_service.shutdown failed")
        runner = getattr(self, "subagent_runner", None)
        if runner is not None:
            subagent_timeout = None if timeout is None else min(timeout, 3.0)
            try:
                await runner.shutdown(timeout=subagent_timeout)
            except Exception:
                logger.exception("subagent_runner.shutdown failed")
        remaining = (
            None
            if timeout is None
            else max(min(timeout, 0.5), timeout - (monotonic() - started))
        )
        await super().shutdown(timeout=remaining)

    def _resolve_vocab(self, group_id: str) -> VocabIndex:
        if not group_id:
            return self.vocab
        cache_key = str(group_id)
        cached = self._group_vocabs.get(cache_key)
        if cached is not None:
            return cached
        group_path = self.vocab_path.parent / cache_key / "vocab.yaml"
        if group_path.exists():
            group_vocab = VocabIndex.from_file(group_path)
            merged = self.vocab.merge(group_vocab)
        else:
            merged = self.vocab
        if len(self._group_vocabs) >= _GROUP_CACHE_MAX:
            self._group_vocabs.popitem(last=False)
        self._group_vocabs[cache_key] = merged
        return merged

    @property
    def storage_available(self) -> bool:
        """Conversation storage can serve persistent chat and deployment readiness."""
        return self.store is not None and not self.store._unavailable

    @property
    def identities(self) -> IdentityIndex:
        return self._identity_repository.snapshot("").index

    @identities.setter
    def identities(self, value: IdentityIndex) -> None:
        self._identity_repository.set_base_index(value)

    def _resolve_identities(self, group_id: str) -> IdentityIndex:
        return self._identity_repository.snapshot(group_id).index

    def group_identities(self, group_id: str) -> IdentityIndex:
        """按群返回合并后的身份索引，供装配层等外部调用方使用。"""
        return self._resolve_identities(group_id)

    def reload_config(self) -> LLMConfig:
        if self.config_service is None:
            return self.config
        from quickquip.llm.config_document import compile_published_document
        published = self.config_service.read("published")
        config = compile_published_document(
            published["document"],
            config_dir=self.config_dir,
            revision=published["revision"],
        )
        if config.mcp != self.config.mcp:
            raise RuntimeError("MCP 配置更新须通过配置应用任务执行")
        self.activate_configuration(self.prepare_configuration(config))
        _reload_sensitive_filter()
        self.rebuild_image_preprocessor()
        self.vocab = VocabIndex.from_file(self.vocab_path)
        self._identity_repository.invalidate()
        identities.invalidate()
        self._group_vocabs.clear()
        return self.config

    def reload_personas(self) -> tuple[int, str | None]:
        """Reload independent files from ``config/personas/``.

        Does **not** touch providers / MCP / runtime — those stay as loaded at
        startup, since reloading them requires restarting provider clients and
        reinitialising MCP sessions. Returns ``(count, error_message)``; on
        error or an empty result, the previous ``self.config.personas`` is kept.
        """
        try:
            from quickquip.llm.personas import load_personas
            new_personas = load_personas(self.config_dir / "personas")
        except Exception as exc:
            return 0, str(exc)
        if not new_personas:
            return 0, "配置中没有可用的人格"
        runtime = self.config.runtime
        if runtime.default_persona not in new_personas:
            runtime = replace(runtime, default_persona=next(iter(new_personas)))
        self.config = replace(self.config, personas=new_personas, runtime=runtime)
        return len(new_personas), None

    def get_chat_settings(
        self, chat_id: int | str, chat_type: str = "group"
    ) -> ResolvedGroupSettings:
        scope_key = self.build_chat_scope_key(chat_id, chat_type)
        settings = resolve_group_settings(self.scope_settings, self.config, scope_key)
        if chat_type == "private":
            settings = replace(
                settings,
                enabled=self.store.private_chat_active(str(chat_id))
                if self.store is not None
                else False,
                allow_at=False,
            )
        return settings

    def get_group_settings(self, group_id: int | str) -> ResolvedGroupSettings:
        return self.get_chat_settings(group_id, chat_type="group")

    def _update_chat_settings(
        self, chat_id: int | str, chat_type: str = "group", **fields: object
    ) -> None:
        scope_key = self.build_chat_scope_key(chat_id, chat_type)
        if self.config_service is not None:
            self.config_service.update_group_override(scope_key, **fields)
        elif self.scope_settings is not None:
            self.scope_settings.update_group_settings(scope_key, **fields)
        else:
            raise RuntimeError(self.config.load_error or "LLM 配置不可用")

    def _build_system_prompt(
        self,
        persona: PersonaConfig,
        group_id: int | str,
        chat_type: str,
        tool_specs: Sequence[LLMToolSpec],
        provider_style_overrides: str = "",
        session_preset: str = "",
        provider_id: str | None = None,
        builtin_search_active: bool = False,
        search_mode: str | None = None,
        skills_catalog_block: str = "",
        compiled_persona: PersonaV3Compiled | None = None,
        capability_catalog_block: str = "",
    ) -> str:
        return build_system_prompt(
            persona=persona,
            group_id=group_id,
            tool_specs=tool_specs,
            search_tool_name=SEARCH_TOOL_NAME,
            search_mode=(
                search_mode if search_mode is not None else (
                    "builtin" if builtin_search_active else
                    ("searxng" if self.config.auto_search.enabled
                     and self.config.runtime.tool_calling_enabled else "none")
                )
            ),
            chat_type=chat_type,
            provider_style_overrides=provider_style_overrides,
            session_preset=session_preset,
            skills_catalog_block=skills_catalog_block,
            compiled_persona=compiled_persona,
            capability_catalog_block=capability_catalog_block,
        )

    def _build_turn_envelope(
        self,
        group_id: int | str,
        chat_type: str,
        prompt: str,
        memories: list[dict[str, object]],
        participants: list[dict[str, Any]] | None = None,
        mention_profiles: list[dict[str, Any]] | None = None,
        persona_lore: list[object] | tuple[object, ...] | None = None,
        passive_capability_forbidden: bool = False,
        passive_sticker_collect_forbidden: bool = False,
        passive_sticker_send_forbidden: bool = False,
        stickers_block: str = "",
        profile_card_level: int = 0,
    ) -> dict[str, str]:
        # 时钟唯一注入点：信封以外的 prompt 组装全链路无时钟。返回分段分解，
        # join 由 TurnRequestAssembler 统一执行（字节口径单点）。
        mp_cfg = self.config.member_profiles
        effective_card_level = (
            profile_card_level
            if self.is_profiles_enabled(group_id, chat_type)
            else max(profile_card_level, 2)
        )
        return build_turn_envelope_segments(
            now=datetime.now(ZoneInfo(BEIJING_TIMEZONE)),
            prompt=prompt,
            memories=memories,
            vocab=self._resolve_vocab(str(group_id)),
            chat_type=chat_type,
            participants=participants,
            mention_profiles=mention_profiles,
            persona_lore=persona_lore,
            passive_capability_forbidden=passive_capability_forbidden,
            passive_sticker_collect_forbidden=passive_sticker_collect_forbidden,
            passive_sticker_send_forbidden=passive_sticker_send_forbidden,
            stickers_block=stickers_block,
            profile_card_level=effective_card_level,
            envelope_max_participants=mp_cfg.envelope_max_participants,
            envelope_max_summary_chars=mp_cfg.envelope_max_summary_chars,
            envelope_max_tokens=mp_cfg.envelope_max_tokens,
        )

    def _collect_mention_profiles(
        self,
        *,
        chat_id: int | str,
        mentioned_qq_ids: list[str],
        prompt: str,
        quoted_text: str,
        forward_text: str,
        history: list[dict[str, object]],
        scene_patch: list[dict[str, str]] | None,
        current_user_id: str,
        quoted_user_id: str,
    ) -> list[dict[str, Any]]:
        """信封档案编排下沉薄委托：本体在 ``llm/identity.py``。"""
        profile_svc = getattr(self, "profile_service", None)
        if profile_svc is not None and not self.is_profiles_enabled(chat_id, "group"):
            profile_svc = None
        return collect_mention_profiles(
            self._resolve_identities(str(chat_id)),
            mentioned_qq_ids=mentioned_qq_ids,
            prompt=prompt,
            quoted_text=quoted_text,
            forward_text=forward_text,
            history=history,
            scene_patch=scene_patch,
            current_user_id=current_user_id,
            quoted_user_id=quoted_user_id,
            profile_service=profile_svc,
            group_id=str(chat_id),
        )

    @snapshot_entry
    async def quick_judge(self, prompt: str, max_tokens: int | None = None) -> str:
        """
        一次性极速判定的纯文本契约（现存调用方：draw_svg 内容裁决）。
        结构化判定（awakening、context_rules）走
        ``quick_judge_detailed``。不走群配置、不注入记忆、不启用工具，
        只发单条 system+user；优先使用 [triggers.quick_judge] 配置的
        provider/model，max_tokens 缺省沿用其 max_tokens。
        """
        # 薄委托：通道本体在 quickquip.llm.quick_judge。显式传本模块级
        # build_provider_client，保持既有 patch 点有效，且不向通道传递 self。
        return await run_quick_judge(
            self.config, prompt, max_tokens, client_builder=build_provider_client
        )

    @snapshot_entry
    async def quick_judge_detailed(
        self, prompt: str, max_tokens: int | None = None
    ) -> QuickJudgeResult:
        """``quick_judge`` 的结构化内部通道：按结果类别返回诊断字段，
        不抛 provider 异常。诊断只含 provider/model/类别/finish reason/
        token/耗时，禁止携带 prompt、模型原始响应、凭据或 endpoint。"""
        return await run_quick_judge_detailed(
            self.config, prompt, max_tokens, client_builder=build_provider_client
        )

    def persona_interest_topics(self, persona_id: str) -> list[str]:
        """persona extras 中 awakening 兴趣话题的窄读取（清洗为非空字符串列表）。

        配置形状知识归 persona 所有者；唤醒域经 ``PersonaTopicsSource``
        结构化接口消费，不直达 ``config.personas`` 内部。
        """
        persona = self.config.personas.get(persona_id)
        if persona is None:
            return []
        topics = persona.extras.get("awakening", {}).get("interest_topics", [])
        if not isinstance(topics, list):
            return []
        return [str(t).strip() for t in topics if str(t).strip()]

    def bind_delivery_sink(self, sink) -> None:
        """绑定逐 Turn 交付出口（adapters 装配时调用）。"""
        self._delivery_sink = sink

    def _build_request_guard(self, provider: ProviderConfig):
        """逐轮预算门禁闭包（§8.3）：超限以 DeliveryAborted 终止 Loop。"""
        from quickquip.llm.service_parts.agent_runtime import DeliveryAborted

        def _guard(request: LLMRequest) -> None:
            try:
                enforce_request_budget(self.config, provider, request)
            except RequestBudgetExceeded as exc:
                logger.warning(
                    "request budget exceeded mid-loop provider=%s model=%s: %s",
                    provider.id, request.model, exc,
                )
                raise DeliveryAborted("request_budget_exceeded") from exc

        return _guard

    def _sweep_published_history(self, scope_key: str) -> None:
        self.store.crop_conversation_messages(
            scope_key, floor_seq=self._epochs.oldest_floor_seq(scope_key),
            keep_last=MAX_STORED_CONVERSATION_MESSAGES,
        )
        self.maintain_agent_retention(scope_key)

    def maintain_agent_retention(self, scope_key: str) -> None:
        """D5 保留维护（§8.4）：Loop 关闭后调用，按三上限清理最旧完整 Loop。

        数量或字节硬上限要求删除活动记录时，先推进受影响纪元再清理。
        """
        from quickquip.llm.store_parts.agent_records import RetentionPolicy

        policy = RetentionPolicy(
            retention_days=self.config.runtime.agent_record_retention_days,
            max_loops=self.config.runtime.agent_record_max_loops_per_scope,
            max_bytes=self.config.runtime.agent_record_max_bytes_per_scope,
        )
        report = self.store.prune_closed_loops(
            scope_key, (), policy, active_floor_seq=self._epochs.oldest_floor_seq(scope_key),
        )
        if report.required_floor_seq is not None:
            self._epochs.advance_scope(
                scope_key, report.required_floor_seq, store=self.store, reason="retention",
            )
            self._skill_activations.clear_scope(scope_key)
            report = self.store.prune_closed_loops(
                scope_key, (), policy, active_floor_seq=self._epochs.oldest_floor_seq(scope_key),
            )
        if report.deleted_loop_ids:
            logger.info(
                "agent record pruned scope=%s loops=%d",
                scope_key, len(report.deleted_loop_ids),
            )
        if report.blocked_active_anchors:
            logger.info(
                "agent record hard cap blocked by active epoch scope=%s anchors=%s",
                scope_key, list(report.blocked_active_anchors),
            )

    def _merge_image_urls(self, *collections: list[str]) -> list[str]:
        return merge_image_urls(*collections)


    def _build_messages(
        self,
        *,
        prompt: str,
        image_urls: list[str],
        history: list[dict[str, str]],
        recent_messages: list[dict[str, str]] | None,
        chat_type: str = "group",
        group_id: str = "",
        current_sender_name: str = "",
        current_user_id: str = "",
        current_sender_role: str = "unknown",
        current_message_id: str = "",
        quoted_text: str = "",
        quoted_sender_name: str = "",
        quoted_user_id: str = "",
        quoted_image_urls: list[str] | None = None,
        quoted_is_bot_self: bool = False,
        forward_text: str = "",
        forward_image_urls: list[str] | None = None,
        image_descriptions: list[object] | None = None,
        include_recent_images: bool = False,
        recent_images_messages: list[dict[str, str]] | None = None,
        turn_envelope: str = "",
        projected_history_segments: dict[str, list[LLMConversationMessage]] | None = None,
        dialogue_examples: list[object] | tuple[object, ...] | None = None,
    ) -> list[LLMConversationMessage]:
        return build_messages(
            prompt=prompt,
            image_urls=image_urls,
            history=history,
            recent_messages=recent_messages,
            max_trigger_context_messages=MAX_TRIGGER_CONTEXT_MESSAGES,
            recent_images_messages=recent_images_messages,
            chat_type=chat_type,
            identities=self._resolve_identities(group_id),
            current_sender_name=current_sender_name,
            current_user_id=current_user_id,
            current_sender_role=current_sender_role,
            current_message_id=current_message_id,
            quoted_text=quoted_text,
            quoted_sender_name=quoted_sender_name,
            quoted_user_id=quoted_user_id,
            quoted_image_urls=quoted_image_urls,
            quoted_is_bot_self=quoted_is_bot_self,
            forward_text=forward_text,
            forward_image_urls=forward_image_urls,
            image_descriptions=image_descriptions,
            include_recent_images=include_recent_images,
            turn_envelope=turn_envelope,
            projected_history_segments=projected_history_segments,
            dialogue_examples=dialogue_examples,
        )

    def _collect_known_participants(
        self,
        *,
        user_id: int | str,
        sender_name: str,
        history: list[dict[str, str]],
        recent_messages: list[dict[str, str]] | None = None,
        quoted_sender_name: str = "",
        quoted_user_id: str = "",
        group_id: str = "",
    ) -> list[dict[str, Any]]:
        """信封参与者编排下沉薄委托：本体在 ``llm/identity.py``。"""
        profile_svc = getattr(self, "profile_service", None)
        if profile_svc is not None and group_id and not self.is_profiles_enabled(group_id, "group"):
            profile_svc = None
        return collect_known_participants(
            self._resolve_identities(group_id),
            user_id=user_id,
            sender_name=sender_name,
            history=history,
            recent_messages=recent_messages,
            quoted_sender_name=quoted_sender_name,
            quoted_user_id=quoted_user_id,
            profile_service=profile_svc,
            group_id=group_id,
        )

    def _loop_missing_or_superseded(self, recorder: TurnRecorder | None) -> bool:
        if recorder is None or self.store is None:
            return False
        handle = recorder.handle
        try:
            current_gen, _ = self.store.agent_scope_state(handle.scope_key)
        except Exception:
            return False
        if current_gen != handle.scope_generation:
            return True
        loop_exists = getattr(self.store, "loop_exists", None)
        if callable(loop_exists):
            try:
                return not loop_exists(handle.loop_id)
            except Exception:
                return False
        return False

    def _begin_agent_recorder(
        self,
        *,
        scope_key: str,
        chat_type: str,
        user_id: int | str,
        sender_name: str,
        stored_prompt: str,
        sender_role: str = "unknown",
        message_id: str | None,
        store_user_message: bool,
        normalized_quoted_text: str,
        normalized_quoted_image_urls: list[str],
        normalized_forward_text: str,
        normalized_forward_image_urls: list[str],
        image_descriptions: list[ImageDescription] | None,
        delivery_sink=None,
        trigger_kind: TriggerKind | None = None,
        agent_delivery_intermediate_enabled: bool,
        agent_delivery_final_enabled: bool,
        expected_generation: int | None = None,
        check_current=None,
    ):
        """创建 Loop 与 user 触发行（§5.3.1），返回 TurnRecorder。

        合成触发（``store_user_message=False``）与 store 不可用时本期保持
        旧路径（无 Loop 记录），属已记录的渐进边界。
        """
        from quickquip.llm.service_parts.agent_runtime import RecorderConfig, TurnRecorder
        from quickquip.llm.store_parts.agent_records import UserTriggerPayload

        if not store_user_message or self.store is None:
            return None
        current_identity = self._resolve_identities(
            scope_key.removeprefix("private:")
        ).resolve_user(user_id, sender_name)
        raw_turn = build_raw_turn_text(
            stored_prompt,
            quoted_text=normalized_quoted_text,
            quoted_image_urls=normalized_quoted_image_urls,
            forward_text=normalized_forward_text,
            forward_image_urls=normalized_forward_image_urls,
            image_descriptions=image_descriptions,
        )
        generation = expected_generation
        if generation is None:
            generation, _ = self.store.agent_scope_state(scope_key)
        if trigger_kind is not None:
            trigger = trigger_kind
        else:
            trigger = (
                TriggerKind.PRIVATE_DIRECT if chat_type == "private" else TriggerKind.GROUP_DIRECT
            )
        try:
            handle = self.store.begin_loop(
                scope_key,
                generation,
                trigger,
                UserTriggerPayload(
                    user_id=str(user_id),
                    sender_name=sender_name,
                    sender_role=sender_role,
                    canonical_name=current_identity.canonical_name,
                    content=stored_prompt,
                    raw_content=raw_turn,
                    message_id=str(message_id) if message_id else None,
                ),
            )
        except ScopeGenerationMismatch as exc:
            raise SessionInvalidated("会话在开始执行前已失效") from exc
        except LoopNotWritable as exc:
            self._scope_gate.record_bypass(scope_key, str(exc))
            return None
        except AgentStoreError:
            logger.exception("begin_loop 失败 scope=%s，本轮退回无记录路径", scope_key)
            return None
        runtime = self.config.runtime
        return TurnRecorder(
            store=self.store,
            handle=handle,
            config=RecorderConfig(
                agent_delivery_intermediate_enabled=agent_delivery_intermediate_enabled,
                agent_delivery_final_enabled=agent_delivery_final_enabled,
                reply_split_threshold_chars=runtime.reply_split_threshold_chars,
                reply_chunk_max_chars=runtime.reply_chunk_max_chars,
                reply_max_chunks_per_loop=runtime.reply_max_chunks_per_loop,
            ),
            sink=delivery_sink or self._delivery_sink,
            check_current=check_current,
            sensitive_scan=(
                _get_sensitive_filter().scan
                if _get_sensitive_filter().is_loaded
                else None
            ),
        )

    async def _run_tool_call_loop(
        self,
        *,
        provider: ProviderConfig,
        request: LLMRequest,
        context: ToolExecutionContext,
        turn_recorder: TurnRecorder | None = None,
        request_guard=None,
        on_round_complete: Callable[[int], None] | None = None,
    ):
        epoch_key = EpochKey(context.chat_scope, provider.id, request.model)
        history_enabled = bool(getattr(context, "history", None))

        # 结果空间探针（#72 §8.1）：按当前 request 实况推导"还能塞进多少
        # 工具结果"，历史工具的结果预算据此在每轮刷新。
        def _result_space_probe(current_request: LLMRequest) -> int:
            from quickquip.llm.request_budget import check_request_budget

            check = check_request_budget(self.config, provider, current_request)
            return check.remaining_input_tokens

        return await run_tool_call_loop(
            provider=provider,
            request=request,
            context=context,
            turn_recorder=turn_recorder,
            request_guard=request_guard,
            on_round_complete=on_round_complete,
            on_provider_activity=lambda: self._epochs.note_activity(
                epoch_key, epoch_id=request.epoch_id,
            ),
            build_provider_client=build_provider_client,
            tool_registry=self.tool_registry,
            runtime_config=self.config.runtime,
            logger=logger,
            search_tool_name=(
                "web_run" if provider.responses_profile in RESPONSES_STANDALONE_SEARCH
                else SEARCH_TOOL_NAME
            ),
            search_failsafe_max_rounds=SEARCH_TOOL_FAILSAFE_MAX_ROUNDS,
            search_failsafe_max_calls_per_round=SEARCH_TOOL_FAILSAFE_MAX_CALLS_PER_ROUND,
            search_max_calls_per_round=self.config.auto_search.search_max_calls_per_round,
            image_preprocessor=self.image_preprocessor,
            result_space_probe=(
                _result_space_probe
                if (history_enabled or provider.responses_profile in RESPONSES_STANDALONE_SEARCH)
                else None
            ),
        )

    def _capture_epoch_read(
        self, key: EpochKey, params: EpochParams, settings: ResolvedGroupSettings,
    ) -> EpochRead:
        if self._epochs.maybe_advance(key, store=self.store, params=params):
            self._skill_activations.clear_scope(key.scope_key)
        self._epochs.activate(key, store=self.store)
        if settings.history_limit is not None:
            self._epochs.cap_history_rows(key, store=self.store, keep_rows=settings.history_limit)
        self._skill_activations.drop_outdated(
            key.scope_key, self._epochs.current_anchor(key) or 0,
        )
        return self._epochs.capture_read(key, self.store.history_watermark())

    def _load_scrubbed_history_and_participants(
        self,
        *,
        chat_id: int | str,
        chat_type: str,
        scope_key: str,
        settings: ResolvedGroupSettings,
        sensitive: SensitiveFilter,
        user_id: int | str,
        sender_name: str,
        recent_messages: list[dict[str, str]] | None,
        message_id: str | None,
        quoted_sender_name: str,
        quoted_user_id: str,
        epoch_key: EpochKey,
        epoch_params: EpochParams,
        provider: ProviderConfig | None = None,
        replay_budget: int | None = None,
        epoch_read: EpochRead | None = None,
    ) -> tuple[
        list[dict[str, object]],
        list[dict[str, str]],
        list[dict[str, str]] | None,
        dict[str, list[LLMConversationMessage]],
    ]:
        if epoch_read is None:
            epoch_read = self._capture_epoch_read(epoch_key, epoch_params, settings)
        history = self.store.published_history(
            scope_key, epoch_read.floor_seq, epoch_read.watermark,
        )
        if sensitive.is_loaded and history:
            # Re-scan history with the *current* word list — entries written
            # under an older list may now contain blocked content. Scrubbing
            # here keeps the next request's context clean without rewriting
            # the on-disk store.
            history_blocked = 0
            for item in history:
                for field_name in ("content", "raw_content"):
                    original = item.get(field_name)
                    if not original:
                        continue
                    scrubbed = sensitive.scrub(str(original), SCRUB_PLACEHOLDER)
                    if scrubbed != original:
                        item[field_name] = scrubbed
                        history_blocked += 1
            if history_blocked:
                logger.info(
                    "sensitive_filter[history] scrubbed scope=%s fields=%d",
                    scope_key, history_blocked,
                )
        projected_segments: dict[str, list[LLMConversationMessage]] = {}
        if provider is not None:
            projected_segments = self._projected_history_segments(
                scope_key=scope_key,
                history=history,
                provider=provider,
                model=epoch_key.model,
                sensitive=sensitive,
                effort=settings.reasoning_effort,
                replay_budget=replay_budget,
                epoch_read=epoch_read,
            )

        exclude_ids = {str(item["message_id"]) for item in history if item.get("message_id")}
        if message_id:
            exclude_ids.add(str(message_id))
        cutoff = (
            self.recent_message_buffer.get_moderation_cutoff(scope_key, provider.id)
            if provider is not None and self.recent_message_buffer is not None else None
        )
        if recent_messages is not None:
            recent_messages = [
                item for item in recent_messages
                if (not item.get("message_id") or str(item["message_id"]) not in exclude_ids)
                and (cutoff is None or not isinstance(item.get("created_at"), (int, float))
                     or item["created_at"] > cutoff)
            ]
            if sensitive.is_loaded and recent_messages:
                scrubbed_recent: list[dict[str, str]] = []
                for item in recent_messages:
                    copied = dict(item)
                    for field_name in ("text", "sender_name", "canonical_name"):
                        original = copied.get(field_name)
                        if original:
                            copied[field_name] = sensitive.scrub(str(original), SCRUB_PLACEHOLDER)
                    scrubbed_recent.append(copied)
                recent_messages = scrubbed_recent
        participants = self._collect_known_participants(
            user_id=user_id,
            sender_name=sender_name,
            history=history,
            recent_messages=recent_messages,
            quoted_sender_name=quoted_sender_name,
            quoted_user_id=quoted_user_id,
            group_id=str(chat_id),
        )
        if sensitive.is_loaded and participants:
            scrubbed_participants: list[dict[str, Any]] = []
            for p in participants:
                copied = dict(p)
                for key in ("sender_name", "canonical_name", "display_name", "name", "bio", "note"):
                    val = copied.get(key)
                    if isinstance(val, str) and val:
                        copied[key] = sensitive.scrub(val, SCRUB_PLACEHOLDER)
                for list_key in ("aliases", "facts"):
                    vals = copied.get(list_key)
                    if isinstance(vals, list) and vals:
                        copied[list_key] = [
                            sensitive.scrub(str(item), SCRUB_PLACEHOLDER)
                            for item in vals
                        ]
                scrubbed_participants.append(copied)
            participants = scrubbed_participants
        return history, participants, recent_messages, projected_segments

    def _projected_history_segments(
        self, *, scope_key: str, history: list[dict[str, object]],
        provider: ProviderConfig, model: str, sensitive: SensitiveFilter,
        effort: str = "", replay_budget: int | None = None, epoch_read: EpochRead | None = None,
    ) -> dict[str, list[LLMConversationMessage]]:
        """Freeze allowed historical expressions, rebuilding the epoch on changes."""
        key = EpochKey(scope_key, provider.id, model)
        params = self.config.resolve_epoch_params(provider)
        if epoch_read is None:
            if self._epochs.current_id(key) is None:
                self._epochs.maybe_advance(key, store=self.store, params=params)
            epoch_read = self._epochs.capture_read(key, self.store.history_watermark())
        loop_ids = {str(row["agent_loop_id"]) for row in history if row.get("agent_loop_id")}
        loaded = self.store.load_closed_loops_by_ids(scope_key, loop_ids) if loop_ids else []
        loaded, archive_loop_ids = prepare_safe_history(loaded, sensitive)
        target = None if provider.fallback_urls else build_response_owner(
            provider, primary_endpoint_url(provider, model), model,
        )
        budget = derive_replay_budget(self.config, provider, model)
        surface = epoch_read.surface_plan
        search_enabled = (
            surface.allow_tool_calls and surface.builtin_search_active if surface else
            self.config.runtime.tool_calling_enabled and provider_builtin_search_active(provider)
        )
        profile = json.dumps((asdict(target) if target else None, provider.protocol,
                              budget, effort or provider.reasoning_effort, search_enabled),
                             sort_keys=True)
        previous = epoch_read.history
        try:
            selection = select_history(
                history, loaded, previous=previous, target=target,
                protocol=provider.protocol, profile=profile, budget=budget,
                target_ratio=params.hot_target_tokens / params.cap_tokens,
                archive_loop_ids=archive_loop_ids, effort=effort or provider.reasoning_effort,
                rebuild_budget=replay_budget,
                responses_search_enabled=search_enabled,
            )
        except HistoryProjectionError:
            logger.exception("history projection failed scope=%s; using stored text", scope_key)
            self._epochs.finish_read(
                key, epoch_read, store=self.store, history=None, reason="history",
            )
            return {}
        anchor = selection.frozen.rows[0] if selection.anchor is not None else None
        self._epochs.finish_read(
            key, epoch_read, store=self.store, history=selection.frozen,
            reason=selection.reason, anchor=anchor,
        )
        if selection.reason:
            logger.info(
                "epoch history rebuilt scope=%s epoch=%s reason=%s replay_tokens=%d diff=%s",
                scope_key, epoch_read.epoch_id, selection.reason,
                selection.frozen.replay_tokens, selection.diff_summary or "-",
            )
        history[:] = selection.frozen.rows
        return deepcopy(selection.frozen.segments)

    def _persist_turn_and_build_reply(
        self,
        *,
        chat_id: int | str,
        session: SessionIdentity,
        session_generation: int,
        user_id: int | str,
        sender_name: str,
        scope_key: str,
        settings: ResolvedGroupSettings,
        provider: ProviderConfig,
        model: str,
        text: str,
        stored_prompt: str,
        store_user_message: bool,
        trigger_auto_memory: bool,
        message_id: str | None,
        normalized_quoted_text: str,
        normalized_quoted_image_urls: list[str],
        normalized_forward_text: str,
        normalized_forward_image_urls: list[str],
        image_descriptions: list[ImageDescription] | None = None,
        tool_context: ToolExecutionContext,
        recorder_rows_written: bool = False,
        presentation: dict | None = None,
    ) -> ReplyResult:
        current_identity = self._resolve_identities(str(chat_id)).resolve_user(user_id, sender_name)
        user_message = None
        if store_user_message and not recorder_rows_written:
            raw_turn = build_raw_turn_text(
                stored_prompt,
                quoted_text=normalized_quoted_text,
                quoted_image_urls=normalized_quoted_image_urls,
                forward_text=normalized_forward_text,
                forward_image_urls=normalized_forward_image_urls,
                image_descriptions=image_descriptions,
            )
            user_message = {
                "user_id": user_id, "sender_name": sender_name,
                "sender_role": tool_context.sender_role,
                "canonical_name": current_identity.canonical_name,
                "content": stored_prompt, "message_id": str(message_id) if message_id else None,
                "raw_content": raw_turn,
            }
        assistant_row_id = self.store.append_session_reply(
            scope_key, session, session_generation, user_message=user_message,
            assistant_text=None if recorder_rows_written else text,
            assistant_presentation=(
                None if recorder_rows_written or tool_context.ephemeral_touched else presentation
            ),
        )

        # 发送回执按群回填无记录路径的 assistant 行（无 agent_turn_row_id 时
        # record_final_receipt 依赖此键定位）；工具外发图片（base64 PNG）与
        # 预留表情包（仅正常路径透传）由适配层发送。
        return reply_result(
            text,
            llm_used=True,
            provider_id=provider.id,
            model=model,
            scope_key=scope_key,
            images=outbound_images_payload(tool_context),
            stickers=list(tool_context.outbound_stickers) or None,
            assistant_row_id=assistant_row_id,
        )

    async def _generate_reply_for_scope(self, request: ChatTurnRequest) -> ReplyResult:
        """Admit a chat request before resolving its settings and history."""
        budget = None
        priority = CallPriority.EXPLICIT
        if request.trigger_kind in PASSIVE_TRIGGER_KINDS:
            priority = CallPriority.PASSIVE
            budget = LoopBudget(
                max_tool_rounds=PASSIVE_LOOP_MAX_TOOL_ROUNDS,
                max_model_calls=PASSIVE_LOOP_MAX_MODEL_CALLS,
                max_physical_attempts=PASSIVE_LOOP_MAX_PHYSICAL_ATTEMPTS,
                deadline_monotonic=monotonic() + PASSIVE_LOOP_WALL_CLOCK_BUDGET_S,
            )
        elif request.trigger_kind == TriggerKind.SCHEDULED_LLM:
            priority = CallPriority.BACKGROUND
            budget = LoopBudget(
                max_tool_rounds=4,
                max_model_calls=6,
                max_physical_attempts=10,
                deadline_monotonic=monotonic() + 75.0,
            )
        scope_key = self.build_chat_scope_key(request.chat_id, request.chat_type)
        try:
            with (
                provider_call_priority(priority),
                provider_request_metrics() as metrics,
                loop_budget_scope(budget),
            ):
                async with limit_loop_time(budget) as scope_timeout:
                    async with self._scope_gate.guarded(
                        scope_key,
                        limit=self.config.runtime.group_max_concurrency,
                        chat_type=request.chat_type,
                        user_id=request.user_id,
                        trigger_kind=request.trigger_kind,
                        patience_s=(
                            PASSIVE_TRIGGER_QUEUE_PATIENCE_S
                            if request.trigger_kind in PASSIVE_TRIGGER_KINDS
                            else None
                        ),
                    ) as hold:
                        metrics.scope_wait_ms = hold.waited_s * 1000
                        if budget is not None:
                            budget.check_deadline()
                        if request.message_id and self._is_message_recalled(
                            scope_key, str(request.message_id),
                        ):
                            return reply_result(
                                "", llm_used=False, cancelled_reason="session_invalidated",
                            )
                        if not self.config.load_error and not self.storage_available:
                            raise SessionStoreError("LLM 会话存储不可用")
                        with ExitStack() as history_reader:
                            return await self._generate_admitted_reply(
                                request, history_reader=history_reader, scope_timeout=scope_timeout,
                            )
        except QueuePatienceExceeded:
            return reply_result("", llm_used=False, cancelled_reason="queue_patience_exceeded")
        except PassivePreempted:
            return reply_result("", llm_used=False, cancelled_reason="passive_preempted")
        except LoopBudgetExceeded as exc:
            if budget is None:
                raise
            logger.info("passive reply budget exhausted scope=%s limit=%s", scope_key, exc)
            return reply_result(
                "", llm_used=budget.model_calls > 0, cancelled_reason=_PASSIVE_BUDGET_REASON,
            )
        except (SessionInvalidated, ParentCancelled):
            return reply_result("", llm_used=False, cancelled_reason="session_invalidated")
        except SessionStoreError:
            logger.exception("chat session storage failed scope=%s", scope_key)
            return reply_result("会话存储不可用，请稍后重试。", llm_used=False)

    @chat_model_entry
    async def _generate_admitted_reply(
        self, request: ChatTurnRequest, *, history_reader: ExitStack,
        scope_timeout: asyncio.Timeout | None = None,
    ) -> ReplyResult:
        budget = current_loop_budget()
        if request.user_id is None:
            request = replace(request, user_id="")
        turn = normalize_turn_input(
            request, max_prompt_chars=self.config.runtime.max_prompt_chars
        )
        if not turn.has_content:
            return reply_result(self.config.triggers.empty_prompt_reply, llm_used=False)

        scope_key = self.build_chat_scope_key(request.chat_id, request.chat_type)
        sensitive = _get_sensitive_filter()
        if sensitive.is_loaded:
            input_blob = "\n".join(
                part for part in (
                    turn.prompt,
                    turn.quoted_text,
                    turn.forward_text,
                ) if part
            )
            input_scan = sensitive.scan(input_blob)
            if input_scan.hits:
                _log_sensitive_hits("input", scope_key, input_scan)
            if input_scan.blocked:
                return reply_result(DEFAULT_BLOCK_REPLY, llm_used=False)

        if self.config.load_error:
            return reply_result(f"LLM 配置不可用：{self.config.load_error}", llm_used=False)

        if not self.storage_available:
            raise SessionStoreError("LLM 会话存储不可用")
        settings = self.get_chat_settings(request.chat_id, chat_type=request.chat_type)
        if not settings.enabled:
            return reply_result(
                f"{self._scope_subject(request.chat_type)} LLM 已关闭。", llm_used=False
            )

        provider = self.config.providers.get(settings.provider_id)
        if provider is None:
            return reply_result(f"当前 provider 不存在：{settings.provider_id}", llm_used=False)
        if not provider.enabled:
            return reply_result(
                DISABLED_PROVIDER_REPLY.format(provider_id=settings.provider_id), llm_used=False
            )

        from quickquip.llm.config_document import resolve_model_provider
        try:
            provider = resolve_model_provider(
                self.config, provider.id, settings.model or provider.default_model
            )
        except ValueError:
            return reply_result("当前模型不可用。", llm_used=False)

        persona = self.config.personas.get(settings.persona_id)
        if persona is None:
            return reply_result(f"当前 persona 不存在：{settings.persona_id}", llm_used=False)

        session, session_generation = self.store.get_or_create_chat_session(scope_key)

        fence = ReplyFence(
            scope_key, session, session_generation, self.chat_config_revision(scope_key),
            (settings.provider_id, settings.model, settings.persona_id),
            message_id=str(request.message_id) if request.message_id else None,
        )

        def check_session() -> None:
            self.assert_reply_current(fence)

        # ── history load + sensitive scrub + 【现场】补丁自取 + participants ──
        # 先于图片预处理：补丁去重要用 history 的 message_id，而预处理的
        # 近期图候选与 participants 都消费补丁。注意 epoch 锚点推进因此早于
        # 预处理早退路径（图片拦截/下载失败），锚点轻幅漂移属可接受边界。
        epoch_key = EpochKey(
            scope_key=scope_key,
            provider_id=provider.id,
            model=settings.model or provider.default_model,
        )
        epoch_params = self.config.resolve_epoch_params(provider)
        epoch_read = self._capture_epoch_read(epoch_key, epoch_params, settings)
        history_reader.callback(self._sweep_published_history, scope_key)
        history_reader.enter_context(self.store.protect_published_history(
            scope_key, epoch_read.floor_seq, epoch_read.watermark,
        ))
        ambient_snapshot = None
        scene_patch_snapshot = request.recent_messages
        buffer = self.recent_message_buffer
        if scene_patch_snapshot is None and request.chat_type == "group" and buffer is not None:
            visible_ids = {
                str(row["message_id"]) for row in self.store.published_history(
                    scope_key, epoch_read.floor_seq, epoch_read.watermark,
                ) if row.get("message_id")
            }
            if request.message_id:
                visible_ids.add(str(request.message_id))
            ambient_snapshot = buffer.snapshot_patch(
                scope_key,
                exclude_message_ids=visible_ids,
                budget_tokens=self.config.runtime.recent_context_token_budget,
                floor_seconds=self.config.runtime.recent_context_floor_seconds,
                token_estimator=estimate_tokens,
                min_created_at_exclusive=buffer.get_moderation_cutoff(scope_key, provider.id),
            )
            scene_patch_snapshot = ambient_snapshot.messages
        (
            history,
            participants,
            scene_patch,
            projected_segments,
        ) = self._load_scrubbed_history_and_participants(
            chat_id=request.chat_id,
            chat_type=request.chat_type,
            scope_key=scope_key,
            settings=settings,
            sensitive=sensitive,
            user_id=request.user_id,
            sender_name=request.sender_name,
            recent_messages=scene_patch_snapshot,
            message_id=request.message_id,
            quoted_sender_name=request.quoted_sender_name,
            quoted_user_id=request.quoted_user_id,
            epoch_key=epoch_key,
            epoch_params=epoch_params,
            provider=provider,
            epoch_read=epoch_read,
        )

        # ── image preprocessing & non-VLM stripping ──────────────────
        # 被动唤醒「看见近期图」是全量快照语义（TTL 窗，list_recent），不随【现场】
        # 补丁的增量游标收窄——无聊唤醒恰在冷场（补丁最空）时触发，增量图源会让
        # 该特性静默失效。文本上下文仍走增量补丁（scene_patch）；显式注入
        # recent_messages（测试注入口）时注入列表即图源，不被 buffer 覆盖。
        def moderation_cutoff() -> float | None:
            return buffer.get_moderation_cutoff(scope_key, provider.id) if buffer else None

        recent_image_snapshot = None
        if (
            request.include_recent_images
            and request.recent_messages is None
            and request.chat_type == "group"
            and buffer is not None
        ):
            recent_image_snapshot = buffer.snapshot_recent(
                scope_key, min_created_at_exclusive=moderation_cutoff(), include_created_at=True,
            )
            recent_images_source = recent_image_snapshot.messages
        else:
            recent_images_source = scene_patch
        if budget is not None:
            budget.check_deadline()
        image_outcome = await self._preprocess_images_for_model(
            chat_id=request.chat_id,
            scope_key=scope_key,
            provider=provider,
            settings=settings,
            request_image_urls=list(turn.image_urls),
            request_quoted_image_urls=list(turn.quoted_image_urls),
            request_forward_image_urls=list(turn.forward_image_urls),
            normalized_image_urls=turn.image_urls,
            normalized_quoted_image_urls=turn.quoted_image_urls,
            normalized_forward_image_urls=turn.forward_image_urls,
            recent_messages=recent_images_source,
            include_recent_images=request.include_recent_images,
            sensitive=sensitive,
            session=session,
            epoch_id=epoch_read.epoch_id,
        )
        if budget is not None:
            budget.check_model_available()
        check_session()
        if isinstance(image_outcome, dict):
            return image_outcome
        effective_image_urls = image_outcome.effective_image_urls
        request_quoted_image_urls = image_outcome.request_quoted_image_urls
        request_forward_image_urls = image_outcome.request_forward_image_urls
        image_descriptions = image_outcome.image_descriptions
        is_non_vision = image_outcome.is_non_vision
        # ── end image preprocessing ─────────────────────────────────
        # 转发图注并入 forward_text：当轮渲染（_build_messages）与落库
        # （_persist_turn_and_build_reply）共用同一变量，两条路径字节一致；
        # 并入后从 image_descriptions 摘除，避免视觉转述行与落库 caption 双重出现
        forward_text = turn.forward_text
        forward_descs = [
            d for d in image_descriptions
            if d.context_label.startswith(FORWARD_IMAGE_CONTEXT_PREFIX)
        ]
        if forward_descs:
            forward_caption_count, forward_caption_blob = image_caption_blob(forward_descs)
            if forward_caption_count:
                forward_text = "\n".join(
                    part
                    for part in (
                        forward_text,
                        f"[转发图片 {forward_caption_count} 张：{forward_caption_blob}]",
                    )
                    if part
                )
                image_descriptions = [
                    d for d in image_descriptions
                    if not d.context_label.startswith(FORWARD_IMAGE_CONTEXT_PREFIX)
                ]
        if self.config.mcp.enabled:
            await self.ensure_mcp_ready()
        retrieval_query = turn.analysis_prompt or turn.trimmed_prompt
        neighbors = scene_patch or [item for item in history if item.get("role") == "user"]
        retrieval_query = "\n".join([retrieval_query] + [
            str(item.get("text") or item.get("content", ""))[:512]
            for item in neighbors[-2:]
        ])[:4096]
        memories: list[dict[str, object]] = []
        if settings.memory_enabled:
            recalled = self.store.search_memories(
                scope_key, query=retrieval_query,
                limit=min(self.config.runtime.memory_limit, 5))
            recalled_ids = {item['id'] for item in recalled}
            directory = self.store.list_memories(scope_key, limit=None)
            memories = [
                dict(item, recalled=True, recall_query=retrieval_query) for item in recalled
            ] + [
                dict(item, recalled=False) for item in directory
                if item['id'] not in recalled_ids
            ]

        history_enabled = self._effective_history_enabled(request.chat_id, request.chat_type)
        stickers_enabled = self._effective_stickers_enabled(request.chat_id, request.chat_type)
        surface_plan = self.compile_surface_plan(
            provider,
            model=settings.model,
            chat_type=request.chat_type,
            history_enabled=history_enabled,
            stickers_enabled=stickers_enabled,
        )
        self._epochs.bind_surface(
            epoch_key, epoch_read, surface_plan=surface_plan, store=self.store,
        )
        search_mode = surface_plan.search_mode
        capability_catalog_block = render_capability_catalog(surface_plan.capability_catalog_packs)
        session_preset = (
            self.get_session_preset(scope_key) if request.chat_type == "private" else ""
        )
        compiled_persona = (
            compile_persona_v3(persona, chat_type=request.chat_type)
            if is_persona_v3(persona)
            else None
        )
        system_prompt = self._build_system_prompt(
            persona,
            request.chat_id,
            request.chat_type,
            surface_plan.tool_specs,
            provider_style_overrides=provider.style_overrides,
            session_preset=session_preset,
            provider_id=provider.id,
            search_mode={"gemini_grounding": "builtin", "local": "searxng"}.get(
                search_mode, search_mode),
            skills_catalog_block=surface_plan.skills_catalog_block,
            compiled_persona=compiled_persona,
            capability_catalog_block=capability_catalog_block,
        )
        compiled_examples = (
            compiled_persona.dialogue_examples
            if compiled_persona is not None
            and should_inject_dialogue_examples(
                persona,
                provider_protocol=provider.protocol,
                policy=getattr(provider, "persona_few_shot", "auto"),
                compiled=compiled_persona,
            )
            else ()
        )
        is_passive_or_scheduled = request.trigger_kind in (
            PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}
        )
        passive_capability_forbidden = (
            is_passive_or_scheduled
            and not self.config.capability_packs.allow_passive
            and surface_plan.allow_tool_calls
            and any(
                spec.name == USE_CAPABILITY_TOOL_NAME
                for spec in surface_plan.tool_specs
            )
        )
        from quickquip.llm.sticker_turn import (
            prepare_sticker_turn_context,
            rebuild_sticker_media_after_moderation,
            resolve_sticker_only_compat_text,
        )

        sticker_turn = await prepare_sticker_turn_context(
            sticker_service=self.sticker_service,
            stickers_config=self.config.stickers,
            scope_key=scope_key,
            surface_plan=surface_plan,
            request=request,
            turn=turn,
            retrieval_query=retrieval_query,
            recent_rows=(
                recent_images_source if recent_images_source is not None else scene_patch_snapshot
            ),
            buffer=buffer,
            moderation_cutoff=moderation_cutoff,
            sensitive=sensitive,
        )

        # 装配对象持有当轮上下文；账本 meter 消费 assemble() 后的最终值。
        assembler = TurnRequestAssembler(
            load_history=self._load_scrubbed_history_and_participants,
            collect_mention_profiles=self._collect_mention_profiles,
            build_turn_envelope=self._build_turn_envelope,
            history_enabled=history_enabled,
            sender_role=request.sender_role,
            build_messages=self._build_messages,
            chat_id=request.chat_id,
            chat_type=request.chat_type,
            scope_key=scope_key,
            session=session,
            get_epoch_id=lambda: epoch_read.epoch_id,
            settings=settings,
            sensitive=sensitive,
            user_id=request.user_id,
            sender_name=request.sender_name,
            message_id=request.message_id,
            quoted_sender_name=request.quoted_sender_name,
            quoted_user_id=request.quoted_user_id,
            epoch_key=epoch_key,
            epoch_params=epoch_params,
            provider=provider,
            scene_patch_snapshot=scene_patch_snapshot,
            epoch_read=epoch_read,
            check_session=check_session,
            get_moderation_cutoff=moderation_cutoff,
            mentioned_qq_ids=request.mentioned_qq_ids,
            analysis_prompt=turn.analysis_prompt,
            trimmed_prompt=turn.trimmed_prompt,
            quoted_prompt=turn.quoted_prompt,
            memories=memories,
            effective_image_urls=effective_image_urls,
            recent_images_source=recent_images_source if recent_image_snapshot is None else None,
            recent_image_snapshot=recent_image_snapshot,
            request_quoted_image_urls=request_quoted_image_urls,
            request_forward_image_urls=request_forward_image_urls,
            quoted_is_bot_self=request.quoted_is_bot_self,
            forward_text=forward_text,
            image_descriptions=image_descriptions,
            include_recent_images=request.include_recent_images,
            is_non_vision=is_non_vision,
            surface_plan=surface_plan,
            system_prompt=system_prompt,
            persona=persona,
            compiled_persona=compiled_persona,
            dialogue_examples=compiled_examples,
            passive_capability_forbidden=passive_capability_forbidden,
            sticker_candidates=sticker_turn.sticker_candidates,
            sticker_envelope_max_tokens=self.config.stickers.envelope_max_tokens,
            media_sources_hint=sticker_turn.media_sources_hint,
            passive_sticker_collect_forbidden=sticker_turn.passive_collect_forbidden,
            passive_sticker_send_forbidden=sticker_turn.passive_send_forbidden,
            animated_media_collage_enabled=self.config.runtime.animated_media_collage_enabled,
        )

        # §8.3 先降级再拒绝：超限时按 stickers -> 成员卡 L0->L1 -> memories ->
        # dialogue_examples -> 成员卡 L1->L2 -> 锚点缩到热水位的顺序降级重建；仍超限才终止本轮。
        llm_request = assembler.assemble()
        budget_retry_used = False
        while True:
            try:
                enforce_request_budget(self.config, provider, llm_request)
                break
            except RequestBudgetExceeded as exc:
                logger.warning(
                    "request budget exceeded scope=%s provider=%s model=%s: %s",
                    scope_key, provider.id, llm_request.model, exc,
                )
                if assembler.sticker_candidates:
                    assembler.sticker_candidates = ()
                    assembler.stickers_dropped = True
                    llm_request = assembler.assemble()
                    continue
                if assembler.profile_card_level < 1:
                    assembler.profile_card_level = 1
                    llm_request = assembler.assemble()
                    continue
                if assembler.memories:
                    assembler.memories = []
                    llm_request = assembler.assemble()
                    continue
                if assembler.dialogue_examples:
                    assembler.dialogue_examples = ()
                    llm_request = assembler.assemble()
                    continue
                if assembler.profile_card_level < 2:
                    assembler.profile_card_level = 2
                    llm_request = assembler.assemble()
                    continue
                if budget_retry_used:
                    return reply_result(
                        BUDGET_EXCEEDED_REPLY,
                        llm_used=False,
                        provider_id=provider.id,
                        model=llm_request.model,
                    )
                candidate = self._epochs._pick_anchor_by_tokens(
                    assembler.history, epoch_params.hot_target_tokens,
                )
                if not candidate or int(candidate["publication_seq"]) <= epoch_read.floor_seq:
                    frozen = epoch_read.history
                    if frozen and frozen.replay_tokens:
                        assembler.replay_budget = max(1, frozen.replay_tokens // 2)
                    else:
                        candidate = window_start(assembler.history, len(assembler.history) // 2)
                if candidate and int(candidate["publication_seq"]) > epoch_read.floor_seq:
                    self._epochs.finish_read(
                        epoch_key, epoch_read, store=self.store, history=None,
                        reason="budget", anchor=candidate,
                    )
                elif assembler.replay_budget is None:
                    return reply_result(
                        BUDGET_EXCEEDED_REPLY, llm_used=False,
                        provider_id=provider.id, model=llm_request.model,
                    )
                budget_retry_used = True
                logger.info("epoch budget rebuild scope=%s", scope_key)
                llm_request = assembler.assemble()
        check_session()
        budget_guard = self._build_request_guard(provider)

        def request_guard(current_request: LLMRequest) -> None:
            check_session()
            budget_guard(current_request)

        def memory_sources() -> dict[str, dict[str, str]]:
            messages = [*assembler.history, *(assembler.scene_patch or [])]
            if request.store_user_message:
                messages.append({
                    "message_id": request.message_id,
                    "user_id": request.user_id,
                    "sender_role": request.sender_role,
                })
            return {
                str(item["message_id"]): {
                    "source_message_id": str(item["message_id"]),
                    "source_user_id": str(item.get("user_id") or ""),
                    "source_role": str(item.get("sender_role") or "unknown"),
                }
                for item in messages
                if item.get("message_id") and item.get("role", "user") == "user"
            }

        from quickquip.profiles.sanitize import QQ_PATTERN

        resolved_memory_sources = memory_sources()
        ring1_qqs: set[str] = set()
        for raw_qq in (
            request.user_id,
            request.quoted_user_id,
            *(request.mentioned_qq_ids or ()),
            *(meta.get("source_user_id", "") for meta in resolved_memory_sources.values()),
            *(item.get("user_id", "") for item in (assembler.scene_patch or ())),
        ):
            qq_str = str(raw_qq or "").strip()
            if QQ_PATTERN.fullmatch(qq_str):
                ring1_qqs.add(qq_str)

        skill_catalog = dict(self._skills_catalog_by_name)
        tool_context = ToolExecutionContext(
            group_id=request.chat_id,
            user_id=request.user_id,
            sender_name=request.sender_name,
            provider_id=provider.id,
            model=llm_request.model,
            chat_scope=scope_key,
            chat_type=request.chat_type,
            sender_role=request.sender_role,
            history=(
                HistoryToolState()
                if history_enabled and self.group_history_service is not None
                else None
            ),
            memory_sources=resolved_memory_sources,
            skill_catalog=skill_catalog,
            surface_plan=surface_plan,
            skill_activations=self.visible_skill_activations(
                scope_key, skill_catalog, assembler.messages,
            ),
            media_sources=dict(sticker_turn.media_sources),
            trusted_qqs=frozenset(ring1_qqs),
            is_non_vision=is_non_vision,
            trigger_kind=request.trigger_kind,
            parent_cancel_check=check_session,
            persona_id=settings.persona_id or None,
            message_id=request.message_id,
        )

        recorder: TurnRecorder | None = None
        completed_rounds = 0
        scene_patch_retry_used = False
        stripped_cutoff_ts: float | None = None

        def on_round_complete(round_index: int) -> None:
            nonlocal completed_rounds
            completed_rounds = round_index + 1

        if tool_context.history is not None:
            # 调查执行器在每次子模型活动前复核父会话有效性（§7：取消传播）
            tool_context.history.parent_cancel_check = check_session

        def check_error_session() -> None:
            try:
                check_session()
            except (SessionInvalidated, ParentCancelled, SessionStoreError):
                if recorder is not None:
                    recorder.close(LoopStatus.INTERRUPTED, "session_invalidated")
                raise

        def handle_unexpected_error(exc: Exception) -> ReplyResult:
            logger.exception(
                "LLM call raised unexpectedly scope=%s provider=%s model=%s",
                scope_key, provider.id, llm_request.model,
            )
            check_error_session()
            if recorder is not None:
                recorder.close(LoopStatus.FAILED, "exception")
            return reply_result(
                f"LLM 调用异常：{sanitize_error_message(str(exc))}",
                llm_used=True,
                provider_id=provider.id,
                model=llm_request.model,
                delivery_fence=fence,
                images=outbound_images_payload(tool_context),
            )

        if budget is not None:
            budget.check_model_available()
        try:
            check_session()
            # 拿到群级 persona 后把聊天主链路升级为带人格归因的 scope；
            # scope 生命周期与 provider 调用同处一个函数，退出即复位。
            # group_id 用 scope_key（群聊 = str(chat_id)，私聊 = private:{id}），
            # 该作用域也用于工具调用的用量归因。
            recorder = self._begin_agent_recorder(
                scope_key=scope_key,
                chat_type=request.chat_type,
                user_id=request.user_id,
                sender_name=request.sender_name,
                stored_prompt=turn.stored_prompt,
                sender_role=request.sender_role,
                message_id=request.message_id,
                store_user_message=request.store_user_message,
                normalized_quoted_text=turn.quoted_text,
                normalized_quoted_image_urls=turn.quoted_image_urls,
                normalized_forward_text=forward_text,
                normalized_forward_image_urls=turn.forward_image_urls,
                # 同 _persist_turn_and_build_reply 的落库口径：他人近期图注不落触发者名下。
                image_descriptions=[
                    d for d in image_descriptions
                    if not d.context_label.startswith(RECENT_IMAGE_CONTEXT_PREFIX)
                ] or None,
                delivery_sink=request.delivery_sink,
                trigger_kind=request.trigger_kind,
                agent_delivery_intermediate_enabled=(
                    budget is None and settings.agent_delivery_intermediate_enabled
                ),
                agent_delivery_final_enabled=settings.agent_delivery_final_enabled,
                expected_generation=session_generation,
                check_current=check_session,
            )
            if recorder is not None:
                fence = replace(fence, loop_id=recorder.handle.loop_id)
            while True:
                try:
                    # 信封构成缓存：装配最终态已知（预算降级重建后的 assembler），
                    # 记最近一次分段分解供纪元看板实时态导出。
                    self._envelope_cache.record(epoch_key, assembler.envelope_parts)
                    with (
                        usage_scope(
                            "chat", group_id=scope_key, persona_id=settings.persona_id or None,
                        ),
                        envelope_meter(estimate_tokens(assembler.turn_envelope)),
                        epoch_meter(estimate_rows_budget(assembler.history)),
                        # 保留条数锯齿的计量源：窗口行数与 token 同口径同生命周期
                        epoch_rows_meter(len(assembler.history)),
                        # 媒体账本：当轮实际随请求附带的图片数（只有末条 user 消息携带
                        # image_urls；非 VLM 剥离后恒 0，0 也是有效信号）
                        media_meter(len(assembler.messages[-1].image_urls)),
                        # 补丁账本：【现场】块 token 估算，与预算同单位（AVG=预算利用率）。
                        # 三态：None=未自取（私聊/buffer 未绑定）；0=自取但补丁为空（有效
                        # 信号，与 media 的 0 同理）；正值=自取有货。空补丁轮计入 coverage
                        # 分子，否则 patch_coverage 测的是「非空补丁轮占比」而非自取覆盖率
                        patch_meter(
                            sum(
                                estimate_tokens(str(item.get("text", "")))
                                for item in assembler.scene_patch
                            )
                            if assembler.scene_patch is not None
                            else None
                        ),
                    ):
                        response = await self._run_tool_call_loop(
                            provider=provider,
                            request=llm_request,
                            context=tool_context,
                            turn_recorder=recorder,
                            request_guard=request_guard,
                            on_round_complete=on_round_complete,
                        )
                    break
                except LLMProviderError as exc:
                    if (
                        completed_rounds
                        or scene_patch_retry_used
                        or not is_moderation_rejection(
                            exc, patterns=provider.moderation_rejection_patterns,
                        )
                    ):
                        raise

                    # The snapshot can contain text-only rows or images already in the prompt.
                    current_image_urls = {
                        *assembler.effective_image_urls,
                        *assembler.request_quoted_image_urls,
                        *assembler.request_forward_image_urls,
                    }
                    has_recent_images = (
                        assembler.include_recent_images
                        and not assembler.is_non_vision
                        and any(
                            url not in current_image_urls
                            for url in llm_request.messages[-1].image_urls
                        )
                    )
                    kept_descriptions = [
                        description for description in assembler.image_descriptions
                        if not description.context_label.startswith(RECENT_IMAGE_CONTEXT_PREFIX)
                    ]
                    has_recent_descriptions = (
                        len(kept_descriptions) < len(assembler.image_descriptions)
                    )
                    if not (assembler.scene_patch or has_recent_images or has_recent_descriptions):
                        raise

                    if request.recent_messages is None:
                        stripped_items = list(assembler.scene_patch or [])
                        if has_recent_images or has_recent_descriptions:
                            stripped_items.extend(recent_images_source or [])
                        stripped_cutoff_ts = max(
                            (
                                float(created_at) for item in stripped_items
                                if isinstance(created_at := item.get("created_at"), (int, float))
                            ),
                            default=None,
                        )

                    logger.warning(
                        "Upstream moderation rejected request; stripping 【现场】 context and "
                        "retrying once scope=%s provider=%s model=%s status=%s detail=%s",
                        scope_key, provider.id, llm_request.model, exc.status_code,
                        provider_error_log_detail(exc),
                    )
                    scene_patch_retry_used = True
                    assembler.scene_patch_snapshot = []
                    assembler.recent_images_source = []
                    assembler.recent_image_snapshot = None
                    assembler.image_descriptions = kept_descriptions
                    rebuilt_media, rebuilt_hint = rebuild_sticker_media_after_moderation(
                        sticker_turn,
                        scope_key=scope_key,
                        request=request,
                        turn=turn,
                        sensitive=sensitive,
                    )
                    assembler.media_sources_hint = rebuilt_hint
                    llm_request = assembler.assemble()
                    tool_context.memory_sources = memory_sources()
                    tool_context.media_sources = rebuilt_media
                    tool_context.skill_activations = self.visible_skill_activations(
                        scope_key, skill_catalog, assembler.messages,
                    )
                    check_session()
            if stripped_cutoff_ts is not None and self.recent_message_buffer is not None:
                self.recent_message_buffer.note_moderation_cutoff(
                    scope_key, provider.id, stripped_cutoff_ts,
                )
        except (SessionInvalidated, ParentCancelled, SessionStoreError):
            if recorder is not None:
                recorder.close(LoopStatus.INTERRUPTED, "session_invalidated")
            raise
        except ScopeGenerationMismatch as exc:
            logger.info(
                "LLM turn cancelled due to scope generation mismatch scope=%s loop=%s",
                scope_key,
                recorder.handle.loop_id if recorder is not None else "-",
            )
            if recorder is not None:
                recorder.close(LoopStatus.INTERRUPTED, "scope_generation_mismatch")
            raise SessionInvalidated("当前会话已撤回、清空或切换") from exc
        except LoopNotWritable as exc:
            if self._loop_missing_or_superseded(recorder):
                logger.info(
                    "LLM turn cancelled because loop is gone or superseded "
                    "scope=%s loop=%s: %s",
                    scope_key,
                    recorder.handle.loop_id if recorder is not None else "-",
                    exc,
                )
                if recorder is not None:
                    recorder.close(LoopStatus.INTERRUPTED, "loop_recalled")
                raise SessionInvalidated("当前会话已撤回、清空或切换") from exc
            return handle_unexpected_error(exc)
        except (LoopBudgetExceeded, asyncio.CancelledError) as exc:
            if recorder is not None:
                if isinstance(exc, LoopBudgetExceeded) or (
                    scope_timeout is not None and scope_timeout.expired()
                ):
                    recorder.mark_interrupted(_PASSIVE_BUDGET_REASON)
                recorder.close(
                    LoopStatus.INTERRUPTED, recorder.terminal_reason or "request_cancelled",
                )
            raise
        except DeliveryAborted as exc:
            check_error_session()
            if recorder is not None:
                recorder.close(LoopStatus.INTERRUPTED, str(exc) or "delivery_aborted")
            # 静默的依据是「用户已看到至少一条成功交付的分段」——零交付时
            # （如中间轮抑制 + 最终轮未及交付即中止）必须给出可见中止提示，
            # 否则用户既无正文也无通知。无记录路径没有任何 sink 交付，
            # 同样必须可见。
            aborted_silently = recorder is not None and recorder.summary().sent > 0
            return reply_result(
                "" if aborted_silently else "本次回复未确认送达，已停止后续生成。",
                llm_used=True,
                provider_id=provider.id,
                model=llm_request.model,
                delivery_fence=fence,
            )
        except LLMProviderError as exc:
            logger.warning(
                "LLM provider call failed scope=%s provider=%s model=%s "
                "status=%s moderation=%s: %s",
                scope_key, provider.id, llm_request.model, exc.status_code,
                is_moderation_rejection(exc, patterns=provider.moderation_rejection_patterns),
                provider_error_log_detail(exc),
            )
            check_error_session()
            if recorder is not None:
                recorder.close(LoopStatus.FAILED, "provider_error")
            return reply_result(
                format_provider_error_reply(
                    exc, moderation_patterns=provider.moderation_rejection_patterns,
                ),
                llm_used=True,
                provider_id=provider.id,
                model=llm_request.model,
                delivery_fence=fence,
                # 工具已产出的图片不因后续 LLM 调用失败而丢弃
                images=outbound_images_payload(tool_context),
            )
        except Exception as exc:
            return handle_unexpected_error(exc)

        final_prepared = recorder.prepared_for(response) if recorder is not None else None
        prepared_reply = finalize_reply(
            response,
            provider_id=provider.id,
            model=llm_request.model,
            sensitive=sensitive,
            scope_key=scope_key,
            # 纯图或纯表情响应不补占位文本；以外发通道实际存活条目为准——图片全部
            # 被超限/限流过滤时按丢弃原因返回明确提示，避免用户既无图又误报空文本。
            allow_empty=bool(tool_context.outbound_images or tool_context.outbound_stickers),
            empty_placeholder=resolve_empty_reply_placeholder(
                tool_context.generated_image_drops,
            ),
            prepared=final_prepared,
        )
        sticker_only_compat = resolve_sticker_only_compat_text(
            reply_text=prepared_reply.text,
            outbound_images=tool_context.outbound_images,
            outbound_stickers=tool_context.outbound_stickers,
        )

        # ── persistence + auto-memory dispatch + reply assembly ──────
        try:
            check_session()
            result_payload = self._persist_turn_and_build_reply(
                session=session,
                session_generation=session_generation,
                chat_id=request.chat_id,
                user_id=request.user_id,
                sender_name=request.sender_name,
                scope_key=scope_key,
                settings=settings,
                provider=provider,
                model=llm_request.model,
                text=sticker_only_compat or prepared_reply.text,
                stored_prompt=turn.stored_prompt,
                store_user_message=request.store_user_message,
                trigger_auto_memory=request.trigger_auto_memory,
                message_id=request.message_id,
                normalized_quoted_text=turn.quoted_text,
                normalized_quoted_image_urls=turn.quoted_image_urls,
                normalized_forward_text=forward_text,
                normalized_forward_image_urls=turn.forward_image_urls,
                # 落库图注只含当轮用户自己相关的三类（当前/引用/转发）；近期缓冲图是
                # 他人消息的内容，落库会把他人图注记到触发者名下且跨轮重复累积——
                # 当轮渲染仍走完整 image_descriptions（带「近期上下文图片 N」标签）
                image_descriptions=[
                    d for d in image_descriptions
                    if not d.context_label.startswith(RECENT_IMAGE_CONTEXT_PREFIX)
                ] or None,
                tool_context=tool_context,
                recorder_rows_written=recorder is not None,
                presentation=prepared_reply.presentation,
            )
        except (SessionInvalidated, ParentCancelled, SessionStoreError):
            if recorder is not None:
                recorder.close(LoopStatus.INTERRUPTED, "session_invalidated")
            raise
        result_payload["reply"] = prepared_reply.display.text
        if recorder is not None:
            terminal_status = (
                LoopStatus.INTERRUPTED if recorder.terminal_reason else LoopStatus.COMPLETED
            )
            recorder.close(
                terminal_status,
                recorder.terminal_reason,
                final_compat_text=sticker_only_compat or None,
            )
            if recorder.final_turn_record is not None:
                row_id = recorder.final_turn_record.message_row_id
                if row_id is not None:
                    result_payload["assistant_row_id"] = row_id
                    result_payload["agent_turn_row_id"] = row_id
        if recorder is not None and settings.agent_delivery_final_enabled:
            # 最终轮分段模式：最终正文已由 sink 交付，reply 不再二次发送
            # （§5.1）。若最终轮原本无正文（sink 未投递任何文字）且
            # finalize_reply 补出了兜底提示，则必须保留 reply 作为唯一出口。
            if final_prepared is None or bool(final_prepared.text):
                result_payload["reply"] = ""
        result_payload["delivery_fence"] = fence
        if ambient_snapshot is not None and buffer is not None and (
            recorder is None or recorder.terminal_reason is None
        ):
            buffer.note_patch_served(scope_key, upto_seq=ambient_snapshot.watermark)
        return result_payload

    async def generate_reply(
        self,
        *,
        group_id: int | str,
        user_id: int | str | None,
        sender_name: str,
        prompt: str,
        sender_role: str = "unknown",
        delivery_sink=None,
        trigger_kind: TriggerKind | None = None,
        image_urls: list[str] | None = None,
        recent_messages: list[dict[str, str]] | None = None,
        quoted_text: str = "",
        quoted_image_urls: list[str] | None = None,
        quoted_sender_name: str = "",
        quoted_user_id: str = "",
        quoted_is_bot_self: bool = False,
        forward_text: str = "",
        forward_image_urls: list[str] | None = None,
        voice_text: str = "",
        raw_user_text: str | None = None,
        store_user_message: bool = True,
        trigger_auto_memory: bool = True,
        message_id: str | None = None,
        include_recent_images: bool = False,
        mentioned_qq_ids: list[str] | None = None,
        media_candidates: list[Any] | None = None,
        quoted_media_candidates: list[Any] | None = None,
        quoted_message_id: str = "",
        forward_media_candidates: list[Any] | None = None,
    ) -> ReplyResult:
        with usage_scope("chat", group_id=str(group_id)):
            return await self._generate_reply_for_scope(ChatTurnRequest(
                chat_id=group_id,
                chat_type="group",
                user_id=user_id,
                sender_name=sender_name,
                prompt=prompt,
                sender_role=sender_role,
                image_urls=image_urls,
                recent_messages=recent_messages,
                quoted_text=quoted_text,
                quoted_image_urls=quoted_image_urls,
                quoted_sender_name=quoted_sender_name,
                quoted_user_id=quoted_user_id,
                quoted_is_bot_self=quoted_is_bot_self,
                forward_text=forward_text,
                forward_image_urls=forward_image_urls,
                voice_text=voice_text,
                raw_user_text=raw_user_text,
                store_user_message=store_user_message,
                trigger_auto_memory=trigger_auto_memory,
                message_id=message_id,
                include_recent_images=include_recent_images,
                delivery_sink=delivery_sink,
                trigger_kind=trigger_kind,
                mentioned_qq_ids=mentioned_qq_ids,
                media_candidates=media_candidates,
                quoted_media_candidates=quoted_media_candidates,
                quoted_message_id=quoted_message_id,
                forward_media_candidates=forward_media_candidates,
            ))

    async def generate_private_reply(
        self,
        *,
        user_id: int | str,
        sender_name: str,
        prompt: str,
        sender_role: str = "unknown",
        delivery_sink=None,
        trigger_kind: TriggerKind | None = None,
        image_urls: list[str] | None = None,
        recent_messages: list[dict[str, str]] | None = None,
        quoted_text: str = "",
        quoted_image_urls: list[str] | None = None,
        quoted_sender_name: str = "",
        quoted_user_id: str = "",
        quoted_is_bot_self: bool = False,
        forward_text: str = "",
        forward_image_urls: list[str] | None = None,
        voice_text: str = "",
        raw_user_text: str | None = None,
        store_user_message: bool = True,
        trigger_auto_memory: bool = True,
        message_id: str | None = None,
        include_recent_images: bool = False,
        mentioned_qq_ids: list[str] | None = None,
        media_candidates: list[Any] | None = None,
        quoted_media_candidates: list[Any] | None = None,
        quoted_message_id: str = "",
        forward_media_candidates: list[Any] | None = None,
    ) -> ReplyResult:
        with usage_scope("chat"):
            return await self._generate_reply_for_scope(ChatTurnRequest(
                chat_id=user_id,
                chat_type="private",
                user_id=user_id,
                sender_name=sender_name,
                prompt=prompt,
                sender_role=sender_role,
                image_urls=image_urls,
                recent_messages=recent_messages,
                quoted_text=quoted_text,
                quoted_image_urls=quoted_image_urls,
                quoted_sender_name=quoted_sender_name,
                quoted_user_id=quoted_user_id,
                quoted_is_bot_self=quoted_is_bot_self,
                forward_text=forward_text,
                forward_image_urls=forward_image_urls,
                voice_text=voice_text,
                raw_user_text=raw_user_text,
                store_user_message=store_user_message,
                trigger_auto_memory=trigger_auto_memory,
                message_id=message_id,
                include_recent_images=include_recent_images,
                delivery_sink=delivery_sink,
                trigger_kind=trigger_kind,
                mentioned_qq_ids=mentioned_qq_ids,
                media_candidates=media_candidates,
                quoted_media_candidates=quoted_media_candidates,
                quoted_message_id=quoted_message_id,
                forward_media_candidates=forward_media_candidates,
            ))


def _degraded_llm_service(error: Exception) -> LLMService:
    service = LLMService.__new__(LLMService)
    service._init_error = str(error)
    service.config_path = CONFIG_PATH
    service.config_dir = (
        CONFIG_PATH.parent.parent
        if CONFIG_PATH.parent.name == "managed"
        else CONFIG_PATH.parent.parent / "config"
    )
    service.config = LLMConfig(load_error=str(error))
    service.config_service = None
    service.scope_settings = None
    service.mcp_manager = MCPClientManager()
    service.tool_registry = ToolRegistry()
    service.image_preprocessor = None
    service.stats_tracker = None
    service._delivery_sink = None
    service.rule_switch = None
    service.recent_message_buffer = None
    service.group_history_service = None
    service.group_quote_store = None
    service.sticker_service = None
    service._sticker_recall_checker = None
    service._sticker_collect_rate_limiter = None
    service.profile_service = None
    service._profile_recall_checker = None
    service._profile_write_rate_limiter = None
    service.subagent_runner = SubAgentRunner()
    service._auto_dream_service = None
    service._auto_dream_scheduler = None
    service._init_mcp_lifecycle()
    service._configuration_gate = asyncio.Lock()
    service._session_presets = {}
    service._epochs = EpochManager()
    service._envelope_cache = EnvelopeBreakdownCache()
    service._init_skills()
    service.vocab = VocabIndex()
    service._identity_repository = IdentityRepository()
    service.identities = IdentityIndex()
    service.identity_path = LLM_IDENTITIES_YAML_PATH
    service.vocab_path = LLM_VOCAB_YAML_PATH
    service._group_vocabs = OrderedDict()
    service.store = None
    service._scope_gate = ScopeGate()
    service._capability_pack_pool = CapabilityPackConcurrencyPool()
    service._chat_config_revisions = {}
    service._recall_tombstones_lock = threading.Lock()
    service._recall_tombstones = OrderedDict()
    return service


_llm_service: LLMService | None = None
_init_attempted: bool = False


def get_llm_service() -> LLMService:
    """Return the singleton LLMService, lazily initialising it on first call.

    Unlike the old module-level ``llm_service = LLMService()`` pattern, this
    function does not run any initialisation at import time.  If
    ``LLMService.__init__`` fails, the exception is logged and a degraded
    service object (with ``_init_error`` set) is returned rather than
    crashing the process.
    """
    global _llm_service, _init_attempted
    if not _init_attempted:
        _init_attempted = True
        try:
            _llm_service = LLMService()
        except Exception as exc:
            logger.critical("LLMService 初始化失败，创建降级实例：%s", exc)
            _llm_service = _degraded_llm_service(exc)
    return _llm_service  # type: ignore[return-value]
