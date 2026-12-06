"""Unit tests for cross-turn built-in web search summary persistence and replay."""
from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest

from quickquip.llm.agent_records import (
    LoopStatus,
    NativeOmissionReason,
    ResultRetention,
    TextPolicy,
    TriggerKind,
    TurnOutputStatus,
    TurnResponseRecord,
)
from quickquip.llm.config import ProviderConfig
from quickquip.llm.epoch_history import select_history
from quickquip.llm.history_projection import (
    _project_loop_archive_bounded,
    project_loops,
    project_loops_with_budget,
)
from quickquip.llm.history_safety import prepare_safe_history
from quickquip.llm.provider.base import (
    LLMRequest,
    LLMResponse,
    LLMWebSearchReport,
    LLMWebSearchSource,
)
from quickquip.llm.provider.claude import ClaudeProviderClient
from quickquip.llm.provider.gemini import GeminiProviderClient
from quickquip.llm.provider.openai_responses.request import build_responses_payload
from quickquip.llm.provider.openai_responses.web_search import search_report
from quickquip.llm.provider.owner import build_response_owner
from quickquip.llm.search_summary import (
    MAX_SEARCH_SUMMARY_BYTES,
    MAX_SEARCH_SUMMARY_QUERIES,
    MAX_SEARCH_SUMMARY_SOURCES,
    MAX_SEARCH_SUMMARY_URL_CHARS,
    build_search_summary,
    format_search_summary_line,
    validate_search_summary,
)
from quickquip.llm.service_parts.agent_runtime import RecorderConfig, TurnRecorder
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts.agent_records import UserTriggerPayload
from quickquip.llm.tools import LLMConversationMessage, LLMToolCall, LLMToolResult
from tests.fixtures.sensitive_filter import make_sensitive_filter


def _make_report(
    queries: list[str] | None = None,
    sources: list[tuple[str, str]] | None = None,
) -> LLMWebSearchReport:
    return LLMWebSearchReport(
        queries=queries or [],
        sources=[LLMWebSearchSource(title=t, url=u) for t, u in (sources or [])],
        link_urls=True,
        raw_metadata={"encrypted_content": "SHOULD_NEVER_PERSIST"},
    )


def _claude_provider() -> ProviderConfig:
    return ProviderConfig(
        id="claude-main",
        protocol="claude",
        client_fingerprint="legacy-claude",
        base_url="https://api.anthropic.com/v1",
        api_key_env="CLAUDE_KEY",
        default_model="claude-sonnet-5-5",
        models=["claude-sonnet-5-5"],
        builtin_search=True,
    )


def _gemini_provider() -> ProviderConfig:
    return ProviderConfig(
        id="gemini-main",
        protocol="gemini",
        client_fingerprint="none",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key_env="GEMINI_KEY",
        default_model="gemini-3-flash",
        models=["gemini-3-flash"],
        builtin_search=True,
    )


def _responses_provider() -> ProviderConfig:
    return ProviderConfig(
        id="resp-main",
        protocol="openai_responses",
        client_fingerprint="none",
        responses_profile="codex-relay-hosted-tools",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_KEY",
        default_model="gpt-6.2-sol",
        models=["gpt-6.2-sol"],
        builtin_search=True,
    )


def _begin_loop(store: LLMStore, scope: str = "group:1", content: str = "查一下版本"):
    return store.begin_loop(
        scope,
        0,
        TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(
            user_id="10001",
            sender_name="tester",
            canonical_name="tester",
            content=content,
            message_id="msg-1",
        ),
    )


