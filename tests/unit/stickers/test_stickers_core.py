"""表情包核心领域测试：标签、去重、三步租约 GC、四分支幂等、跨群隔离、粘滞位与闸门。"""

from __future__ import annotations

from io import BytesIO

from PIL import Image
import pytest

from quickquip.common.admins import ActorRole
from quickquip.stickers import (
    PUBLIC_SCOPE_KEY,
    StickerConflictError,
    StickerOutboundGate,
    StickerService,
    StickerStore,
    StickersConfig,
    compute_dhash_from_image,
    extract_clean_summary_tags,
    extract_media_key,
    normalize_auto_label,
    prepare_sticker_media,
    sanitize_single_line,
    validate_explicit_label,
)


def _png_pattern(seed: int, *, size: tuple[int, int] = (96, 96), alpha: bool = False) -> bytes:
    mode = "RGBA" if alpha else "RGB"
    img = Image.new(mode, size, (255, 255, 255, 0) if alpha else (255, 255, 255))
    for y in range(size[1]):
        for x in range(size[0]):
            if ((x // 12 + y // 12 + seed) % 3) == 0:
                color = ((seed * 53 + x) % 240, (seed * 97 + y) % 240, (x + y) % 240)
                img.putpixel((x, y), (*color, 255) if alpha else color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _gif_from_png_seed(seed: int, frames: int = 3) -> bytes:
    base = Image.open(BytesIO(_png_pattern(seed))).convert("RGB")
    seq = [base.copy() for _ in range(frames)]
    buf = BytesIO()
    seq[0].save(buf, format="GIF", save_all=True, append_images=seq[1:], duration=100, loop=0)
    return buf.getvalue()


def test_label_validation_and_summary_noise_filter():
    assert validate_explicit_label("柴犬憋笑_1") == "柴犬憋笑_1"
    with pytest.raises(ValueError):
        validate_explicit_label("pub:柴犬")
    with pytest.raises(ValueError):
        validate_explicit_label("坏\n标签")
    with pytest.raises(ValueError):
        validate_explicit_label("标签<script>")

    assert normalize_auto_label("pub:柴犬 憋笑!") == "柴犬_憋笑"
    assert sanitize_single_line("【当前提问】你好\n<tag>", max_len=50) == "[当前提问]你好 tag"

    assert extract_clean_summary_tags("[动画表情]") == ()
    assert extract_clean_summary_tags("[柴犬笑]") == ("柴犬笑",)


def test_media_key_tiered_extraction_and_transparent_dhash():
    assert (
        extract_media_key("https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=EhS123&rkey=abc")
        == "fileid:EhS123"
    )
    assert (
        extract_media_key(
            "https://gxh.vip.qq.com/club/item/parcel/item/12/raw300.gif",
            segment_type="mface",
            emoji_id="9988",
            emoji_package_id="12",
        )
        == "mface:12:9988"
    )
    assert (
        extract_media_key(
            "https://gchat.qpic.cn/gchatpic_new/0/0-0-0123456789ABCDEF0123456789ABCDEF/0"
        )
        == "qpicmd5:0123456789abcdef0123456789abcdef"
    )
    k1 = extract_media_key("https://example.com/pic/1.png?rkey=aaa&id=7")
    k2 = extract_media_key("https://example.com/pic/1.png?rkey=bbb&id=7")
    assert k1.startswith("urlhash:") and k1 == k2
    assert extract_media_key("") == ""

    # 透明底黑线图像铺白后不应退化成全黑常量（dHash 不应为 0）
    alpha_img = Image.open(BytesIO(_png_pattern(3, alpha=True)))
    assert compute_dhash_from_image(alpha_img) != "0000000000000000"


def test_single_cjk_bm25_search_and_private_over_public_dedup(tmp_path):
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store, is_sensitive_blocked=lambda _t, _s: False)

    raw_a = _png_pattern(1)
    raw_b = _png_pattern(2)

    out_pub = svc.collect_from_bytes(
        scope_key=PUBLIC_SCOPE_KEY,
        raw_bytes=raw_a,
        label="公共急了",
        desc="猫猫急眼",
        tags=["急"],
        emotion="急",
        use_when="群友急眼时",
        source_kind="admin_upload",
    )
    assert out_pub.status == "created"

    # 群 A 独立关闭公共池收录同图 raw_a，之后打开公共池，检索应去重且私有优先
    out_priv = svc.collect_from_bytes(
        scope_key="10001",
        raw_bytes=raw_a,
        label="本群急了",
        desc="猫猫很急",
        tags=["急"],
        emotion="急",
        use_when="催进度",
        source_kind="tool",
        owner_user_id="42",
        owner_role="member",
        use_public_pool=False,
    )
    assert out_priv.status == "created"

    out_b = svc.collect_from_bytes(
        scope_key="10001",
        raw_bytes=raw_b,
        label="乐子人",
        desc="笑看热闹",
        tags=["乐"],
        emotion="乐",
        use_when="吃瓜",
        source_kind="tool",
        owner_user_id="42",
        owner_role="member",
    )
    assert out_b.status == "created"

    # 单字中文「急」必须稳定命中
    hits = svc.search_visible("10001", use_public_pool=True, query="急")
    assert len(hits) == 1
    assert hits[0].record.display_label == "本群急了"

    hits_le = svc.search_visible("10001", use_public_pool=True, query="乐")
    assert [h.record.display_label for h in hits_le] == ["乐子人"]


def test_four_branch_dedup_cross_group_isolation_and_disabled_anti_revive(tmp_path):
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store, is_sensitive_blocked=lambda _t, _s: False)

    raw_1 = _png_pattern(11)
    # 1. 群 A 入库
    r1 = svc.collect_from_bytes(
        scope_key="group_a",
        raw_bytes=raw_1,
        label="绝密内部梗",
        desc="群A私密描述",
        tags=["私密"],
        emotion="笑",
        use_when="A群专用",
        source_kind="tool",
        owner_user_id="101",
        owner_role="member",
        media_key="fileid:AAA",
    )
    assert r1.status == "created" and r1.sticker is not None

    # 2. 同群再次显式收藏：幂等短路，不覆写原描述
    r_dup = svc.collect_from_bytes(
        scope_key="group_a",
        raw_bytes=raw_1,
        label="企图覆盖",
        desc="新描述",
        tags=["新"],
        emotion="怒",
        use_when="改写",
        source_kind="tool",
        owner_user_id="202",
        owner_role="member",
        media_key="fileid:AAA2",
    )
    assert r_dup.status == "already_exists"
    assert r_dup.sticker is not None and r_dup.sticker.label == "绝密内部梗"
    assert r_dup.sticker.desc == "群A私密描述"

    # 3. 群 B 收藏同图：零跨群信息暴露，独立入库且磁盘仅一份原件
    r_b = svc.collect_from_bytes(
        scope_key="group_b",
        raw_bytes=raw_1,
        label="群B新梗",
        desc="B群自己的描述",
        tags=["搞笑"],
        emotion="乐",
        use_when="B群斗图",
        source_kind="tool",
        owner_user_id="303",
        owner_role="member",
    )
    assert r_b.status == "created" and r_b.sticker is not None
    assert r_b.sticker.label == "群B新梗"
    assert len(list(store.originals_dir.iterdir())) == 1
    blob = store.get_blob(r_b.sticker.sha256)
    assert blob is not None and blob.ref_count == 2

    # 4. 群 A 被管理员 disabled 后：
    #    - 提权至 global_admin，原收藏者 member 不能删除；
    #    - 同图及同图转 3 帧 GIF 均不可复活！
    updated = svc.update_metadata(r1.sticker.id, expected_version=1, status="disabled")
    assert updated is not None and updated.status == "disabled"
    assert (
        svc.can_delete_in_chat(updated, actor_user_id="101", actor_role=ActorRole.MEMBER)
        is False
    )
    assert (
        svc.can_delete_in_chat(updated, actor_user_id="101", actor_role=ActorRole.GROUP_ADMIN)
        is False
    )
    assert (
        svc.can_delete_in_chat(updated, actor_user_id="999", actor_role=ActorRole.GLOBAL_ADMIN)
        is True
    )

    revive_still = svc.collect_from_bytes(
        scope_key="group_a",
        raw_bytes=raw_1,
        label="强行复活",
        desc="复活",
        tags=["复活"],
        emotion="笑",
        use_when="复活",
        source_kind="tool",
        owner_user_id="101",
        owner_role="member",
    )
    assert revive_still.status == "disabled_by_admin"

    revive_gif = svc.collect_from_bytes(
        scope_key="group_a",
        raw_bytes=_gif_from_png_seed(11, frames=3),
        label="转GIF复活",
        desc="复活",
        tags=["复活"],
        emotion="笑",
        use_when="复活",
        source_kind="tool",
        owner_user_id="101",
        owner_role="member",
    )
    assert revive_gif.status == "disabled_by_admin"

    # 5. 群友显式收藏覆盖旁路 negative 负库
    raw_neg = _png_pattern(22)
    assets_neg = prepare_sticker_media(raw_neg)
    store.add_negative(
        scope_key="group_a",
        sha256=assets_neg.sha256,
        dhash=assets_neg.dhash,
        is_animated=False,
        media_key="fileid:NEG1",
        reason="non_sticker",
    )
    override_res = svc.collect_from_bytes(
        scope_key="group_a",
        raw_bytes=raw_neg,
        label="群友救回",
        desc="确实是好表情",
        tags=["好图"],
        emotion="赞",
        use_when="夸人",
        source_kind="tool",
        owner_user_id="101",
        owner_role="member",
        media_key="fileid:NEG1",
    )
    assert override_res.status == "created"
    assert store.find_active_negative("group_a", sha256=assets_neg.sha256) is None


def test_blob_lease_prevents_gc_toctou_and_lru_protects_disabled_and_tool(tmp_path):
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store, is_sensitive_blocked=lambda _t, _s: False)

    raw = _png_pattern(31)
    assets = prepare_sticker_media(raw)

    # 群 A 已入库，群 B 正在执行 Step 1+2（登记租约 pin_until）
    r_a = store.insert_sticker_with_assets(
        scope_key="group_a",
        label="旧图",
        assets=assets,
        desc="d",
        tags=(),
        emotion="e",
        use_when="w",
        avoid="",
        status="active",
        source_kind="auto",
        now=1000.0,
    )
    store.pin_and_write_blob(assets, pin_seconds=300.0, now=2000.0)

    # 此时删除群 A，ref_count 降为 0 但仍在 pin_until=2300 保护期内 -> 物理文件绝不能被删！
    store.delete_sticker(r_a.id, now=2010.0)
    assert store.original_path(assets.sha256, assets.file_ext).exists()

    # 租约过期后 sweep_orphans 正确清理
    cleaned = store.sweep_orphans(now=2500.0)
    assert cleaned >= 1
    assert not store.original_path(assets.sha256, assets.file_ext).exists()

    # 旁路 LRU 淘汰绝不删除 disabled 与 tool 条目；仅淘汰 active+auto+pinned=0
    cfg = StickersConfig(max_stickers_per_scope=2)
    r_auto = svc.collect_from_bytes(
        scope_key="g_cap",
        raw_bytes=_png_pattern(41),
        label="自动1",
        desc="a",
        tags=(),
        emotion="e",
        use_when="w",
        source_kind="auto",
        config=cfg,
        now=100.0,
    ).sticker
    r_dis = svc.collect_from_bytes(
        scope_key="g_cap",
        raw_bytes=_png_pattern(42),
        label="被禁用",
        desc="b",
        tags=(),
        emotion="e",
        use_when="w",
        source_kind="auto",
        config=cfg,
        now=90.0,
    ).sticker
    assert r_auto is not None and r_dis is not None
    svc.update_metadata(r_dis.id, expected_version=1, status="disabled", now=95.0)

    # 插入第 3 张 auto：应淘汰 r_auto，保留更旧的 r_dis（disabled 墓碑）
    r_auto2 = svc.collect_from_bytes(
        scope_key="g_cap",
        raw_bytes=_png_pattern(43),
        label="自动2",
        desc="c",
        tags=(),
        emotion="e",
        use_when="w",
        source_kind="auto",
        config=cfg,
        now=200.0,
    )
    assert r_auto2.status == "created"
    assert store.get_by_id(r_auto.id) is None
    assert store.get_by_id(r_dis.id) is not None

    # use_count 独立更新不推进 version / updated_at
    assert r_auto2.sticker is not None
    store.record_usage(r_auto2.sticker.id, now=300.0)
    reloaded = store.get_by_id(r_auto2.sticker.id)
    assert reloaded is not None
    assert reloaded.use_count == 1
    assert reloaded.version == r_auto2.sticker.version
    assert reloaded.updated_at == r_auto2.sticker.updated_at


