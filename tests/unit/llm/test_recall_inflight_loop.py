"""Regression tests for recalling an in-flight Agent Loop."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from quickquip.llm.agent_records import LoopStatus, TriggerKind
from quickquip.llm.provider import LLMResponse
from quickquip.llm.service_parts.agent_runtime import RecorderConfig, TurnRecorder
from quickquip.llm.store_parts.agent_records import (
    HistoryMutation,
    LoopNotWritable,
    ScopeGenerationMismatch,
    StaleRevision,
    UserTriggerPayload,
)
from quickquip.llm.tools import LLMToolCall, LLMToolResult, LLMToolSpec


def _seed_running_loop(store, scope_key: str, message_id: str, text: str = "hello"):
    gen, _ = store.agent_scope_state(scope_key)
    handle = store.begin_loop(
        scope_key,
        gen,
        TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(
            user_id="2002",
            sender_name="tester",
            canonical_name="tester",
            content=text,
            message_id=message_id,
        ),
    )
    with store._connect() as conn:
        anchor = conn.execute(
            "SELECT anchor_row_id FROM agent_loops WHERE loop_id = ?",
            (handle.loop_id,),
        ).fetchone()["anchor_row_id"]
    return handle, int(anchor)


def test_delete_loop_by_anchor_preserves_scope_generation(llm_service):
    store = llm_service.store
    scope = "1001"
    handle, anchor = _seed_running_loop(store, scope, "msg-anchor-1")
    assert store.agent_scope_state(scope) == (0, 0)

    assert store.delete_loop_by_anchor(scope, anchor) is True
    assert store.loop_exists(handle.loop_id) is False
    # Single-loop deletion does not bump scope-wide generation or revision.
    assert store.agent_scope_state(scope) == (0, 0)

    assert store.delete_loop_by_anchor(scope, anchor) is False
    assert store.agent_scope_state(scope) == (0, 0)


def test_delete_message_from_context_marks_tombstone_and_bumps_revision_only(llm_service):
    store = llm_service.store
    scope = "1001"

    _seed_running_loop(store, scope, "msg-anchor-2")
    assert store.agent_scope_state(scope) == (0, 0)
    assert llm_service.delete_message_from_context(scope, "msg-anchor-2") is True
    assert store.agent_scope_state(scope) == (0, 1)
    assert llm_service._is_message_recalled(scope, "msg-anchor-2") is True

    store.append_conversation_message(
        scope, "2002", "user", "unrecorded", message_id="msg-unrec-1",
    )
    assert llm_service.delete_message_from_context(scope, "msg-unrec-1") is True
    assert store.agent_scope_state(scope) == (0, 2)
    assert llm_service._is_message_recalled(scope, "msg-unrec-1") is True


def test_bump_scope_generation_retries_on_stale_revision(llm_service, monkeypatch):
    store = llm_service.store
    scope = "1001"
    attempts: list[int] = []
    real_mutate = store.mutate_history
    real_state = store.agent_scope_state
    seen_revs = [0, 1, 2]

    def fake_state(scope_key: str):
        if attempts:
            return 0, seen_revs[min(len(attempts), len(seen_revs) - 1)]
        return real_state(scope_key)

    def flaky_mutate(scope_key: str, expected_revision: int, mutation: str):
        attempts.append(expected_revision)
        if len(attempts) < 3:
            raise StaleRevision("concurrent edit")
        return real_mutate(scope_key, 0, mutation)

    monkeypatch.setattr(store, "agent_scope_state", fake_state)
    monkeypatch.setattr(store, "mutate_history", flaky_mutate)

    llm_service._bump_scope_generation(scope, HistoryMutation.RECALL)
    assert attempts == [0, 1, 2]
    assert real_state(scope) == (1, 1)


def test_bump_scope_generation_stops_after_max_retries(llm_service, monkeypatch):
    store = llm_service.store
    attempts: list[int] = []

    def always_stale(scope_key: str, expected_revision: int, mutation: str):
        attempts.append(expected_revision)
        raise StaleRevision("always stale")

    monkeypatch.setattr(store, "mutate_history", always_stale)

    with pytest.raises(StaleRevision):
        llm_service._bump_scope_generation("1001", HistoryMutation.RECALL)
    assert len(attempts) == 5


async def test_recall_inflight_anchor_cancels_cleanly_without_images(
    llm_service, patch_provider_builder,
):
    scope = "1001"
    msg_id = "inflight-anchor-1"
    call_count = 0

    class Client:
        async def complete(self, request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return LLMResponse(
                    text="",
                    model=request.model,
                    tool_calls=[
                        LLMToolCall(id="call-img", name="fake_img", arguments_json="{}"),
                    ],
                )
            # Simulate user recalling the trigger message while round 2 is in flight.
            assert llm_service.delete_message_from_context(scope, msg_id) is True
            return LLMResponse(text="should be discarded", model=request.model)

    executed = False

    async def fake_handler(arguments, context):
        nonlocal executed
        executed = True
        context.outbound_images.append("https://example.invalid/secret.png")
        return LLMToolResult(call_id="call-img", name="fake_img", content="image generated")

    llm_service.tool_registry.register(
        LLMToolSpec(
            name="fake_img",
            description="fake image generator",
            input_schema={"type": "object", "properties": {}},
        ),
        fake_handler,
    )
    llm_service.config = replace(
        llm_service.config,
        runtime=replace(llm_service.config.runtime, tool_calling_enabled=True),
        tools=replace(llm_service.config.tools, enabled=["fake_img"], enabled_mode="replace"),
    )
    patch_provider_builder(lambda _provider: Client())

    result = await llm_service.generate_reply(
        group_id=1001,
        user_id="2002",
        sender_name="tester",
        prompt="draw something",
        message_id=msg_id,
        recent_messages=[],
    )

    assert executed is True
    assert result["reply"] == ""
    assert result.get("images", []) == []
    assert result["cancelled_reason"] == "session_invalidated"
    # Per-turn fence cancels without bumping scope-wide generation.
    assert llm_service.store.agent_scope_state(scope) == (0, 1)


async def test_commit_turn_loop_not_writable_after_recall_degrades_to_cancellation(
    llm_service, patch_provider_builder, monkeypatch,
):
    msg_id = "inflight-race-1"

    class Client:
        async def complete(self, request):
            return LLMResponse(text="late answer", model=request.model)

    def delete_without_bump_then_fail(handle, *_args, **_kwargs):
        with llm_service.store._connect() as conn:
            conn.execute(
                "DELETE FROM conversation_messages WHERE agent_loop_id = ?",
                (handle.loop_id,),
            )
            conn.execute("DELETE FROM agent_loops WHERE loop_id = ?", (handle.loop_id,))
            conn.commit()
        raise LoopNotWritable(f"loop={handle.loop_id} 不存在")

    monkeypatch.setattr(llm_service.store, "commit_turn", delete_without_bump_then_fail)
    patch_provider_builder(lambda _provider: Client())

    result = await llm_service.generate_reply(
        group_id=1001,
        user_id="2002",
        sender_name="tester",
        prompt="hi",
        message_id=msg_id,
        recent_messages=[],
    )

    assert result["reply"] == ""
    assert result.get("images", []) == []
    assert result["cancelled_reason"] == "session_invalidated"


def test_recorder_close_handles_deleted_loop_errors(llm_service):
    store = llm_service.store
    handle, _ = _seed_running_loop(store, "1001", "msg-close-1")
    recorder = TurnRecorder(
        store=store,
        handle=handle,
        config=RecorderConfig(),
        sink=None,
    )

    def raise_not_writable(*_args, **_kwargs):
        raise LoopNotWritable("loop=gone 不存在")

    def raise_gen_mismatch(*_args, **_kwargs):
        raise ScopeGenerationMismatch("generation mismatch")

    original = store.close_loop
    try:
        store.close_loop = raise_not_writable
        recorder.close(LoopStatus.FAILED, "exception")
        store.close_loop = raise_gen_mismatch
        recorder.close(LoopStatus.INTERRUPTED, "scope_generation_mismatch")
    finally:
        store.close_loop = original


async def test_mark_tool_started_recall_cancels_silently(
    llm_service, patch_provider_builder, monkeypatch,
):
    msg_id = "inflight-tool-start-1"

    class Client:
        async def complete(self, request):
            return LLMResponse(
                text="",
                model=request.model,
                tool_calls=[
                    LLMToolCall(id="call-1", name="fake_tool", arguments_json="{}"),
                ],
            )

    called_start = False

    def fail_start(handle, _execution_id):
        nonlocal called_start
        called_start = True
        raise ScopeGenerationMismatch(f"loop={handle.loop_id} superseded")

    monkeypatch.setattr(llm_service.store, "mark_tool_started", fail_start)
    llm_service.tool_registry.register(
        LLMToolSpec(
            name="fake_tool",
            description="fake tool",
            input_schema={"type": "object", "properties": {}},
        ),
        lambda _arguments, _context: "never-run",
    )
    llm_service.config = replace(
        llm_service.config,
        runtime=replace(llm_service.config.runtime, tool_calling_enabled=True),
        tools=replace(llm_service.config.tools, enabled=["fake_tool"], enabled_mode="replace"),
    )
    patch_provider_builder(lambda _provider: Client())

    result = await llm_service.generate_reply(
        group_id=1001,
        user_id="2002",
        sender_name="tester",
        prompt="run tool",
        message_id=msg_id,
        recent_messages=[],
    )

    assert called_start is True
    assert result["reply"] == ""
    assert result.get("images", []) == []
    assert result["cancelled_reason"] == "session_invalidated"


async def test_concurrent_recall_during_tool_wait_is_safe(
    llm_service, patch_provider_builder,
):
    scope = "1001"
    msg_id = "inflight-concurrent-1"
    entered = asyncio.Event()
    release = asyncio.Event()

    class Client:
        async def complete(self, request):
            entered.set()
            await release.wait()
            return LLMResponse(text="too late", model=request.model)

    patch_provider_builder(lambda _provider: Client())
    task = asyncio.create_task(
        llm_service.generate_reply(
            group_id=1001,
            user_id="2002",
            sender_name="tester",
            prompt="hello",
            message_id=msg_id,
            recent_messages=[],
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=3)
    assert llm_service.delete_message_from_context(scope, msg_id) is True
    release.set()
    result = await asyncio.wait_for(task, timeout=3)

    assert result["reply"] == ""
    assert result.get("images", []) == []
    assert result["cancelled_reason"] == "session_invalidated"


async def test_concurrent_group_recall_cancels_only_target_turn(
    llm_service, patch_provider_builder,
):
    scope = "1001"
    llm_service.config = replace(
        llm_service.config,
        runtime=replace(llm_service.config.runtime, group_max_concurrency=3),
    )
    both_entered = asyncio.Event()
    release = asyncio.Event()
    entered_count = 0

    class Client:
        async def complete(self, request):
            nonlocal entered_count
            entered_count += 1
            if entered_count >= 2:
                both_entered.set()
            await release.wait()
            return LLMResponse(
                text=f"reply-for-{request.messages[-1].content}", model=request.model,
            )

    patch_provider_builder(lambda _provider: Client())
    task_a = asyncio.create_task(
        llm_service.generate_reply(
            group_id=1001,
            user_id="2001",
            sender_name="alice",
            prompt="msg-a",
            message_id="mid-a",
            recent_messages=[],
        )
    )
    task_b = asyncio.create_task(
        llm_service.generate_reply(
            group_id=1001,
            user_id="2002",
            sender_name="bob",
            prompt="msg-b",
            message_id="mid-b",
            recent_messages=[],
        )
    )
    await asyncio.wait_for(both_entered.wait(), timeout=3)
    assert llm_service.delete_message_from_context(scope, "mid-a") is True
    release.set()
    result_a, result_b = await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=3)

    assert result_a["reply"] == ""
    assert result_a.get("images", []) == []
    assert result_a["cancelled_reason"] == "session_invalidated"

    assert "reply-for-" in result_b["reply"]
    assert "cancelled_reason" not in result_b
    # Member B's post-commit delivery fence must remain valid for send_final_reply.
    llm_service.assert_reply_current(result_b["delivery_fence"])
    assert llm_service.store.agent_scope_state(scope)[0] == 0


async def test_pre_begin_loop_recall_cancels_without_persisting_or_calling_llm(
    llm_service, patch_provider_builder,
):
    scope = "1001"
    provider_calls = 0

    class Client:
        async def complete(self, request):
            nonlocal provider_calls
            provider_calls += 1
            return LLMResponse(text="should not run", model=request.model)

    patch_provider_builder(lambda _provider: Client())
    # Recall happens before generate_reply enters _scope_gate / _begin_agent_recorder.
    assert llm_service.delete_message_from_context(scope, "pre-mid-1") is False
    result = await llm_service.generate_reply(
        group_id=1001,
        user_id="2002",
        sender_name="alice",
        prompt="early recalled",
        message_id="pre-mid-1",
        recent_messages=[],
    )

    assert result["reply"] == ""
    assert result.get("images", []) == []
    assert result["cancelled_reason"] == "session_invalidated"
    assert provider_calls == 0
    assert llm_service.store.conversation_rows_by_message_id(scope, "pre-mid-1") == []


async def test_web_admin_delete_conversation_row_single_revision_and_retry(
    llm_service, monkeypatch,
):
    from quickquip.adapters.nonebot import web_admin_actions
    from quickquip.app.web.action_queue import WebAdminAction

    scope = "10001"
    handle, anchor = _seed_running_loop(llm_service.store, scope, "web-msg-1")
    assert llm_service.store.agent_scope_state(scope) == (0, 0)

    attempts = 0
    real_mutate = llm_service.store.mutate_history

    def flaky_mutate(scope_key: str, expected_revision: int, mutation: str):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise StaleRevision("transient concurrent edit")
        return real_mutate(scope_key, expected_revision, mutation)

    monkeypatch.setattr(web_admin_actions, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(web_admin_actions, "get_llm_service", lambda: llm_service)
    monkeypatch.setattr(llm_service.store, "mutate_history", flaky_mutate)

    action = WebAdminAction(
        id="act-1",
        action_type="delete_conversation_row",
        payload={"scope_key": scope, "row_id": anchor},
        status="pending",
        created_at="2026-12-24T00:00:00+00:00",
        updated_at="2026-12-24T00:00:00+00:00",
    )
    resp = await web_admin_actions._execute_runtime_action(action)
    assert resp == {"deleted": True}
    assert attempts == 2
    assert llm_service.store.loop_exists(handle.loop_id) is False
    # Revision increments by exactly +1 and scope-wide generation stays unchanged.
    assert llm_service.store.agent_scope_state(scope) == (0, 1)
