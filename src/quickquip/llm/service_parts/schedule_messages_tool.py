"""manage_scheduled_messages 工具：LLM 管理当前群的定时消息任务。

从 tools.py 拆出的独立 mixin——后者已超文件长度预警线，新工具不再堆入。
MRO 契约：本 mixin 只依赖宿主（LLMService）的 ``tool_registry`` 属性。
"""

from __future__ import annotations

import logging

from quickquip.chat.scheduled_messages import (
    ScheduledMessage,
    ScheduledMessageStore,
    validate_min_cron_interval,
)
from quickquip.common.admins import ActorRole, can_mutate_sticky_item, parse_actor_role
from quickquip.common.config_writes import ConfigurationBusy
from quickquip.common.sensitive_filter import scan_and_log
from quickquip.llm.agent_records import TriggerKind
from quickquip.llm.service_parts.scope_gate import PASSIVE_TRIGGER_KINDS
from quickquip.llm.tools import LLMToolSpec, ToolExecutionContext

logger = logging.getLogger(__name__)

SCHEDULE_MESSAGES_TOOL_NAME = "manage_scheduled_messages"

_ACTIONS = ("list", "create", "set_enabled", "delete")
_MAX_JOBS_PER_GROUP = 20
_MAX_JOBS_PER_MEMBER_PER_GROUP = 5
_MIN_RECURRING_INTERVAL_SECONDS = 600
_MUTATION_BLOCKED_TRIGGERS = PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}

SCHEDULE_MESSAGES_TOOL_SPEC = LLMToolSpec(
    name=SCHEDULE_MESSAGES_TOOL_NAME,
    description=(
        "管理当前群的定时消息任务（创建后机器人会按 cron 周期自动在群里发消息）。"
        "cron 为 5 段式：分 时 日 月 周，按北京时间（Asia/Shanghai）执行，"
        "周字段 0=周一…6=周日（不支持 7），"
        "例如 \"0 9 * * *\" 表示每天 09:00。"
        "任务有两种 kind：\"text\" 为固定文案，到点原样发送 message；"
        "\"llm\" 为任务指令，到点把 message 作为指令交给你生成内容后发群——"
        "提醒某人做某事、或需要结合群聊动态生成的内容应使用 llm 类。"
        "创建一次性任务（如\"今晚七点提醒我\"）时设 recurring=false，"
        "并把 cron 的分/时/日/月钉到具体日期值（周字段用 *），"
        "当轮用户消息开头的【轮次上下文】中提供了当前北京时间与星期，请据此推算日/月字段；"
        "一次性任务触发后会自动删除。"
        "操作前请先用 action=\"list\" 查看当前群已有任务；"
        "set_enabled / delete 需要先从 list 结果中取得任务 id（job_id）。"
        "任务只作用于当前群，不能跨群操作。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(_ACTIONS),
                "description": "list 列出任务 / create 创建 / set_enabled 启停 / delete 删除",
            },
            "cron": {
                "type": "string",
                "description": "5 段 cron 表达式（分 时 日 月 周），action=create 时必填",
            },
            "message": {
                "type": "string",
                "description": (
                    "定时发送的内容（text 类为固定文案，llm 类为任务指令），"
                    "action=create 时必填"
                ),
            },
            "kind": {
                "type": "string",
                "enum": ["text", "llm"],
                "description": (
                    "任务类型：text 固定文案（默认）/ llm 任务指令，"
                    "action=create 时可选"
                ),
            },
            "recurring": {
                "type": "boolean",
                "description": (
                    "是否周期重复（默认 true）；false 为一次性任务，触发后自动删除，"
                    "action=create 时可选"
                ),
            },
            "enabled": {
                "type": "boolean",
                "description": (
                    "action=create 时的初始启用状态（默认 true）；"
                    "action=set_enabled 时的目标状态"
                ),
            },
            "job_id": {
                "type": "string",
                "description": "任务 id，action=set_enabled / delete 时必填",
            },
        },
        "required": ["action"],
    },
)


def _format_job_summary(job: ScheduledMessage) -> str:
    """单行任务摘要：id（状态，类型，周期标记，cron）：内容。"""
    state = "启用" if job.enabled else "停用"
    kind_label = "LLM 任务" if job.kind == "llm" else "固定文案"
    recurrence = "周期" if job.recurring else "一次性"
    return f"{job.id}（{state}，{kind_label}，{recurrence}，cron：{job.cron}）：{job.message}"


def _reload_scheduled_message_jobs() -> None:
    """变更后重注册调度任务；失败只记日志，不影响工具结果。

    必须 lazy import：LLM service 模块不能在 import 时依赖 nonebot 适配层。
    """
    try:
        from quickquip.adapters.nonebot.scheduler_plugin import (
            reload_scheduled_message_jobs,
        )

        reload_scheduled_message_jobs()
    except Exception:
        logger.warning("manage_scheduled_messages: 重注册定时任务失败", exc_info=True)


