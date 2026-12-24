"""Skill 系统工具缝：4 个模型工具的注册、惰性注册与 handler。

从 tools.py 拆出的独立 mixin——后者已超文件长度预警线，新工具不再堆入
（draw_svg 先例）。MRO 契约：本 mixin 依赖宿主（LLMService）的
``tool_registry`` / ``config`` 属性与 ScopeMixin 的 ``_context_scope_key`` /
``build_chat_scope_key`` 方法。

每轮扫描附带预置漂移巡检（只读）：与 ``skills.example/`` 同名的已安装
Skill 做全文件字节级指纹比对，分叉名单变化时记 WARNING（同状态不刷屏）；
分叉信息只进日志与 ``/skill list`` 命令回复，不进 catalog 块、系统提示
与任何模型注入面。

空目录短路（默认零扰动）：``[skills].enabled = false``、扫描为空或
``runtime.tool_calling_enabled = false`` 时不渲染 catalog 块（工具注册
与 spec 广告是两个概念：启动注册只看前两者，spec 广告面额外要求工具
调用开启）；catalog 每轮请求现扫一次（service.py 在
tool specs 计算前调 ``prepare_surface_skills``，渲染块与当轮
specs 出自同一次扫描），首次扫到非空即惰性注册工具（热部署，无 reload
钩子，新 skill 当轮即进 spec 广告面）；此后目录变空则块消失、handler
fail-closed 返回"未安装"文本（不抛异常）。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from quickquip.common.paths import SKILLS_EXAMPLE_DIR
from quickquip.common.sensitive_filter import (
    get_filter as _get_sensitive_filter,
    log_hits as _log_sensitive_hits,
)
from quickquip.llm.context_windows import resolve_context_window
from quickquip.llm.skills import (
    ACTIVATE_SKILL_TOOL_KEYWORDS,
    ACTIVATION_STATUS_ACTIVATED,
    READ_SKILL_RESOURCE_SPEC,
    READ_SKILL_RESOURCE_TOOL_KEYWORDS,
    RUN_SKILL_SCRIPT_SPEC,
    RUN_SKILL_SCRIPT_TOOL_KEYWORDS,
    SEARCH_SKILL_RESOURCES_SPEC,
    SEARCH_SKILL_RESOURCES_TOOL_KEYWORDS,
    LoadedSkill,
    activate_skill,
    build_activate_skill_spec,
    build_catalog,
    derive_catalog_budget_bytes,
    detect_preset_drift,
    format_activation_block,
    read_skill_resource,
    render_catalog_block,
    render_skill_list,
    resolve_catalog_dir,
    run_skill_script,
    scan_skills,
    search_skill_resources,
)
from quickquip.llm.skills import SkillActivationState
from quickquip.llm.skills.tools.activate import contains_activation_body
from quickquip.llm.tools import LLMConversationMessage, LLMToolOutput, ToolExecutionContext

logger = logging.getLogger(__name__)


class SkillsToolMixin:
    def _init_skills(self) -> None:
        self._skill_activations = SkillActivationState()
        self._skill_tools_registered = False
        self._skill_registered_names: list[str] = []
        # 当轮扫描的 host 侧映射；空目录/未扫描时为空，handler fail-closed。
        self._skills_catalog_by_name = {}
        # 上一轮预置漂移巡检的分叉名单（内存去重：状态不变不重复告警）。
        self._skill_drift_names: frozenset[str] = frozenset()

    # ── 注册 ────────────────────────────────────────────────────

    def register_skill_tools(self) -> None:
        """启动路径：配置启用且目录非空时注册 4 个工具；空目录留待惰性注册。"""
        if not self.config.skills.enabled:
            return
        catalog, _, _ = self._scan_skill_catalog(context_window_tokens=None)
        self._skills_catalog_by_name = catalog.by_name
        if catalog.entries:
            self._register_skill_tools(catalog.names)

    def _register_skill_tools(self, names: list[str]) -> None:
        self.tool_registry.register(
            build_activate_skill_spec(names),
            self._tool_activate_skill,
            category="skills",
            keywords=list(ACTIVATE_SKILL_TOOL_KEYWORDS),
        )
        self.tool_registry.register(
            READ_SKILL_RESOURCE_SPEC,
            self._tool_read_skill_resource,
            category="skills",
            keywords=list(READ_SKILL_RESOURCE_TOOL_KEYWORDS),
        )
        self.tool_registry.register(
            SEARCH_SKILL_RESOURCES_SPEC,
            self._tool_search_skill_resources,
            category="skills",
            keywords=list(SEARCH_SKILL_RESOURCES_TOOL_KEYWORDS),
        )
        self.tool_registry.register(
            RUN_SKILL_SCRIPT_SPEC,
            self._tool_run_skill_script,
            category="skills",
            keywords=list(RUN_SKILL_SCRIPT_TOOL_KEYWORDS),
        )
        self._skill_tools_registered = True
        self._skill_registered_names = list(names)

    # ── catalog 扫描与系统提示块 ────────────────────────────────

    def _skills_root(self) -> Path:
        return self.config_dir.parent / "skills"

    def _scan_skill_catalog(self, *, context_window_tokens: int | None):
        config = self.config.skills
        budget = derive_catalog_budget_bytes(context_window_tokens, config.catalog_max_bytes)
        try:
            catalog_dir = resolve_catalog_dir(
                config.catalog_dir, skills_root=self._skills_root()
            )
        except ValueError as exc:
            logger.warning("skill catalog_dir 无效（%s），按空目录 fail-closed 处理", exc)
            return build_catalog([], budget_bytes=budget), frozenset(), frozenset()
        installed = scan_skills(catalog_dir)
        self._refresh_preset_drift(catalog_dir)
        skills = self._drop_blocked_skill_descriptions(installed)
        installed_names = frozenset(skill.name for skill in installed)
        blocked_names = installed_names - {skill.name for skill in skills}
        return build_catalog(skills, budget_bytes=budget), installed_names, blocked_names

    @staticmethod
    def _preset_drift_names(catalog_dir: Path) -> frozenset[str] | None:
        """当前分叉名单的纯查询（不触碰记忆化状态）。

        巡检自身失败返回 None：调用方按无分叉处理，诊断路径绝不波及
        请求链路。
        """
        try:
            drift = detect_preset_drift(catalog_dir, SKILLS_EXAMPLE_DIR)
        except Exception as exc:  # 诊断路径防御
            logger.warning("预置 Skill 漂移巡检失败（按无分叉处理）：%s", exc)
            return None
        return frozenset(item.name for item in drift)

    def _refresh_preset_drift(self, catalog_dir: Path) -> frozenset[str]:
        """刷新记忆化的分叉名单并返回最新值：状态翻转才记日志，平时静默。

        分叉信息只进日志与 ``/skill list`` 命令回复，不进 catalog 块、
        系统提示与任何模型注入面。``skills.example/`` 缺失时 fail-open
        （pip 安装形态无此目录）。
        """
        names = self._preset_drift_names(catalog_dir)
        if names is None or names == self._skill_drift_names:
            return self._skill_drift_names
        if names:
            logger.warning(
                "已安装 Skill 与当前版本预置副本分叉"
                "（可运行 scripts/maintenance/sync_preset_skills.py 检视并同步）：%s",
                "、".join(sorted(names)),
            )
        else:
            logger.info(
                "已安装 Skill 已回归与当前版本预置副本一致：%s",
                "、".join(sorted(self._skill_drift_names)),
            )
        self._skill_drift_names = names
        return names

    @staticmethod
    def _drop_blocked_skill_descriptions(skills: list[LoadedSkill]) -> list[LoadedSkill]:
        """description 进系统提示静态段（全员可见），命中拦截词的 skill 整只剔除。"""
        sensitive = _get_sensitive_filter()
        if not sensitive.is_loaded:
            return skills
        kept = []
        for skill in skills:
            scan = sensitive.scan(skill.metadata.description)
            if scan.blocked:
                logger.warning(
                    "跳过 skill %s [description-blocked]：描述命中拦截词，已从 catalog 剔除",
                    skill.name,
                )
                continue
            kept.append(skill)
        return kept

    def prepare_surface_skills(self, *, provider, model: str):
        """Refresh declarations and return the catalog and scan diagnostics for this turn."""
        if not self.config.skills.enabled or not self.config.runtime.tool_calling_enabled:
            self._skills_catalog_by_name = {}
            return "", frozenset(), frozenset()
        window = resolve_context_window(provider.model_context_windows, model) if provider else None
        catalog, installed, blocked = self._scan_skill_catalog(context_window_tokens=window)
        self._skills_catalog_by_name = catalog.by_name
        if catalog.entries and (
            not self._skill_tools_registered
            or self._skill_registered_names != catalog.names
            or not self.tool_registry.has_tool("activate_skill")
        ):
            self._register_skill_tools(catalog.names)
        return render_catalog_block(catalog) if catalog.entries else "", installed, blocked

    def _skills_catalog_block(self, *, provider, model: str) -> str:
        return self.prepare_surface_skills(provider=provider, model=model)[0]

    def format_skill_list(self, chat_id: int | str, chat_type: str = "group") -> str:
        """``/skill list``：已安装项 + 当前会话已激活项 + 预置分叉标注。

        不改会话与历史状态；会刷新记忆化的漂移名单（分叉状态翻转时记日志）。
        """
        if not self.config.skills.enabled:
            return "Skill 功能当前未启用，请在 LLM 配置管理中启用。"
        try:
            catalog_dir = resolve_catalog_dir(
                self.config.skills.catalog_dir, skills_root=self._skills_root()
            )
        except ValueError as exc:
            logger.warning("skill catalog_dir 无效（%s），按空目录 fail-closed 处理", exc)
            return render_skill_list([], frozenset(), diverged_names=frozenset())
        skills = self._drop_blocked_skill_descriptions(scan_skills(catalog_dir))
        scope = self.build_chat_scope_key(chat_id, chat_type)
        return render_skill_list(
            skills,
            self._skill_activations.activated_names(scope),
            diverged_names=self._refresh_preset_drift(catalog_dir),
        )

    # ── handlers ────────────────────────────────────────────────

    @staticmethod
    def visible_skill_activations(
        scope: str, skills: dict[str, LoadedSkill],
        messages: Sequence[LLMConversationMessage],
    ) -> SkillActivationState:
        state = SkillActivationState()
        for message in messages:
            if message.role != "tool" or message.tool_name != "activate_skill":
                continue
            for skill in skills.values():
                if contains_activation_body(message.content, skill):
                    state.record(scope, skill.name, skill.body_sha256)
        return state

    @staticmethod
    def _activation_state(context: ToolExecutionContext) -> SkillActivationState:
        if context.skill_activations is None:
            context.skill_activations = SkillActivationState()
        return context.skill_activations

    def _skills_disabled_result(self) -> LLMToolOutput | None:
        if not self.config.skills.enabled:
            return LLMToolOutput(
                content="Skill 功能当前未启用，请在 LLM 配置管理中启用。",
                is_error=True,
            )
        return None

    def _tool_activate_skill(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
        disabled = self._skills_disabled_result()
        if disabled is not None:
            return disabled
        name = str(arguments.get("name", "")).strip()
        scope = self._context_scope_key(context)
        skills = context.skill_catalog
        if skills is None:
            skills = self._skills_catalog_by_name
        state = self._activation_state(context)
        skill = skills.get(name)
        record = True
        if skill is not None:
            sensitive = _get_sensitive_filter()
            if sensitive.is_loaded:
                # 登记先于结果管道：预扫与管道逐字节同源的注入文本，命中拦截
                # 则本次不登记——正文会被管道整段丢弃，留下登记会让重试只
                # 拿到"已激活"短文本而永远拿不到正文。
                scan = sensitive.scan(
                    format_activation_block(skill, status=ACTIVATION_STATUS_ACTIVATED)
                )
                if scan.blocked:
                    _log_sensitive_hits(f"skill_activation:{name}", scope, scan)
                    record = False
        tail_row_id = self.store.latest_conversation_row_id(scope)
        if skill is not None and record:
            # This scope-wide record is used by /skill list. Model dedup uses its own state.
            self._skill_activations.record(scope, name, skill.body_sha256, tail_row_id)
        return activate_skill(
            name=name,
            skills=skills,
            state=state,
            scope=scope,
            record=record,
            tail_row_id=tail_row_id,
        )

    def _tool_read_skill_resource(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
        disabled = self._skills_disabled_result()
        if disabled is not None:
            return disabled
        start_line = arguments.get("start_line")
        end_line = arguments.get("end_line")
        return read_skill_resource(
            skill_name=str(arguments.get("skill", "")).strip(),
            path=str(arguments.get("path", "")).strip(),
            skills=(self._skills_catalog_by_name
                    if context.skill_catalog is None else context.skill_catalog),
            state=self._activation_state(context),
            scope=self._context_scope_key(context),
            max_bytes=self.config.skills.resource_max_bytes,
            start_line=start_line if isinstance(start_line, int) else None,
            end_line=end_line if isinstance(end_line, int) else None,
        )

    def _tool_search_skill_resources(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
        disabled = self._skills_disabled_result()
        if disabled is not None:
            return disabled
        return search_skill_resources(
            skill_name=str(arguments.get("skill", "")).strip(),
            query=str(arguments.get("query", "")),
            skills=(self._skills_catalog_by_name
                    if context.skill_catalog is None else context.skill_catalog),
            state=self._activation_state(context),
            scope=self._context_scope_key(context),
            is_regex=bool(arguments.get("is_regex", False)),
            case_sensitive=bool(arguments.get("case_sensitive", False)),
            max_results=self.config.skills.search_max_results,
            max_output_bytes=self.config.skills.search_max_output_bytes,
        )

    async def _tool_run_skill_script(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> str | LLMToolOutput:
        disabled = self._skills_disabled_result()
        if disabled is not None:
            return disabled
        raw_args = arguments.get("args", [])
        if not isinstance(raw_args, list) or any(not isinstance(item, str) for item in raw_args):
            return LLMToolOutput(content="args 必须是字符串数组。", is_error=True)
        timeout_ms = arguments.get("timeout_ms")
        return await run_skill_script(
            skill_name=str(arguments.get("skill", "")).strip(),
            path=str(arguments.get("path", "")).strip(),
            script_args=raw_args,
            timeout_ms=timeout_ms if isinstance(timeout_ms, int) else None,
            skills=(self._skills_catalog_by_name
                    if context.skill_catalog is None else context.skill_catalog),
            state=self._activation_state(context),
            scope=self._context_scope_key(context),
            default_timeout_ms=self.config.skills.script_timeout_ms,
            max_output_bytes=self.config.skills.script_max_output_bytes,
        )
