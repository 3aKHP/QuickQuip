"""会话纪元（epoch.py）单元测试。

覆盖：懒初始化 CTX 跨度锚定、冷场/触顶/行数兜底三种锚点推进、pair 边界与
MIN_EPOCH_ROWS 保护、reset_scope / persona 挪锚 / note_activity 续期语义。
测试使用小 token 预算与行数上限，覆盖窗口边界。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from quickquip.llm import epoch as epoch_module
from quickquip.llm.epoch import (
    MIN_EPOCH_ROWS,
    EpochKey,
    EpochManager,
    EpochParams,
    estimate_rows_budget,
)
from quickquip.llm.epoch_snapshot import build_epoch_snapshot
from quickquip.llm.store import LLMStore
from tests.fixtures.agent_loop import seed_out_of_order_loops


@pytest.fixture
def store(tmp_path: Path) -> LLMStore:
    return LLMStore(tmp_path / "epoch_test.db")


@pytest.fixture
def row_limit(monkeypatch) -> int:
    limit = 32
    monkeypatch.setattr(epoch_module, "DEFAULT_EPOCH_MAX_ROWS", limit)
    return limit


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _seed_pairs(store: LLMStore, scope: str, pairs: int, chars: int = 10) -> None:
    text = "字" * chars
    for i in range(pairs):
        store.append_conversation_message(scope, "u", "user", f"问{i}{text}")
        store.append_conversation_message(scope, None, "assistant", f"答{i}{text}")


def _rows_since(store: LLMStore, scope: str, anchor: int) -> list[dict[str, object]]:
    return store.list_conversation_messages_since(
        scope, anchor, limit=epoch_module.DEFAULT_EPOCH_MAX_ROWS + 100
    )


_KEY = EpochKey(scope_key="1001", provider_id="p1", model="m1")
# 小参数组：20 行（10 对，每行约 21 token）下，懒初始化窗口 ≈200 > 触发水位 150，
# 暖轮靠 idle 闸防重置，冷场缩到 100，触顶（>500）缩到 400。
_SMALL = EpochParams(
    context_tokens=200,
    cold_idle_seconds=300,
    cold_target_tokens=100,
    cold_trigger_tokens=150,
    hot_target_tokens=400,
    cap_tokens=500,
)


def test_lazy_init_empty_store(store: LLMStore) -> None:
    mgr = EpochManager(clock=FakeClock())
    event = mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    assert event is None
    assert mgr.current_anchor(_KEY) == 0


def test_lazy_init_anchor_spans_context_tokens(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 10)
    mgr = EpochManager(clock=FakeClock())
    event = mgr.maybe_advance(_KEY, store=store, params=_SMALL)

    assert event is None  # 懒初始化本身不算重置事件
    anchor = mgr.current_anchor(_KEY)
    assert anchor is not None and anchor > 0  # 不从空纪元起步
    rows = _rows_since(store, "1001", anchor)
    assert rows[0]["role"] == "user"  # pair 边界
    budget = estimate_rows_budget(rows)
    # 跨度 ≈ CTX（pair 对齐前移最多损失两行预算）
    assert budget <= _SMALL.context_tokens + 2 * 25
    assert budget >= _SMALL.context_tokens - 2 * 25
    assert len(rows) < 20  # 确实有裁剪


def test_warm_turn_no_reset(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 10)
    clock = FakeClock()
    mgr = EpochManager(clock=clock)
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    anchor = mgr.current_anchor(_KEY)
    # 窗口 > H_cold 但 idle < T：暖轮绝不重置（前缀稳定性 > 预算）
    event = mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    assert event is None
    assert mgr.current_anchor(_KEY) == anchor


def test_cold_reset_shrinks_to_cold_target(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 10)
    clock = FakeClock()
    mgr = EpochManager(clock=clock)
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    old_anchor = mgr.current_anchor(_KEY)

    clock.advance(301)
    event = mgr.maybe_advance(_KEY, store=store, params=_SMALL)

    assert event is not None and event.reason == "cold"
    assert event.new_anchor_id > old_anchor
    rows = _rows_since(store, "1001", event.new_anchor_id)
    assert rows[0]["role"] == "user"
    assert estimate_rows_budget(rows) <= _SMALL.cold_target_tokens + 2 * 25


def test_cold_reset_skipped_below_trigger(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 3)  # ≈126 token，低于 H_cold=150
    clock = FakeClock()
    mgr = EpochManager(clock=clock)
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    anchor = mgr.current_anchor(_KEY)

    clock.advance(301)
    event = mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    assert event is None
    assert mgr.current_anchor(_KEY) == anchor


def test_hot_reset_shrinks_to_hot_target(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 20)  # 40 行 ≈840 token
    params = EpochParams(
        context_tokens=10000,  # 懒初始化保留全量，直接把窗口推过 cap
        cold_idle_seconds=300,
        cold_target_tokens=100,
        cold_trigger_tokens=150,
        hot_target_tokens=400,
        cap_tokens=500,
    )
    mgr = EpochManager(clock=FakeClock())
    event = mgr.maybe_advance(_KEY, store=store, params=params)

    assert event is not None and event.reason == "hot"
    rows = _rows_since(store, "1001", event.new_anchor_id)
    assert rows[0]["role"] == "user"
    assert estimate_rows_budget(rows) <= params.hot_target_tokens + 2 * 25


def test_anchor_pair_boundary_and_min_rows(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 2)
    big = "字" * 2000  # 单条 ≈1400 token 的超长行（大转发形态）
    store.append_conversation_message("1001", "u", "user", big)
    store.append_conversation_message("1001", None, "assistant", "答")
    params = EpochParams(
        context_tokens=10000,
        cold_idle_seconds=300,
        cold_target_tokens=100,
        cold_trigger_tokens=150,
        hot_target_tokens=400,
        cap_tokens=50000,
    )
    clock = FakeClock()
    mgr = EpochManager(clock=clock)
    mgr.maybe_advance(_KEY, store=store, params=params)

    clock.advance(301)
    event = mgr.maybe_advance(_KEY, store=store, params=params)

    assert event is not None and event.reason == "cold"
    rows = _rows_since(store, "1001", event.new_anchor_id)
    # 单条超长行不得把窗口吃空到不足 MIN_EPOCH_ROWS
    assert len(rows) >= MIN_EPOCH_ROWS
    assert rows[0]["role"] == "user"


def test_lazy_init_measures_ctx_span_from_true_head(store: LLMStore, row_limit) -> None:
    """行数超过读取上限时，CTX 跨度必须从最新消息起量。"""
    _seed_pairs(store, "1001", row_limit, chars=1)
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)  # CTX=200

    anchor = mgr.current_anchor(_KEY)
    rows = _rows_since(store, "1001", anchor)
    assert rows[0]["role"] == "user"
    assert estimate_rows_budget(rows) <= _SMALL.context_tokens + 2 * 25
    assert len(rows) < row_limit


def test_row_backstop_advances_anchor(store: LLMStore, row_limit) -> None:
    """纪元窗口随回合增长超过行数硬兜底时锚点必须推进（而非 LIMIT 截最新端）。"""
    _seed_pairs(store, "1001", 4, chars=1)
    params = EpochParams(
        context_tokens=200000,  # 懒初始化保留全量（锚在第一行）
        cold_idle_seconds=300,
        cold_target_tokens=100000,
        cold_trigger_tokens=150000,
        hot_target_tokens=180000,
        cap_tokens=190000,
    )
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=params)
    old_anchor = mgr.current_anchor(_KEY)

    _seed_pairs(store, "1001", row_limit, chars=1)
    event = mgr.maybe_advance(_KEY, store=store, params=params)

    assert event is not None and event.reason == "rows"
    anchor = mgr.current_anchor(_KEY)
    assert anchor > old_anchor
    rows = _rows_since(store, "1001", anchor)
    assert len(rows) <= row_limit
    assert rows[0]["role"] == "user"  # 行数兜底同样 pair 对齐


def test_reset_scope_clears_all_keys(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 5)
    _seed_pairs(store, "2002", 5)
    mgr = EpochManager(clock=FakeClock())
    key_a = EpochKey(scope_key="1001", provider_id="p1", model="m1")
    key_b = EpochKey(scope_key="1001", provider_id="p2", model="m2")
    key_c = EpochKey(scope_key="2002", provider_id="p1", model="m1")
    for key in (key_a, key_b, key_c):
        mgr.maybe_advance(key, store=store, params=_SMALL)

    mgr.reset_scope("1001")

    assert mgr.current_anchor(key_a) is None
    assert mgr.current_anchor(key_b) is None
    assert mgr.current_anchor(key_c) is not None
    assert mgr.oldest_anchor("1001") is None
    assert mgr.oldest_anchor("2002") is not None


def test_persona_advance_ignores_idle(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 10)
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    old_anchor = mgr.current_anchor(_KEY)

    # idle ≈ 0（暖轮），persona 切换仍按冷场水位挪锚——缓存全灭是免费重置窗口
    event = mgr.advance_to_cold_water(_KEY, store=store, params=_SMALL)

    assert event is not None and event.reason == "persona"
    assert event.new_anchor_id > old_anchor
    rows = _rows_since(store, "1001", event.new_anchor_id)
    assert estimate_rows_budget(rows) <= _SMALL.cold_target_tokens + 2 * 25


def test_note_activity_refreshes_timestamp(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 10)
    clock = FakeClock()
    mgr = EpochManager(clock=clock)
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)

    clock.advance(200)
    mgr.note_activity(_KEY)
    clock.advance(200)  # 距初始化 400s > T，但距最近请求仅 200s < T
    event = mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    assert event is None

    clock.advance(150)  # 距最近请求 350s > T
    event = mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    assert event is not None and event.reason == "cold"


def test_oldest_anchor_returns_min_across_keys(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 10)
    clock = FakeClock()
    mgr = EpochManager(clock=clock)
    key_a = EpochKey(scope_key="1001", provider_id="p1", model="m1")
    key_b = EpochKey(scope_key="1001", provider_id="p2", model="m2")
    mgr.maybe_advance(key_a, store=store, params=_SMALL)
    clock.advance(301)
    mgr.maybe_advance(key_a, store=store, params=_SMALL)  # key_a 冷场前移
    mgr.maybe_advance(key_b, store=store, params=_SMALL)  # key_b 后初始化，锚点更靠后

    oldest = mgr.oldest_anchor("1001")
    assert oldest == min(mgr.current_anchor(key_a), mgr.current_anchor(key_b))
    # key_a 冷场缩窗后锚点更新（id 更大），key_b 窗口更大锚点更老
    assert mgr.current_anchor(key_a) > mgr.current_anchor(key_b)
    assert oldest == mgr.current_anchor(key_b)


# ── 容量 reset 路径（force_advance_to_hot）与口径锁定 ────────────


def test_force_advance_to_hot_shrinks_to_hot_watermark(store: LLMStore) -> None:
    # 模拟真实流：小窗口初始化 → 窗口增长超过热水位 → 容量 reset 强制收缩。
    _seed_pairs(store, "1001", pairs=4, chars=40)
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    _seed_pairs(store, "1001", pairs=12, chars=40)
    grown = estimate_rows_budget(_rows_since(store, "1001", mgr.current_anchor(_KEY) or 0))
    assert grown > _SMALL.hot_target_tokens, "前置：窗口已超过热水位"
    event = mgr.force_advance_to_hot(_KEY, store=store, params=_SMALL)
    assert event is not None
    assert event.reason == "hot"
    assert event.new_anchor_id > event.old_anchor_id
    rows = _rows_since(store, "1001", mgr.current_anchor(_KEY))
    # 推进后窗口收敛到热水位附近（允许一行对齐余量）。
    per_row_max = max(estimate_rows_budget([row]) for row in rows) if rows else 0
    assert estimate_rows_budget(rows) <= _SMALL.hot_target_tokens + per_row_max


def test_force_advance_to_hot_stateless_and_converges(store: LLMStore) -> None:
    _seed_pairs(store, "1001", pairs=10, chars=40)
    mgr = EpochManager(clock=FakeClock())
    # 本进程无该键状态：返回 None，由调用方走终止路径。
    assert mgr.force_advance_to_hot(_KEY, store=store, params=_SMALL) is None
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    # 反复收缩在热水位（含逐行对齐余量）内收敛：最终返回 None。
    for _ in range(32):
        if mgr.force_advance_to_hot(_KEY, store=store, params=_SMALL) is None:
            break
    else:
        pytest.fail("force_advance_to_hot 未收敛")
    assert mgr.force_advance_to_hot(_KEY, store=store, params=_SMALL) is None


def test_epoch_row_budget_ignores_native_state() -> None:
    # 口径锁定：纪元预算只读可见行正文，执行记录的原生状态不参与计量。
    from quickquip.llm.epoch import ROW_OVERHEAD_TOKENS, row_budget
    from quickquip.llm.token_estimate import estimate_tokens

    row = {
        "raw_content": "字" * 100,
        "content": "",
        "native_state_json": "n" * 10_000,
        "agent_loop_id": "loop_1",
    }
    assert row_budget(row) == estimate_tokens("字" * 100) + ROW_OVERHEAD_TOKENS
    assert estimate_rows_budget([row]) == estimate_tokens("字" * 100) + ROW_OVERHEAD_TOKENS


def test_force_advance_to_hot_applies_rows_backstop(store: LLMStore, row_limit) -> None:
    # 容量降级通过推进锚点保留最新端，范围读取受行数上限保护。
    big_cap = EpochParams(
        context_tokens=200,
        cold_idle_seconds=300,
        cold_target_tokens=100,
        cold_trigger_tokens=150,
        hot_target_tokens=400,
        cap_tokens=10_000_000,
    )
    # 先小窗口初始化锚点，再灌入超过 DEFAULT_EPOCH_MAX_ROWS 的行量，
    # 让窗口行数越界（模拟锚点不动、对话持续增长的真实形态）。
    _seed_pairs(store, "1001", pairs=4, chars=10)
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=big_cap)
    _seed_pairs(store, "1001", pairs=row_limit, chars=10)
    grown_rows = _rows_since(store, "1001", mgr.current_anchor(_KEY) or 0)
    assert len(grown_rows) > row_limit, "前置：窗口行数已越界"
    event = mgr.force_advance_to_hot(_KEY, store=store, params=big_cap)
    assert event is not None
    rows = _rows_since(store, "1001", mgr.current_anchor(_KEY))
    assert len(rows) <= row_limit


def test_snapshot_exports_value_copies(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 5)
    clock = FakeClock()
    mgr = EpochManager(clock=clock)
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    anchor = mgr.current_anchor(_KEY)

    snap = mgr.snapshot()
    assert len(snap) == 1
    entry = snap[0]
    assert entry["scope_key"] == "1001"
    assert entry["provider_id"] == "p1"
    assert entry["model"] == "m1"
    assert entry["anchor_id"] == anchor
    assert entry["last_activity_at"] == clock.now

    # 值拷贝：改导出 dict 不影响进程内真值
    entry["anchor_id"] = 999999
    assert mgr.current_anchor(_KEY) == anchor


def test_snapshot_and_evictions_follow_the_publication_floor(llm_service):
    store = llm_service.store
    key = EpochKey("1001", "openai-main", "gpt-test")
    fast, slow = seed_out_of_order_loops(store, key.scope_key)
    assert slow.anchor_row_id < fast.anchor_row_id
    manager = llm_service._epochs
    manager.maybe_advance(key, store=store, params=EpochParams())
    manager.cap_history_rows(key, store=store, keep_rows=2)

    [entry] = build_epoch_snapshot(llm_service)["keys"]
    assert entry["frozen_segments"] == 0
    assert (entry["floor_seq"], entry["anchor_id"]) == (slow.commit_seq, slow.anchor_row_id)
    a_tokens = estimate_rows_budget([{"content": "Question A"}, {"content": "Answer A"}])
    b_tokens = estimate_rows_budget([{"content": "Question B"}, {"content": "Answer B"}])
    assert (entry["window_rows"], entry["window_tokens"]) == (2, a_tokens)
    assert manager.capture_scope_evictions(key.scope_key, store) == {key: (2, a_tokens)}

    init, trim = store.list_epoch_events(key.scope_key)
    assert (init["old_floor_seq"], init["new_floor_seq"]) == (0, fast.commit_seq)
    assert (trim["old_anchor_id"], trim["new_anchor_id"]) == (
        fast.anchor_row_id, slow.anchor_row_id,
    )
    assert (trim["old_floor_seq"], trim["new_floor_seq"]) == (fast.commit_seq, slow.commit_seq)
    assert (trim["evicted_rows"], trim["evicted_tokens"]) == (2, b_tokens)
    llm_service.clear_group_context(key.scope_key)
    clear = store.list_epoch_events(key.scope_key)[-1]
    assert clear["reason"] == "clear"
    assert (clear["old_floor_seq"], clear["new_floor_seq"]) == (slow.commit_seq, None)
    assert (clear["evicted_rows"], clear["evicted_tokens"]) == (2, a_tokens)


def test_advance_records_init_and_hot_events(store: LLMStore) -> None:
    # 先初始化（窗口 ≈ context_tokens），再生长越过 cap 触发热缩——
    # 懒初始化窗口天然低于 cap，单轮播种触不了 hot。
    _seed_pairs(store, "1001", 4)
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    _seed_pairs(store, "1001", 40)
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)

    events = store.list_epoch_events("1001")
    reasons = [e["reason"] for e in events]
    assert reasons[0] == "init"
    assert "hot" in reasons

    hot = next(e for e in events if e["reason"] == "hot")
    assert hot["provider_id"] == "p1" and hot["model"] == "m1"
    assert hot["new_anchor_id"] > hot["old_anchor_id"]
    assert hot["evicted_rows"] > 0
    assert hot["evicted_tokens"] > 0


def test_reset_scope_records_clear_events(store: LLMStore) -> None:
    _seed_pairs(store, "1001", 5)
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    anchor = mgr.current_anchor(_KEY)

    mgr.reset_scope("1001", store=store)

    events = store.list_epoch_events("1001")
    clear = events[-1]
    assert clear["reason"] == "clear"
    assert clear["old_anchor_id"] == anchor
    assert clear["new_anchor_id"] is None
    assert clear["evicted_rows"] > 0


def test_event_write_failure_tolerated(store: LLMStore, monkeypatch) -> None:
    _seed_pairs(store, "1001", 12)

    def boom(**kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "record_epoch_event", boom)
    mgr = EpochManager(clock=FakeClock())
    mgr.maybe_advance(_KEY, store=store, params=_SMALL)
    # 事件写失败不阻断主链路：锚点照常推进
    assert mgr.current_anchor(_KEY) is not None
    assert store.list_epoch_events("1001") == []


def _record_hot(store: LLMStore, anchor: int) -> None:
    store.record_epoch_event(
        scope_key="1001",
        provider_id="p1",
        model="m1",
        reason="hot",
        old_anchor_id=anchor,
        new_anchor_id=anchor + 1,
    )


def test_list_epoch_events_keeps_newest_when_over_limit(store: LLMStore) -> None:
    # 超限截断保最新（丢弃最新会让锚点推导停在过期值），返回仍按时间正序
    for i in range(5):
        _record_hot(store, i)

    events = store.list_epoch_events("1001", limit=3)

    assert [e["new_anchor_id"] for e in events] == [3, 4, 5]


def test_record_epoch_event_cleans_up_expired(store: LLMStore) -> None:
    # 直接落一条远超保留窗口的旧事件，再 record 一条触发按日节流清理
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO epoch_events (
                ts, scope_key, provider_id, model, reason,
                old_anchor_id, new_anchor_id, epoch_tokens,
                evicted_rows, evicted_tokens
            ) VALUES (?, '1001', 'p1', 'm1', 'cold', 0, 1, -1, 0, 0)
            """,
            (datetime(2000, 1, 1, tzinfo=timezone.utc).isoformat(),),
        )

    _record_hot(store, 1)

    assert [e["reason"] for e in store.list_epoch_events("1001")] == ["hot"]