class ScheduleMessagesToolMixin:
    def register_schedule_messages_tool(self) -> None:
        self.tool_registry.register(
            SCHEDULE_MESSAGES_TOOL_SPEC,
            self._tool_manage_scheduled_messages,
            category="schedule",
            keywords=["定时", "提醒", "每天", "闹钟", "定时消息", "schedule", "cron"],
        )

    async def _tool_manage_scheduled_messages(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
    ) -> str:
        if context.chat_type != "group":
            return "该工具仅支持群聊。"
        if context.trigger_kind in _MUTATION_BLOCKED_TRIGGERS:
            return "被动触发或定时任务执行期间不允许管理定时消息。"
        action = str(arguments.get("action", "")).strip()
        group_id = str(context.group_id)
        actor_user_id = str(context.user_id)
        actor_role = parse_actor_role(context.sender_role)
        store = ScheduledMessageStore()

        if action == "list":
            try:
                jobs = [job for job in store.list() if group_id in job.group_ids]
            except ConfigurationBusy:
                return "配置维护中，暂时无法读取定时消息任务，请稍后再试。"
            if not jobs:
                return "当前群没有定时消息任务。"
            lines = ["当前群定时消息任务："]
            for job in jobs:
                lines.append(f"- {_format_job_summary(job)}")
            return "\n".join(lines)

        if action == "create":
            cron = str(arguments.get("cron", "")).strip()
            message = str(arguments.get("message", "")).strip()
            if not cron or not message:
                return "create 需要提供 cron 和 message。"
            if scan_and_log(
                message, channel="scheduled_message_create", scope=group_id
            ).blocked:
                return "创建定时消息失败：消息内容被敏感词规则拦截。"
            try:
                group_jobs = [job for job in store.list() if group_id in job.group_ids]
            except ConfigurationBusy:
                return "创建定时消息失败：配置维护中，请稍后再试。"
            if len(group_jobs) >= _MAX_JOBS_PER_GROUP:
                return f"创建定时消息失败：当前群任务数已达上限（{_MAX_JOBS_PER_GROUP}）。"
            if actor_role == ActorRole.MEMBER:
                owned_count = sum(
                    1 for job in group_jobs if job.owner_user_id == actor_user_id
                )
                if owned_count >= _MAX_JOBS_PER_MEMBER_PER_GROUP:
                    return (
                        "创建定时消息失败：你在当前群创建的任务数已达上限"
                        f"（{_MAX_JOBS_PER_MEMBER_PER_GROUP}）。"
                    )
            enabled = bool(arguments.get("enabled", True))
            # 未知 kind 值由 store.add 归一为 "text"（与存储层容错风格一致）
            kind = str(arguments.get("kind", "text")).strip() or "text"
            recurring = bool(arguments.get("recurring", True))
            try:
                if recurring:
                    validate_min_cron_interval(cron, _MIN_RECURRING_INTERVAL_SECONDS)
                job = store.add(
                    cron=cron,
                    group_ids=[group_id],
                    message=message,
                    enabled=enabled,
                    origin="llm",
                    kind=kind,
                    recurring=recurring,
                    owner_user_id=actor_user_id,
                    origin_role=actor_role.name,
                )
            except ConfigurationBusy:
                return "创建定时消息失败：配置维护中，请稍后再试。"
            except ValueError as exc:
                return f"创建定时消息失败：{exc}"
            _reload_scheduled_message_jobs()
            return f"已创建定时消息任务 {_format_job_summary(job)}"

        if action in ("set_enabled", "delete"):
            job_id = str(arguments.get("job_id", "")).strip()
            if not job_id:
                return f"{action} 需要提供 job_id。"
            try:
                job = store.get(job_id)
            except ConfigurationBusy:
                return "操作定时消息失败：配置维护中，请稍后再试。"
            if job is None or group_id not in job.group_ids:
                return f"当前群不存在定时消息任务 {job_id}。"
            if len(job.group_ids) > 1 and actor_role != ActorRole.GLOBAL_ADMIN:
                return "该任务涉及多个群，仅全局管理员可修改或删除。"
            if not can_mutate_sticky_item(
                actor_user_id=actor_user_id,
                actor_role=actor_role,
                owner_user_id=job.owner_user_id,
                origin_role=job.origin_role,
                legacy_min_role=ActorRole.GROUP_ADMIN,
                origin=job.origin,
            ):
                return f"无权修改或删除定时消息任务 {job_id}。"
            if action == "set_enabled":
                enabled = arguments.get("enabled")
                if enabled is None:
                    return "set_enabled 需要提供 enabled 布尔值（true 启用 / false 停用）。"
                elevated_role = max(
                    parse_actor_role(job.origin_role, default=ActorRole.MEMBER),
                    actor_role,
                ).name
                try:
                    store.update(job_id, enabled=bool(enabled), origin_role=elevated_role)
                except ConfigurationBusy:
                    return "修改定时消息失败：配置维护中，请稍后再试。"
                _reload_scheduled_message_jobs()
                state = "启用" if enabled else "停用"
                return f"已将定时消息任务 {job_id} {state}。"
            try:
                store.remove(job_id)
            except ConfigurationBusy:
                return "删除定时消息失败：配置维护中，请稍后再试。"
            _reload_scheduled_message_jobs()
            return f"已删除定时消息任务 {job_id}。"

        return "未知 action。可用 action：list、create、set_enabled、delete。"
