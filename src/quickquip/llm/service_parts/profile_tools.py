"""member_profile 双轨工具与成员档案绑定 Mixin。

从 ``service_parts/tools.py`` 拆出的独立 Mixin，遵循 ``QuoteToolMixin`` /
``DrawSvgToolMixin`` / ``ScheduleMessagesToolMixin`` 模式。
"""

from __future__ import annotations

from typing import Any

from quickquip.llm.agent_records import TriggerKind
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
from quickquip.llm.provider import build_provider_client
from quickquip.llm.service_parts.scope_gate import PASSIVE_TRIGGER_KINDS
from quickquip.llm.tools import LLMToolOutput, ToolExecutionContext
from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.models import ProfileRecallBlockedError
from quickquip.profiles.sanitize import QQ_PATTERN


class ProfileToolMixin:
    """成员档案绑定、门禁校验与 ``member_profile`` 双轨工具 Mixin。"""

    def register_profile_tools(self) -> None:
        self.tool_registry.register(
            MEMBER_PROFILE_SPEC,
            self._tool_member_profile,
            category="identity",
            keywords=["身份", "人物", "群友", "别名", "qq", "成员档案", "档案"],
            result_retention="bounded",
            redact_arguments=redact_member_profile_arguments,
        )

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

    def _make_profile_write_guard(self, scope_key: str, trigger_message_id: str):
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

    def _lookup_member_profile(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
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

    def _check_member_profile_update_gates(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> tuple[str, str, str, Any] | LLMToolOutput:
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

        # 6. Non-empty instruction (>= 4 chars) and not pure lookup mistake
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

        # 7. Optional target_qq must hit dual-ring trusted_qqs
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

        # 8. Rate-limit bucket (member_profile_write) — only consume after cheap input checks pass
        scope_key = self._context_scope_key(context)
        allowed, retry_after = self._check_profile_write_rate_limit(
            scope_key, str(context.user_id)
        )
        if not allowed:
            wait_s = max(1, int(retry_after + 0.999))
            return LLMToolOutput(
                f"成员档案更新过于频繁，请约 {wait_s} 秒后再试。", is_error=True
            )

        return scope_key, instruction, target_qq, profile_svc

    async def _dispatch_member_profile_archivist(
        self,
        *,
        scope_key: str,
        instruction: str,
        target_qq: str,
        profile_svc,
        context: ToolExecutionContext,
    ) -> str | LLMToolOutput:
        runner = getattr(self, "subagent_runner", None)
        if runner is None:
            return LLMToolOutput("SubAgent 运行器未初始化，无法更新成员档案。", is_error=True)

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
        private_registry = ArchivistToolset(deps).build_registry()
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
            return summarize_archivist_receipt(result.text, status="completed")
        if result.status == "partial":
            return summarize_archivist_receipt(
                result.text,
                status="partial",
                error_code=result.error_code or "budget_exceeded",
            )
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

    async def _tool_member_profile(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
        action = str(arguments.get("action") or "").strip()
        if action == "lookup":
            return self._lookup_member_profile(arguments, context)
        if action != "update":
            return LLMToolOutput(
                "参数错误：action 必须为 lookup 或 update。", is_error=True
            )
        gate_outcome = self._check_member_profile_update_gates(arguments, context)
        if isinstance(gate_outcome, LLMToolOutput):
            return gate_outcome
        scope_key, instruction, target_qq, profile_svc = gate_outcome
        return await self._dispatch_member_profile_archivist(
            scope_key=scope_key,
            instruction=instruction,
            target_qq=target_qq,
            profile_svc=profile_svc,
            context=context,
        )
