"""PR 2 测试：独立表情气泡两阶段 Commit、失败不扣冷却、粘滞位删除与命令权限矩阵。"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from quickquip.adapters.nonebot._llm_reply import (
    build_sticker_message,
    reset_delivery_throttle,
    send_outbound_stickers,
)
from quickquip.common.admins import ActorRole
from quickquip.llm.session import SessionInvalidated
from quickquip.stickers.config import StickersConfig
from quickquip.stickers.service import StickerService
from quickquip.stickers.store import StickerStore


class _FakeSegment:
    def __init__(self, seg_type: str, data: dict):
        self.type = seg_type
        self.data = data

    @classmethod
    def reply(cls, msg_id: int):
        return cls("reply", {"id": str(msg_id)})


class _FakeMessage(list):
    def __init__(self, items=()):
        super().__init__(items)


def _png_bytes(color: tuple[int, int, int] = (120, 90, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 48), color).save(buf, format="PNG")
    return buf.getvalue()


def test_build_sticker_message_segment_fields():
    msg = build_sticker_message(b"raw-bytes", _FakeMessage, _FakeSegment)
    assert len(msg) == 1
    seg = msg[0]
    assert seg.type == "image"
    assert seg.data["file"].startswith("base64://")
    assert seg.data["sub_type"] == 1
    assert seg.data["subType"] == 1
    assert seg.data["summary"] == "[动画表情]"


async def test_send_outbound_stickers_two_phase_commit_and_failure_no_cooldown(tmp_path: Path):
    reset_delivery_throttle()
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store)
    cfg = StickersConfig(
        enabled=True,
        send_group_cooldown_seconds=60,
        send_same_sticker_cooldown_seconds=1800,
    )
    outcome = svc.collect_from_bytes(
        scope_key="g1",
        raw_bytes=_png_bytes(),
        label="冲鸭",
        desc="加油冲鸭",
        tags=["加油"],
        emotion="鼓劲",
        use_when="鼓励人时",
        source_kind="tool",
        owner_user_id="u1",
        owner_role="member",
        config=cfg,
    )
    assert outcome.sticker is not None

    outbound, reason, _ = svc.reserve_outbound(
        scope_key="g1", raw_label="冲鸭", use_public_pool=True, config=cfg
    )
    assert reason == "ok" and outbound is not None

    fake_llm_svc = SimpleNamespace(
        sticker_service=svc,
        config=SimpleNamespace(runtime=SimpleNamespace(reply_send_interval_ms=0)),
        assert_reply_current=lambda fence: None,
    )

    # 1. 发送失败（返回无 message_id）→ 不提交冷却与 use_count
    async def _send_fail(msg):
        return {}

    ids_fail = await send_outbound_stickers(
        fake_llm_svc,
        {"stickers": [outbound]},
        scope_key="g1",
        send=_send_fail,
        Message=_FakeMessage,
        MessageSegment=_FakeSegment,
        has_text_reply=True,
    )
    assert ids_fail == []
    assert store.get_by_id(outcome.sticker.id).use_count == 0
    # 冷却未被消耗，再次 reserve 仍允许
    again, reason2, _ = svc.reserve_outbound(
        scope_key="g1", raw_label="冲鸭", use_public_pool=True, config=cfg
    )
    assert reason2 == "ok" and again is not None

    # 2. 围栏失效（SessionInvalidated）→ 不发送、不提交冷却
    def _fence_fail(_fence):
        raise SessionInvalidated("recalled")

    fake_llm_svc.assert_reply_current = _fence_fail
    sent_messages: list = []

    async def _send_ok(msg):
        sent_messages.append(msg)
        return {"message_id": "9001"}

    ids_fenced = await send_outbound_stickers(
        fake_llm_svc,
        {"stickers": [outbound], "delivery_fence": object()},
        scope_key="g1",
        send=_send_ok,
        Message=_FakeMessage,
        MessageSegment=_FakeSegment,
        has_text_reply=False,
        reply_to_message_id="500",
    )
    assert ids_fenced == []
    assert sent_messages == []
    assert store.get_by_id(outcome.sticker.id).use_count == 0

    # 3. 正常发送拿到可信 message_id → 提交冷却与 use_count，且纯表情时带 reply 引用段
    fake_llm_svc.assert_reply_current = lambda fence: None
    ids_ok = await send_outbound_stickers(
        fake_llm_svc,
        {"stickers": [outbound]},
        scope_key="g1",
        send=_send_ok,
        Message=_FakeMessage,
        MessageSegment=_FakeSegment,
        has_text_reply=False,
        reply_to_message_id="500",
    )
    assert ids_ok == ["9001"]
    assert len(sent_messages) == 1
    assert sent_messages[0][0].type == "reply"
    assert sent_messages[0][1].type == "image"
    assert store.get_by_id(outcome.sticker.id).use_count == 1
    # 冷却已生效
    blocked, reason3, _ = svc.reserve_outbound(
        scope_key="g1", raw_label="冲鸭", use_public_pool=True, config=cfg
    )
    assert blocked is None
    assert reason3 in ("group_cooldown", "same_sticker_cooldown")


def test_sticky_delete_and_disabled_tombstone_permissions(tmp_path: Path):
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store)

    # 群友收藏的条目：本人可删、群管可删、其他普通成员不可删
    rec_member = svc.collect_from_bytes(
        scope_key="g1",
        raw_bytes=_png_bytes((10, 20, 30)),
        label="成员图",
        desc="d",
        tags=[],
        emotion="",
        use_when="",
        source_kind="tool",
        owner_user_id="1001",
        owner_role="member",
    ).sticker
    assert rec_member is not None
    assert svc.can_delete_in_chat(rec_member, actor_user_id="1001", actor_role=ActorRole.MEMBER)
    assert not svc.can_delete_in_chat(rec_member, actor_user_id="1002", actor_role=ActorRole.MEMBER)
    assert svc.can_delete_in_chat(
        rec_member, actor_user_id="2001", actor_role=ActorRole.GROUP_ADMIN
    )

    # 管理员置为 disabled 墓碑：即使原创建者或群主也禁止删除，仅全局管理员可删
    disabled_rec = store.update_sticker(
        rec_member.id, expected_version=rec_member.version, status="disabled"
    )
    assert disabled_rec is not None
    assert not svc.can_delete_in_chat(
        disabled_rec, actor_user_id="1001", actor_role=ActorRole.MEMBER
    )
    assert not svc.can_delete_in_chat(
        disabled_rec, actor_user_id="2001", actor_role=ActorRole.GROUP_OWNER
    )
    assert svc.can_delete_in_chat(
        disabled_rec, actor_user_id="9999", actor_role=ActorRole.GLOBAL_ADMIN
    )

    # Web Admin 上传的条目（admin_upload）：群管/群主不可删，仅全局管理员可删
    rec_web = svc.collect_from_bytes(
        scope_key="g1",
        raw_bytes=_png_bytes((200, 10, 10)),
        label="后台图",
        desc="d",
        tags=[],
        emotion="",
        use_when="",
        source_kind="admin_upload",
    ).sticker
    assert rec_web is not None
    assert not svc.can_delete_in_chat(
        rec_web, actor_user_id="2001", actor_role=ActorRole.GROUP_OWNER
    )
    assert svc.can_delete_in_chat(rec_web, actor_user_id="9999", actor_role=ActorRole.GLOBAL_ADMIN)


# ── 真实命令边界测试：/stickers 与 /llm stickers ──────────────────────────────


class _FinishSignal(BaseException):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _HarnessCommand:
    def __init__(self) -> None:
        self.handler = None

    def handle(self):
        def deco(fn):
            self.handler = fn
            return fn

        return deco

    async def finish(self, message: str):
        raise _FinishSignal(str(message))

    async def send(self, message: str):
        return None


def _make_event(
    text: str,
    *,
    user_id: int,
    group_id: int | None = None,
    sender_role: str = "member",
):
    return SimpleNamespace(
        user_id=user_id,
        group_id=group_id,
        sender=SimpleNamespace(role=sender_role),
        get_message=lambda: text,
    )


async def _run_cmd(cmd: _HarnessCommand, event) -> str:
    try:
        await cmd.handler(event)
    except _FinishSignal as sig:
        return sig.message
    return ""


async def test_stickers_and_llm_stickers_real_command_boundaries(tmp_path: Path, monkeypatch):
    from quickquip.adapters.nonebot.command_parts import llm as llm_cmd_mod
    from quickquip.adapters.nonebot.command_parts import stickers as stickers_cmd_mod
    from quickquip.app import message_pipeline

    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store)
    cfg = StickersConfig(enabled=False, auto_collect_enabled=False, use_public_pool_default=True)
    fake_llm_svc = SimpleNamespace(
        config=SimpleNamespace(stickers=cfg),
        build_chat_scope_key=lambda cid, ct="group": (
            f"private:{cid}" if ct == "private" else str(cid)
        ),
    )

    monkeypatch.setattr(message_pipeline, "sticker_service", svc)
    monkeypatch.setattr(stickers_cmd_mod, "sticker_service", svc)
    monkeypatch.setattr(stickers_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(stickers_cmd_mod, "get_llm_service", lambda: fake_llm_svc)
    monkeypatch.setattr(llm_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(llm_cmd_mod, "get_llm_service", lambda: fake_llm_svc)

    # 控制全局管理员判定：仅 9999 为全局管理员
    monkeypatch.setattr(
        "quickquip.common.admins.is_global_admin", lambda uid: str(uid) == "9999"
    )
    monkeypatch.setattr(
        llm_cmd_mod, "_allow_global_management", lambda ev, command="": str(ev.user_id) == "9999"
    )
    monkeypatch.setattr(
        llm_cmd_mod,
        "_allow_scope_management",
        lambda ev: str(ev.user_id) == "9999"
        or getattr(getattr(ev, "sender", None), "role", "") in {"admin", "owner"},
    )

    cmds: dict[str, _HarnessCommand] = {}

    def _on_command(name: str, **kwargs):
        cmd = _HarnessCommand()
        cmds[name] = cmd
        return cmd

    stickers_cmd_mod.register_stickers_commands(_on_command, _FakeMessage, _FakeSegment)
    llm_cmd_mod.register_llm_commands(_on_command, _FakeMessage, _FakeSegment)

    # 1. /llm stickers 权限矩阵（群聊 vs 私聊）
    out_status = await _run_cmd(
        cmds["llm"], _make_event("/llm stickers status", user_id=1001, group_id=100)
    )
    assert "总开关：关（继承全局）" in out_status

    out_member_deny = await _run_cmd(
        cmds["llm"], _make_event("/llm stickers on", user_id=1001, group_id=100)
    )
    assert "仅管理员" in out_member_deny

    out_gadmin_on = await _run_cmd(
        cmds["llm"],
        _make_event("/llm stickers on", user_id=2001, group_id=100, sender_role="admin"),
    )
    assert "总开关：开（本会话覆写）" in out_gadmin_on
    assert store.get_group_flags("100").enabled is True

    out_gadmin_auto = await _run_cmd(
        cmds["llm"],
        _make_event("/llm stickers auto on", user_id=2001, group_id=100, sender_role="admin"),
    )
    assert "旁路自动采集：开（本会话覆写）" in out_gadmin_auto

    # 私聊禁止 auto；非全局管理员禁止写开关；全局管理员允许写开关
    out_priv_auto = await _run_cmd(
        cmds["llm"], _make_event("/llm stickers auto on", user_id=9999, group_id=None)
    )
    assert "私聊不支持" in out_priv_auto

    out_priv_deny = await _run_cmd(
        cmds["llm"], _make_event("/llm stickers on", user_id=1001, group_id=None)
    )
    assert store.get_group_flags("private:1001").enabled is None
    assert out_priv_deny

    out_priv_global = await _run_cmd(
        cmds["llm"], _make_event("/llm stickers on", user_id=9999, group_id=None)
    )
    assert "总开关：开（本会话覆写）" in out_priv_global
    assert store.get_group_flags("private:9999").enabled is True

    # 2. /stickers list / info / del 与粘滞位权限
    svc.collect_from_bytes(
        scope_key="100",
        raw_bytes=_png_bytes((220, 40, 40)),
        label="猫猫叹气",
        desc="一只叹气的猫",
        tags=["猫", "叹气"],
        emotion="无奈",
        use_when="无语时",
        source_kind="tool",
        owner_user_id="1001",
        owner_role="member",
    )
    svc.collect_from_bytes(
        scope_key="public",
        raw_bytes=_png_bytes((40, 220, 40)),
        label="公共图",
        desc="公共表情",
        tags=["公共"],
        emotion="开心",
        use_when="通用",
        source_kind="admin_upload",
    )

    out_list = await _run_cmd(
        cmds["stickers"], _make_event("/stickers list", user_id=1001, group_id=100)
    )
    assert "猫猫叹气" in out_list
    assert "公共池 1 张" in out_list

    out_info = await _run_cmd(
        cmds["stickers"], _make_event("/stickers info pub:公共图", user_id=1001, group_id=100)
    )
    assert "公共表情" in out_info

    out_del_pub = await _run_cmd(
        cmds["stickers"], _make_event("/stickers del pub:公共图", user_id=9999, group_id=100)
    )
    assert "Web Admin" in out_del_pub

    # 他人不可删，本人可删
    out_del_other = await _run_cmd(
        cmds["stickers"], _make_event("/stickers del 猫猫叹气", user_id=1002, group_id=100)
    )
    assert "权限不足" in out_del_other
    assert store.get_by_label("100", "猫猫叹气") is not None

    out_del_owner = await _run_cmd(
        cmds["stickers"], _make_event("/stickers del 猫猫叹气", user_id=1001, group_id=100)
    )
    assert "已删除表情包：猫猫叹气" in out_del_owner
    assert store.get_by_label("100", "猫猫叹气") is None
