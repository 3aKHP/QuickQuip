from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace

import pytest

from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.agent_records import ResponseOwner
from quickquip.llm.config import ProviderConfig
from quickquip.llm.history_projection import project_loops_with_budget
from quickquip.llm.history_safety import prepare_safe_history
from quickquip.llm.provider import LLMRequest
from quickquip.llm.store_parts.agent_records import LoadedLoop, LoadedToolExecution, LoadedTurn
from quickquip.llm.tools import LLMConversationMessage
from tests.fixtures.provider_fakes import FakeClaudeClient, FakeGeminiClient, FakeOpenAIClient
from tests.fixtures.sensitive_filter import make_sensitive_filter
from tests.fixtures.client_fingerprints import protocol_only_config


MARKER = "blocked"


def _loop(protocol="claude"):
    owner = ResponseOwner("p", protocol, "m", "m", "endpoint", "profile")
    if protocol == "gemini":
        blocks = [
            {"text": "thinking", "thought": True, "thoughtSignature": "sig"},
            {"text": "answer"},
            {"functionCall": {"name": "lookup", "id": "call_0", "args": {"query": "safe"}}},
        ]
    else:
        blocks = [
            {"type": "thinking", "thinking": "thinking", "signature": "sig"},
            {"type": "text", "text": "answer"},
            {"type": "tool_use", "id": "call_0", "name": "lookup", "input": {"query": "safe"}},
        ]
    tool = LoadedToolExecution(
        "exec", 0, "call_0", "lookup", '{"query":"safe"}', None,
        "succeeded", {"content": "safe result"}, "bounded", None,
    )
    turn = LoadedTurn(
        "turn", 0, 2, "answer", (), {"blocks": blocks}, None, asdict(owner),
        "stop", "allowed", "visible", "all_turns", (tool,), (),
    )
    return LoadedLoop(
        "loop", "1001", 1, "group_direct", "2026-09-01", "2026-09-01",
        "completed", None, False, 0, 100, {"content": "question"}, (turn,),
    ), owner


@pytest.mark.parametrize("location", [
    "trigger", "text", "arguments", "result", "native_text", "thinking",
    "native_arguments", "policy", "malformed_arguments",
])
@pytest.mark.parametrize("protocol", ["openai", "claude", "gemini"])
def test_blocked_loop_uses_safe_archive_without_mutating_records(tmp_path, location, protocol):
    loop, owner = _loop(protocol)
    turn = loop.turns[0]
    tool = turn.tools[0]
    if location == "trigger":
        loop = replace(loop, user_row={"content": MARKER})
    elif location == "text":
        turn = replace(turn, text=MARKER)
    elif location == "arguments":
        tool = replace(tool, arguments_json='{"nested":[{"key":"\\u0062locked"}]}')
    elif location == "malformed_arguments":
        tool = replace(tool, arguments_json='{"unfinished":')
    elif location == "result":
        tool = replace(tool, result={"content": MARKER})
    elif location == "policy":
        turn = replace(turn, text_policy="replaced_by_filter")
    else:
        blocks = turn.native_state["blocks"]
        if location == "native_text":
            blocks[1]["text"] = MARKER
        elif location == "thinking":
            blocks[0]["text" if protocol == "gemini" else "thinking"] = MARKER
        else:
            if protocol == "gemini":
                blocks[2]["functionCall"]["args"] = {"nested": [MARKER]}
            else:
                blocks[2]["input"] = {"nested": [MARKER]}
    loop = replace(loop, turns=(replace(turn, tools=(tool,)),))
    original = deepcopy(loop)
    sensitive = make_sensitive_filter(tmp_path, "block")
    safe, archived = prepare_safe_history([loop], sensitive)
    assert archived == {"loop"}
    for budget in (100000, 100, 10, 0):
        projection = project_loops_with_budget(
            safe, target=owner, protocol=protocol, budget_tokens=budget,
            archive_loop_ids=archived,
        )
        serialized = json.dumps([asdict(message) for message in projection.messages])
        assert MARKER not in serialized
        assert not any(
            message.native_content or message.tool_calls for message in projection.messages
        )
        assert not any(message.role == "tool" for message in projection.messages)
    assert loop == original


@pytest.mark.parametrize("mode", ["block", "soft", "unloaded"])
def test_unaffected_loop_preserves_native_bytes(tmp_path, mode):
    loop, owner = _loop()
    loop.turns[0].native_state["blocks"][0]["signature"] = MARKER
    sensitive = SensitiveFilter() if mode == "unloaded" else make_sensitive_filter(tmp_path, mode)
    if mode == "soft":
        loop = replace(loop, user_row={"content": MARKER})
    safe, archived = prepare_safe_history([loop], sensitive)
    assert safe[0] is loop
    assert not archived
    original = project_loops_with_budget(
        [loop], target=owner, protocol="claude", budget_tokens=10000
    )
    result = project_loops_with_budget(safe, target=owner, protocol="claude", budget_tokens=10000)
    assert result == original
    assert result.messages[1].native_content == loop.turns[0].native_state["blocks"]