def test_epoch_sticky_tools_preserve_order_cap_and_clear_on_transitions(store: LLMStore) -> None:
    mgr = EpochManager()
    params = EpochParams()
    key_a = EpochKey("1001", "p1", "m1")
    key_b = EpochKey("1001", "p1", "m2")
    mgr.maybe_advance(key_a, store=store, params=params)
    mgr.maybe_advance(key_b, store=store, params=params)
    eid_a = mgr.current_id(key_a)

    # Stale epoch_id ignored; valid epoch_id preserves order, dedupes, and respects cap
    mgr.remember_loaded_tools(key_a, ["tool_x"], epoch_id="stale-id", max_tools=3)
    assert mgr.loaded_tools(key_a) == ()

    mgr.remember_loaded_tools(key_a, ["tool_b", "tool_a", "tool_b"], epoch_id=eid_a, max_tools=3)
    mgr.remember_loaded_tools(key_a, ["tool_c", "tool_d"], epoch_id=eid_a, max_tools=3)
    assert mgr.loaded_tools(key_a) == ("tool_b", "tool_a", "tool_c")
    assert mgr.loaded_tools(key_b) == ()

    # Rebuild clears sticky tools
    mgr.rebuild(key_a, store=store, reason="history")
    assert mgr.loaded_tools(key_a) == ()

    # Persona switch (advance_to_cold_water) clears sticky tools AND rotates epoch_id
    eid_a2 = mgr.current_id(key_a)
    mgr.remember_loaded_tools(key_a, ["tool_x"], epoch_id=eid_a2)
    assert mgr.loaded_tools(key_a) == ("tool_x",)
    mgr.advance_to_cold_water(key_a, store=store, params=params)
    assert mgr.loaded_tools(key_a) == ()
    assert mgr.current_id(key_a) != eid_a2
    # In-flight tool load from old persona is rejected
    mgr.remember_loaded_tools(key_a, ["tool_stale"], epoch_id=eid_a2)
    assert mgr.loaded_tools(key_a) == ()

    # reset_scope clears all keys in scope
    mgr.remember_loaded_tools(key_b, ["tool_y"], epoch_id=mgr.current_id(key_b))
    mgr.reset_scope("1001", store=store)
    assert mgr.loaded_tools(key_b) == ()