def test_outbound_gate_two_phase_and_sticky_roles(tmp_path):
    now = [1000.0]
    gate = StickerOutboundGate(clock=lambda: now[0])

    # 只读预检不会扣冷却
    assert gate.can_send(
        scope_key="g1",
        sha256="aaa",
        group_cooldown_seconds=30,
        same_sticker_cooldown_seconds=1800,
        hourly_limit=2,
        daily_limit=5,
    ).allowed is True
    assert gate.can_send(
        scope_key="g1",
        sha256="aaa",
        group_cooldown_seconds=30,
        same_sticker_cooldown_seconds=1800,
        hourly_limit=2,
        daily_limit=5,
    ).allowed is True

    # Commit 后触发群冷却与同图冷却
    gate.commit_send(scope_key="g1", sha256="aaa")
    assert gate.can_send(
        scope_key="g1",
        sha256="bbb",
        group_cooldown_seconds=30,
        same_sticker_cooldown_seconds=1800,
        hourly_limit=2,
        daily_limit=5,
    ).reason == "group_cooldown"

    now[0] += 40.0
    assert gate.can_send(
        scope_key="g1",
        sha256="aaa",
        group_cooldown_seconds=30,
        same_sticker_cooldown_seconds=1800,
        hourly_limit=2,
        daily_limit=5,
    ).reason == "same_sticker_cooldown"

    # 后台上传条目（origin="web"）群管与群主均不可删，仅全局管理员可删
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store, gate=gate, is_sensitive_blocked=lambda _t, _s: False)
    up = svc.collect_from_bytes(
        scope_key="g1",
        raw_bytes=_png_pattern(55),
        label="后台图",
        desc="d",
        tags=(),
        emotion="e",
        use_when="w",
        source_kind="admin_upload",
    ).sticker
    assert up is not None
    assert svc.can_delete_in_chat(up, actor_user_id="1", actor_role=ActorRole.GROUP_ADMIN) is False
    assert svc.can_delete_in_chat(up, actor_user_id="1", actor_role=ActorRole.GROUP_OWNER) is False
    assert svc.can_delete_in_chat(up, actor_user_id="1", actor_role=ActorRole.GLOBAL_ADMIN) is True

    # promote_to_public 拒绝重复 sha256 与 disabled
    pub = store.promote_to_public(up.id)
    assert pub.scope_key == PUBLIC_SCOPE_KEY
    assert pub.display_label == "pub:后台图"
    with pytest.raises(StickerConflictError) as exc_info:
        store.promote_to_public(up.id)
    assert exc_info.value.code == "duplicate_sha256"
