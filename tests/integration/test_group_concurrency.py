"""Exercise admission, published history and QQ delivery through the chat entry points."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

from quickquip.adapters.nonebot._llm_reply import (
    build_llm_reply_message,
    make_matcher_sink,
    record_final_receipt,
    send_final_reply,
)
from quickquip.common.recent_message_buffer import RecentMessageBuffer
from quickquip.llm.agent_records import LoopStatus, TriggerKind
from quickquip.llm.provider import LLMProviderError, LLMResponse
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts.agent_records import LoopNotWritable, UserTriggerPayload
from quickquip.llm.tools import LLMToolCall
from tests.unit.llm.skills.conftest import write_skill

SCOPE = "1001"
CHUNKED = "\n\n".join(letter * 120 for letter in "abc")


@dataclass
class Turn:
    label: str
    user: str | None
    quote: str
    invoked: asyncio.Event = field(default_factory=asyncio.Event)
    requests: asyncio.Queue = field(default_factory=asyncio.Queue)
    responses: asyncio.Queue = field(default_factory=asyncio.Queue)
    received: list[tuple[str | None, str, str]] = field(default_factory=list)
    task: asyncio.Task | None = None

    @property
    def question(self):
        return f"Question [{self.label}]"

    @property
    def answer(self):
        return f"Answer [{self.label}]"

    async def next_request(self):
        return await asyncio.wait_for(self.requests.get(), 5)

    def respond(self, text=None, *, call=None):
        self.responses.put_nowait((self.answer if text is None else text, call))

    async def result(self):
        return await asyncio.wait_for(self.task, 5)


class Chat:
    def __init__(self, service, patch_provider_builder):
        self.service = service
        self.turns: list[Turn] = []
        self.sends = []
        patch_provider_builder(lambda _provider: self)

    async def complete(self, request):
        prompt = next(message.content for message in reversed(request.messages)
                      if message.role == "user")
        turn = next(turn for turn in self.turns if turn.question in prompt)
        turn.requests.put_nowait(request)
        text, call = await turn.responses.get()
        if isinstance(text, BaseException):
            raise text
        return LLMResponse(
            text=text, model=request.model, tool_calls=[call] if call else [],
            finish_reason="tool_calls" if call else "stop",
        )

    async def start(self, label, user, kind=None, *, private=False, before_send=None):
        turn = Turn(label, user, str(4000 + len(self.turns)))
        self.turns.append(turn)
        scope = f"private:{user}" if private else SCOPE

        async def send(message):
            if before_send is not None:
                await before_send(message)
            quote = next((str(part.data["id"]) for part in message if part.type == "reply"), None)
            sent_id = str(6000 + len(self.sends))
            entry = (quote, message.extract_plain_text(), sent_id)
            self.sends.append((label, *entry))
            turn.received.append(entry)
            return {"message_id": sent_id}

        sink = make_matcher_sink(
            SimpleNamespace(send=send), Message, MessageSegment, scope_key=scope,
            interval_ms=0, reply_to_message_id=None if private else turn.quote,
        )

        async def run():
            turn.invoked.set()
            options = dict(
                user_id=user, sender_name=f"Member {user}", prompt=turn.question,
                trigger_kind=kind, message_id=turn.quote, delivery_sink=sink,
            )
            if private:
                result = await self.service.generate_private_reply(**options)
            else:
                result = await self.service.generate_reply(group_id=SCOPE, **options)
            if result["reply"]:
                response = await send_final_reply(
                    self.service, result, scope_key=scope, send=send,
                    message=build_llm_reply_message(result, Message, MessageSegment),
                    Message=Message, MessageSegment=MessageSegment,
                    reply_to_message_id=None if private else turn.quote,
                )
                if response:
                    record_final_receipt(self.service, result, response["message_id"])
            return result

        turn.task = asyncio.create_task(run())
        await turn.invoked.wait()
        return turn

    def history(self, scope=SCOPE):
        return self.service.store.published_history(scope)

    async def assert_reply(self, turn, *, text=None, scope=SCOPE):
        text = turn.answer if text is None else text
        result = await turn.result()
        quote = None if scope.startswith("private:") else turn.quote
        assert len(turn.received) == 1
        assert turn.received[0][:2] == (quote, text)
        sent_id = turn.received[0][2]
        [row] = self.service.store.conversation_rows_by_message_id(scope, sent_id)
        assert (row["id"], row["role"]) == (result["assistant_row_id"], "assistant")
        [message] = [item for item in self.history(scope) if item["id"] == row["id"]]
        assert message["content"] == text
        return result


@pytest.fixture
async def chat(llm_service, patch_provider_builder, monkeypatch):
    monkeypatch.setattr(llm_service.config.runtime, "reply_send_interval_ms", 0)
    harness = Chat(llm_service, patch_provider_builder)
    yield harness
    active = [turn.task for turn in harness.turns if turn.task and not turn.task.done()]
    for task in active:
        task.cancel()
    await asyncio.gather(*active, return_exceptions=True)


def history_prefix(request):
    return [(message.role, message.content) for message in request.messages[:-1]]


def assert_history(request, *turns):
    prefix = history_prefix(request)
    assert [role for role, _ in prefix] == ["user", "assistant"] * len(turns)
    for index, turn in enumerate(turns):
        assert turn.question in prefix[index * 2][1]
        assert prefix[index * 2 + 1] == ("assistant", turn.answer)
    return prefix


async def test_faster_loop_appends_first_and_slow_loop_extends_the_frozen_prefix(chat):
    a = await chat.start("A", "member-a")
    assert_history(await a.next_request())
    b = await chat.start("B", "member-b")
    assert_history(await b.next_request())
    b.respond()
    await chat.assert_reply(b)

    c = await chat.start("C", "member-c")
    after_b = await c.next_request()
    prefix = assert_history(after_b, b)
    a.respond()
    await chat.assert_reply(a)

    d = await chat.start("D", "member-d")
    after_a = await d.next_request()
    assert assert_history(after_a, b, a)[:len(prefix)] == prefix
    assert after_a.epoch_id == after_b.epoch_id
    assert after_a.system_prompt == after_b.system_prompt
    for turn in (c, d):
        turn.respond()
        await chat.assert_reply(turn)
    assert [entry[0] for entry in chat.sends] == ["B", "A", "C", "D"]
    assert [row["content"] for row in chat.history()] == [
        item for turn in (b, a, c, d) for item in (turn.question, turn.answer)
    ]


@pytest.mark.parametrize("same_user", [False, True], ids=["fourth-in-group", "per-user-queue"])
async def test_group_capacity_and_user_queue(chat, same_user):
    a = await chat.start("A", "member-a")
    assert_history(await a.next_request())
    a2 = await chat.start("A2", a.user) if same_user else None
    b = await chat.start("B", "member-b")
    c = await chat.start("C", "member-c")
    assert_history(await b.next_request())
    assert_history(await c.next_request())
    d = await chat.start("D", "member-d")
    assert d.requests.empty()
    if a2 is not None:
        assert a2.requests.empty()

    a.respond()
    await chat.assert_reply(a)
    # A2 becomes eligible after A closes, behind D which was already in the group queue.
    first_prefix = assert_history(await d.next_request(), a)
    if a2 is not None:
        assert a2.requests.empty()
    b.respond()
    await chat.assert_reply(b)
    if a2 is not None:
        assert assert_history(await a2.next_request(), a, b)[:2] == first_prefix
    for turn in (c, d, a2):
        if turn is not None:
            turn.respond()
            await chat.assert_reply(turn)
    after = await chat.start("After", "member-e")
    expected = [a, b, c, d] + ([a2] if a2 else [])
    assert assert_history(await after.next_request(), *expected)[:2] == first_prefix
    after.respond()
    await chat.assert_reply(after)


async def test_passive_reservation_priority_and_queue_expiry(chat, monkeypatch):
    from quickquip.llm import service as service_module

    p = await chat.start("Passive", "member-p", TriggerKind.GROUP_PASSIVE)
    assert_history(await p.next_request())
    p2 = await chat.start("Waiting passive", "member-q", TriggerKind.BOREDOM)
    assert p2.requests.empty()
    b = await chat.start("B", "member-b")
    c = await chat.start("C", "member-c")
    assert_history(await b.next_request())
    assert_history(await c.next_request())
    scheduled = await chat.start("Scheduled", None, TriggerKind.SCHEDULED_LLM)
    explicit = await chat.start("Explicit", "member-d")
    assert scheduled.requests.empty() and explicit.requests.empty()

    monkeypatch.setattr(service_module, "PASSIVE_TRIGGER_QUEUE_PATIENCE_S", 0.01)
    expired = await chat.start("Expired", "member-e", TriggerKind.GROUP_PASSIVE)
    result = await expired.result()
    assert result["cancelled_reason"] == "queue_patience_exceeded"
    assert expired.requests.empty() and expired.received == []

    p.respond()
    await chat.assert_reply(p)
    prefix = assert_history(await explicit.next_request(), p)
    assert p2.requests.empty() and scheduled.requests.empty()
    for turn in (b, c, explicit):
        turn.respond()
        await chat.assert_reply(turn)
        if turn is b:
            assert assert_history(await scheduled.next_request(), p, b)[:2] == prefix
    assert assert_history(await p2.next_request(), p, b, c, explicit)[:2] == prefix
    for turn in (p2, scheduled):
        turn.respond()
        await chat.assert_reply(turn)
    assert [row["content"] for row in chat.history() if row["role"] == "user"] == [
        turn.question for turn in (p, b, c, explicit, p2, scheduled)
    ]


@pytest.mark.parametrize("limit", [1, 3])
async def test_explicit_preempts_passive_and_waits_for_cleanup(
    chat, patch_provider_builder, monkeypatch, limit,
):
    monkeypatch.setattr(chat.service.config.runtime, "group_max_concurrency", limit)
    cancelling = asyncio.Event()
    cleanup = asyncio.Event()

    async def complete(request):
        try:
            return await chat.complete(request)
        except asyncio.CancelledError:
            cancelling.set()
            await cleanup.wait()
            raise

    patch_provider_builder(lambda _provider: SimpleNamespace(complete=complete))
    passive = await chat.start("Passive", "member-p", TriggerKind.GROUP_PASSIVE)
    assert_history(await passive.next_request())
    explicit = await chat.start("Explicit", passive.user if limit == 3 else "other")
    await asyncio.wait_for(cancelling.wait(), 5)
    assert explicit.requests.empty()
    cleanup.set()
    result = await passive.result()
    assert result["cancelled_reason"] == "passive_preempted"
    assert passive.received == []
    assert_history(await explicit.next_request())
    explicit.respond()
    await chat.assert_reply(explicit)
    after = await chat.start("After", "observer")
    assert_history(await after.next_request(), explicit)
    after.respond()
    await chat.assert_reply(after)


async def test_private_scope_serializes_at_group_capacity(chat):
    chat.service.start_private_session(2002)
    a = await chat.start("Private A", "2002", private=True)
    assert_history(await a.next_request())
    b = await chat.start("Private B", "2002", private=True)
    assert b.requests.empty()
    a.respond()
    await chat.assert_reply(a, scope="private:2002")
    assert_history(await b.next_request(), a)
    b.respond()
    await chat.assert_reply(b, scope="private:2002")
    assert chat.history() == []


async def test_open_anchor_and_turn_survive_trim_and_record_retention(chat, monkeypatch):
    service = chat.service
    monkeypatch.setattr(service.config.runtime, "agent_record_max_loops_per_scope", 2)
    service.set_chat_history_limit(SCOPE, 4)
    service.set_chat_agent_delivery_enabled(SCOPE, True, domain="intermediate")
    a = await chat.start("A", "member-a")
    assert_history(await a.next_request())
    a.respond("Working on A", call=LLMToolCall("identity-a", "get_identity", '{"query":"2002"}'))
    await a.next_request()
    [(quote, text, sent_id)] = a.received
    assert (quote, text) == (a.quote, "Working on A")
    [anchor] = service.store.conversation_rows_by_message_id(SCOPE, a.quote)
    [intermediate] = service.store.conversation_rows_by_message_id(SCOPE, sent_id)

    with service.store._connect() as conn:
        conn.executemany(
            "INSERT INTO conversation_messages (group_id,role,content,created_at) "
            "VALUES (?, 'user', ?, '2026-01-01')",
            [(SCOPE, f"Older ambient row {i}") for i in range(2050)],
        )
    service.store.crop_conversation_messages(SCOPE, floor_id=None, keep_last=2048)
    assert service.store.count_conversation_messages(SCOPE) == 2050
    b, c, d = [await chat.start(label, f"member-{label}") for label in ("B", "C", "D")]
    await b.next_request()
    await c.next_request()
    b.respond()
    await chat.assert_reply(b)
    await d.next_request()
    for turn in (c, d):
        turn.respond()
        await chat.assert_reply(turn)
    assert service.store.conversation_rows_by_message_id(SCOPE, a.quote) == [anchor]
    assert service.store.conversation_rows_by_message_id(SCOPE, sent_id) == [intermediate]
    assert all(row["agent_loop_id"] != anchor["agent_loop_id"] for row in chat.history())

    a.respond()
    result = await a.result()
    assert a.received[-1][:2] == (a.quote, a.answer)
    [assistant] = service.store.conversation_rows_by_message_id(SCOPE, a.received[-1][2])
    assert assistant["id"] == result["assistant_row_id"]
    assert [loop.user_row["content"] for loop in service.store.load_closed_loops(SCOPE)] == [
        d.question, a.question,
    ]
    assert service.store.count_conversation_messages(SCOPE) <= 2048
    # Restore an unrestricted window so both retained units can be inspected.
    service.reset_chat_history_limit(SCOPE)
    after = await chat.start("After trim", "observer")
    prefix = history_prefix(await after.next_request())
    assert d.question in str(prefix) and a.question in str(prefix)
    assert prefix.index(("assistant", d.answer)) < prefix.index(("assistant", a.answer))
    after.respond()
    await chat.assert_reply(after)


async def test_turn_batches_and_fallback_final_share_one_lock_and_exact_receipt(chat, monkeypatch):
    service = chat.service
    service.set_chat_agent_delivery_enabled(SCOPE, True, domain="final")
    monkeypatch.setattr(service.config.runtime, "reply_split_threshold_chars", 120)
    monkeypatch.setattr(service.config.runtime, "reply_chunk_max_chars", 125)
    first_send = asyncio.Event()
    release_send = asyncio.Event()

    async def block_first(_message):
        first_send.set()
        await release_send.wait()

    a = await chat.start("A", "member-a", before_send=block_first)
    assert_history(await a.next_request())
    a.respond(CHUNKED)
    await asyncio.wait_for(first_send.wait(), 5)
    b = await chat.start("B", "member-b")
    assert_history(await b.next_request())
    b.respond(CHUNKED.replace("a", "d"))
    original_begin = service.store.begin_loop

    def begin(scope, generation, trigger, user, **kwargs):
        if user.content in {"Question [Fallback]", "Question [Unrecorded]"}:
            raise LoopNotWritable("synthetic recorder error")
        return original_begin(scope, generation, trigger, user, **kwargs)

    monkeypatch.setattr(service.store, "begin_loop", begin)
    f = await chat.start("Fallback", "member-c")
    assert_history(await f.next_request())
    f.respond()
    release_send.set()
    for turn, chars in ((a, "abc"), (b, "dbc")):
        result = await turn.result()
        assert [(quote, text) for quote, text, _ in turn.received] == [
            (turn.quote if i == 0 else None, letter * 120) for i, letter in enumerate(chars)
        ]
        with service.store._connect() as conn:
            rows = conn.execute("""
                SELECT t.message_row_id, attempt.qq_message_id
                FROM agent_delivery_attempts attempt
                JOIN agent_deliveries d USING (delivery_id)
                JOIN agent_turns t USING (turn_id)
                WHERE t.message_row_id = ? ORDER BY d.chunk_index
            """, (result["assistant_row_id"],)).fetchall()
        assert [tuple(row) for row in rows] == [
            (result["assistant_row_id"], sent_id) for _, _, sent_id in turn.received
        ]
    await chat.assert_reply(f)
    assert [label for label, *_ in chat.sends] == ["A"] * 3 + ["B"] * 3 + ["Fallback"]

    service.set_chat_agent_delivery_enabled(SCOPE, False, domain="final")
    first_send.clear()
    release_send.clear()
    second_persisted = asyncio.Event()
    append_reply = service.store.append_session_reply

    def append(*args, **kwargs):
        row = append_reply(*args, **kwargs)
        if kwargs["assistant_text"] is None:
            second_persisted.set()
        return row

    monkeypatch.setattr(service.store, "append_session_reply", append)
    f1 = await chat.start("Unrecorded", "member-u", before_send=block_first)
    before_fallback = await f1.next_request()
    assert [role for role, _ in history_prefix(before_fallback)] == ["user", "assistant"] * 3
    published = history_prefix(before_fallback)
    assert f.question in published[0][1]
    assert a.question in published[2][1]
    assert b.question in published[4][1]
    f1.respond()
    await asyncio.wait_for(first_send.wait(), 5)
    f2 = await chat.start("Recorded", "member-v")
    await f2.next_request()
    f2.respond()
    await asyncio.wait_for(second_persisted.wait(), 5)
    release_send.set()
    await chat.assert_reply(f1)
    await chat.assert_reply(f2)
    assert service._scope_gate.bypassed_count == 2
    assert service.delete_message_from_context(SCOPE, f1.received[0][2])
    assert service.store.conversation_rows_by_message_id(SCOPE, f1.received[0][2]) == []
    assert service.store.conversation_rows_by_message_id(SCOPE, f2.received[0][2])[0]["id"] == (
        await f2.result()
    )["assistant_row_id"]
    after = await chat.start("After recall", "observer")
    history = str(history_prefix(await after.next_request()))
    assert f1.answer not in history and f2.answer in history
    assert history.index(a.question) < history.index(b.question) < history.index(f2.question)
    after.respond()
    await chat.assert_reply(after)


@pytest.mark.parametrize("change", ["reset", "model", "persona"])
async def test_switch_during_turn_keeps_confirmed_receipt_and_stops_later_chunks(
    chat, monkeypatch, change,
):
    service = chat.service
    service.config.personas["other"] = replace(
        service.config.personas["default"], id="other", system_prompt="Alternate persona",
    )
    service.set_chat_agent_delivery_enabled(SCOPE, True, domain="final")
    monkeypatch.setattr(service.config.runtime, "reply_split_threshold_chars", 120)
    monkeypatch.setattr(service.config.runtime, "reply_chunk_max_chars", 125)
    first_send = asyncio.Event()
    release_send = asyncio.Event()

    async def block_first(_message):
        first_send.set()
        await release_send.wait()

    stale = await chat.start("Old", "member-a", before_send=block_first)
    assert_history(await stale.next_request())
    stale.respond(CHUNKED)
    await asyncio.wait_for(first_send.wait(), 5)
    if change == "reset":
        service.clear_group_context(SCOPE)
    elif change == "model":
        service.set_group_model(SCOPE, "openai-main", "gpt-alt")
    else:
        service.set_group_persona(SCOPE, "other")
    release_send.set()

    assert (await stale.result())["cancelled_reason"] == "session_invalidated"
    [(quote, text, sent_id)] = stale.received
    assert (quote, text) == (stale.quote, "a" * 120)
    receipt = service.store.lookup_delivery(SCOPE, sent_id)
    assert receipt["status"] == "sent"
    if change == "reset":
        assert chat.history() == []
    else:
        [row] = service.store.conversation_rows_by_message_id(SCOPE, sent_id)
        assert row["id"] == service.store.load_closed_loops(SCOPE)[0].turns[0].message_row_id

    after = await chat.start("After switch", "member-b")
    request = await after.next_request()
    assert request.model == ("gpt-alt" if change == "model" else "gpt-test")
    if change == "persona":
        assert "Alternate persona" in request.system_prompt
    if change == "reset":
        assert_history(request)
    after.respond()
    await chat.assert_reply(after)


async def test_queued_requests_use_live_capacity_and_latest_model(chat, monkeypatch):
    service = chat.service
    monkeypatch.setattr(service.config.runtime, "group_max_concurrency", 1)
    a = await chat.start("Old model", "member-a")
    assert (await a.next_request()).model == "gpt-test"
    b = await chat.start("New model", "member-b")
    assert b.requests.empty()
    service.set_group_model(SCOPE, "openai-main", "gpt-alt")
    service.config = replace(
        service.config, runtime=replace(service.config.runtime, group_max_concurrency=3),
    )
    new_request = await b.next_request()
    assert_history(new_request)
    assert new_request.model == "gpt-alt"
    a.respond()
    assert (await a.result())["cancelled_reason"] == "session_invalidated"
    assert a.received == []
    b.respond()
    await chat.assert_reply(b)


async def test_restart_recovers_two_open_loops_and_private_archive_preserves_sequence(chat):
    service = chat.service
    store = service.store
    for role in ("first", "second"):
        store.begin_loop(SCOPE, 0, TriggerKind.GROUP_DIRECT, UserTriggerPayload(
            user_id=role, sender_name=role, canonical_name="", content=f"Crash {role}",
            raw_content=f"Crash {role}", message_id=None,
        ))
    assert chat.history() == []
    reopened = LLMStore(store.path)
    assert len(reopened.recover_unfinished_loops().closed_loops) == 2
    recovered = reopened.load_closed_loops(SCOPE)
    assert all(loop.status == LoopStatus.INTERRUPTED for loop in recovered)
    assert recovered[0].commit_seq < recovered[1].commit_seq
    assert reopened.recover_unfinished_loops().closed_loops == ()

    g = await chat.start("After crash", "member-g")
    assert_history(await g.next_request())
    g.respond()
    await chat.assert_reply(g)

    service.start_private_session(2002)
    a = await chat.start("Private history", "2002", private=True)
    assert_history(await a.next_request())
    a.respond()
    await chat.assert_reply(a, scope="private:2002")
    [original] = store.load_closed_loops("private:2002")
    archive = service.end_private_session(2002, save=True)["archive_number"]
    [archived] = store.load_closed_loops(f"archive:2002:{archive}")
    assert archived.commit_seq == original.commit_seq
    assert service.resume_private_session(2002, archive)["archive_number"] == archive
    [restored] = store.load_closed_loops("private:2002")
    assert restored.commit_seq == original.commit_seq
    b = await chat.start("After restore", "2002", private=True)
    assert_history(await b.next_request(), a)
    b.respond()
    await chat.assert_reply(b, scope="private:2002")
    assert store.load_closed_loops("private:2002")[-1].commit_seq > original.commit_seq


async def test_ambient_snapshot_advances_only_to_the_entry_watermark(chat, monkeypatch):
    service = chat.service
    buffer = RecentMessageBuffer()
    service.bind_recent_message_buffer(buffer)
    monkeypatch.setattr(service.config.runtime, "recent_context_floor_seconds", 0)
    monkeypatch.setattr("quickquip.common.recent_message_buffer.time", lambda: 1000.0)
    buffer.add_message(SCOPE, "member-x", "X", "", "Ambient one", now_ts=990)
    a = await chat.start("A", "member-a")
    assert "Ambient one" in (await a.next_request()).messages[-1].content
    buffer.add_message(SCOPE, "member-x", "X", "", "Ambient two", now_ts=990)
    b = await chat.start("B", "member-b")
    b_prompt = (await b.next_request()).messages[-1].content
    assert "Ambient one" in b_prompt and "Ambient two" in b_prompt
    buffer.add_message(SCOPE, "member-x", "X", "", "Ambient three", now_ts=990)
    for turn in (b, a):
        turn.respond()
        await chat.assert_reply(turn)
    c = await chat.start("C", "member-c")
    request = await c.next_request()
    assert_history(request, b, a)
    assert "Ambient three" in request.messages[-1].content
    assert "Ambient one" not in request.messages[-1].content
    assert "Ambient two" not in request.messages[-1].content
    c.respond()
    await chat.assert_reply(c)


async def test_moderation_retry_preserves_committed_watermark_after_sibling_closes(chat):
    buffer = RecentMessageBuffer()
    chat.service.bind_recent_message_buffer(buffer)
    buffer.add_message(SCOPE, "member-x", "X", "", "Ambient snapshot", message_id="scene")
    a = await chat.start("A", "member-a")
    first = await a.next_request()
    assert "Ambient snapshot" in first.messages[-1].content
    b = await chat.start("B", "member-b")
    assert_history(await b.next_request())
    b.respond()
    await chat.assert_reply(b)
    c = await chat.start("C", "member-c")
    shared = await c.next_request()
    prefix = assert_history(shared, b)

    a.respond(LLMProviderError(
        'HTTP 403 {"error":{"code":"request_rejected"}}', status_code=403, http_reject=True,
    ))
    retry = await a.next_request()
    assert_history(retry)
    assert retry.epoch_id == first.epoch_id
    assert "Ambient snapshot" not in retry.messages[-1].content
    a.respond()
    await chat.assert_reply(a)
    d = await chat.start("D", "member-d")
    next_request = await d.next_request()
    assert assert_history(next_request, b, a)[:2] == prefix
    assert next_request.epoch_id == shared.epoch_id
    for turn in (c, d):
        turn.respond()
        await chat.assert_reply(turn)


async def test_skill_activation_checks_each_loops_visible_tool_output(chat, tmp_path, monkeypatch):
    from quickquip.llm.skills import catalog as skill_catalog

    service = chat.service
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "Example skill", body="The complete skill body.\n")
    monkeypatch.setattr(skill_catalog, "SKILLS_DIR", catalog)
    monkeypatch.setattr(service.config.skills, "catalog_dir", "skills")

    async def activate(turn, call_id):
        turn.respond("", call=LLMToolCall(call_id, "activate_skill", '{"name":"demo"}'))
        return await turn.next_request()

    a = await chat.start("A", "member-a")
    assert_history(await a.next_request())
    a_tool = await activate(a, "activate-a")
    assert "The complete skill body." in a_tool.messages[-1].content
    b = await chat.start("B", "member-b")
    assert_history(await b.next_request())
    b_tool = await activate(b, "activate-b")
    assert "The complete skill body." in b_tool.messages[-1].content

    b.respond()
    await chat.assert_reply(b)
    c = await chat.start("C", "member-c")
    after_b = await c.next_request()
    prefix = history_prefix(after_b)
    assert any("The complete skill body." in content for _, content in prefix)
    c_tool = await activate(c, "activate-c")
    assert 'status="already-active"' in c_tool.messages[-1].content
    a.respond()
    await chat.assert_reply(a)
    d = await chat.start("D", "member-d")
    assert history_prefix(await d.next_request())[:len(prefix)] == prefix
    for turn in (c, d):
        turn.respond()
        await chat.assert_reply(turn)
