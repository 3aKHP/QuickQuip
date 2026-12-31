"""群聊与私聊 `/stickers` 命令（列表、详情、粘滞位删除）及 `/llm stickers` 辅助函数。"""

from __future__ import annotations

from quickquip.adapters.nonebot.command_parts.common import _strip_command_name
from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    get_llm_service,
    sticker_service,
)
from quickquip.common.admins import ActorRole, message_actor_role
from quickquip.stickers.models import PUBLIC_SCOPE_KEY
from quickquip.stickers.sanitize import parse_display_label

_LIST_PAGE_SIZE = 15


def _flag_label(override: bool | None, effective: bool) -> str:
    state = "开" if effective else "关"
    if override is None:
        return f"{state}（继承全局）"
    return f"{state}（本会话覆写）"


def format_stickers_status(svc, chat_id: int | str, *, chat_type: str) -> str:
    scope_key = svc.build_chat_scope_key(chat_id, chat_type)
    cfg = svc.config.stickers
    raw_flags = sticker_service.store.get_group_flags(scope_key)
    eff = sticker_service.resolve_scope_flags(scope_key, cfg)
    local_items = sticker_service.store.list_scope_stickers(scope_key)
    active_cnt = sum(1 for item in local_items if item.status == "active")
    uncertain_cnt = sum(1 for item in local_items if item.status == "uncertain")
    disabled_cnt = sum(1 for item in local_items if item.status == "disabled")
    lines = [
        f"表情包子系统状态（{'私聊' if chat_type == 'private' else f'群 {chat_id}'}）：",
        f"- 总开关：{_flag_label(raw_flags.enabled, eff.enabled)}",
    ]
    if chat_type == "group":
        auto_label = _flag_label(raw_flags.auto_collect_enabled, eff.auto_collect_enabled)
        lines.append(f"- 旁路自动采集：{auto_label}")
    else:
        lines.append("- 旁路自动采集：不支持（仅群聊可用）")
    lines.append(
        f"- 公共池继承：{_flag_label(raw_flags.use_public_pool, eff.use_public_pool)}"
    )
    lines.append(
        f"- 本会话表情数：启用 {active_cnt} / 待审核 {uncertain_cnt} / 停用 {disabled_cnt}"
    )
    if eff.use_public_pool:
        pub_active = len(
            sticker_service.store.list_scope_stickers(PUBLIC_SCOPE_KEY, status="active")
        )
        lines.append(f"- 全局公共池可用：{pub_active} 张")
    if chat_type == "group":
        lines.append(
            "切换命令：/llm stickers on|off|reset · "
            "auto on|off|reset（旁路自动采集）· public on|off|reset"
        )
    else:
        lines.append("切换命令：/llm stickers on|off|reset · public on|off|reset")
    return "\n".join(lines)


