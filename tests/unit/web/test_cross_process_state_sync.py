from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from unittest.mock import patch

import pytest

from quickquip.app.web.action_queue import ActionQueueFullError, WebAdminActionQueue
from quickquip.app.web.session_store import WebAdminSessionStore
from quickquip.chat import rule_switch as rule_switch_mod
from quickquip.chat.group_quotes import GroupQuoteStore
from quickquip.chat.offline_messages import OfflineMessageStore
from quickquip.chat.rule_switch import GroupRuleSwitch
from quickquip.chat.scheduled_messages import ScheduledMessageStore
from quickquip.common.config_writes import ConfigurationBusy
from quickquip.common.opt_in_groups import OptInGroupSet, normalize_digit_group_id
from quickquip.games.economy import GameEconomyStore
from quickquip.games.niuniu.store import NiuNiuStore
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.config_execution_store import ConfigExecutionStore
from quickquip.llm.config_runtime import _cap_trace_calls
from quickquip.llm.config_service import ConfigService
from quickquip.llm.mcp.jsonrpc import JsonRpcSession
from quickquip.llm.mcp.transport import SseTransport
from quickquip.llm.service_parts.schedule_messages_tool import ScheduleMessagesToolMixin
from quickquip.llm.tools import ToolExecutionContext


def _write_maintenance_marker(data_dir: Path, token: str = "other-owner") -> None:
    marker = data_dir / "config-sync" / "maintenance.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"token": token}), encoding="utf-8")


