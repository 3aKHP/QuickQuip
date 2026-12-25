from __future__ import annotations

from quickquip.common.admins import message_actor_role
from quickquip.llm.memory_commands import write_arguments, list_arguments

from quickquip.adapters.nonebot.record_content import prepare_body
from quickquip.app.identities import identities
from quickquip.common.record_content import QQ, render

from quickquip.adapters.nonebot.command_parts.common import (
    _allow_scope_management,
    _chat_id,
    _chat_label,
    _chat_type,
    _is_private_chat,
    _strip_command_name,
)
from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    get_llm_service,
    get_sender_name,
    offline_message_store,
)


def register_memory_commands(on_command, Message, MessageSegment) -> None:
    remember_cmd = on_command("remember", priority=10, block=True)

    @remember_cmd.handle()
    async def _(event, bot=None):
        if not _allow_scope_management(event):
            await remember_cmd.finish(MessageSegment.text("仅管理员可执行此操作"))
        body, _ = await prepare_body(
            event.get_message(),
            _chat_id(event) if not _is_private_chat(event) else "",
            bot,
            "remember",
        )
        content = render(body).strip()
        if not content:
            await remember_cmd.finish(MessageSegment.text("用法：/remember <要保存的记忆>"))
        _ensure_llm_bindings()
        svc = get_llm_service()
        chat_type = _chat_type(event)
        chat_id = _chat_id(event)
        try:
            memory_id, body = write_arguments(body)
            memory_id = svc.remember_memory(
                chat_id, render(body), chat_type=chat_type, content_parts=body,
                memory_id=memory_id, source_role=message_actor_role(event).name,
                source_user_id=str(event.user_id),
                source_message_id=str(getattr(event, 'message_id', '') or '') or None,
                actor_user_id=str(event.user_id),
                actor_role=message_actor_role(event))

        except ValueError as exc:
            await remember_cmd.finish(MessageSegment.text(str(exc)))
        notice = ("（当前记忆注入已关闭）"
                  if not svc.get_chat_settings(chat_id, chat_type).memory_enabled else "")
        await remember_cmd.finish(
            MessageSegment.text(f"已写入{_chat_label(event)}记忆 #{memory_id}{notice}")
        )

    memories_cmd = on_command("memories", priority=10, block=True)

    @memories_cmd.handle()
    async def _(event):
        _ensure_llm_bindings()
        svc = get_llm_service()
        keyword = _strip_command_name(str(event.get_message()).strip(), "memories")
        try:
            memory_id, page, keyword = list_arguments(keyword)
            if memory_id is not None:
                item = svc.store.read_memory(
                    svc.build_chat_scope_key(_chat_id(event), _chat_type(event)), memory_id)
                reply = f"#{item['id']} {item['title']}\n{item['content_display']}"
            else:
                reply = svc.format_memories(
                    _chat_id(event), keyword=keyword or None,
                    chat_type=_chat_type(event), page=page)
        except ValueError as exc:
            reply = str(exc)
        await memories_cmd.finish(MessageSegment.text(reply))

    forget_cmd = on_command("forget", priority=10, block=True)

    @forget_cmd.handle()
    async def _(event):
        if not _allow_scope_management(event):
            await forget_cmd.finish(MessageSegment.text("仅管理员可执行此操作"))
        keyword = _strip_command_name(str(event.get_message()).strip(), "forget")
        if not keyword:
            await forget_cmd.finish(MessageSegment.text("用法：/forget <关键词>"))
        _ensure_llm_bindings()
        svc = get_llm_service()
        try:
            deleted, skipped = svc.forget_memories(
                _chat_id(event), keyword.removeprefix("-- "), chat_type=_chat_type(event),
                literal=keyword.startswith("-- "),
                actor_user_id=str(event.user_id),
                actor_role=message_actor_role(event),
                return_skipped=True)
        except ValueError as exc:
            await forget_cmd.finish(MessageSegment.text(str(exc)))
        msg = f"已删除{_chat_label(event)}中的 {deleted} 条记忆"
        if skipped:
            msg += f"（已跳过 {skipped} 条受保护的高权限记忆）"
        await forget_cmd.finish(MessageSegment.text(msg))

    forget_all_cmd = on_command("forget_all", priority=10, block=True)

    @forget_all_cmd.handle()
    async def _(event):
        if not _allow_scope_management(event):
            await forget_all_cmd.finish(MessageSegment.text("仅管理员可执行此操作"))
        _ensure_llm_bindings()
        svc = get_llm_service()
        deleted, skipped = svc.clear_memories(
            _chat_id(event), chat_type=_chat_type(event),
            actor_user_id=str(event.user_id),
            actor_role=message_actor_role(event),
            return_skipped=True)
        if skipped:
            reply = (
                f"已删除{_chat_label(event)}中的 {deleted} 条记忆"
                f"（保留 {skipped} 条受保护的高权限记忆）"
            )
        else:
            reply = f"已清空{_chat_label(event)}全部长期记忆（共 {deleted} 条）"
        await forget_all_cmd.finish(MessageSegment.text(reply))

    tell_cmd = on_command("tell", priority=10, block=True)

    @tell_cmd.handle()
    async def _(event, bot=None):
        if _is_private_chat(event):
            await tell_cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        to_user_id = None
        segments = []
        at_found = False
        for seg in event.get_message():
            seg_type = getattr(seg, "type", None)
            data = getattr(seg, "data", {})
            if seg_type == "at" and not at_found and QQ.fullmatch(str(data.get("qq", ""))):
                to_user_id = str(data["qq"])
                at_found = True
            elif at_found:
                segments.append(seg)
        if not to_user_id:
            await tell_cmd.finish(MessageSegment.text("用法：/tell @某人 <内容>"))
        if str(to_user_id) == str(event.user_id):
            await tell_cmd.finish(MessageSegment.text("不能给自己留言"))
        body, _ = await prepare_body(segments, event.group_id, bot)
        content = render(body).strip()
        if not content:
            await tell_cmd.finish(MessageSegment.text("留言内容不能为空"))
        try:
            offline_message_store.add(
                group_id=event.group_id,
                from_user_id=event.user_id,
                from_sender_name=get_sender_name(event),
                to_user_id=to_user_id,
                content=content,
                content_parts=body,
            )
        except ValueError as exc:
            await tell_cmd.finish(MessageSegment.text(str(exc)))
        await tell_cmd.finish(MessageSegment.text("留言已存，TA 下次发言时会收到"))

    tells_cmd = on_command("tells", priority=10, block=True)

    @tells_cmd.handle()
    async def _(event):
        if _is_private_chat(event):
            await tells_cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        pending = offline_message_store.list_pending_for(event.group_id, event.user_id)
        if not pending:
            await tells_cmd.finish(MessageSegment.text("没有待接收的留言"))
        lines = [f"有 {len(pending)} 条留言等着你："]
        snapshot = identities.snapshot(event.group_id)
        for m in pending:
            lines.append(m.format_display(snapshot))
        await tells_cmd.finish(MessageSegment.text("\n".join(lines)))

    untell_cmd = on_command("untell", priority=10, block=True)

    @untell_cmd.handle()
    async def _(event):
        if _is_private_chat(event):
            await untell_cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        to_user_id = offline_message_store.retract_latest(event.group_id, event.user_id)
        if to_user_id is None:
            await untell_cmd.finish(MessageSegment.text("没有可撤回的留言"))
        await untell_cmd.finish(
            MessageSegment.text(
                f"已撤回最新留言（收件人："
                f"{identities.snapshot(event.group_id).name(to_user_id)}）"
            )
        )