def register_stickers_commands(on_command, Message, MessageSegment) -> None:
    stickers_cmd = on_command("stickers", priority=10, block=True)

    @stickers_cmd.handle()
    async def _(event):
        _ensure_llm_bindings()
        svc = get_llm_service()
        group_id = getattr(event, "group_id", None)
        chat_type = "group" if group_id is not None else "private"
        chat_id = group_id if group_id is not None else event.user_id
        scope_key = svc.build_chat_scope_key(chat_id, chat_type)
        actor_role = message_actor_role(event)
        is_manager = actor_role >= ActorRole.GROUP_ADMIN

        raw_args = _strip_command_name(str(event.get_message()).strip(), "stickers")
        tokens = raw_args.split()
        sub = tokens[0].lower() if tokens else "list"

        flags = sticker_service.resolve_scope_flags(scope_key, svc.config.stickers)

        if sub == "list":
            page = 1
            if len(tokens) >= 2:
                try:
                    page = max(1, int(tokens[1]))
                except ValueError:
                    await stickers_cmd.finish("用法：/stickers list [页码]")
            local_all = sticker_service.store.list_scope_stickers(scope_key)
            active_local = [item for item in local_all if item.status == "active"]
            total = len(active_local)
            total_pages = max(1, (total + _LIST_PAGE_SIZE - 1) // _LIST_PAGE_SIZE)
            page = min(page, total_pages)
            start = (page - 1) * _LIST_PAGE_SIZE
            page_items = active_local[start : start + _LIST_PAGE_SIZE]

            lines = [f"本会话表情库（第 {page}/{total_pages} 页，共 {total} 张启用）："]
            if not page_items:
                lines.append("（暂无已启用表情包）")
            else:
                for item in page_items:
                    kind = "动图" if item.is_animated else "静图"
                    emo = f"｜{item.emotion}" if item.emotion else ""
                    desc = f"：{item.desc}" if item.desc else ""
                    lines.append(f"- {item.label}（{kind}{emo}）{desc}")
            if flags.use_public_pool:
                pub_cnt = len(
                    sticker_service.store.list_scope_stickers(PUBLIC_SCOPE_KEY, status="active")
                )
                lines.append(f"另继承公共池 {pub_cnt} 张（使用 pub:<标签> 查看或调用）。")
            if is_manager:
                uncertain_cnt = sum(1 for item in local_all if item.status == "uncertain")
                disabled_cnt = sum(1 for item in local_all if item.status == "disabled")
                if uncertain_cnt or disabled_cnt:
                    lines.append(
                        f"管理员统计：待审核 {uncertain_cnt} 张，已停用 {disabled_cnt} 张。"
                    )
            await stickers_cmd.finish("\n".join(lines))

        if sub == "info":
            if len(tokens) < 2:
                await stickers_cmd.finish("用法：/stickers info <标签>")
            raw_label = tokens[1]
            record = sticker_service.resolve_display_label(
                scope_key,
                raw_label,
                use_public_pool=flags.use_public_pool,
                active_only=not is_manager,
            )
            if record is None:
                await stickers_cmd.finish(f"未找到表情包：{raw_label}")
            pool_name = (
                "全局公共池" if record.scope_key == PUBLIC_SCOPE_KEY else "当前会话私有池"
            )
            lines = [
                f"表情详情：{record.display_label}",
                f"- 所属池：{pool_name}",
                f"- 状态：{record.status}｜来源：{record.source_kind}",
                f"- 类型：{'动图' if record.is_animated else '静图'}"
                + (f"（{record.frame_count} 帧）" if record.is_animated else "")
                + f"｜尺寸：{record.width}×{record.height}",
            ]
            if record.desc:
                lines.append(f"- 描述：{record.desc}")
            if record.emotion:
                lines.append(f"- 情绪：{record.emotion}")
            if record.tags:
                lines.append(f"- 关键词：{'、'.join(record.tags)}")
            if record.use_when:
                lines.append(f"- 适用：{record.use_when}")
            if record.avoid:
                lines.append(f"- 避免：{record.avoid}")
            lines.append(f"- 使用次数：{record.use_count}")
            await stickers_cmd.finish("\n".join(lines))

        if sub == "del":
            if len(tokens) < 2:
                await stickers_cmd.finish("用法：/stickers del <标签>")
            raw_label = tokens[1]
            is_public, bare_label = parse_display_label(raw_label)
            if is_public:
                await stickers_cmd.finish(
                    "公共池表情包请在 Web Admin 中管理，群聊命令仅允许删除本会话私有表情。"
                )
            if not bare_label:
                await stickers_cmd.finish("标签格式无效。")
            record = sticker_service.store.get_by_label(scope_key, bare_label)
            if record is None:
                await stickers_cmd.finish(f"本会话中未找到表情包：{bare_label}")
            if not sticker_service.can_delete_in_chat(
                record,
                actor_user_id=event.user_id,
                actor_role=actor_role,
            ):
                if record.status == "disabled":
                    await stickers_cmd.finish("该表情包已被管理员停用，仅全局管理员可删除。")
                await stickers_cmd.finish("权限不足：仅创建者本人或对应级别管理员可删除该表情包。")
            deleted = sticker_service.store.delete_sticker(record.id)
            if deleted is None:
                await stickers_cmd.finish(f"删除失败，未找到表情包：{bare_label}")
            await stickers_cmd.finish(f"已删除表情包：{deleted.label}")

        await stickers_cmd.finish("用法：/stickers [list [页码] | info <标签> | del <标签>]")