def test_rule_switch_set_enabled_locked_merges_and_swaps_atomically(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(rule_switch_mod, "SWITCHABLE_RULES", {"rule_a", "rule_b", "rule_c"})
    path = tmp_path / "rule_switch.json"
    path.write_text(json.dumps({"10001": ["legacy_rule", "rule_a"]}), encoding="utf-8")

    bot = GroupRuleSwitch()
    web = GroupRuleSwitch()
    bot.load(path)
    web.load(path)

    old_ref = bot.disabled
    old_enabled = bot.set_enabled_locked(path, "10001", "rule_b", False, data_dir=tmp_path)
    assert old_enabled is True
    # Reference swapped atomically instead of mutated in-place.
    assert bot.disabled is not old_ref
    assert "rule_b" not in old_ref.get("10001", set())

    # Web toggles a different rule without clobbering bot's edit or legacy_rule.
    web.set_enabled_locked(path, "10001", "rule_c", False, data_dir=tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw == {"10001": ["legacy_rule", "rule_a", "rule_b", "rule_c"]}

    # Reload via stat signature picks up web's change.
    assert bot.reload_if_changed(path) is True
    assert bot.is_enabled("10001", "rule_c") is False
    # Calling again with no change is a no-op.
    assert bot.reload_if_changed(path) is False


def test_rule_switch_respects_configuration_busy(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(rule_switch_mod, "SWITCHABLE_RULES", {"rule_a"})
    path = tmp_path / "rule_switch.json"
    _write_maintenance_marker(tmp_path)
    rs = GroupRuleSwitch()
    with pytest.raises(ConfigurationBusy):
        rs.set_enabled_locked(path, "10001", "rule_a", False, data_dir=tmp_path)


def test_opt_in_groups_ascii_digits_lock_and_reload(tmp_path: Path):
    assert normalize_digit_group_id(" 123456 ") == "123456"
    with pytest.raises(ValueError, match="ASCII digits"):
        normalize_digit_group_id("１２３４５６")

    path = tmp_path / "opt_in.json"
    a = OptInGroupSet(path, data_dir=tmp_path)
    b = OptInGroupSet(path, data_dir=tmp_path)
    a.add("10001")
    # b sees a's cross-process write automatically on read.
    assert b.contains("10001") is True
    assert b.all_groups() == ["10001"]

    # Errors during save must propagate instead of being silently swallowed.
    with patch("quickquip.common.opt_in_groups.durable_write", side_effect=OSError("ro fs")):
        with pytest.raises(OSError, match="ro fs"):
            a.add("10002")

    _write_maintenance_marker(tmp_path)
    with pytest.raises(ConfigurationBusy):
        a.add("10003")


def test_scheduled_messages_handles_non_dict_and_corrupt_intent(tmp_path: Path):
    path = tmp_path / "scheduled_messages.json"
    store = ScheduledMessageStore(path, data_dir=tmp_path)
    path.write_text('["not", "a", "dict"]', encoding="utf-8")
    assert store.list() == []

    store.intent_path.write_text("{corrupt", encoding="utf-8")
    assert store.list() == []
    assert not store.intent_path.exists()

    _write_maintenance_marker(tmp_path)
    with pytest.raises(ConfigurationBusy):
        store.add(cron="0 9 * * *", group_ids=["10001"], message="hi")


@pytest.mark.asyncio
async def test_schedule_messages_tool_reports_configuration_busy(monkeypatch):
    class _BusyStore:
        def list(self):
            raise ConfigurationBusy("maintenance active")

    monkeypatch.setattr(
        "quickquip.llm.service_parts.schedule_messages_tool.ScheduledMessageStore",
        lambda: _BusyStore(),
    )
    host = ScheduleMessagesToolMixin()
    ctx = ToolExecutionContext(
        chat_type="group",
        group_id="10001",
        user_id="20002",
        sender_name="tester",
        provider_id="p1",
        model="m1",
        sender_role="admin",
    )
    out = await host._tool_manage_scheduled_messages({"action": "list"}, ctx)
    assert "配置维护中" in out


def test_action_queue_migration_coalescing_fencing_ttl_and_malformed_row(tmp_path: Path):
    db_path = tmp_path / "actions.db"
    # Pre-create legacy table without claim_token / expires_at / boot_id.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE web_admin_actions (
                id           TEXT PRIMARY KEY,
                action_type  TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status       TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                result_json  TEXT,
                error        TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.commit()

    queue = WebAdminActionQueue(db_path, max_queued=5)
    # Coalescing for *_reload and epoch_snapshot.
    r1 = queue.enqueue("llm_reload")
    r2 = queue.enqueue("llm_reload")
    assert r2["id"] == r1["id"]
    assert r2["deduplicated"] is True

    e1 = queue.enqueue("epoch_snapshot")
    e2 = queue.enqueue("epoch_snapshot")
    assert e2["id"] == e1["id"]

    # Prune completed epoch_snapshot rows down to latest 5.
    for _ in range(7):
        snap = queue.enqueue("epoch_snapshot")
        claimed = queue.claim(limit=1, boot_id="boot-1")
        while claimed and claimed[0].id != snap["id"]:
            queue.complete(claimed[0].id, {}, claim_token=claimed[0].claim_token)
            claimed = queue.claim(limit=1, boot_id="boot-1")
        assert claimed
        queue.complete(claimed[0].id, {"ok": True}, claim_token=claimed[0].claim_token)

    with closing(queue._connect()) as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM web_admin_actions WHERE action_type='epoch_snapshot'"
        ).fetchone()[0]
    assert cnt <= 5

    # Max queue depth cap.
    for i in range(5):
        queue.enqueue("clear_context", {"scope_key": f"1000{i}"})
    with pytest.raises(ActionQueueFullError):
        queue.enqueue("clear_context", {"scope_key": "99999"})

    # Claim fencing & heartbeat & requeue.
    claimed = queue.claim(limit=1, boot_id="boot-1")
    act = claimed[0]
    assert act.claim_token
    assert queue.complete(act.id, {"ok": True}, claim_token="wrong-token") is False
    assert queue.fail(act.id, "nope", claim_token="wrong-token") is False
    assert queue.heartbeat(act.id, "wrong-token") is False
    assert queue.heartbeat(act.id, act.claim_token) is True
    assert queue.requeue_claimed(act.id, act.claim_token) is True
    assert queue.get(act.id)["status"] == "queued"

    # Recover previous boot's running rows.
    claimed_prev = queue.claim(limit=1, boot_id="boot-old")[0]
    assert queue.recover_previous_boot("boot-new") == 1
    assert queue.get(claimed_prev.id)["status"] == "failed"

    # Drain remaining queued items before testing malformed payload & expiry.
    for item in queue.claim(limit=10, boot_id="boot-new"):
        queue.complete(item.id, {}, claim_token=item.claim_token)

    # Malformed payload_json fails only that row, not its sibling.
    bad = queue.enqueue("clear_context", {"scope_key": "11111"})
    good = queue.enqueue("clear_context", {"scope_key": "22222"})
    with closing(queue._connect()) as conn:
        conn.execute(
            "UPDATE web_admin_actions SET payload_json = '{bad' WHERE id = ?",
            (bad["id"],),
        )
        conn.commit()
    batch = queue.claim(limit=2, boot_id="boot-new")
    assert good["id"] in {item.id for item in batch}
    assert queue.get(bad["id"])["status"] == "failed"
    assert "malformed" in queue.get(bad["id"])["error"]

    # Expired queued action is marked failed on claim.
    exp = queue.enqueue("clear_context", {"scope_key": "33333"})
    with closing(queue._connect()) as conn:
        conn.execute(
            "UPDATE web_admin_actions SET expires_at = ? WHERE id = ?",
            ((datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(), exp["id"]),
        )
        conn.commit()
    queue.claim(limit=5, boot_id="boot-new")
    assert queue.get(exp["id"])["status"] == "failed"
    assert "expired" in queue.get(exp["id"])["error"]


@pytest.mark.asyncio
async def test_jsonrpc_and_sse_aclose_propagate_outer_cancellation():
    closed = {"transport": False, "sse_client": False, "inbox": False}

    async def _hang():
        await asyncio.sleep(60)

    class _NoopTransport:
        async def aclose(self):
            closed["transport"] = True

    session = JsonRpcSession(_NoopTransport(), server_id="s1", timeout_seconds=5.0)
    session._reader_task = asyncio.create_task(_hang())

    # Outer cancellation must propagate out of aclose() AFTER closing transport.
    t = asyncio.create_task(session.aclose())
    await asyncio.sleep(0)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert closed["transport"] is True
    assert session._reader_task is None

    sse = SseTransport.__new__(SseTransport)
    sse._sse_task = asyncio.create_task(_hang())

    async def _fake_close_client():
        closed["sse_client"] = True

    sse._close_client = _fake_close_client
    sse._close_inbox = lambda: closed.__setitem__("inbox", True)
    t2 = asyncio.create_task(sse.aclose())
    await asyncio.sleep(0)
    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2
    assert closed["sse_client"] is True
    assert closed["inbox"] is True
    assert sse._sse_task is None


def test_cap_trace_calls_bounds_count_and_bytes():
    huge = [{"id": f"c{i}", "payload": "x" * 20_000} for i in range(30)]
    capped = _cap_trace_calls(huge)
    assert len(capped) <= 4
    encoded = json.dumps(capped, ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 64 * 1024


def test_config_task_queue_priority_probe_cap_and_pruning(tmp_path: Path):
    svc = ConfigService(tmp_path / "config.db")
    svc.initialize()
    draft = svc.read("draft")
    doc = draft["document"]
    doc["providers"] = [{
        "id": "p1",
        "protocol": "openai",
        "base_url": "https://example.com/v1",
        "api_key_env": "KEY_P1",
        "default_model": "m1",
        "models": [{"model": "m1"}],
    }]
    updated = svc.update(draft["revision"], lambda d: d.update(doc))
    rev = updated["revision"]

    # Enqueue a probe first, then an apply: apply must be claimed before probe!
    probe = svc.probe("draft", "p1", "m1", "req-probe-0")
    apply_op = svc.apply(rev, "req-apply-0")
    claimed = svc.tasks.claim("bot-1")
    assert claimed["id"] == apply_op["id"]
    svc.tasks.finish(claimed["id"], claimed["claim_token"], result={"loaded_revision": rev})

    # Claim remaining probe and finish.
    claimed_p = svc.tasks.claim("bot-1")
    assert claimed_p["id"] == probe["id"]
    svc.tasks.finish(claimed_p["id"], claimed_p["claim_token"], result={"ok": True})

    # Enforce pending/running probe cap of 10.
    for i in range(10):
        svc.probe("draft", "p1", "m1", f"cap-probe-{i}")
    with pytest.raises(ConfigError) as exc_info:
        svc.probe("draft", "p1", "m1", "cap-probe-overflow")
    assert exc_info.value.code == "queue_full"


def test_config_execution_store_create_wal_and_error_translation(tmp_path: Path):
    db_path = tmp_path / "exec.db"
    store = ConfigExecutionStore(db_path)
    store.create(1, json.dumps({"providers": []}), time.time())
    with closing(sqlite3.connect(db_path)) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    assert not list(tmp_path.glob("*.initializing*"))

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    bad_store = ConfigExecutionStore(corrupt)
    with pytest.raises(ConfigError) as exc_info:
        with bad_store.connect():
            pass
    assert exc_info.value.code == "database_corrupt"


def test_session_store_touch_and_purge_throttles(tmp_path: Path):
    store = WebAdminSessionStore(tmp_path / "sessions.db")
    exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    created = store.create_session(expires_at=exp)
    sid = created["session_id"]

    # Touch with 60s throttle skips update when last_seen_at is just now.
    later = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    assert (
        store.touch_session(
            sid,
            expires_at=later,
            min_interval_seconds=60.0,
            last_seen_at=created["last_seen_at"],
        )
        is True
    )
    row = store.get_session_readonly(sid)
    assert row["expires_at"] == exp

    # Explicit purge throttle skips second sweep within interval.
    assert store.maybe_purge_expired(interval_seconds=300.0) == 0
    with patch.object(store, "purge_expired_sessions", return_value=0) as spy:
        assert store.maybe_purge_expired(interval_seconds=300.0) == 0
        spy.assert_not_called()


def test_economy_and_niuniu_atomic_adjust(tmp_path: Path):
    eco = GameEconomyStore(str(tmp_path / "eco.db"))
    assert eco.adjust_gold("10001", "20001", 50) == (0, 50)
    assert eco.adjust_gold("10001", "20001", -80) is None
    assert eco.get_balance("10001", "20001")["gold"] == 50
    assert eco.adjust_gold("10001", "20001", -20) == (50, 30)

    nn = NiuNiuStore(str(tmp_path / "nn.db"))
    assert nn.adjust_length("10001", 20.0) is None
    initial = nn.register("10001")
    old = nn.adjust_length("10001", 42.5)
    assert old == pytest.approx(initial)
    assert nn.get_length("10001") == 42.5
    assert nn.get_records("10001", limit=1)[0]["action"] == "admin_adjust"


def test_offline_message_store_thread_safety(tmp_path: Path):
    store = OfflineMessageStore(tmp_path / "offline.db")
    delivered: list[str] = []
    del_lock = threading.Lock()
    stop = threading.Event()

    def _producer():
        for i in range(40):
            store.add("10001", "111", "sender", "222", f"msg-{i}")

    def _consumer():
        while not stop.is_set():
            items = store.pop_pending("10001", "222")
            if items:
                with del_lock:
                    delivered.extend(m.content for m in items)

    c = threading.Thread(target=_consumer)
    p = threading.Thread(target=_producer)
    c.start()
    p.start()
    p.join()
    time.sleep(0.05)
    stop.set()
    c.join()
    # Drain anything added right before stop.
    delivered.extend(m.content for m in store.pop_pending("10001", "222"))
    assert sorted(delivered) == sorted(f"msg-{i}" for i in range(40))
    store.close()


def test_group_quotes_migrate_continues_from_max_group_seq(tmp_path: Path):
    db_path = tmp_path / "quotes.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE quotes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id TEXT NOT NULL,
                quoted_user_id TEXT NOT NULL DEFAULT '',
                quoted_sender_name TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                saved_by_user_id TEXT NOT NULL DEFAULT '',
                saved_at INTEGER NOT NULL,
                group_seq INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.executemany(
            "INSERT INTO quotes (group_id, content, saved_at, group_seq) VALUES (?, ?, ?, ?)",
            [("10001", "a", 1, 5), ("10001", "b", 2, 0), ("10001", "c", 3, 0)],
        )
        conn.commit()

    store = GroupQuoteStore(db_path)
    with closing(store._connect()) as conn:
        seqs = [
            r[0]
            for r in conn.execute(
                "SELECT group_seq FROM quotes WHERE group_id='10001' ORDER BY id"
            ).fetchall()
        ]
    assert seqs == [5, 6, 7]
    # Also ensure WAL mode and no persistent _db leak.
    assert not hasattr(store, "_db")
    with closing(store._connect()) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    assert os.path.exists(db_path)


def test_config_task_queue_prunes_old_applies_and_unreferenced_snapshots(tmp_path: Path):
    svc = ConfigService(tmp_path / "config.db")
    svc.initialize()
    with svc.execution.connect(write=True) as conn:
        now = time.time()
        for rev in range(2, 207):
            conn.execute(
                "INSERT INTO execution_snapshots VALUES(?,?,?)",
                (rev, json.dumps({"providers": []}), now + rev),
            )
            conn.execute(
                "INSERT INTO config_operations "
                "(id,request_id,kind,target_revision,status,stage,payload,"
                "created_at,updated_at) VALUES(?,?,?,?, 'succeeded','finished','{}',?,?)",
                (f"apply-{rev}", f"req-{rev}", "apply", rev, now + rev, now + rev),
            )
        # Orphan snapshot with no publication/operation reference
        conn.execute(
            "INSERT INTO execution_snapshots VALUES(?,?,?)",
            (999, json.dumps({"providers": []}), now),
        )
    # Trigger pruning via finish on one more apply operation
    draft = svc.read("draft")
    op = svc.apply(draft["revision"], "req-final")
    claimed = svc.tasks.claim("bot-1")
    assert claimed["id"] == op["id"]
    svc.tasks.finish(claimed["id"], claimed["claim_token"], result={"ok": True})

    with svc.execution.connect() as conn:
        apply_count = conn.execute(
            "SELECT COUNT(*) FROM config_operations WHERE kind='apply'"
        ).fetchone()[0]
        snap_revs = {
            r[0] for r in conn.execute("SELECT revision FROM execution_snapshots").fetchall()
        }
        pub_rev = conn.execute("SELECT published_revision FROM publication").fetchone()[0]
    assert apply_count == 200
    assert pub_rev in snap_revs
    assert 999 not in snap_revs
    assert 2 not in snap_revs


def test_llm_store_route_singletons_reuse_instance(tmp_path: Path, monkeypatch):
    from quickquip.app.web.routes import group_settings, memory

    db = tmp_path / "llm.db"
    monkeypatch.setattr(group_settings, "_DB", db)
    monkeypatch.setattr(memory, "_DB", db)
    group_settings._LLM_STORE_CACHE.clear()
    memory._LLM_STORE_CACHE.clear()

    s1 = group_settings._llm_store()
    s2 = group_settings._llm_store()
    assert s1 is s2

    m1 = memory._store()
    m2 = memory._store()
    assert m1 is m2

    # Recreating the DB file with a new inode refreshes the cached store.
    db.unlink()
    s3 = group_settings._llm_store()
    assert s3 is not s1


@pytest.mark.asyncio
async def test_config_runtime_post_publish_error_never_rolls_back_or_fails():
    from types import SimpleNamespace
    from quickquip.llm.config_runtime import ConfigRuntimeWorker

    worker = ConfigRuntimeWorker.__new__(ConfigRuntimeWorker)
    worker.boot_id = "boot-1"
    worker._tick_lock = asyncio.Lock()
    rolled_back = []
    finished = []
    published_flag = {"done": False}

    class _FakeTasks:
        def update_stage(self, *_a):
            return None

        def assert_claim(self, *_a):
            return None

        def heartbeat(self, *_a):
            return None

        def claim(self, *_a, **_kw):
            if published_flag["done"]:
                return None
            return {
                "id": "op-1",
                "kind": "apply",
                "target_revision": 2,
                "claim_token": "tok-1",
                "payload": {},
            }

        def finish(self, *args, **kwargs):
            finished.append((args, kwargs))

    class _FakeExec:
        def connect(self):
            from contextlib import nullcontext

            return nullcontext()

    def _publish(*_a, **_kw):
        published_flag["done"] = True

    def _verify(_op):
        if published_flag["done"]:
            raise RuntimeError("transient post-publish error")

    class _FakeRuntime:
        def __init__(self):
            self._configuration_gate = asyncio.Lock()
            self._runtime_snapshot = SimpleNamespace(
                config=SimpleNamespace(revision=1, mcp=SimpleNamespace(enabled=False)),
                resources=SimpleNamespace(dirty=False, manager=SimpleNamespace(bindings={})),
                apply_provider_limits=lambda: None,
            )
            self.config = self._runtime_snapshot.config

        def prepare_configuration(self, config):
            return SimpleNamespace(
                config=config,
                resources=SimpleNamespace(dirty=False, manager=SimpleNamespace(bindings={})),
            )

        def configuration_view(self, _snap):
            from contextlib import nullcontext

            return nullcontext()

        def activate_configuration(self, snap):
            self._runtime_snapshot = snap
            self.config = snap.config

        def fence_configuration_runtime(self):
            return None

        async def _close_resources(self, _res):
            return None

    worker.runtime = _FakeRuntime()
    worker.service = SimpleNamespace(
        tasks=_FakeTasks(),
        execution=_FakeExec(),
        config_dir=Path("."),
        publish=_publish,
        assert_bot_boot=lambda _b: None,
        read_execution=lambda rev: {"revision": rev, "document": {"providers": []}},
        validate_group_overrides=lambda _d: None,
    )
    worker.compiler = lambda _doc, revision, config_dir: SimpleNamespace(
        revision=revision, mcp=SimpleNamespace(enabled=False)
    )
    worker.schedules = lambda _old, _new: (lambda: rolled_back.append(True))
    worker._verify = _verify
    worker._validate_local = lambda _cfg, _doc: {}
    worker.report = lambda: None
    worker.components = lambda: {"core": {"state": "ready"}}

    await worker.tick()
    assert published_flag["done"] is True
    assert rolled_back == []
    assert worker.runtime.config.revision == 2
    assert finished == []


@pytest.mark.asyncio
async def test_config_runtime_cancel_during_publish_activates_without_rollback():
    from types import SimpleNamespace
    from quickquip.llm.config_runtime import ConfigRuntimeWorker

    worker = ConfigRuntimeWorker.__new__(ConfigRuntimeWorker)
    worker.boot_id = "boot-1"
    worker._tick_lock = asyncio.Lock()
    started = threading.Event()
    release = threading.Event()
    rolled_back = []
    finished = []
    published_flag = {"done": False}
    activated = []

    class _FakeTasks:
        def update_stage(self, *_a):
            return None

        def assert_claim(self, *_a):
            return None

        def heartbeat(self, *_a):
            return None

        def claim(self, *_a, **_kw):
            if published_flag["done"]:
                return None
            return {
                "id": "op-cancel",
                "kind": "apply",
                "target_revision": 2,
                "claim_token": "tok-1",
                "payload": {},
            }

        def finish(self, *args, **kwargs):
            finished.append((args, kwargs))

    class _FakeExec:
        def connect(self):
            from contextlib import nullcontext

            return nullcontext()

    def _publish(*_a, **_kw):
        started.set()
        release.wait(timeout=5.0)
        published_flag["done"] = True

    class _FakeRuntime:
        def __init__(self):
            self._configuration_gate = asyncio.Lock()
            self._runtime_snapshot = SimpleNamespace(
                config=SimpleNamespace(revision=1, mcp=SimpleNamespace(enabled=False)),
                resources=SimpleNamespace(dirty=False, manager=SimpleNamespace(bindings={})),
                apply_provider_limits=lambda: None,
            )
            self.config = self._runtime_snapshot.config

        def prepare_configuration(self, config):
            return SimpleNamespace(
                config=config,
                resources=SimpleNamespace(dirty=False, manager=SimpleNamespace(bindings={})),
            )

        def configuration_view(self, _snap):
            from contextlib import nullcontext

            return nullcontext()

        def activate_configuration(self, snap):
            activated.append(snap.config.revision)
            self._runtime_snapshot = snap
            self.config = snap.config

        def fence_configuration_runtime(self):
            return None

        async def _close_resources(self, _res):
            return None

    worker.runtime = _FakeRuntime()
    worker.service = SimpleNamespace(
        tasks=_FakeTasks(),
        execution=_FakeExec(),
        config_dir=Path("."),
        publish=_publish,
        assert_bot_boot=lambda _b: None,
        read_execution=lambda rev: {"revision": rev, "document": {"providers": []}},
        validate_group_overrides=lambda _d: None,
    )
    worker.compiler = lambda _doc, revision, config_dir: SimpleNamespace(
        revision=revision, mcp=SimpleNamespace(enabled=False)
    )
    worker.schedules = lambda _old, _new: (lambda: rolled_back.append(True))
    worker._verify = lambda _op: None
    worker._validate_local = lambda _cfg, _doc: {}
    worker.report = lambda: None
    worker.components = lambda: {"core": {"state": "ready"}}

    tick_task = asyncio.create_task(worker.tick())
    while not started.is_set():
        await asyncio.sleep(0.01)
    tick_task.cancel()
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await tick_task

    assert published_flag["done"] is True
    assert rolled_back == []
    assert activated == [2]
    assert finished == []


@pytest.mark.asyncio
async def test_config_runtime_captures_event_loop_state_off_worker_thread():
    from types import SimpleNamespace
    from quickquip.llm.config_runtime import ConfigRuntimeWorker

    main_thread_id = threading.get_ident()
    observed_threads: list[tuple[str, int]] = []

    class _FakeManager:
        def get_statuses(self):
            observed_threads.append(("get_statuses", threading.get_ident()))
            return []

    worker = ConfigRuntimeWorker.__new__(ConfigRuntimeWorker)
    worker.boot_id = "boot-1"
    worker.application_version = "1.0.0"
    worker.runtime = SimpleNamespace(
        config=SimpleNamespace(revision=3, load_error=None),
        storage_available=True,
        mcp_manager=_FakeManager(),
        is_mcp_initializing=lambda: (
            observed_threads.append(("is_mcp_initializing", threading.get_ident())) or False
        ),
        is_mcp_dirty=lambda: (
            observed_threads.append(("is_mcp_dirty", threading.get_ident())) or False
        ),
        fence_configuration_runtime=lambda: None,
    )
    worker.service = SimpleNamespace(
        read=lambda _kind: {"document": {"providers": []}},
        report_bot=lambda *args, **kwargs: observed_threads.append(
            ("report_bot", threading.get_ident())
        ),
    )

    await worker._async_report()
    comps = await worker._async_components()
    assert comps["core"]["state"] == "ready"
    for name, tid in observed_threads:
        if name == "report_bot":
            assert tid != main_thread_id
        else:
            assert tid == main_thread_id, f"{name} ran on worker thread {tid}"


@pytest.mark.asyncio
async def test_drain_configuration_resources_closes_manager_even_on_timeout():
    from types import SimpleNamespace
    from quickquip.llm.runtime_snapshot import RuntimeResources, RuntimeSnapshotMixin

    closed_managers: list[str] = []

    class _FakeManager:
        def __init__(self, label):
            self.label = label

        async def aclose(self):
            closed_managers.append(self.label)

    class _Host(RuntimeSnapshotMixin):
        pass

    host = _Host()
    live_res = RuntimeResources(_FakeManager("live"), SimpleNamespace())
    live_res.leases = 1
    live_res.drained.clear()
    retired_res = RuntimeResources(_FakeManager("retired"), SimpleNamespace())
    retired_res.retired = True
    retired_res.drained.clear()

    host._runtime_snapshot = SimpleNamespace(resources=live_res)
    host._retired_resources = {retired_res}
    host._resource_cleanup_tasks = set()
    host._configuration_stopping = False

    await host.drain_configuration_resources(timeout=0.05)
    assert set(closed_managers) == {"live", "retired"}
    assert live_res.closed is True
    assert retired_res.closed is True


@pytest.mark.asyncio
async def test_mcp_lifecycle_legacy_shutdown_closes_manager_on_timeout():
    from quickquip.llm.service_parts.mcp_lifecycle import McpLifecycleMixin

    closed = {"called": False}

    class _StubbornTaskHost(McpLifecycleMixin):
        def __init__(self):
            self._init_mcp_lifecycle()
            self.mcp_manager = self

        async def aclose(self):
            closed["called"] = True

    host = _StubbornTaskHost()

    async def _shielded_hang():
        while True:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(10)

    host._mcp_startup_task = asyncio.create_task(_shielded_hang())
    await asyncio.sleep(0)
    await host.shutdown(timeout=0.05)
    assert closed["called"] is True


def test_action_queue_coalesced_bypass_cap_and_strips_claim_token(tmp_path: Path):
    queue = WebAdminActionQueue(tmp_path / "actions.db", max_queued=2)
    queue.enqueue("clear_context", {"scope_key": "10001"})
    queue.enqueue("clear_context", {"scope_key": "10002"})
    with pytest.raises(ActionQueueFullError):
        queue.enqueue("clear_context", {"scope_key": "10003"})

    # Coalesced reload & epoch_snapshot signals still enqueue when non-coalesced cap is full.
    reload_op = queue.enqueue("scheduler_reload", {})
    assert reload_op["status"] == "queued"
    snap_op = queue.enqueue("epoch_snapshot", {})
    assert snap_op["status"] == "queued"

    # claim() exposes claim_token internally, while get()/list_recent() strip it.
    claimed = queue.claim(limit=1, boot_id="b1")[0]
    assert claimed.claim_token
    public_item = queue.get(claimed.id)
    assert "claim_token" not in public_item
    for item in queue.list_recent(10, include_internal=True):
        assert "claim_token" not in item


def test_action_queue_full_returns_429_and_scheduled_messages_busy_returns_409(
    tmp_path: Path, monkeypatch
):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from quickquip.app.web.routes import scheduled_messages as sm_routes

    app = FastAPI()

    @app.exception_handler(ConfigurationBusy)
    async def _busy(_req, err):
        return JSONResponse(
            status_code=409, content={"code": "configuration_busy", "message": str(err)}
        )

    @app.exception_handler(ActionQueueFullError)
    async def _full(_req, err):
        return JSONResponse(
            status_code=429, content={"code": "action_queue_full", "message": str(err)}
        )

    @app.post("/boom-full")
    def _boom_full():
        raise ActionQueueFullError("queue full")

    app.include_router(sm_routes.router, prefix="/ops/api")

    sm_path = tmp_path / "scheduled_messages.json"
    _write_maintenance_marker(tmp_path)
    monkeypatch.setattr(
        sm_routes, "_get_store", lambda: ScheduledMessageStore(sm_path, data_dir=tmp_path)
    )

    client = TestClient(app)
    r_full = client.post("/boom-full")
    assert r_full.status_code == 429
    assert r_full.json()["code"] == "action_queue_full"

    r_busy = client.post(
        "/ops/api/scheduled-messages",
        json={"cron": "0 9 * * *", "group_ids": ["10001"], "message": "hi"},
    )
    assert r_busy.status_code == 409
    assert r_busy.json()["code"] == "configuration_busy"


@pytest.mark.asyncio
async def test_rules_commands_reply_busy_on_maintenance(tmp_path: Path, monkeypatch):
    from quickquip.adapters.nonebot.command_parts import rules as rules_cmd_mod

    monkeypatch.setattr(rule_switch_mod, "SWITCHABLE_RULES", {"rule_a"})
    _write_maintenance_marker(tmp_path)
    monkeypatch.setattr(rules_cmd_mod, "RULE_SWITCH_PATH", tmp_path / "rule_switch.json")
    monkeypatch.setattr(rules_cmd_mod, "_is_private_chat", lambda _e: False)
    monkeypatch.setattr(rules_cmd_mod, "_is_admin", lambda _e: True)

    class _Finished(Exception):
        pass

    class _FakeMatcher:
        def __init__(self, name):
            self.name = name
            self.handler = None
            self.messages = []

        def handle(self):
            def _dec(fn):
                self.handler = fn
                return fn
            return _dec

        async def finish(self, msg):
            self.messages.append(msg)
            raise _Finished()

    matchers = {}

    def _on_command(name, **_kw):
        m = _FakeMatcher(name)
        matchers[name] = m
        return m

    rules_cmd_mod.register_rules_commands(_on_command, None, None)

    class _Event:
        group_id = "10001"

        def __init__(self, text):
            self._text = text

        def get_message(self):
            return self._text

    for cmd_name in ("disable", "enable"):
        with pytest.raises(_Finished):
            await matchers[cmd_name].handler(_Event(f"/{cmd_name} rule_a"))
        assert "配置维护中" in matchers[cmd_name].messages[-1]


def test_lazy_store_proxy_initializes_once_under_concurrency():
    from quickquip.app.message_pipeline import _LazyStoreProxy

    calls = 0
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _factory():
        nonlocal calls
        time.sleep(0.02)
        with lock:
            calls += 1
        return object()

    proxy = _LazyStoreProxy(_factory)
    results = []

    def _worker():
        barrier.wait()
        results.append(proxy._get_store())

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == 1
    assert len({id(r) for r in results}) == 1


def test_boredom_opt_in_reload_false_preserves_removal_diff(tmp_path: Path, monkeypatch):
    from quickquip.adapters.nonebot import awakening_plugin

    path = tmp_path / "boredom_groups.json"
    path.write_text(json.dumps({"enabled": ["123", "456"]}), encoding="utf-8")
    store = awakening_plugin.boredom_enabled_groups
    monkeypatch.setattr(store, "path", path)
    store.load()

    state = awakening_plugin.get_state()
    state.record_message("456")
    state.mark_boredom_triggered("456")

    # External edit removes 456; reload=False must NOT preempt reload_boredom_groups.
    path.write_text(json.dumps({"enabled": ["123"]}), encoding="utf-8")
    assert store.all_groups(reload=False) == ["123", "456"]
    assert store.contains("456", reload=False) is True

    awakening_plugin.reload_boredom_groups()
    assert state.get_group_silence_seconds("456") is None


def test_economy_and_niuniu_connect_require_available(tmp_path: Path):
    eco = GameEconomyStore(str(tmp_path / "eco.db"))
    eco._unavailable = True
    with pytest.raises(RuntimeError, match="经济系统 数据库不可用"):
        eco.connect()

    nn = NiuNiuStore(str(tmp_path / "nn.db"))
    nn._unavailable = True
    with pytest.raises(RuntimeError, match="牛牛大作战 数据库不可用"):
        nn.connect()


@pytest.mark.asyncio
async def test_mcp_manager_aclose_closes_all_clients_inside_cancelled_handler():
    from quickquip.llm.mcp.client import MCPClientManager

    closed: list[str] = []

    class _FakeClient:
        def __init__(self, label):
            self.label = label

        async def aclose(self):
            await asyncio.sleep(0)
            closed.append(self.label)

    manager = MCPClientManager()
    manager._clients = {"a": _FakeClient("a"), "b": _FakeClient("b")}

    async def _task_body():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await manager.aclose()
            raise

    task = asyncio.create_task(_task_body())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(closed) == {"a", "b"}


@pytest.mark.asyncio
async def test_jsonrpc_aclose_fails_pending_even_if_transport_aclose_raises():
    class _BrokenTransport:
        async def aclose(self):
            raise RuntimeError("transport close boom")

    session = JsonRpcSession(_BrokenTransport(), server_id="s1", timeout_seconds=5.0)
    fut = asyncio.get_running_loop().create_future()
    session._pending[1] = fut
    with pytest.raises(RuntimeError, match="transport close boom"):
        await session.aclose()
    assert fut.done()
    assert not session._pending


@pytest.mark.asyncio
async def test_drain_configuration_resources_closes_manager_when_startup_hangs():
    from types import SimpleNamespace
    from quickquip.llm.runtime_snapshot import RuntimeResources, RuntimeSnapshotMixin

    closed = {"called": False}

    class _FakeManager:
        async def aclose(self):
            closed["called"] = True

    class _Host(RuntimeSnapshotMixin):
        pass

    async def _shielded_startup():
        while True:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(10)

    host = _Host()
    res = RuntimeResources(_FakeManager(), SimpleNamespace())
    res.startup_task = asyncio.create_task(_shielded_startup())
    host._runtime_snapshot = SimpleNamespace(resources=res)
    host._retired_resources = set()
    host._resource_cleanup_tasks = set()
    host._configuration_stopping = False
    await asyncio.sleep(0)

    started = time.monotonic()
    await host.drain_configuration_resources(timeout=0.05)
    elapsed = time.monotonic() - started
    assert closed["called"] is True
    assert res.closed is True
    assert elapsed < 3.0


@pytest.mark.asyncio
async def test_stdio_transport_aclose_kills_process_on_cancel():
    from quickquip.llm.mcp.transport import StdioTransport

    killed = {"called": False}
    waiting = asyncio.Event()

    class _FakeStdin:
        def close(self):
            pass

    class _FakeProc:
        stdin = _FakeStdin()
        returncode = None

        def terminate(self):
            pass

        def kill(self):
            killed["called"] = True
            self.returncode = -9

        async def wait(self):
            waiting.set()
            await asyncio.sleep(60)

    transport = StdioTransport.__new__(StdioTransport)
    transport._reader_task = None
    transport._stderr_task = None
    transport._close_inbox = lambda: None
    transport._stdout_buffer = bytearray()
    transport.process = _FakeProc()

    task = asyncio.create_task(transport.aclose())
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed["called"] is True


@pytest.mark.asyncio
async def test_sse_transport_start_cancel_closes_task_and_client(monkeypatch):
    from quickquip.llm.mcp.transport import SseTransport

    sse = SseTransport.__new__(SseTransport)
    sse.config = type(
        "_Cfg", (), {"id": "sse1", "url": "https://example.com/sse", "headers": {},
                     "timeout_seconds": 30.0}
    )()
    sse._sse_task = None
    sse._client = None
    sse._endpoint_ready = asyncio.Event()
    sse._endpoint_error = None
    sse._post_url = None
    sse._closed = False
    closed = {"inbox": False, "client": False, "loop_cancelled": False}

    class _FakeClient:
        async def aclose(self):
            closed["client"] = True

    async def _noop_validate(_id, url):
        return url

    async def _fake_sse_loop():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            closed["loop_cancelled"] = True
            raise

    monkeypatch.setattr("quickquip.llm.mcp.transport._validate_mcp_http_url", _noop_validate)
    monkeypatch.setattr(
        "quickquip.llm.mcp.transport.httpx.AsyncClient",
        lambda **_kw: _FakeClient(),
    )
    sse._sse_loop = _fake_sse_loop
    sse._close_inbox = lambda: closed.__setitem__("inbox", True)

    task = asyncio.create_task(sse.start())
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed["loop_cancelled"] is True
    assert closed["client"] is True
    assert closed["inbox"] is True
    assert sse._sse_task is None
    assert sse._client is None


@pytest.mark.asyncio
async def test_drain_configuration_resources_completes_retired_and_active_generations():
    from types import SimpleNamespace
    from quickquip.llm.runtime_snapshot import RuntimeResources, RuntimeSnapshotMixin

    closed: list[str] = []

    class _FakeManager:
        def __init__(self, label: str):
            self.label = label

        async def aclose(self):
            await asyncio.sleep(0.01)
            closed.append(self.label)

    class _Host(RuntimeSnapshotMixin):
        pass

    host = _Host()
    r1 = RuntimeResources(_FakeManager("R1"), SimpleNamespace())
    r1.retired = True
    r1.leases = 1
    r1.drained.clear()
    r1.startup_task = asyncio.create_task(asyncio.sleep(60))

    r2 = RuntimeResources(_FakeManager("R2"), SimpleNamespace())

    host._runtime_snapshot = SimpleNamespace(resources=r2)
    host._retired_resources = {r1}
    host._resource_cleanup_tasks = set()
    host._configuration_stopping = False

    async def _release_r1():
        await asyncio.sleep(0.02)
        r1.leases = 0
        r1.drained.set()
        host._release_retired(r1)

    releaser = asyncio.create_task(_release_r1())
    await host.drain_configuration_resources(timeout=1.0)
    await releaser

    assert set(closed) == {"R1", "R2"}
    assert r1.closing is True and r1.closed is True
    assert r2.closing is True and r2.closed is True
    assert r1 not in host._retired_resources