def test_previous_output_replacement_survives_unloaded_filter():
    loop, _ = _loop()
    loop = replace(loop, turns=(replace(loop.turns[0], text_policy="replaced_by_filter"),))
    _, archived = prepare_safe_history([loop], SensitiveFilter())
    assert archived == {loop.loop_id}


def test_numeric_tool_arguments_are_scanned(tmp_path):
    loop, _ = _loop()
    tool = replace(loop.turns[0].tools[0], arguments_json='{"user_id":123456789}')
    loop = replace(loop, turns=(replace(loop.turns[0], tools=(tool,)),))
    _, archived = prepare_safe_history(
        [loop], make_sensitive_filter(tmp_path, "block", "123456789")
    )
    assert archived == {loop.loop_id}


@pytest.mark.parametrize("blocks", [None, 7, "invalid", {"text": "invalid"}])
def test_invalid_native_blocks_preserve_existing_projection_fallback(tmp_path, blocks):
    loop, owner = _loop()
    loop = replace(loop, turns=(replace(loop.turns[0], native_state={"blocks": blocks}),))
    safe, archived = prepare_safe_history([loop], make_sensitive_filter(tmp_path, "block"))
    assert not archived
    before = project_loops_with_budget([loop], target=owner, protocol="claude", budget_tokens=10000)
    after = project_loops_with_budget(safe, target=owner, protocol="claude", budget_tokens=10000)
    assert before == after


@pytest.mark.parametrize("protocol", ["openai", "claude", "gemini"])
async def test_safe_history_serializes_without_native_or_blocked_payload(tmp_path, protocol):
    loop, owner = _loop(protocol)
    loop = replace(loop, turns=(replace(loop.turns[0], text=MARKER),))
    safe, archived = prepare_safe_history([loop], make_sensitive_filter(tmp_path, "block"))
    projection = project_loops_with_budget(
        safe, target=owner, protocol=protocol, budget_tokens=10000, archive_loop_ids=archived,
    )
    provider = protocol_only_config(ProviderConfig(
        client_fingerprint="legacy-claude" if protocol == "claude" else "default",
        id="p", protocol=protocol, base_url="https://example.test/v1",
        api_key_env="TEST_KEY", default_model="m", models=["m"],
    ))
    clients = {
        "openai": (FakeOpenAIClient, {"choices": [{"message": {"content": "ok"}}]}),
        "claude": (FakeClaudeClient, {"content": [{"type": "text", "text": "ok"}]}),
        "gemini": (FakeGeminiClient, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
    }
    factory, response = clients[protocol]
    client = factory(provider, response)
    await client.complete(LLMRequest(
        model="m", system_prompt="safe system",
        messages=[*projection.messages, LLMConversationMessage("user", "next")],
        temperature=0.2, max_output_tokens=128,
    ))
    wire = json.dumps(client.last_payload)
    assert MARKER not in wire
    assert "signature" not in wire
    assert "tool_use" not in wire and "functionCall" not in wire and "tool_calls" not in wire


@pytest.mark.parametrize("location", ["message_text", "summary_text", "call_arguments"])
def test_responses_native_nested_text_is_scanned(tmp_path, location):
    """Responses output items 的可读载荷嵌在 content/summary parts 与参数里，
    原生回放上 wire 前必须与 turn.text 同门槛受当前词表重扫。"""
    blocks = [
        {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [{"type": "summary_text", "text": "安全的摘要。"}],
            "encrypted_content": "cipher-opaque",
        },
        {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_0",
            "name": "lookup",
            "arguments": '{"query":"safe"}',
        },
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "answer"}],
        },
    ]
    if location == "message_text":
        blocks[2]["content"][0]["text"] = MARKER
    elif location == "summary_text":
        blocks[0]["summary"][0]["text"] = MARKER
    else:
        blocks[1]["arguments"] = '{"query":"blocked"}'
    owner = ResponseOwner("p", "openai_responses", "m", "m", "endpoint", "profile")
    turn = LoadedTurn(
        "turn", 0, 2, "answer", (), {"blocks": blocks}, None, asdict(owner),
        "stop", "allowed", "visible", "all_turns", (), (),
    )
    loop = LoadedLoop(
        "loop", "1001", 1, "group_direct", "2026-09-01", "2026-09-01",
        "completed", None, False, 0, 100, {"content": "question"}, (turn,),
    )
    sensitive = make_sensitive_filter(tmp_path, "block")
    prepared, archived = prepare_safe_history([loop], sensitive)
    assert loop.loop_id in archived
    # 密文与 id 字段保持不透明（不在扫描面）。
    assert prepared[0].turns[0].native_state is None


