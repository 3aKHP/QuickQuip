from __future__ import annotations


import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from quickquip.llm.archivist_tools import (
    ARCHIVIST_SPEC,
    ArchivistDeps,
    ArchivistToolset,
    MEMBER_PROFILE_SPEC,
    MIN_UPDATE_INSTRUCTION_CHARS,
    build_archivist_system_prompt,
    build_archivist_user_prompt,
    format_member_profile_lookup_identities,
    format_member_profile_lookup_members,
    is_pure_lookup_instruction,
    redact_member_profile_arguments,
    summarize_archivist_receipt,
)
from quickquip.llm.capability_pack import (
    USE_CAPABILITY_SPEC, CapabilityPackError, CapabilityPackResult, render_capability_result,
    run_capability_pack,
)
from quickquip.llm.config import LLMConfig
from quickquip.llm.config_document import resolve_model_provider
from quickquip.llm.image_preprocessor import ImagePreprocessor, VisionImagePreprocessor
from quickquip.llm.provider import build_provider_client
from quickquip.llm.service_parts.constants import (
    MAX_TRIGGER_CONTEXT_MESSAGES,
    SEARCH_TOOL_NAME,
)
from quickquip.llm.history_tools import (
    CONTEXT_NOTE_MAX_CHARS,
    INVESTIGATION_BUDGET_REPLY,
    HistoryToolDeps,
    INVESTIGATE_GROUP_HISTORY_SPEC,
    MAX_ANCHORS,
    MIN_PARENT_REPORT_SPACE,
    QUESTION_MAX_CHARS,
    READ_GROUP_HISTORY_SPEC,
    SEARCH_GROUP_HISTORY_SPEC,
    INVESTIGATION_REPORT_TOKEN_CAP,
    parse_history_time,
    redact_read_arguments,
    redact_recent_arguments,
    redact_search_arguments,
    render_investigation_result,
    run_group_history_read,
    run_group_history_search,
)
from quickquip.llm.service_parts.mcp_lifecycle import McpLifecycleMixin
from quickquip.llm.service_parts.scope_gate import PASSIVE_TRIGGER_KINDS
from quickquip.llm.tools import LLMToolOutput, LLMToolSpec, ToolExecutionContext
from quickquip.search.web_search import SearXNGSearchClient, format_search_response

if TYPE_CHECKING:
    from quickquip.chat.message_stats import GroupStatsTracker
    from quickquip.chat.rule_switch import GroupRuleSwitch
    from quickquip.common.recent_message_buffer import RecentMessageBuffer

logger = logging.getLogger(__name__)

# 模型可见的身份类工具输出统一附带的路由说明：画图/语音/搜索等能力可能由
# 不同模型通道服务，Provider/Model 字段只描述当前对话的路由，避免模型
# 据此把历史回复归因给虚构的其他"模型人格"。
_MODEL_ROUTING_NOTE = (
    "路由说明：Provider/Model 仅表示当前对话的路由配置；"
    "画图、语音、搜索等其他能力可能由不同模型通道服务，"
    "对话人格始终是同一个机器人。"
)