def test_build_and_validate_search_summary_bounds_and_dedup():
    report = _make_report(
        queries=["  q1\nline  ", "q1", *[f"q{i}" for i in range(2, 15)]],
        sources=[
            ("", "https://example.com/a"),
            ("Title A", "https://example.com/a"),  # backfill title on dup URL
            ("Overlong URL", "https://example.com/" + "x" * (MAX_SEARCH_SUMMARY_URL_CHARS + 10)),
            ("Bad scheme", "ftp://example.com/bad"),
            *[(f"Title {i}", f"https://example.com/{i}") for i in range(15)],
        ],
    )
    summary = build_search_summary(report)
    assert summary is not None
    validate_search_summary(summary)
    assert summary["version"] == 1
    assert len(summary["queries"]) == MAX_SEARCH_SUMMARY_QUERIES
    assert summary["queries"][0] == "q1 line"
    assert len(summary["sources"]) == MAX_SEARCH_SUMMARY_SOURCES
    assert summary["sources"][0] == {"title": "Title A", "url": "https://example.com/a"}
    assert all(len(s["url"]) <= MAX_SEARCH_SUMMARY_URL_CHARS for s in summary["sources"])
    assert "SHOULD_NEVER_PERSIST" not in str(summary)

    # Query-only without sources is valid
    q_only = build_search_summary(_make_report(queries=["only query"]))
    assert q_only == {"version": 1, "queries": ["only query"], "sources": []}
    validate_search_summary(q_only)

    # Empty title with valid URL is valid
    u_only = build_search_summary(_make_report(sources=[("", "https://example.com/bare")]))
    assert u_only == {
        "version": 1,
        "queries": [],
        "sources": [{"title": "", "url": "https://example.com/bare"}],
    }
    validate_search_summary(u_only)

    # Byte ceiling drops trailing sources wholesale rather than slicing URLs
    big_report = _make_report(
        queries=["q" * 180 for _ in range(8)],
        sources=[(f"T{i}" * 70, f"https://example.com/path/{i}/" + "z" * 350) for i in range(10)],
    )
    bounded = build_search_summary(big_report)
    assert bounded is not None
    validate_search_summary(bounded)
    import json

    raw_bytes = len(json.dumps(bounded, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert raw_bytes <= MAX_SEARCH_SUMMARY_BYTES
    assert all(s["url"].endswith("z" * 350) for s in bounded["sources"])

    # Whitelist validation rejects extra top-level or source keys (e.g. encrypted_content)
    with pytest.raises(ValueError):
        validate_search_summary({**q_only, "encrypted_content": "SECRET"})
    with pytest.raises(ValueError):
        validate_search_summary(
            {
                "version": 1,
                "queries": [],
                "sources": [{"title": "A", "url": "https://example.com/a", "snippet": "nope"}],
            }
        )


def test_openai_responses_search_report_preserves_action_source_titles():
    items = [
        {
            "type": "web_search_call",
            "id": "ws_1",
            "status": "completed",
            "action": {
                "type": "search",
                "queries": ["sqlite changelog"],
                "sources": [
                    {
                        "type": "url",
                        "url": "https://sqlite.org/changes.html",
                        "title": "SQLite Changes",
                    },
                    {"type": "url", "url": "https://sqlite.org/news.html"},
                ],
            },
        },
        {
            "type": "message",
            "content": [
                {
                    "type": "output_text",
                    "text": "See SQLite news.",
                    "annotations": [
                        {
                            "type": "url_citation",
                            "url": "https://sqlite.org/changes.html",
                            "title": "",
                        },
                        {
                            "type": "url_citation",
                            "url": "https://sqlite.org/news.html",
                            "title": "SQLite News",
                        },
                    ],
                }
            ],
        },
    ]
    report = search_report(items)
    assert report is not None
    assert [(s.title, s.url) for s in report.sources] == [
        ("SQLite Changes", "https://sqlite.org/changes.html"),
        ("SQLite News", "https://sqlite.org/news.html"),
    ]


def test_schema_v6_migration_from_v5_and_rollback_recall_cleanup(tmp_path: Path):
    db_path = tmp_path / "llm.db"
    initial = LLMStore(db_path)
    # Pre-populate a legacy turn before simulating a real v5 schema (without search_summary_json)
    legacy_handle = _begin_loop(initial, scope="group:legacy", content="v5 旧问句")
    initial.commit_turn(
        legacy_handle,
        TurnResponseRecord(
            text="普通历史回复",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="end_turn",
            search_summary=None,
        ),
        [],
        [],
    )
    initial.close_loop(legacy_handle, LoopStatus.COMPLETED, None)

    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS clear_search_summary_on_recall_cleanup")
        conn.execute("ALTER TABLE agent_turns DROP COLUMN search_summary_json")
        conn.execute("DELETE FROM agent_schema_migrations WHERE version = 6")
        cols_v5 = {row[1] for row in conn.execute("PRAGMA table_info(agent_turns)")}
        assert "search_summary_json" not in cols_v5
        conn.commit()

    # Reopening triggers real v5 -> v6 ADD COLUMN migration and is idempotent
    reopened = LLMStore(db_path)
    LLMStore(db_path)
    with sqlite3.connect(db_path) as conn:
        versions = {row[0] for row in conn.execute("SELECT version FROM agent_schema_migrations")}
        cols = {row[1] for row in conn.execute("PRAGMA table_info(agent_turns)")}
    assert 6 in versions
    assert "search_summary_json" in cols

    loaded = reopened.load_closed_loops_by_ids("group:legacy", [legacy_handle.loop_id])
    assert loaded[0].turns[0].search_summary is None
    proj = project_loops(loaded, target=None, protocol="claude")
    assert "历史内置搜索记录" not in proj.segments[legacy_handle.loop_id][1].content

    # Simulate v6 write -> rollback to v5 recall_cleanup (which only updates native_omission_reason)
    # -> re-open v6: trigger clears search_summary_json and load guard also blocks stale replay
    h_rb = _begin_loop(reopened, scope="group:rb", content="回滚撤回测试")
    reopened.commit_turn(
        h_rb,
        TurnResponseRecord(
            text="带搜索摘要的回复",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="end_turn",
            search_summary={
                "version": 1,
                "queries": ["rollback query"],
                "sources": [{"title": "RB", "url": "https://example.com/rb"}],
            },
        ),
        [],
        [],
    )
    reopened.close_loop(h_rb, LoopStatus.COMPLETED, None)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE agent_turns SET native_omission_reason = 'recall_cleanup' WHERE loop_id = ?",
            (h_rb.loop_id,),
        )
        conn.commit()
    rb_loaded = reopened.load_closed_loops_by_ids("group:rb", [h_rb.loop_id])
    assert rb_loaded[0].turns[0].search_summary is None


@pytest.mark.asyncio
async def test_intermediate_search_turn_replays_across_all_three_serializers(tmp_path: Path):
    """Turn 0 searches (empty text) + external tool; Turn 1 answers without web_search.

    Next user turn must surface Turn 0's queries and sources across Claude,
    Gemini, and OpenAI Responses serializers.
    """
    store = LLMStore(tmp_path / "llm.db")
    handle = _begin_loop(store, content="帮我查 Python 3.13 最新版")
    recorder = TurnRecorder(store=store, handle=handle, config=RecorderConfig(), sink=None)

    claude_cfg = _claude_provider()
    claude_owner = build_response_owner(
        claude_cfg, "https://api.anthropic.com/v1/messages?beta=true", claude_cfg.default_model
    )
    # Turn 0: empty text, built-in search report + external tool call
    turn0_resp = LLMResponse(
        text="",
        model=claude_cfg.default_model,
        tool_calls=[LLMToolCall(id="toolu_1", name="fetch_page", arguments_json='{"url":"https://python.org"}')],
        finish_reason="tool_use",
        native_blocks=[
            {"type": "thinking", "thinking": "查一下", "signature": "sig-0"},
            {"type": "tool_use", "id": "toolu_1", "name": "fetch_page", "input": {"url": "https://python.org"}},
        ],
        owner=claude_owner,
        web_search=_make_report(
            queries=["Python 3.13 latest"],
            sources=[("Python 3.13.18", "https://www.python.org/downloads/release/python-31318/")],
        ),
    )
    exec_ids = recorder.on_turn(
        turn0_resp,
        declared_calls=turn0_resp.tool_calls,
        executable_calls=turn0_resp.tool_calls,
        has_more_rounds=True,
    )
    await recorder.deliver_turn()
    recorder.on_tool_started(exec_ids["toolu_1"])
    recorder.on_tool_finished(
        exec_ids["toolu_1"],
        LLMToolResult(call_id="toolu_1", name="fetch_page", content="release notes body"),
        retention=ResultRetention.BOUNDED,
    )

    # Turn 1: final text reply, no web_search report on final response
    turn1_resp = LLMResponse(
        text="最新版本是 Python 3.13.18。",
        model=claude_cfg.default_model,
        finish_reason="end_turn",
        native_blocks=[{"type": "text", "text": "最新版本是 Python 3.13.18。"}],
        owner=claude_owner,
        web_search=None,
    )
    recorder.on_turn(turn1_resp, declared_calls=[], executable_calls=[], has_more_rounds=False)
    await recorder.deliver_turn()
    store.close_loop(handle, LoopStatus.COMPLETED, None)

    loaded = store.load_closed_loops_by_ids("group:1", [handle.loop_id])
    assert loaded[0].turns[0].search_summary is not None
    assert loaded[0].turns[1].search_summary is None
    rows = store.list_conversation_messages_since("group:1", 0, limit=20)

    # 1) Same-owner Claude native path -> trigger user message carries Turn 0 summary once
    sel_claude = select_history(
        rows,
        loaded,
        previous=None,
        profile="claude-native",
        target=claude_owner,
        protocol="claude",
        budget=50_000,
        target_ratio=0.7,
        archive_loop_ids=frozenset(),
        effort=None,
    )
    claude_msgs = [
        *sel_claude.frozen.segments[handle.loop_id],
        LLMConversationMessage(role="user", content="这条信息从哪查到的？"),
    ]
    claude_client = ClaudeProviderClient(claude_cfg)
    claude_serialized = await claude_client._serialize_messages(claude_msgs)
    claude_wire = str(claude_serialized)
    assert claude_wire.count("Python 3.13 latest") == 1
    assert claude_wire.count("https://www.python.org/downloads/release/python-31318/") == 1
    assert "核对网页细节需重新检索。" in claude_wire

    # 2) Cross-owner Gemini structured path -> assistant message carries Turn 0 summary once
    sel_gemini = select_history(
        rows,
        loaded,
        previous=None,
        profile="gemini-struct",
        target=None,
        protocol="gemini",
        budget=50_000,
        target_ratio=0.7,
        archive_loop_ids=frozenset(),
        effort=None,
    )
    gemini_msgs = [
        *sel_gemini.frozen.segments[handle.loop_id],
        LLMConversationMessage(role="user", content="这条信息从哪查到的？"),
    ]
    gemini_client = GeminiProviderClient(_gemini_provider())
    gemini_serialized = await gemini_client._serialize_messages(gemini_msgs)
    gemini_wire = str(gemini_serialized)
    assert gemini_wire.count("Python 3.13 latest") == 1
    assert gemini_wire.count("https://www.python.org/downloads/release/python-31318/") == 1

    # 3) Cross-owner OpenAI Responses structured path -> input items carry Turn 0 summary once
    sel_resp = select_history(
        rows,
        loaded,
        previous=None,
        profile="resp-struct",
        target=None,
        protocol="openai_responses",
        budget=50_000,
        target_ratio=0.7,
        archive_loop_ids=frozenset(),
        effort=None,
    )
    resp_msgs = [
        *sel_resp.frozen.segments[handle.loop_id],
        LLMConversationMessage(role="user", content="这条信息从哪查到的？"),
    ]
    resp_cfg = _responses_provider()
    resp_req = LLMRequest(
        model=resp_cfg.default_model,
        system_prompt="系统提示",
        messages=resp_msgs,
        temperature=0.7,
        max_output_tokens=256,
    )
    resp_payload = build_responses_payload(
        resp_req, resp_cfg, prepared_images=[[] for _ in resp_msgs], stream=False
    )
    resp_wire = str(resp_payload["input"])
    assert resp_wire.count("Python 3.13 latest") == 1
    assert resp_wire.count("https://www.python.org/downloads/release/python-31318/") == 1


@pytest.mark.asyncio
async def test_pure_builtin_search_loop_admitted_and_deduplicated_against_native_and_text(
    tmp_path: Path,
):
    store = LLMStore(tmp_path / "llm.db")
    # Pure Claude built-in search (no external tools) with 4 sources;
    # prepare_reply appends at most 3 links to saved text, leaving query + 4th URL missing.
    handle = _begin_loop(store, content="纯内置搜索")
    recorder = TurnRecorder(store=store, handle=handle, config=RecorderConfig(), sink=None)
    claude_cfg = _claude_provider()
    claude_owner = build_response_owner(
        claude_cfg, "https://api.anthropic.com/v1/messages?beta=true", claude_cfg.default_model
    )
    report = _make_report(
        queries=["pure search query"],
        sources=[(f"Doc {i}", f"https://example.com/doc/{i}") for i in range(1, 5)],
    )
    resp = LLMResponse(
        text="这是直接基于内置搜索的回答。",
        model=claude_cfg.default_model,
        finish_reason="end_turn",
        native_blocks=[{"type": "text", "text": "这是直接基于内置搜索的回答。"}],
        owner=claude_owner,
        web_search=report,
    )
    recorder.on_turn(resp, declared_calls=[], executable_calls=[], has_more_rounds=False)
    await recorder.deliver_turn()
    store.close_loop(handle, LoopStatus.COMPLETED, None)

    loaded = store.load_closed_loops_by_ids("group:1", [handle.loop_id])
    rows = store.list_conversation_messages_since("group:1", 0, limit=20)
    sel1 = select_history(
        rows,
        loaded,
        previous=None,
        profile="p1",
        target=claude_owner,
        protocol="claude",
        budget=50_000,
        target_ratio=0.7,
        archive_loop_ids=frozenset(),
        effort=None,
    )
    assert handle.loop_id in sel1.frozen.segments
    trigger_text = sel1.frozen.segments[handle.loop_id][0].content
    assert "pure search query" in trigger_text
    assert "https://example.com/doc/4" in trigger_text

    # Re-selecting identical history reuses frozen segment with zero diff
    sel2 = select_history(
        rows,
        loaded,
        previous=sel1.frozen,
        profile="p1",
        target=claude_owner,
        protocol="claude",
        budget=50_000,
        target_ratio=0.7,
        archive_loop_ids=frozenset(),
        effort=None,
    )
    assert sel2.reason is None
    assert sel2.frozen.segments[handle.loop_id] == sel1.frozen.segments[handle.loop_id]

    # Structured path deduplicates URLs in saved text (1..3), still adds query + 4th URL
    proj_struct = project_loops(loaded, target=None, protocol="claude")
    assistant_text = proj_struct.segments[handle.loop_id][1].content
    assert "pure search query" in assistant_text
    assert assistant_text.count("https://example.com/doc/1") == 1
    assert assistant_text.count("https://example.com/doc/4") == 1

    # Responses native path: queries & URLs already inside web_search_call are NOT duplicated
    resp_cfg = _responses_provider()
    resp_owner = build_response_owner(
        resp_cfg, "https://api.openai.com/v1/responses", resp_cfg.default_model
    )
    h_resp = _begin_loop(store, scope="group:2", content="responses 搜索")
    store.commit_turn(
        h_resp,
        TurnResponseRecord(
            text="Responses 回答。",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="completed",
            native_state={
                "version": 1,
                "owner": dataclasses.asdict(resp_owner),
                "blocks": [
                    {
                        "type": "web_search_call",
                        "id": "ws_1",
                        "status": "completed",
                        "action": {
                            "type": "search",
                            "queries": ["resp query"],
                            "sources": [{"type": "url", "url": "https://example.com/r1"}],
                        },
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Responses 回答。"}],
                    },
                ],
            },
            owner=dataclasses.asdict(resp_owner),
            search_summary={
                "version": 1,
                "queries": ["resp query"],
                "sources": [{"title": "R1", "url": "https://example.com/r1"}],
            },
        ),
        [],
        [],
    )
    store.close_loop(h_resp, LoopStatus.COMPLETED, None)
    resp_loaded = store.load_closed_loops_by_ids("group:2", [h_resp.loop_id])
    # Search enabled -> native path reads web_search_call directly, no duplicate summary line
    proj_resp_on = project_loops(
        resp_loaded, target=resp_owner, protocol="openai_responses", responses_search_enabled=True
    )
    assert "历史内置搜索记录" not in proj_resp_on.segments[h_resp.loop_id][0].content
    # Search disabled -> demotes to structured path and supplements summary!
    proj_resp_off = project_loops(
        resp_loaded, target=resp_owner, protocol="openai_responses", responses_search_enabled=False
    )
    assert "resp query" in proj_resp_off.segments[h_resp.loop_id][1].content
    assert "https://example.com/r1" in proj_resp_off.segments[h_resp.loop_id][1].content


@pytest.mark.asyncio
async def test_sensitive_filter_ephemeral_revocation_and_budget_ladder(tmp_path: Path):
    sensitive = make_sensitive_filter(tmp_path, "block", "机密代号")

    store = LLMStore(tmp_path / "llm.db")

    # 1) Write-time scan blocks summary when hit ONLY in undisplayed query or 4th URL
    h1 = _begin_loop(store, scope="group:s1", content="查一下")
    rec1 = TurnRecorder(
        store=store,
        handle=h1,
        config=RecorderConfig(),
        sink=None,
        sensitive_scan=sensitive.scan,
    )
    resp_hit_query = LLMResponse(
        text="完全正常的回复。",
        model="claude-sonnet-5-5",
        finish_reason="end_turn",
        web_search=_make_report(
            queries=["包含机密代号的检索词"],
            sources=[("Clean", "https://example.com/clean")],
        ),
    )
    rec1.on_turn(resp_hit_query, declared_calls=[], executable_calls=[], has_more_rounds=False)
    await rec1.deliver_turn()
    store.close_loop(h1, LoopStatus.COMPLETED, None)
    loaded1 = store.load_closed_loops_by_ids("group:s1", [h1.loop_id])
    assert loaded1[0].turns[0].search_summary is None

    # 2) Ephemeral omission drops search_summary; SIZE_LIMIT on native_state still keeps it
    h2 = _begin_loop(store, scope="group:s2", content="ephemeral 测试")
    rec2 = TurnRecorder(store=store, handle=h2, config=RecorderConfig(), sink=None)
    resp_eph = LLMResponse(
        text="临时回复。",
        model="claude-sonnet-5-5",
        finish_reason="end_turn",
        web_search=_make_report(queries=["eph query"], sources=[("E", "https://example.com/e")]),
    )
    rec2.on_turn(
        resp_eph,
        declared_calls=[],
        executable_calls=[],
        has_more_rounds=False,
        native_state_omission=NativeOmissionReason.EPHEMERAL_POLICY,
    )
    await rec2.deliver_turn()
    store.close_loop(h2, LoopStatus.COMPLETED, None)
    loaded2 = store.load_closed_loops_by_ids("group:s2", [h2.loop_id])
    assert loaded2[0].turns[0].search_summary is None

    h2_size = _begin_loop(store, scope="group:s2size", content="size limit 测试")
    rec2_size = TurnRecorder(store=store, handle=h2_size, config=RecorderConfig(), sink=None)
    resp_big_native = LLMResponse(
        text="原生块超限但保留搜索摘要。",
        model="claude-sonnet-5-5",
        finish_reason="end_turn",
        native_blocks=[{"type": "thinking", "thinking": "x" * 300_000, "signature": "sig"}],
        web_search=_make_report(
            queries=["size limit query"],
            sources=[("SL", "https://example.com/sl")],
        ),
    )
    rec2_size.on_turn(
        resp_big_native,
        declared_calls=[],
        executable_calls=[],
        has_more_rounds=False,
    )
    await rec2_size.deliver_turn()
    store.close_loop(h2_size, LoopStatus.COMPLETED, None)
    loaded2_size = store.load_closed_loops_by_ids("group:s2size", [h2_size.loop_id])
    assert loaded2_size[0].turns[0].native_omission_reason == NativeOmissionReason.SIZE_LIMIT
    assert loaded2_size[0].turns[0].search_summary is not None
    assert loaded2_size[0].turns[0].search_summary["queries"] == ["size limit query"]

    # 3) Replay-time sensitive rescan catches newly added forbidden word in 4th URL
    h3 = _begin_loop(store, scope="group:s3", content="重扫测试")
    store.commit_turn(
        h3,
        TurnResponseRecord(
            text="普通正文。",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="end_turn",
            search_summary={
                "version": 1,
                "queries": ["normal query"],
                "sources": [
                    {"title": "T1", "url": "https://example.com/1"},
                    {"title": "T2", "url": "https://example.com/2"},
                    {"title": "T3", "url": "https://example.com/3"},
                    {"title": "T4", "url": "https://example.com/机密代号"},
                ],
            },
        ),
        [],
        [],
    )
    store.close_loop(h3, LoopStatus.COMPLETED, None)
    loaded3 = store.load_closed_loops_by_ids("group:s3", [h3.loop_id])
    safe_loops, archived_ids = prepare_safe_history(loaded3, sensitive)
    assert h3.loop_id in archived_ids
    assert safe_loops[0].turns[0].search_summary is None
    proj_safe = project_loops(
        safe_loops, target=None, protocol="claude", archive_loop_ids=archived_ids
    )
    assert "机密代号" not in proj_safe.segments[h3.loop_id][1].content

    # 4) Delete turn / recall delivery chunk clears search_summary_json and bumps replay_revision
    h4 = _begin_loop(store, scope="group:s4", content="撤回测试")
    turn_rec = store.commit_turn(
        h4,
        TurnResponseRecord(
            text="可撤回回复。",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="end_turn",
            search_summary={
                "version": 1,
                "queries": ["recall query"],
                "sources": [{"title": "R", "url": "https://example.com/r"}],
            },
        ),
        [],
        [],
    )
    store.close_loop(h4, LoopStatus.COMPLETED, None)
    before = store.load_closed_loops_by_ids("group:s4", [h4.loop_id])[0]
    assert before.turns[0].search_summary is not None
    assert store.delete_turn_by_message_row("group:s4", turn_rec.message_row_id) is True
    after = store.load_closed_loops_by_ids("group:s4", [h4.loop_id])[0]
    assert after.turns[0].search_summary is None
    assert after.replay_revision == before.replay_revision + 1

    # 5) Budget downgrade ladder: bounded archive drops whole URLs cleanly, minimal drops sources
    long_line = format_search_summary_line(
        ["q1"],
        [
            {"title": "A", "url": "https://example.com/alpha"},
            {"title": "B", "url": "https://example.com/beta-very-long-url"},
        ],
        turn_index=0,
        char_budget=75,
    )
    assert "https://example.com/beta-very-long-url" not in long_line
    assert "https://example.com/beta" not in long_line  # never sliced mid-URL!

    h5 = _begin_loop(store, scope="group:s5", content="预算阶梯")
    store.commit_turn(
        h5,
        TurnResponseRecord(
            text="正文。" * 400,
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="end_turn",
            search_summary={
                "version": 1,
                "queries": ["budget query"],
                "sources": [{"title": "Budget Doc", "url": "https://example.com/budget"}],
            },
        ),
        [],
        [],
    )
    store.close_loop(h5, LoopStatus.COMPLETED, None)
    loaded5 = store.load_closed_loops_by_ids("group:s5", [h5.loop_id])
    # Tight budget forces minimal_archive (sources omitted)
    tight = project_loops_with_budget(
        loaded5, target=None, protocol="claude", budget_tokens=120
    )
    assert "minimal_archive" in (tight.decisions[0].reason or "")
    assert "https://example.com/budget" not in tight.segments[h5.loop_id][1].content

    # Exact URL dedup (/release/10 must not suppress /release/1) & query dedup in prose
    from quickquip.llm.search_summary import missing_search_items

    mq, ms = missing_search_items(
        {
            "version": 1,
            "queries": ["release search", "other query"],
            "sources": [
                {"title": "One", "url": "https://example.com/release/1"},
                {"title": "Ten", "url": "https://example.com/release/10"},
            ],
        },
        visible_text="根据 release search 结果见 https://example.com/release/10。",
    )
    assert mq == ["other query"]
    assert ms == [{"title": "One", "url": "https://example.com/release/1"}]

    # Bounded archive shares per_turn budget and never slices a URL in turn.text
    h6 = _begin_loop(store, scope="group:s6", content="url 边界")
    store.commit_turn(
        h6,
        TurnResponseRecord(
            text=(
                "前缀说明 " + "A" * 40
                + " https://example.com/very/long/source/url/path " + "B" * 40
            ),
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="end_turn",
            search_summary={
                "version": 1,
                "queries": ["q-bound"],
                "sources": [{"title": "S", "url": "https://example.com/extra"}],
            },
        ),
        [],
        [],
    )
    store.close_loop(h6, LoopStatus.COMPLETED, None)
    loaded6 = store.load_closed_loops_by_ids("group:s6", [h6.loop_id])
    bounded_msgs = _project_loop_archive_bounded(loaded6[0], char_budget=200)
    bounded_text = bounded_msgs[1].content
    assert "https://example.com/very/long/source/url/path" not in bounded_text
    assert "https://example.com/very/" not in bounded_text  # never sliced mid-URL!

    # Gemini native replay: thought & toolCall/toolResponse stripping never drops search summary
    gem_cfg = _gemini_provider()
    gem_owner = build_response_owner(
        gem_cfg,
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash:generateContent",
        gem_cfg.default_model,
    )
    h7 = _begin_loop(store, scope="group:s7", content="gemini 降级")
    store.commit_turn(
        h7,
        TurnResponseRecord(
            text="Gemini 最终回答。",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="STOP",
            native_state={
                "version": 1,
                "owner": dataclasses.asdict(gem_owner),
                "blocks": [
                    {"thought": True, "text": "内部思考 gemini query"},
                    {
                        "thoughtSignature": "sig",
                        "toolCall": {
                            "id": "c1",
                            "toolType": "GOOGLE_SEARCH_WEB",
                            "args": {"queries": ["gemini query"]},
                        },
                    },
                    {
                        "thoughtSignature": "sig2",
                        "toolResponse": {
                            "id": "c1",
                            "toolType": "GOOGLE_SEARCH_WEB",
                            "response": {"url": "https://example.com/gem"},
                        },
                    },
                    {"text": "Gemini 最终回答。"},
                ],
            },
            owner=dataclasses.asdict(gem_owner),
            search_summary={
                "version": 1,
                "queries": ["gemini query"],
                "sources": [{"title": "Gem", "url": "https://example.com/gem"}],
            },
        ),
        [],
        [],
    )
    store.close_loop(h7, LoopStatus.COMPLETED, None)
    loaded7 = store.load_closed_loops_by_ids("group:s7", [h7.loop_id])
    proj_gem = project_loops(loaded7, target=gem_owner, protocol="gemini")
    # Even if thought / toolCall / toolResponse are later stripped on 400 retry or budget tier 0,
    # the trigger message already preserves the missing query & URL.
    assert "gemini query" in proj_gem.segments[h7.loop_id][0].content
    assert "https://example.com/gem" in proj_gem.segments[h7.loop_id][0].content