@pytest.mark.parametrize(("url", "title"), [
    ("https://example.test/blockedword/invite", "Clean page"),
    ("https://example.test/clean/invite", "blockedword page"),
])
def test_responses_annotation_text_is_scanned(tmp_path, url, title):
    """output_text 附带的 url_citation annotations（url/title）是第三方
    可控的可读载荷，原生回放上 wire 前必须进扫描面。"""
    blocks = [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "clean answer",
                    "annotations": [
                        {
                            "type": "url_citation",
                            "url": url,
                            "title": title,
                        }
                    ],
                }
            ],
        },
    ]
    owner = ResponseOwner("p", "openai_responses", "m", "m", "endpoint", "profile")
    turn = LoadedTurn(
        "turn", 0, 2, "clean answer", (), {"blocks": blocks}, None, asdict(owner),
        "stop", "allowed", "visible", "all_turns", (), (),
    )
    loop = LoadedLoop(
        "loop", "1001", 1, "group_direct", "2026-09-01", "2026-09-01",
        "completed", None, False, 0, 100, {"content": "question"}, (turn,),
    )
    sensitive = make_sensitive_filter(tmp_path, "block", "blockedword")
    prepared, archived = prepare_safe_history([loop], sensitive)
    assert loop.loop_id in archived
    assert prepared[0].turns[0].native_state is None


@pytest.mark.parametrize("action", [
    {"type": "search", "queries": ["blocked"]},
    {"type": "open_page", "url": "https://example.test/blocked"},
    {"type": "find_in_page", "url": "https://example.test/page", "pattern": "blocked"},
    {"type": "search", "sources": [
        {"type": "url", "url": f"https://example.test/{path}"}
        for path in ("first", "second", "third", "blocked")
    ]},
])
def test_hosted_search_hidden_text_is_filtered_before_native_replay(tmp_path, action):
    from quickquip.llm.provider.openai_responses.response import parse_responses_body
    from quickquip.llm.provider.openai_responses.request import serialize_input_items
    loop, owner = _loop("openai_responses")
    blocks = [
        {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": action},
        {"type": "function_call", "call_id": "call_0", "name": "lookup",
         "arguments": '{"query":"safe"}'},
        {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "safe answer"}]},
    ]
    response = parse_responses_body({"status": "completed", "output": blocks},
                                    provider_id="p", fallback_model="m")
    assert MARKER not in response.text
    turn = replace(loop.turns[0], text=response.text,
                   native_state={"blocks": response.native_blocks})
    loop = replace(loop, turns=(turn,))
    original = deepcopy(loop)
    # The sentinel is genuinely present on the native wire before policy filtering.
    projection = project_loops_with_budget([loop], target=owner,
                                           protocol="openai_responses", budget_tokens=10000)
    before = serialize_input_items(projection.messages, [[] for _ in projection.messages],
                                   provider_id="p")
    assert MARKER in json.dumps(before)
    safe, archived = prepare_safe_history([loop], make_sensitive_filter(tmp_path, "block"))
    assert archived == {loop.loop_id}
    projection = project_loops_with_budget(safe, target=owner, protocol="openai_responses",
                                           budget_tokens=10000, archive_loop_ids=archived)
    after = serialize_input_items(projection.messages, [[] for _ in projection.messages],
                                  provider_id="p")
    assert MARKER not in json.dumps(after)
    assert not any(message.native_content for message in projection.messages)
    assert loop == original


@pytest.mark.parametrize("location", ["tool_call_args", "tool_response", "thought_signature"])
def test_gemini_server_tool_readable_fields_filtered_while_signature_stays_opaque(
    tmp_path, location
):
    loop, owner = _loop("gemini")
    blocks = [
        {
            "thoughtSignature": MARKER if location == "thought_signature" else "opaque-sig-1",
            "toolCall": {
                "id": "call_srv_1",
                "toolType": "GOOGLE_SEARCH_WEB",
                "args": {"queries": [MARKER if location == "tool_call_args" else "safe query"]},
            },
        },
        {
            "thoughtSignature": "opaque-sig-2",
            "toolResponse": {
                "id": "call_srv_1",
                "toolType": "GOOGLE_SEARCH_WEB",
                "response": {"snippet": MARKER if location == "tool_response" else "safe snippet"},
            },
        },
        {
            "functionCall": {"id": "call_0", "name": "lookup", "args": {"query": "safe"}},
        },
    ]
    turn = replace(loop.turns[0], text="safe answer", native_state={"blocks": blocks})
    loop = replace(loop, turns=(turn,))
    safe, archived = prepare_safe_history([loop], make_sensitive_filter(tmp_path, "block"))
    if location == "thought_signature":
        assert not archived
        assert safe[0] is loop
        projection = project_loops_with_budget(
            safe, target=owner, protocol="gemini", budget_tokens=10000, archive_loop_ids=archived,
        )
        assert projection.messages[1].native_content == blocks
    else:
        assert archived == {loop.loop_id}
        projection = project_loops_with_budget(
            safe, target=owner, protocol="gemini", budget_tokens=10000, archive_loop_ids=archived,
        )
        assert MARKER not in json.dumps([asdict(m) for m in projection.messages])
        assert not any(m.native_content for m in projection.messages)
