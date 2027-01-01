"""主模型的会话记忆工具；事实来源只能引用当前上下文中的消息。"""

from __future__ import annotations

import json
from collections.abc import Callable

from quickquip.common.admins import ActorRole, can_mutate_sticky_item, parse_actor_role
from quickquip.llm.agent_records import TriggerKind
from quickquip.llm.service_parts.scope_gate import PASSIVE_TRIGGER_KINDS
from quickquip.llm.tools import LLMToolSpec, ToolExecutionContext
from quickquip.common.record_content import references, validate, render, display
from quickquip.common.sensitive_filter import scan_and_log
from quickquip.llm.memory_content import metadata
from quickquip.llm.memory_envelope import excerpt

MEMORY_TOOL_NAMES = frozenset({"list_memories", "read_memory", "write_memory", "delete_memory"})
_SEARCH_EXCERPT_TOKENS = 128
_MAX_MEMBER_MEMORIES_PER_GROUP = 50
_MUTATION_BLOCKED_TRIGGERS = PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}
_RULES = (
    "自主维护当前会话记忆，修改前先读原条目；约定冲突按全局管理员＞群主＞群管理员＞成员；"
    "个人事实按可靠来源与明确更正；写入来源与角色由程序按当前发言人实时绑定。"
)


def entry_payload(item: dict, *, full: bool = True) -> dict:
    keys = [
        "id",
        "title",
        "description",
        "version",
        "source",
        "writer",
        "source_role",
        "source_user_id",
        "source_message_id",
        "owner_user_id",
        "origin_role",
        "updated_at",
    ]
    if full:
        keys += ["content", "content_display", "content_parts"]
    return {**{key: item.get(key) for key in keys}, "subject_user_id": item.get("user_id")}


class MemoryTools:
    def __init__(self, store, settings: Callable, capacity: Callable[[], int], enabled: Callable):
        self._store = store
        self.settings = settings
        self.capacity = capacity
        self.enabled = enabled

    @property
    def store(self):
        store = self._store() if callable(self._store) else self._store
        if store is None:
            raise ValueError("记忆存储不可用")
        return store

    def scope(self, context: ToolExecutionContext, operation: str) -> str:
        if not self.settings(context.group_id, context.chat_type).memory_enabled:
            raise ValueError("当前会话记忆已关闭")
        if not self.enabled(operation, context):
            raise ValueError(f"当前会话未启用工具 {operation}")
        return context.chat_scope or (
            f"private:{context.group_id}"
            if context.chat_type == "private"
            else str(context.group_id)
        )

    async def list_entries(self, args, context):
        scope = self.scope(context, "list_memories")
        offset = max(0, int(args.get("offset", 0)))
        keyword = (args.get("keyword") or "").strip()
        total = self.store.count_memories(scope)
        if keyword:
            matches = self.store.search_memories(scope, query=keyword, limit=None)
            matched_count = len(matches)
            items = matches[offset:offset + 21]
        else:
            matched_count = total
            items = self.store.list_memories(scope, limit=21, offset=offset)
        entries = []
        for item in items[:20]:
            entry = entry_payload(item, full=False)
            if keyword:
                entry["excerpt"] = excerpt(display(item), keyword, _SEARCH_EXCERPT_TOKENS)
            entries.append(entry)
        return json.dumps(
            {
                "total": total,
                "matched_count": matched_count,
                "next_offset": offset + 20 if len(items) > 20 else None,
                "items": entries,
            },
            ensure_ascii=False,
        )

    async def read(self, args, context):
        return json.dumps(
            entry_payload(self.store.read_memory(self.scope(context, "read_memory"), args["id"])),
            ensure_ascii=False,
        )

    @staticmethod
    def _check_group_mutation_allowed(current: dict, context: ToolExecutionContext) -> ActorRole:
        actor_role = parse_actor_role(context.sender_role)
        if context.chat_type != "group":
            return actor_role
        writer = str(current.get("writer") or "")
        origin = "web" if writer == "web" else ""
        origin_role = str(current.get("origin_role") or "")
        owner_user_id = str(current.get("owner_user_id") or "")
        if not can_mutate_sticky_item(
            actor_user_id=str(context.user_id),
            actor_role=actor_role,
            owner_user_id=owner_user_id,
            origin_role=origin_role,
            legacy_min_role=ActorRole.GROUP_ADMIN,
            origin=origin,
        ):
            raise ValueError("无权修改或删除该记忆条目")
        if actor_role == ActorRole.MEMBER and writer not in ("model", "auto_dream"):
            raise ValueError("普通成员仅可修改或删除自己经对话写入的记忆条目")
        return actor_role

    async def write(self, args, context):
        if context.trigger_kind in _MUTATION_BLOCKED_TRIGGERS:
            raise ValueError("被动触发或定时任务执行期间不允许写入记忆")
        scope = self.scope(context, "write_memory")
        actor_user_id = str(context.user_id)
        actor_role = parse_actor_role(context.sender_role)
        provenance = {
            "source_user_id": actor_user_id,
            "source_role": actor_role.name,
            "source_message_id": str(context.message_id or ""),
            "writer": "model",
            "owner_user_id": actor_user_id,
            "origin_role": actor_role.name,
            "origin_group_id": str(context.group_id),
        }
        values = {
            key: args[key]
            for key in ("content", "title", "description", "content_parts")
            if key in args
        }
        if ("content" in values) == ("content_parts" in values):
            raise ValueError("content 与 content_parts 须恰选一项")
        body = validate(values["content_parts"]) if "content_parts" in values else None
        content = render(body) if body is not None else values["content"]
        title, description = metadata(content, values.get("title"), values.get("description"))
        texts = [content, title, description]
        if body is not None:
            texts.append(render(body, self.store.identity_repository.snapshot(scope)))
        for text in texts:
            if scan_and_log(text, channel="memory_write", scope=scope).blocked:
                raise ValueError("记忆内容被敏感词规则拦截，未保存")
        values.update(content=content, title=title, description=description)
        msg_id = str(context.message_id or "").strip()
        msg_refs = [msg_id] if msg_id else []
        if "id" not in args:
            per_owner_cap = (
                _MAX_MEMBER_MEMORIES_PER_GROUP
                if context.chat_type == "group" and actor_role == ActorRole.MEMBER
                else None
            )
            memory_id = self.store.add_memory(
                scope,
                **values,
                **provenance,
                source="model",
                max_items=self.capacity(),
                max_items_per_owner=per_owner_cap,
                evidence_refs=msg_refs,
                clear_tombstone=False,
            )
            item = {"id": memory_id, "version": 1}
        else:
            if "version" not in args:
                raise ValueError("覆写前请读取条目并提供 version")
            current = self.store.read_memory(scope, args["id"])
            self._check_group_mutation_allowed(current, context)
            if references(current["content_parts"]) and "content_parts" not in values:
                raise ValueError(
                    "原条目包含明确艾特，请基于 read_memory 返回的 content_parts 编辑；"
                    "需要移除引用时，将对应片段明确改为 text"
                )
            old_role = parse_actor_role(
                current.get("origin_role") or current.get("source_role"),
                default=ActorRole.MEMBER,
            )
            provenance["origin_role"] = max(old_role, actor_role).name
            provenance["owner_user_id"] = str(current.get("owner_user_id") or actor_user_id)
            provenance["origin_group_id"] = str(current.get("origin_group_id") or context.group_id)
            item = self.store.update_memory(
                scope,
                args["id"],
                version=args["version"],
                provenance=provenance,
                evidence_refs=msg_refs or None,
                **values,
            )
        # 回执只包含提交结果，展示字段通过 read_memory 按需读取。
        return json.dumps({"saved": True, "id": item["id"], "version": item["version"]})

    async def delete(self, args, context):
        if context.trigger_kind in _MUTATION_BLOCKED_TRIGGERS:
            raise ValueError("被动触发或定时任务执行期间不允许删除记忆")
        scope = self.scope(context, "delete_memory")
        current = self.store.read_memory(scope, args["id"])
        self._check_group_mutation_allowed(current, context)
        count = self.store.delete_memory(
            scope, args["id"], version=args["version"], deleted_by="model"
        )
        return json.dumps({"deleted": count})