class ToolMixin(McpLifecycleMixin):
    # MRO contract: ToolMixin calls self._context_scope_key / self.build_chat_scope_key
    # (defined in ScopeMixin) and self._scope_subject / self._memory_label
    # (also ScopeMixin); _register_builtin_tools additionally
    # calls self.register_draw_svg_tool (defined in DrawSvgToolMixin) and
    # self.register_schedule_messages_tool (defined in ScheduleMessagesToolMixin),
    # and reload_runtime calls self.start_mcp_background / self.ensure_mcp_ready.
    # MCP tool names are read via the public ``mcp_tool_names`` accessor —
    # ToolMixin inherits McpLifecycleMixin (which owns the ``_mcp_*`` state)
    # so that narrow interface is available on any host, minimal fakes included.
    # ScopeMixin, DrawSvgToolMixin and ScheduleMessagesToolMixin must precede
    # ToolMixin in the LLMService base list.
    def _register_builtin_tools(self) -> None:
        self.tool_registry.register(
            MEMBER_PROFILE_SPEC,
            self._tool_member_profile,
            category="identity",
            keywords=["身份", "人物", "群友", "别名", "qq", "成员档案", "档案"],
            result_retention="bounded",
            redact_arguments=redact_member_profile_arguments,
        )
        from quickquip.llm.service_parts.memory_tools import register_memory_tools
        register_memory_tools(self.tool_registry, lambda: self.store,
                              lambda chat_id, chat_type: self.get_chat_settings(chat_id, chat_type),
                              lambda: self.config.runtime.memory_max_items_per_group,
                              self._memory_tool_enabled)
        from quickquip.llm.standalone_search import register_web_tool

        register_web_tool(self.tool_registry)
        self.tool_registry.register(
            LLMToolSpec(
                name=SEARCH_TOOL_NAME,
                description="使用当前搜索后端对最新信息进行联网搜索。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "topic": {"type": "string", "enum": ["general", "news", "finance"]},
                    },
                    "required": ["query"],
                },
            ),
            self._tool_search_web,
            category="search",
            keywords=["联网", "网页", "新闻", "最新", "搜索", "web", "searxng"],
        )
        self.tool_registry.register(
            LLMToolSpec(
                name="get_group_stats",
                description="查看当前群消息统计，包括总消息数、活跃用户和规则触发情况。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "top_n": {"type": "integer"},
                    },
                },
            ),
            self._tool_get_group_stats,
            category="group",
            keywords=["统计", "活跃", "消息数", "群状态"],
        )
        self.tool_registry.register(
            LLMToolSpec(
                name="get_rule_status",
                description="查看当前群规则开关状态，可查询某条规则是否开启，或列出当前被关闭的规则。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "rule_name": {"type": "string"},
                        "show_all": {"type": "boolean"},
                    },
                },
            ),
            self._tool_get_rule_status,
            category="group",
            keywords=["规则", "开关", "状态"],
        )
        self.tool_registry.register(
            LLMToolSpec(
                name="search_recent_messages",
                description="查看当前群最近消息，可按关键词过滤，只检索触发前短期缓冲里的消息。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                },
            ),
            self._tool_search_recent_messages,
            category="context",
            keywords=["最近消息", "上下文", "短期缓冲", "群聊记录"],
            # 短期缓冲正文同为群聊临时载荷（ADR-0005）：声明与结果均走
            # 临时保留策略，持久化只留模式事实。
            result_retention="ephemeral",
            redact_arguments=redact_recent_arguments,
        )
        self.tool_registry.register(
            SEARCH_GROUP_HISTORY_SPEC,
            self._tool_search_group_history,
            category="history",
            keywords=["群聊历史", "历史消息", "归档", "搜索记录", "谁说过"],
            result_retention="ephemeral",
            redact_arguments=redact_search_arguments,
        )
        self.tool_registry.register(
            READ_GROUP_HISTORY_SPEC,
            self._tool_read_group_history,
            category="history",
            keywords=["群聊历史", "上下文", "阅读记录", "附近消息"],
            result_retention="ephemeral",
            redact_arguments=redact_read_arguments,
        )
        self.tool_registry.register(
            INVESTIGATE_GROUP_HISTORY_SPEC,
            self._tool_investigate_group_history,
            category="history",
            keywords=["群聊历史", "调查", "时间线", "追查", "多方核对"],
            result_retention="ephemeral",
            redact_arguments=redact_search_arguments,
        )
        self.tool_registry.register(
            USE_CAPABILITY_SPEC,
            self._tool_use_capability,
            category="capability",
            invalid_arguments_content=render_capability_result(
                CapabilityPackResult("", "failed", "invalid_arguments"), 128,
            ),
        )
        self.tool_registry.register(
            LLMToolSpec(
                name="get_llm_status",
                description="查看当前群 LLM 状态与配置，可选返回简版状态或当前详细配置"
                "（provider、model、persona、触发方式等）。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "detail": {"type": "string", "enum": ["status", "current"]},
                    },
                },
            ),
            self._tool_get_llm_status,
            category="diagnostics",
            keywords=["llm", "状态", "配置", "当前", "模型", "provider", "persona", "触发"],
        )
        self.tool_registry.register(
            LLMToolSpec(
                name="get_health_status",
                description="执行一次轻量内部健康检查，覆盖 LLM 配置、当前 provider/model、"
                "资料库、数据库、工具、MCP、搜索和生成配置。"
                "仅在用户明确要求诊断或自检时调用。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "verbose": {"type": "boolean"},
                    },
                },
            ),
            self._tool_get_health_status,
            category="diagnostics",
            keywords=["健康检查", "诊断", "自检", "health"],
        )
        # draw_svg 独立成 DrawSvgToolMixin（tools.py 已超长度预警线）
        self.register_draw_svg_tool()
        # manage_scheduled_messages 独立成 ScheduleMessagesToolMixin（同上）
        self.register_schedule_messages_tool()
        # query_group_quotes 独立成 QuoteToolMixin（同上）
        self.register_quote_tools()
        # 4 个条件内置表情包工具（send/search/inspect/collect）
        from quickquip.llm.sticker_tools import register_sticker_tools

        register_sticker_tools(
            self.tool_registry,
            get_service=lambda: getattr(self, "sticker_service", None),
            get_config=lambda: self.config.stickers,
            get_recall_checker=lambda: getattr(self, "_sticker_recall_checker", None),
            check_collect_rate_limit=self._check_sticker_collect_rate_limit,
        )

    def _memory_tool_enabled(self, name, context) -> bool:
        if not self.config.runtime.tool_calling_enabled:
            return False
        if context.surface_plan is not None:
            return name in context.surface_plan.tool_names
        tools = self.config.tools
        return tools.enabled_mode != "replace" or name in {item.strip() for item in tools.enabled}

    def register_tool(self, spec: LLMToolSpec, handler) -> None:
        self.tool_registry.register(spec, handler)

    def compile_surface_plan(
        self,
        provider,
        *,
        model="",
        chat_type="group",
        history_enabled=False,
        stickers_enabled=False,
        record=True,
    ):
        from quickquip.llm.surface_plan import admit_surface_plan, measure_surface_candidates

        catalog_block, installed, blocked = self.prepare_surface_skills(
            provider=provider, model=model,
        )
        manager = self.mcp_manager
        plan = admit_surface_plan(measure_surface_candidates(
            self.config, self.tool_registry, provider, model=model, chat_type=chat_type,
            history_enabled=history_enabled,
            stickers_enabled=stickers_enabled,
            mcp_bindings=manager.bindings if self.config.mcp.enabled else {},
            skills=self._skills_catalog_by_name, installed_skill_names=installed,
            blocked_skill_names=blocked, skills_catalog_block=catalog_block,
        ))
        if record:
            self.record_mcp_surface(
                plan,
                chat_type=chat_type,
                history_enabled=history_enabled,
                stickers_enabled=stickers_enabled,
                provider_id=provider.id,
                model=model,
            )
        return plan

    def bind_stickers(
        self,
        sticker_service,
        *,
        recall_checker=None,
        collect_rate_limiter=None,
    ) -> None:
        """注入表情包业务服务、撤回校验器与显式收藏限流器。"""
        self.sticker_service = sticker_service
        self._sticker_recall_checker = recall_checker
        self._sticker_collect_rate_limiter = collect_rate_limiter

    def bind_profiles(
        self,
        profile_service,
        *,
        recall_checker=None,
        write_rate_limiter=None,
    ) -> None:
        """注入成员档案业务服务、撤回校验器与写入限流器。"""
        self.profile_service = profile_service
        self._profile_recall_checker = recall_checker
        self._profile_write_rate_limiter = write_rate_limiter

    def is_profiles_enabled(self, chat_id: int | str, chat_type: str = "group") -> bool:
        """解析群/私聊成员档案总开关（群级覆盖 > 全局 settings.member_profiles.enabled）。"""
        cfg = self.config.member_profiles
        svc = getattr(self, "profile_service", None)
        if svc is None:
            return bool(cfg.enabled)
        scope_key = self.build_chat_scope_key(chat_id, chat_type)
        return bool(svc.resolve_effective_flags(scope_key, cfg).enabled)

    def is_profiles_write_enabled(self, chat_id: int | str, chat_type: str = "group") -> bool:
        """解析成员档案自动写入开关（私聊恒关；需总开关与写开关双开）。"""
        if chat_type != "group":
            return False
        cfg = self.config.member_profiles
        svc = getattr(self, "profile_service", None)
        if svc is None:
            return False
        scope_key = self.build_chat_scope_key(chat_id, chat_type)
        flags = svc.resolve_effective_flags(scope_key, cfg)
        return bool(flags.enabled and flags.archivist_write_enabled)

    def _check_profile_write_rate_limit(
        self, scope_key: str, user_id: str
    ) -> tuple[bool, float]:
        limiter = getattr(self, "_profile_write_rate_limiter", None)
        if limiter is None:
            return True, 0.0
        decision = limiter(scope_key, user_id)
        if isinstance(decision, tuple):
            return bool(decision[0]), float(decision[1])
        allowed = bool(getattr(decision, "allowed", decision))
        retry_after = float(getattr(decision, "retry_after_seconds", 0.0))
        return allowed, retry_after

    def _check_sticker_collect_rate_limit(
        self, scope_key: str, user_id: str
    ) -> tuple[bool, float]:
        limiter = getattr(self, "_sticker_collect_rate_limiter", None)
        if limiter is None:
            return True, 0.0
        decision = limiter(scope_key, user_id)
        if isinstance(decision, tuple):
            return bool(decision[0]), float(decision[1])
        allowed = bool(getattr(decision, "allowed", decision))
        retry_after = float(getattr(decision, "retry_after_seconds", 0.0))
        return allowed, retry_after

    def _effective_stickers_enabled(self, chat_id: int | str, chat_type: str) -> bool:
        svc = getattr(self, "sticker_service", None)
        if svc is None:
            return False
        scope_key = self.build_chat_scope_key(chat_id, chat_type)
        return svc.resolve_scope_flags(scope_key, self.config.stickers).enabled

    def bind_group_stats_tracker(self, tracker: "GroupStatsTracker | None") -> None:
        self.stats_tracker = tracker
        self._identity_repository.names_provider = (
            (lambda gid: getattr(tracker.get_stats(gid), "user_names", {})) if tracker else None
        )

    def bind_rule_switch(self, rule_switch: "GroupRuleSwitch | None") -> None:
        self.rule_switch = rule_switch

    def bind_recent_message_buffer(self, buffer: "RecentMessageBuffer | None") -> None:
        self.recent_message_buffer = buffer

    def bind_group_history(self, query_service) -> None:
        """#72：注入同群只读历史查询服务（app 层 ChatArchive 的门面）。"""
        self.group_history_service = query_service

    def _effective_history_enabled(self, group_id: int | str, chat_type: str) -> bool:
        """群历史双开关仲裁：群级显式开关 > [group_history].enabled；私聊恒关。"""
        if chat_type != "group":
            return False
        override = self.store.get_group_history_flag(group_id) if self.store else None
        return self.config.group_history.enabled if override is None else override

    def _history_deps(self) -> HistoryToolDeps | None:
        service = getattr(self, "group_history_service", None)
        if service is None:
            return None

        def _is_enabled(group_id) -> bool:
            return self._effective_history_enabled(group_id, chat_type="group")

        def _resolve_speaker(group_id, query: str) -> list[str]:
            entries = self._resolve_identities(str(group_id)).match_speakers(query, limit=5)
            qq_ids: list[str] = []
            for entry in entries:
                for qq in entry.qq_ids:
                    if qq not in qq_ids:
                        qq_ids.append(qq)
            return qq_ids

        return HistoryToolDeps(
            query_service=service,
            is_enabled=_is_enabled,
            resolve_speaker=_resolve_speaker,
            include_recalled=lambda gid: self.is_recalled_visible(gid, chat_type="group"),
        )

    async def _tool_search_group_history(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str:
        deps = self._history_deps()
        if deps is None:
            return "群聊历史查询未启用。"
        return await run_group_history_search(deps, arguments, context)

    async def _tool_read_group_history(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str:
        deps = self._history_deps()
        if deps is None:
            return "群聊历史查询未启用。"
        return await run_group_history_read(deps, arguments, context)

    async def _tool_use_capability(
        self, arguments: dict[str, object], context: ToolExecutionContext,
    ) -> LLMToolOutput:
        config = self.config
        settings = config.capability_packs
        requested = arguments.get("pack")
        pack_id = requested.strip() if isinstance(requested, str) else ""
        task = arguments.get("task")
        note = arguments.get("context", "")

        def output(result: CapabilityPackResult) -> LLMToolOutput:
            return LLMToolOutput(
                content=render_capability_result(result, settings.report_max_tokens),
                images=result.images,
                is_error=result.status not in ("completed", "partial"),
            )

        def failure(code: CapabilityPackError) -> LLMToolOutput:
            return output(CapabilityPackResult(pack_id, "failed", code))

        if (not pack_id or not isinstance(task, str) or not task.strip()
                or not isinstance(note, str) or arguments.keys() - {"pack", "task", "context"}):
            return failure("invalid_arguments")
        from quickquip.llm.agent_records import TriggerKind

        if (
            context.trigger_kind in (PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM})
            and not settings.allow_passive
        ):
            return failure("passive_forbidden")
        pack = next((item for item in settings.packs if item.id == pack_id), None)
        if pack is None:
            return failure("unknown_pack")
        if not self.is_live_pack_enabled(pack_id, context.trigger_kind):
            return failure("pack_disabled")
        surface = context.surface_plan
        snapshot = surface.pack_snapshots.get(pack_id) if surface else None
        manager = self.mcp_manager
        if snapshot is None:
            available = any(b.server_id == pack.mcp_server_id for b in manager.bindings.values())
            available = available or any(
                status.id == pack.mcp_server_id and status.connected
                for status in manager.get_statuses()
            )
            return failure("no_tools_available" if available else "pack_unavailable")
        if not self._live_auth.skills_enabled and snapshot.bound_skills:
            snapshot = replace(snapshot, bound_skills=())
        bindings = [
            binding for fingerprint in snapshot.binding_fingerprints
            if (binding := self.authorized_mcp_binding(
                manager, fingerprint, pack_id=pack_id, trigger_kind=context.trigger_kind,
            )) is not None
        ]
        if not bindings:
            return failure("binding_revoked")

        provider_id = settings.provider_id or context.provider_id
        model = settings.model or (context.model if provider_id == context.provider_id else "")
        try:
            provider = resolve_model_provider(config, provider_id, model)
        except ValueError:
            return failure("provider_error")
        model = provider.aliases.get(model, model or provider.default_model)
        scope_key = self._context_scope_key(context)
        pool = self._capability_pack_pool
        if not pool.try_acquire(scope_key, settings):
            return output(CapabilityPackResult(pack_id, "busy", "busy"))
        try:
            result = await run_capability_pack(
                config=config, pack=pack, mcp_manager=manager, bindings=bindings,
                provider=provider, model=model, parent_context=context, scope_key=scope_key,
                task=task.strip()[:2000], context_note=note[:4000],
                image_preprocessor=self.image_preprocessor, pack_snapshot=snapshot,
                live_auth_checker=lambda fingerprint: self.authorized_mcp_binding(
                    manager, fingerprint, pack_id=pack_id, trigger_kind=context.trigger_kind,
                ) is not None,
            )
        finally:
            pool.release(scope_key)
        return output(result)

    def _resolve_investigation_model(self, context: ToolExecutionContext):
        """调查执行器模型解析：专用覆盖 > 父请求路由；无效覆盖显式报错。

        返回 (provider, model) 或错误字符串。
        """
        overrides = self.config.group_history
        provider_id = overrides.investigation_provider_id or context.provider_id
        provider = self.config.providers.get(provider_id)
        if provider is None:
            return f"调查渠道配置无效：provider {provider_id} 不存在"
        if overrides.investigation_model:
            model = overrides.investigation_model
        elif provider_id == context.provider_id:
            model = context.model
        else:
            model = provider.default_model
        try:
            resolved_provider = resolve_model_provider(self.config, provider_id, model)
        except ValueError:
            return (
                f"调查模型配置无效：{provider_id}/{model} 不可用"
                "（不存在或已停用），请修正 [group_history] 配置"
            )
        return resolved_provider, model

    async def _tool_investigate_group_history(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str:
        from quickquip.llm.history_investigation import (
            InvestigationLimits,
            InvestigationTask,
            run_history_investigation,
        )
        from quickquip.llm.token_estimate import estimate_tokens

        if context.chat_type != "group":
            return "该工具仅支持群聊使用。"
        if not self._effective_history_enabled(context.group_id, context.chat_type):
            return "本群未开启群聊历史查询，无法执行。"
        state = getattr(context, "history", None)
        if state is None or self.group_history_service is None:
            return "群聊历史查询未启用。"

        # 父 Loop 最多委派一次；重复调用返回既有当轮结果
        if state.investigation_used:
            return (
                state.investigation_result_text
                + "\n（本回答周期已委派过一次调查，以上为既有结果。）"
            )
        if state.allowance(INVESTIGATION_REPORT_TOKEN_CAP, 0) < MIN_PARENT_REPORT_SPACE:
            return INVESTIGATION_BUDGET_REPLY

        question = str(arguments.get("question", "")).strip()[:QUESTION_MAX_CHARS]
        if not question:
            return "缺少调查问题：question 必须写清要查证什么。"
        task = InvestigationTask(
            question=question,
            context_note=str(arguments.get("context", "") or "").strip()[
                :CONTEXT_NOTE_MAX_CHARS
            ],
            anchors=[
                str(a).strip()
                for a in (arguments.get("anchors") or [])[:MAX_ANCHORS]
                if str(a).strip()
            ],
        )
        for key, target in (("start", "start_ts"), ("end", "end_ts")):
            raw = arguments.get(key)
            if raw:
                parsed = parse_history_time(str(raw))
                if parsed is None:
                    return "时间格式无法解析：请用 YYYY-MM-DD 或 ISO 8601（北京时间）。"
                setattr(task, target, parsed.timestamp())

        resolved = self._resolve_investigation_model(context)
        if isinstance(resolved, str):
            return resolved
        provider, model = resolved

        settings = self.config.group_history
        limits = InvestigationLimits(
            timeout_seconds=settings.investigation_timeout_seconds,
            max_model_calls=settings.investigation_max_calls,
            max_tool_calls=settings.investigation_tool_calls,
        )
        from quickquip.llm.request_budget import resolve_input_budget

        # R04：子任务输入帽与渠道请求预算取小（模型窗口限制同样生效）
        input_token_cap = min(
            24_000,
            resolve_input_budget(self.config, provider, model),
        )
        result = await run_history_investigation(
            task=task,
            provider=provider,
            model=model,
            runtime_config=self.config.runtime,
            query_service=self.group_history_service,
            group_id=context.group_id,
            parent_scope_key=context.chat_scope or str(context.group_id),
            build_provider_client=build_provider_client,
            limits=limits,
            input_token_cap=input_token_cap,
            parent_cancel_check=state.parent_cancel_check,
            include_recalled=(
                self.is_recalled_visible(context.group_id, context.chat_type)
                if hasattr(self, "is_recalled_visible")
                else True
            ),
        )
        # R02：报告按当时实际剩余额度渲染，而不是固定 2000
        text = render_investigation_result(
            result,
            max(
                64,
                min(
                    INVESTIGATION_REPORT_TOKEN_CAP,
                    state.allowance(INVESTIGATION_REPORT_TOKEN_CAP, 0),
                ),
            ),
        )
        state.consume(estimate_tokens(text))
        state.investigation_used = True
        state.investigation_result_text = text
        return text

    def bind_image_preprocessor(self, preprocessor: ImagePreprocessor | None) -> None:
        self.image_preprocessor = preprocessor

    def rebuild_image_preprocessor(self) -> None:
        img_cfg = self.config.image_preprocessing
        if not img_cfg.enabled or not img_cfg.provider_id:
            self.image_preprocessor = None
            return

        vis_provider_cfg = self.config.providers.get(img_cfg.provider_id)
        if vis_provider_cfg is None:
            logger.warning(
                "image_preprocessing.provider_id %r not found in providers",
                img_cfg.provider_id,
            )
            self.image_preprocessor = None
            return

        vision_model = img_cfg.model or vis_provider_cfg.default_model
        from quickquip.llm.config_document import resolve_model_provider
        try:
            vis_provider_cfg = resolve_model_provider(
                self.config, vis_provider_cfg.id, vision_model
            )
        except ValueError:
            self.image_preprocessor = None
            return
        if vision_model in vis_provider_cfg.non_vision_models:
            logger.warning(
                "image_preprocessing model %r is declared non-vision by provider %r",
                vision_model,
                img_cfg.provider_id,
            )
            self.image_preprocessor = None
            return

        vis_client = build_provider_client(replace(vis_provider_cfg, stream_enabled=False))
        self.image_preprocessor = VisionImagePreprocessor(
            provider_client=vis_client,
            model=vision_model,
            max_tokens=img_cfg.max_tokens,
            temperature=(
                img_cfg.temperature
                if img_cfg.temperature is not None
                else vis_provider_cfg.temperature
            ),
            prompt=img_cfg.prompt,
        )

    async def reload_runtime(self, *, background: bool = False) -> LLMConfig:
        async with self._configuration_gate:
            self.reload_config()
        await self.reload_mcp(background=background)
        return self.config

    def _make_profile_write_guard(self, scope_key: str, trigger_message_id: str):
        from quickquip.profiles.models import ProfileRecallBlockedError

        recall_checker = getattr(self, "_profile_recall_checker", None)

        def _assert_write_allowed(message_ids) -> None:
            all_ids = [trigger_message_id, *(message_ids or ())]
            for raw_mid in all_ids:
                mid = str(raw_mid or "").strip()
                if not mid:
                    continue
                if hasattr(self, "_is_message_recalled") and self._is_message_recalled(
                    scope_key, mid
                ):
                    raise ProfileRecallBlockedError(f"消息 {mid} 已撤回，中止档案写入")
                if recall_checker is not None and recall_checker.is_recalled(scope_key, mid):
                    raise ProfileRecallBlockedError(f"消息 {mid} 已撤回，中止档案写入")

        return _assert_write_allowed

    def _collect_archivist_evidence(
        self, scope_key: str, context: ToolExecutionContext
    ) -> list[str]:
        evidence: list[str] = []
        buf = getattr(self, "recent_message_buffer", None)
        if buf is not None:
            recent = buf.list_recent(scope_key, limit=8)
            for item in recent:
                mid = str(item.get("message_id") or "").strip()
                uid = str(item.get("user_id") or "").strip()
                sender = str(item.get("canonical_name") or item.get("sender_name") or uid).strip()
                text = str(item.get("text") or "").strip()[:240]
                if not text:
                    continue
                prefix = f"[msg_id={mid}] " if mid else ""
                evidence.append(f"{prefix}{sender}（QQ {uid}）：{text}")
        if not evidence and context.memory_sources:
            for mid, meta in list(context.memory_sources.items())[-8:]:
                uid = str(meta.get("source_user_id") or "").strip()
                role = str(meta.get("source_role") or "unknown").strip()
                evidence.append(f"[msg_id={mid}] QQ {uid}（角色={role}）")
        return evidence

    async def _tool_member_profile(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
        from quickquip.llm.agent_records import TriggerKind
        from quickquip.profiles.config import GLOBAL_SCOPE_KEY
        from quickquip.profiles.sanitize import QQ_PATTERN

        action = str(arguments.get("action") or "").strip()
        if action not in {"lookup", "update"}:
            return LLMToolOutput(
                "参数错误：action 必须为 lookup 或 update。", is_error=True
            )

        if action == "lookup":
            query = str(arguments.get("query") or "").strip()
            if not query:
                return LLMToolOutput(
                    "参数错误：lookup 必须提供非空 query（标准名、别名或 QQ 号）。",
                    is_error=True,
                )
            profile_svc = getattr(self, "profile_service", None)
            if profile_svc is not None and not self.is_profiles_enabled(
                context.group_id, context.chat_type
            ):
                return "当前会话未开启成员档案功能。"
            if profile_svc is not None:
                lookup_scope = (
                    GLOBAL_SCOPE_KEY
                    if context.chat_type == "private"
                    else str(context.group_id)
                )
                members = profile_svc.search_members(lookup_scope, query, limit=5)
                if members:
                    return format_member_profile_lookup_members(query, members)
            identity_scope = "" if context.chat_type == "private" else str(context.group_id)
            matches = self._resolve_identities(identity_scope).search(query, limit=5)
            return format_member_profile_lookup_identities(query, matches)

        # ── action == "update" zero-cost fast-path gates ─────────────────────
        # 1. Group-only
        if context.chat_type != "group":
            return LLMToolOutput("私聊域只读全局成员身份，不支持修改成员档案。", is_error=True)

        # 2. Disallow passive / scheduled triggers
        if context.trigger_kind in (PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}):
            return LLMToolOutput(
                "被动触发或定时任务执行期间不允许更新成员档案。", is_error=True
            )

        # 3. Group profile master & write switches + service bound
        profile_svc = getattr(self, "profile_service", None)
        if profile_svc is None or not self.is_profiles_enabled(context.group_id, "group"):
            return LLMToolOutput("本群未开启成员档案功能，无法更新。", is_error=True)
        if not self.is_profiles_write_enabled(context.group_id, "group"):
            return LLMToolOutput("本群未开启成员档案自动写入功能，无法更新。", is_error=True)

        # 4. SubAgents master & archivist role switches
        if not self.config.subagents.enabled:
            return LLMToolOutput("SubAgent 运行时未启用，无法执行成员档案更新。", is_error=True)
        archivist_role_cfg = self.config.subagents.roles.get(ARCHIVIST_SPEC.id)
        if archivist_role_cfg is not None and not archivist_role_cfg.enabled:
            return LLMToolOutput("成员档案员（archivist）未启用，无法更新。", is_error=True)

        # 5. Single-turn write cap (max 1 update per turn)
        if context.archivist_update_used:
            return LLMToolOutput(
                "本轮已执行过 1 次成员档案更新，单轮最多执行 1 次。", is_error=True
            )

        # 6. Rate-limit bucket (member_profile_write)
        scope_key = self._context_scope_key(context)
        allowed, retry_after = self._check_profile_write_rate_limit(
            scope_key, str(context.user_id)
        )
        if not allowed:
            wait_s = max(1, int(retry_after + 0.999))
            return LLMToolOutput(
                f"成员档案更新过于频繁，请约 {wait_s} 秒后再试。", is_error=True
            )

        # 7. Non-empty instruction (>= 4 chars) and not pure lookup mistake
        instruction = str(arguments.get("instruction") or "").strip()
        if len(instruction) < MIN_UPDATE_INSTRUCTION_CHARS:
            return LLMToolOutput(
                f"更新说明过短（至少 {MIN_UPDATE_INSTRUCTION_CHARS} 字），"
                "请明确要更新的客观人物信息。",
                is_error=True,
            )
        if is_pure_lookup_instruction(instruction):
            return LLMToolOutput(
                "该请求仅像查人操作，请改用 member_profile(action='lookup', query=...)。",
                is_error=True,
            )

        # 8. Optional target_qq must hit dual-ring trusted_qqs
        target_qq = str(arguments.get("target_qq") or "").strip()
        if target_qq:
            if not QQ_PATTERN.fullmatch(target_qq):
                return LLMToolOutput(f"target_qq 格式无效：{target_qq}", is_error=True)
            if not profile_svc.is_qq_trusted_for_group(
                context.group_id,
                target_qq,
                ring1_qqs=context.trusted_qqs,
            ):
                return LLMToolOutput(
                    f"目标 QQ {target_qq} 未通过本群双环可信核验，已拒绝更新。",
                    is_error=True,
                )

        # Passed all fast-path gates: mark single-turn quota and run Archivist synchronously.
        context.archivist_update_used = True
        trigger_mid = str(context.message_id or "").strip()
        deps = ArchivistDeps(
            profile_service=profile_svc,
            group_id=str(context.group_id),
            writer="archivist",
            actor_user_id=str(context.user_id),
            actor_role=context.sender_role,
            source_message_id=trigger_mid,
            trusted_qqs=frozenset(context.trusted_qqs),
            memory_sources=dict(context.memory_sources),
            assert_write_allowed=self._make_profile_write_guard(scope_key, trigger_mid),
            profiles_config=self.config.member_profiles,
        )
        toolset = ArchivistToolset(deps)
        private_registry = toolset.build_registry()
        evidence_lines = self._collect_archivist_evidence(scope_key, context)
        system_prompt = build_archivist_system_prompt(
            group_id=str(context.group_id),
            actor_role_label=str(context.sender_role or "MEMBER"),
            writer="archivist",
        )
        user_prompt = build_archivist_user_prompt(
            instruction,
            target_qq=target_qq,
            actor_user_id=str(context.user_id),
            actor_name=str(context.sender_name or ""),
            source_message_id=trigger_mid,
            evidence_lines=evidence_lines,
        )
        runner = getattr(self, "subagent_runner", None)
        if runner is None:
            return LLMToolOutput("SubAgent 运行器未初始化，无法更新成员档案。", is_error=True)

        result = await runner.run(
            config=self.config,
            spec=ARCHIVIST_SPEC,
            scope_key=scope_key,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            tool_registry=private_registry,
            parent_context=context,
            trigger_message_id=trigger_mid,
            build_provider_client_fn=build_provider_client,
            image_preprocessor=self.image_preprocessor,
        )
        if result.status == "completed":
            return summarize_archivist_receipt(result.text)
        if result.status == "partial":
            return summarize_archivist_receipt(result.text)
        if result.status == "cancelled":
            return LLMToolOutput("触发消息已撤回或会话已取消，档案更新已中止。", is_error=True)
        if result.status == "busy":
            return LLMToolOutput("成员档案员正忙，本次未执行档案更新。", is_error=True)
        if result.status == "timeout":
            return LLMToolOutput("成员档案更新超时，未完成写入。", is_error=True)
        return LLMToolOutput(
            f"成员档案更新未完成（{result.error_code or result.status}）。",
            is_error=True,
        )

    async def _tool_search_web(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
        _ = context
        if not self.config.auto_search.enabled:
            return LLMToolOutput(content="本地联网搜索（auto_search）当前未启用。", is_error=True)
        query = str(arguments.get("query", "")).strip()
        topic = str(arguments.get("topic", "general")).strip() or "general"
        response = await SearXNGSearchClient().search(query, topic=topic, max_results=5)
        return format_search_response(response, include_answer=True, max_results=3)

    async def _tool_get_group_stats(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> str:
        if context.chat_type == "private":
            return "当前私聊没有群消息统计。"
        if self.stats_tracker is None:
            return "当前运行时没有接入群消息统计。"

        top_n = int(arguments.get("top_n", 5) or 5)
        top_n = max(1, min(top_n, 10))
        stats = self.stats_tracker.get_stats(context.group_id)
        if stats is None or stats.total_messages == 0:
            return "当前群暂无统计数据。"

        lines = ["当前群统计：", f"- 消息总数：{stats.total_messages}"]
        if stats.user_messages:
            top_users = sorted(
                stats.user_messages.items(), key=lambda item: (-item[1], item[0])
            )[:top_n]
            lines.append(f"- 活跃用户 Top {len(top_users)}：")
            for rank, (user_id, count) in enumerate(top_users, 1):
                display_name = stats.user_names.get(user_id, user_id)
                lines.append(f"  {rank}. {display_name}（QQ {user_id}）— {count} 条")
        if stats.rule_triggers:
            top_rules = sorted(
                stats.rule_triggers.items(), key=lambda item: (-item[1], item[0])
            )[:top_n]
            lines.append(f"- 规则触发 Top {len(top_rules)}：")
            for rank, (rule_name, count) in enumerate(top_rules, 1):
                lines.append(f"  {rank}. {rule_name} — {count} 次")
        return "\n".join(lines)

    async def _tool_get_rule_status(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> str:
        if context.chat_type == "private":
            return "当前私聊没有群规则开关。"
        if self.rule_switch is None:
            return "当前运行时没有接入群规则开关状态。"

        from quickquip.chat.rule_switch import SWITCHABLE_RULES

        rule_name = str(arguments.get("rule_name", "")).strip()
        show_all = bool(arguments.get("show_all", False))
        disabled_set = self.rule_switch.list_disabled(context.group_id)

        if rule_name:
            if rule_name not in SWITCHABLE_RULES:
                return f"未知规则：{rule_name}"
            status = "OFF" if rule_name in disabled_set else "ON"
            return f"规则状态：{rule_name} = {status}"

        if not show_all:
            if not disabled_set:
                return "当前群所有可切换规则都处于开启状态。"
            lines = [f"当前群已关闭规则（{len(disabled_set)}）："]
            for item in sorted(disabled_set):
                lines.append(f"- {item}")
            return "\n".join(lines)

        lines = ["当前群规则状态："]
        for item in sorted(SWITCHABLE_RULES):
            status = "OFF" if item in disabled_set else "ON"
            lines.append(f"- {item}: {status}")
        return "\n".join(lines)

    async def _tool_search_recent_messages(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> str:
        if self.recent_message_buffer is None:
            return "当前运行时没有接入最近消息缓冲区。"

        query = str(arguments.get("query", "")).strip()
        limit = int(arguments.get("limit", 5) or 5)
        limit = max(1, min(limit, MAX_TRIGGER_CONTEXT_MESSAGES))
        recent_items = self.recent_message_buffer.list_recent(
            self._context_scope_key(context),
            limit=MAX_TRIGGER_CONTEXT_MESSAGES,
        )
        if not recent_items:
            if context.chat_type == "private":
                return "当前私聊最近消息缓冲区为空。"
            return "当前群最近消息缓冲区为空。"

        filtered_items = recent_items
        if query:
            query_lower = query.lower()
            filtered_items = [
                item
                for item in recent_items
                if query in item["text"]
                or query in item["sender_name"]
                or query in item.get("canonical_name", "")
                or query == item["user_id"]
                or query_lower in item["text"].lower()
                or query_lower in item["sender_name"].lower()
                or query_lower in item.get("canonical_name", "").lower()
            ]
        if not filtered_items:
            return f"最近消息里没有匹配“{query}”的内容。"

        selected_items = list(reversed(filtered_items[-limit:]))
        if context.chat_type == "private":
            header = f"最近私聊消息检索：{query}" if query else "最近私聊消息："
        else:
            header = f"最近消息检索：{query}" if query else "最近消息："
        lines = [header]
        for index, item in enumerate(selected_items, 1):
            sender_name = item["sender_name"].strip() or item["user_id"]
            canonical_name = item.get("canonical_name", "").strip()
            user_id = item["user_id"]
            if canonical_name and canonical_name != sender_name:
                speaker = f"{canonical_name}（QQ {user_id}，当前显示名：{sender_name}）"
            elif canonical_name:
                speaker = f"{canonical_name}（QQ {user_id}）"
            else:
                speaker = f"{sender_name}（QQ {user_id}）"
            lines.append(f"{index}. {speaker}：{item['text']}")
        return "\n".join(lines)

    async def _tool_get_llm_status(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> str:
        detail = str(arguments.get("detail", "status")).strip() or "status"
        if detail == "current":
            text = self.format_current(context.group_id, chat_type=context.chat_type)
        else:
            text = self.format_status(context.group_id, chat_type=context.chat_type)
        return f"{text}\n{_MODEL_ROUTING_NOTE}"

    async def _tool_get_health_status(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> str:
        verbose = bool(arguments.get("verbose", False))
        return await self.format_health(
            context.group_id, chat_type=context.chat_type, verbose=verbose
        )


def builtin_surface_registry(config: LLMConfig):
    """Use the runtime declarations for local configuration preflight."""
    from quickquip.llm.service_parts.draw_svg import DrawSvgToolMixin
    from quickquip.llm.service_parts.quote_tools import QuoteToolMixin
    from quickquip.llm.service_parts.schedule_messages_tool import ScheduleMessagesToolMixin
    from quickquip.llm.tool_registry import ToolRegistry

    class BuiltinTools(DrawSvgToolMixin, QuoteToolMixin, ScheduleMessagesToolMixin, ToolMixin):
        pass

    tools = BuiltinTools()
    tools.config = config
    tools.tool_registry = ToolRegistry()
    tools._register_builtin_tools()
    return tools.tool_registry