def register_memory_tools(registry, store, settings, capacity, enabled) -> None:
    handlers = MemoryTools(store, settings, capacity, enabled)
    integer = {"type": "integer", "minimum": 1}
    definitions = [
        (
            "list_memories",
            handlers.list_entries,
            "按问题或关键词检索当前会话记忆，按相关性返回目录和正文节选；"
            "用 read_memory 按 ID 读取全文。不传关键词时按最新顺序浏览，每页 20 条。",
            {
                "keyword": {"type": "string", "maxLength": 256,
                            "description": "要查的问题或关键词，例如：周末联机什么时候集合"},
                "offset": {"type": "integer", "minimum": 0,
                           "description": "续页使用上次返回的 next_offset，并保持 keyword 不变"},
            },
            [],
        ),
        ("read_memory", handlers.read, "按 ID 读取完整记忆、版本和来源。", {"id": integer}, ["id"]),
        (
            "write_memory",
            handlers.write,
            "新增记忆；id+version 时覆写；content 与 content_parts 恰选一项。" + _RULES,
            {
                "id": integer,
                "version": integer,
                "content": {"type": "string", "minLength": 1, "maxLength": 4096},
                "title": {"type": "string", "minLength": 1, "maxLength": 64},
                "description": {"type": "string", "maxLength": 160},
                "content_parts": {
                    "type": "object",
                    "description": (
                        "仅含艾特条目；回读 read_memory 结构，只改 text，保留 member 引用"
                    ),
                    "properties": {
                        # Gemini's parameters proto only accepts string enum values.
                        "version": {"type": "integer", "minimum": 1, "maximum": 1},
                        "parts": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "type": {
                                        "type": "string",
                                        "enum": ["text", "member", "all", "media"],
                                    },
                                    "text": {"type": "string"},
                                    "qq": {"type": "string"},
                                    "name": {"type": "string"},
                                    "usage": {"type": "string", "enum": ["mention", "identity"]},
                                    "media": {
                                        "type": "string",
                                        "enum": [
                                            "image",
                                            "record",
                                            "video",
                                            "face",
                                            "forward",
                                            "node",
                                        ],
                                    },
                                },
                                "required": ["type"],
                            },
                        },
                    },
                    "required": ["version", "parts"],
                },
            },
            [],
        ),
        (
            "delete_memory",
            handlers.delete,
            "删除指定版本的记忆。" + _RULES,
            {"id": integer, "version": integer},
            ["id", "version"],
        ),
    ]
    for name, handler, description, properties, required in definitions:
        # additionalProperties 省略：本地校验不检查未知键，Gemini parameters
        # 路径本就剥除该键，省下的是常驻 schema 的每请求开销。
        registry.register(
            LLMToolSpec(
                name=name,
                description=description,
                input_schema={
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            ),
            handler,
            category="memory",
            keywords=["记忆", "memory"],
        )
