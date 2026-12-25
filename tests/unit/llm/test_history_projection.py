"""历史重放投影单测（§7.2/§7.4 兼容矩阵的 Phase C 切面）。"""
from __future__ import annotations

from dataclasses import replace

import pytest


from quickquip.llm.agent_records import ResponseOwner
from quickquip.llm.history_projection import (
    HistoryProjectionError,
    PATH_ARCHIVE,
    PATH_NATIVE,
    PATH_STRUCTURED,
    missing_result_explanation,
    project_loops,
    stable_wire_tool_call_id,
)
from quickquip.llm.store_parts.agent_records import (
    LoadedLoop,
    LoadedToolExecution,
    LoadedTurn,
)

OWNER = ResponseOwner(
    provider_id="p1",
    protocol="claude",
    wire_model="m1",
    display_model="m1",
    endpoint_fingerprint="ef-1",
    profile_fingerprint="pf-1",
)

OTHER_OWNER = replace(OWNER, endpoint_fingerprint="ef-2", wire_model="m2")


def _owner_dict(owner: ResponseOwner) -> dict:
    return {
        "provider_id": owner.provider_id,
        "protocol": owner.protocol,
        "wire_model": owner.wire_model,
        "display_model": owner.display_model,
        "endpoint_fingerprint": owner.endpoint_fingerprint,
        "profile_fingerprint": owner.profile_fingerprint,
    }


def _native_state(owner: ResponseOwner, blocks: list[dict]) -> dict:
    return {"version": 1, "owner": _owner_dict(owner), "blocks": blocks}


def _tool_exec(
    execution_id: str,
    *,
    status: str = "succeeded",
    result: dict | None = None,
    arguments_json: str | None = '{"query":"镜子"}',
    retention: str = "bounded",
    provider_call_id: str | None = None,
) -> LoadedToolExecution:
    if result is None and status == "succeeded":
        result = {
            "version": 1, "content": "镜子是群友。", "is_error": False,
            "original_bytes": 15, "retained_ranges": [[0, 5]], "media_descriptions": [],
        }
    return LoadedToolExecution(
        execution_id=execution_id,
        call_index=int(execution_id.rsplit("_", 1)[-1]),
        provider_call_id=provider_call_id or f"call_{execution_id}",
        tool_name="get_identity",
        arguments_json=arguments_json,
        arguments_omission_reason=None,
        status=status,
        result=result,
        result_retention=retention,
        result_omission_reason=None,
    )


def _turn(
    turn_id: str,
    *,
    text: str = "先查一下。",
    tools: tuple[LoadedToolExecution, ...] = (),
    native_state: dict | None = None,
    owner: dict | None = None,
) -> LoadedTurn:
    return LoadedTurn(
        turn_id=turn_id,
        turn_index=int(turn_id.rsplit("_", 1)[-1]),
        message_row_id=100 + int(turn_id.rsplit("_", 1)[-1]),
        text=text,
        parts=({"type": "text_ref", "start": 0, "end": len(text), "origin": "model"},),
        native_state=native_state,
        native_omission_reason=None,
        owner=owner,
        finish_reason="tool_calls" if tools else "stop",
        text_policy="allowed",
        output_status="visible",
        delivery_policy="all_turns",
        tools=tools,
        deliveries=(),
    )


def _loop(
    loop_id: str,
    turns: tuple[LoadedTurn, ...],
    *,
    trigger: str = "K甲赛况如何？",
) -> LoadedLoop:
    return LoadedLoop(
        loop_id=loop_id,
        scope_key="1001",
        anchor_row_id=1,
        trigger_kind="group_direct",
        started_at="2026-09-01T00:00:00+00:00",
        closed_at="2026-09-01T00:01:00+00:00",
        status="completed",
        terminal_reason=None,
        legacy=False,
        replay_revision=0,
        record_bytes=100,
        user_row={"content": trigger, "role": "user"},
        turns=turns,
        deliveries=(),
    )


CLAUDE_SIGNED_BLOCKS = [
    {"type": "thinking", "thinking": "先核对榜单。", "signature": "sig-a"},
    {"type": "text", "text": "先查一下。"},
    {"type": "tool_use", "id": "call_exec_0", "name": "get_identity", "input": {"query": "镜子"}},
]

GEMINI_PARTS = [
    {"text": "检索线索。", "thoughtSignature": "ts-a", "thought": True},
    {"text": "先查一下。"},
    {"functionCall": {"id": "gemini_tool_1", "name": "get_identity", "args": {"query": "镜子"}}},
]


RESPONSES_OWNER = replace(OWNER, protocol="openai_responses")

RESPONSES_OUTPUT_ITEMS = [
    {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [{"type": "summary_text", "text": "需要先查询身份。"}],
        "encrypted_content": "gAAAAABoGogL0EiS",
    },
    {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_resp_identity",
        "name": "get_identity",
        "arguments": '{"query":"镜子"}',
    },
]

RESPONSES_FINAL_ITEMS = [
    {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "镜子是群友。"}],
    },
]


# ── OpenAI Responses：跨轮原生回放（PR-B） ───────────────────────


def _responses_turn(turn_id: str, *, items, tools=(), owner=None, text="先查一下。"):
    return _turn(
        turn_id,
        text=text,
        tools=tools,
        native_state=_native_state(owner, items),
        owner=_owner_dict(owner) if owner else None,
    )


def test_responses_same_owner_replays_native_output_items():
    loop = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
            _responses_turn("turn_1", items=RESPONSES_FINAL_ITEMS, owner=RESPONSES_OWNER),
        ),
    )
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    assert result.decisions[0].path == PATH_NATIVE
    assert result.decisions[0].reason is None
    assistants = [m for m in result.messages if m.role == "assistant"]
    # 原生批次逐字节回放：reasoning 密文、item id、顺序全部保持。
    assert assistants[0].native_content == RESPONSES_OUTPUT_ITEMS
    assert assistants[1].native_content == RESPONSES_FINAL_ITEMS
    tool_messages = [m for m in result.messages if m.role == "tool"]
    # 工具消息应答原生 function_call 的原 call_id（配对不重派生）。
    assert tool_messages[0].tool_call_id == "call_resp_identity"


def test_responses_owner_mismatch_degrades_to_structured():
    loop = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
        ),
    )
    # profile/端点/模型任一指纹变化都构成失配（切档位即降级）。
    other = replace(RESPONSES_OWNER, profile_fingerprint="pf-other")
    result = project_loops([loop], target=other, protocol="openai_responses")
    decision = result.decisions[0]
    assert decision.path == PATH_STRUCTURED
    assert decision.reason == "owner_mismatch"
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    assert assistant.native_content is None
    # 通用重建不带原始 reasoning item（wire 无效果，纯预算虚增）。
    assert not assistant.thinking_blocks
    assert assistant.tool_calls[0].name == "get_identity"
    assert assistant.tool_calls[0].id.startswith("call_")


def test_responses_target_unknown_labelled_owner_unknown():
    loop = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
        ),
    )
    result = project_loops([loop], target=None, protocol="openai_responses")
    decision = result.decisions[0]
    assert decision.path == PATH_STRUCTURED
    # fallback_urls 等导致 target 缺失：与真失配分开标注（可观测不失真）。
    assert decision.reason == "owner_unknown"


def test_responses_reasoning_without_ciphertext_degrades_to_structured():
    cipherless = [
        {
            "type": "reasoning",
            "id": "rs_2",
            "summary": [{"type": "summary_text", "text": "只有摘要。"}],
        },
        dict(RESPONSES_OUTPUT_ITEMS[1]),
    ]
    loop = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=cipherless,
                tools=(_tool_exec("exec_0"),),
                owner=RESPONSES_OWNER,
            ),
        ),
    )
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    decision = result.decisions[0]
    # store:false 回放要求 reasoning 带密文；缺失即不具回放资格。responses
    # 的通用重建不依赖原生块 → structured（区别于 claude/gemini 的档案先例）。
    assert decision.path == PATH_STRUCTURED
    assert decision.reason == "native_structure_invalid"
    # owner 匹配下走空集 thinking 过滤：原始 reasoning item 不入 thinking_blocks
    # （responses 序列化端不消费该字段，装入只会虚增预算计量）。
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    assert not assistant.thinking_blocks


def test_responses_unknown_item_type_invalid():
    blocks = [
        dict(RESPONSES_OUTPUT_ITEMS[0]),
        {"type": "custom_tool_call", "id": "ct_1", "status": "completed"},
    ]
    loop = _loop(
        "loop_1",
        (_responses_turn("turn_0", items=blocks, owner=RESPONSES_OWNER),),
    )
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    assert result.decisions[0].path == PATH_STRUCTURED
    assert result.decisions[0].reason == "native_structure_invalid"


@pytest.mark.parametrize(
    "search_block",
    [
        {"type": "web_search_call", "id": "ws_1", "status": "completed"},
        {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": None},
        {
            "type": "web_search_call",
            "id": "ws_1",
            "status": "completed",
            "action": {"type": "other"},
        },
    ],
)
def test_responses_optional_or_opaque_search_action_demotes_to_structured(search_block):
    blocks = [dict(RESPONSES_OUTPUT_ITEMS[0]), search_block]
    summary = {
        "version": 1,
        "queries": ["夜君临"],
        "sources": [{"title": "图库", "url": "https://example.test/gallery"}],
    }
    turn = replace(
        _responses_turn("turn_0", items=blocks, text="", owner=RESPONSES_OWNER),
        search_summary=summary,
    )
    loop = _loop("loop_1", (turn,))
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    assert result.decisions[0].path == PATH_STRUCTURED
    assert result.decisions[0].reason == "native_structure_invalid"
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    assert "夜君临" in assistant.content
    assert "https://example.test/gallery" in assistant.content


def test_responses_demoted_empty_turn_without_summary_uses_neutral_placeholder():
    blocks = [
        dict(RESPONSES_OUTPUT_ITEMS[0]),
        {"type": "web_search_call", "id": "ws_1", "status": "completed"},
    ]
    turn = _responses_turn("turn_0", items=blocks, text="", owner=RESPONSES_OWNER)
    loop = _loop("loop_1", (turn,))
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    assert result.decisions[0].path == PATH_STRUCTURED
    assert result.decisions[0].reason == "native_structure_invalid"
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    assert assistant.content == "（无普通正文）"


def test_responses_cross_loop_call_id_collision_demotes_later_loop():
    first = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
        ),
    )
    # 中转回显短 id：跨 Loop 重复声明同一 call_id。
    second = _loop(
        "loop_2",
        (
            _responses_turn(
                "turn_0",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
        ),
    )
    result = project_loops(
        [first, second], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    assert result.decisions[0].path == PATH_NATIVE
    decision = result.decisions[1]
    assert decision.path == PATH_STRUCTURED
    assert decision.reason == "native_call_id_collision"
    # 后到 Loop 重投影为 stable wire id（构造性唯一），配对自洽。
    second_tool = [m for m in result.segments["loop_2"] if m.role == "tool"][0]
    assert second_tool.tool_call_id != "call_resp_identity"
    assert second_tool.tool_call_id.startswith("call_")


def test_responses_native_pairing_mismatch_demotes_loop():
    # 原生批次声明两个 function_call，执行记录只剩一个（记录部分损坏）。
    twin_calls = [
        dict(RESPONSES_OUTPUT_ITEMS[0]),
        dict(RESPONSES_OUTPUT_ITEMS[1]),
        {
            "type": "function_call",
            "id": "fc_2",
            "call_id": "call_resp_second",
            "name": "get_identity",
            "arguments": '{"query":"4s"}',
        },
    ]
    loop = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=twin_calls,
                tools=(_tool_exec("exec_0"),),
                owner=RESPONSES_OWNER,
            ),
        ),
    )
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    decision = result.decisions[0]
    assert decision.path == PATH_STRUCTURED
    assert decision.reason == "native_pairing_incomplete"


# ── 同 owner：原生路径 ─────────────────────────────────────────────


def test_claude_same_owner_replays_native_blocks_with_signatures():
    loop = _loop(
        "loop_1",
        (_turn("turn_0", tools=(_tool_exec("exec_0"),),
               native_state=_native_state(OWNER, CLAUDE_SIGNED_BLOCKS),
               owner=_owner_dict(OWNER)),),
    )
    result = project_loops([loop], target=OWNER, protocol="claude")
    assert result.decisions[0].path == PATH_NATIVE
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    assert assistant.native_content == CLAUDE_SIGNED_BLOCKS
    tool_messages = [m for m in result.messages if m.role == "tool"]
    # 原生路径保持原 call ID 与签名关联（§7.4）。
    assert tool_messages[0].tool_call_id == "call_exec_0"


def test_gemini_same_owner_replays_parts_in_order():
    gemini_owner = replace(OWNER, protocol="gemini")
    loop = _loop(
        "loop_1",
        (_turn("turn_0", tools=(_tool_exec("exec_0"),),
               native_state=_native_state(gemini_owner, GEMINI_PARTS),
               owner=_owner_dict(gemini_owner)),),
    )
    result = project_loops([loop], target=gemini_owner, protocol="gemini")
    assert result.decisions[0].path == PATH_NATIVE
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    assert assistant.native_content == GEMINI_PARTS
    assert assistant.native_content[0]["thoughtSignature"] == "ts-a"


# ── 跨 owner / 缺签名：降级 ───────────────────────────────────────


def test_claude_owner_mismatch_degrades_to_archive_not_forged():
    loop = _loop(
        "loop_1",
        (_turn("turn_0", tools=(_tool_exec("exec_0"),),
               native_state=_native_state(OWNER, CLAUDE_SIGNED_BLOCKS),
               owner=_owner_dict(OWNER)),),
    )
    result = project_loops([loop], target=OTHER_OWNER, protocol="claude")
    decision = result.decisions[0]
    assert decision.path == PATH_ARCHIVE
    assert decision.reason == "owner_mismatch_claude_signed_history"
    # 无签名伪造：档案里没有任何 thinking/signature 或 tool_use。
    for message in result.messages:
        assert not message.thinking_blocks
        assert message.native_content is None
        assert not message.tool_calls


def test_claude_missing_signature_degrades_to_archive():
    broken = [
        {"type": "thinking", "thinking": "签名丢了。", "signature": ""},
        {"type": "tool_use", "id": "call_exec_0", "name": "get_identity", "input": {}},
    ]
    loop = _loop(
        "loop_1",
        (_turn("turn_0", tools=(_tool_exec("exec_0"),),
               native_state=_native_state(OWNER, broken),
               owner=_owner_dict(OWNER)),),
    )
    result = project_loops([loop], target=OWNER, protocol="claude")
    assert result.decisions[0].path == PATH_ARCHIVE
    assert result.decisions[0].reason == "native_structure_invalid"


def test_gemini_owner_mismatch_uses_structured_without_signed_parts():
    gemini_owner = replace(OWNER, protocol="gemini")
    other_gemini = replace(OTHER_OWNER, protocol="gemini")
    loop = _loop(
        "loop_1",
        (_turn("turn_0", tools=(_tool_exec("exec_0"),),
               native_state=_native_state(gemini_owner, GEMINI_PARTS),
               owner=_owner_dict(gemini_owner)),),
    )
    result = project_loops([loop], target=other_gemini, protocol="gemini")
    assert result.decisions[0].path == PATH_STRUCTURED
    assert result.decisions[0].reason == "owner_mismatch"
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    # 通用路径去掉不具备有效来源的原生推理（无 gemini_part）。
    assert assistant.native_content is None
    assert not assistant.thinking_blocks
    assert assistant.tool_calls[0].name == "get_identity"


async def test_gemini_same_owner_replays_server_tool_parts_end_to_end():
    from quickquip.llm.config import ProviderConfig
    from quickquip.llm.provider.gemini import GeminiProviderClient
    from quickquip.llm.provider.base import LLMRequest
    from quickquip.llm.tools import LLMConversationMessage, LLMToolSpec
    from tests.fixtures.client_fingerprints import protocol_only_config

    gemini_owner = replace(OWNER, protocol="gemini")
    parts = [
        {"thought": True, "text": "需要先搜索。"},
        {
            "thoughtSignature": "sig-tc",
            "toolCall": {
                "id": "call_srv_1",
                "toolType": "GOOGLE_SEARCH_WEB",
                "args": {"queries": ["quickquip"]},
            },
        },
        {
            "thoughtSignature": "sig-tr",
            "toolResponse": {
                "id": "call_srv_1",
                "toolType": "GOOGLE_SEARCH_WEB",
            },
        },
        {
            "functionCall": {
                "id": "call_exec_0",
                "name": "get_identity",
                "args": {"query": "镜子"},
            },
            "thoughtSignature": "sig-fc",
        },
    ]
    loop = _loop(
        "loop_srv",
        (
            _turn(
                "turn_0",
                tools=(_tool_exec("exec_0", provider_call_id="call_exec_0"),),
                native_state=_native_state(gemini_owner, parts),
                owner=_owner_dict(gemini_owner),
            ),
        ),
    )
    result = project_loops([loop], target=gemini_owner, protocol="gemini")
    assert result.decisions[0].path == PATH_NATIVE
    assert result.decisions[0].reason is None
    assistant = [m for m in result.messages if m.role == "assistant"][0]
    assert assistant.native_content == parts

    cfg = protocol_only_config(
        ProviderConfig(
            id="p1",
            protocol="gemini",
            base_url="https://example.test/v1beta",
            api_key_env="GEMINI_API_KEY",
            default_model="gemini-3.7-flash",
            models=["gemini-3.7-flash"],
            builtin_search=True,
        )
    )
    client = GeminiProviderClient(cfg)
    client._get_api_key = lambda: "test-key"  # type: ignore[method-assign]
    req = LLMRequest(
        model="gemini-3.7-flash",
        system_prompt="系统提示",
        messages=[*result.messages, LLMConversationMessage(role="user", content="继续")],
        temperature=0.2,
        tools=[
            LLMToolSpec(
                name="get_identity",
                description="身份查询",
                input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
            )
        ],
        allow_tool_calls=True,
        builtin_search=True,
        max_output_tokens=128,
    )
    _url, _headers, payload = await client._build_request_parts(req)
    assert payload["contents"][1]["parts"] == parts
    assert payload["contents"][2]["parts"][0]["functionResponse"]["id"] == "call_exec_0"
    assert payload["toolConfig"] == {"includeServerSideToolInvocations": True}


@pytest.mark.parametrize(
    "bad_part",
    [
        {"toolCall": "not-a-dict"},
        {"toolCall": {}},
        {"toolCall": {"toolType": "   "}},
        {"toolCall": {"id": " ", "toolType": "GOOGLE_SEARCH_WEB"}},
        {"toolResponse": {}},
        {"toolResponse": {"id": "call_srv_1", "toolType": ""}},
        {"toolResponse": {"toolType": 123}},
    ],
)
def test_gemini_invalid_server_tool_part_demotes_to_archive(bad_part):
    gemini_owner = replace(OWNER, protocol="gemini")
    loop = _loop(
        "loop_bad_srv",
        (
            _turn(
                "turn_0",
                tools=(_tool_exec("exec_0"),),
                native_state=_native_state(gemini_owner, [bad_part]),
                owner=_owner_dict(gemini_owner),
            ),
        ),
    )
    result = project_loops([loop], target=gemini_owner, protocol="gemini")
    assert result.decisions[0].path == PATH_ARCHIVE
    assert result.decisions[0].reason == "native_structure_invalid"


def test_openai_owner_match_keeps_reasoning_cross_owner_drops():
    openai_owner = replace(OWNER, protocol="openai")
    blocks = [{"type": "reasoning", "reasoning_content": "解题思路。"}]
    loop = _loop(
        "loop_1",
        (_turn("turn_0", native_state=_native_state(openai_owner, blocks),
               owner=_owner_dict(openai_owner)),),
    )
    kept = project_loops([loop], target=openai_owner, protocol="openai")
    assistant = [m for m in kept.messages if m.role == "assistant"][0]
    assert kept.decisions[0].path == PATH_STRUCTURED
    assert assistant.thinking_blocks == blocks

    other_openai = replace(OTHER_OWNER, protocol="openai")
    dropped = project_loops([loop], target=other_openai, protocol="openai")
    assistant2 = [m for m in dropped.messages if m.role == "assistant"][0]
    assert not assistant2.thinking_blocks


# ── 稳定 wire ID 与配对 ───────────────────────────────────────────


def test_structured_path_disambiguates_duplicate_provider_call_ids():
    # 跨 Turn 重复 call_0（§3.1：provider call_id 只在批次内有意义）。
    loop = _loop(
        "loop_1",
        (
            _turn("turn_0", tools=(_tool_exec("exec_0", provider_call_id="duplicate"),)),
            _turn("turn_1", tools=(_tool_exec("exec_1", provider_call_id="duplicate"),)),
        ),
    )
    result = project_loops([loop], target=None, protocol="openai")
    assert result.decisions[0].path == PATH_STRUCTURED
    wire_ids = [m.tool_call_id for m in result.messages if m.role == "tool"]
    assert len(wire_ids) == 2
    assert wire_ids[0] != wire_ids[1]
    # 同输入同输出（确定性切分契约的投影面）。
    again = project_loops([loop], target=None, protocol="openai")
    assert [m.tool_call_id for m in again.messages if m.role == "tool"] == wire_ids


def test_stable_wire_tool_call_id_is_deterministic_and_distinct():
    a = stable_wire_tool_call_id("loop_1", "turn_0", 0)
    assert a == stable_wire_tool_call_id("loop_1", "turn_0", 0)
    assert a != stable_wire_tool_call_id("loop_1", "turn_1", 0)
    assert a != stable_wire_tool_call_id("loop_2", "turn_0", 0)


def test_orphan_result_fails_before_sending():
    dangling = _tool_exec("exec_0", status="declared")
    loop = _loop("loop_1", (_turn("turn_0", tools=(dangling,)),))
    with pytest.raises(HistoryProjectionError):
        project_loops([loop], target=None, protocol="openai")


# ── 缺失结果的确定说明（§5.5） ────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "fragment"),
    [
        ("not_executed", "未执行"),
        ("failed", "执行失败"),
        ("indeterminate", "结果未知"),
        ("succeeded", "结果正文按政策未保留"),
    ],
)
def test_missing_result_explanations_are_deterministic(status, fragment):
    result_payload = {"detail": "limit"} if status == "not_executed" else None
    execution = _tool_exec("exec_0", status=status, result=result_payload)
    text = missing_result_explanation(execution)
    assert fragment in text
    assert "get_identity" in text


def test_ephemeral_tool_result_replays_as_explanation_only():
    ephemeral = _tool_exec(
        "exec_0",
        status="succeeded",
        retention="ephemeral",
        result={
            "version": 1, "content": "", "is_error": False,
            "original_bytes": 1200, "retained_ranges": [],
            "media_descriptions": [], "retention": "ephemeral",
        },
    )
    loop = _loop("loop_1", (_turn("turn_0", tools=(ephemeral,), native_state=None),))
    result = project_loops([loop], target=None, protocol="openai")
    tool_message = [m for m in result.messages if m.role == "tool"][0]
    assert tool_message.content == missing_result_explanation(ephemeral)
    assert "命中" not in tool_message.content


def test_legacy_orphan_loop_uses_host_note_trigger():
    loop = LoadedLoop(
        loop_id="legacy_orphan_1",
        scope_key="1001",
        anchor_row_id=1,
        trigger_kind="legacy_orphan",
        started_at="t",
        closed_at="t",
        status="legacy",
        terminal_reason=None,
        legacy=True,
        replay_revision=0,
        record_bytes=1,
        user_row={},
        turns=(_turn("turn_0", text="开场白。"),),
        deliveries=(),
    )
    result = project_loops([loop], target=None, protocol="openai")
    first_user = [m for m in result.messages if m.role == "user"][0]
    assert "原始触发消息未保留" in first_user.content


def test_archive_path_summarizes_tool_states():
    indeterminate = _tool_exec("exec_0", status="indeterminate", result=None)
    ok = _tool_exec("exec_1")
    loop = _loop(
        "loop_1",
        (_turn("turn_0", text="正文A。", tools=(indeterminate, ok)),),
    )
    result = project_loops(
        [loop], target=OTHER_OWNER, protocol="claude"
    )  # 无原生 → owner 未知路径也走档案判定？此 loop 无原生，decision 仍需可观测
    archive_messages = [m for m in result.messages if m.role == "assistant"]
    blob = "\n".join(m.content for m in archive_messages)
    assert "Turn 0" in blob
    assert "indeterminate×1" in blob
    assert "succeeded×1" in blob


# ── owner 指纹（provider/owner.py） ───────────────────────────────


def test_endpoint_fingerprint_strips_sensitive_query():
    from quickquip.llm.provider.owner import endpoint_fingerprint, normalize_endpoint

    with_key = "https://api.example.test/v1/models/gemini-pro:generateContent?key=SECRET&alt=json"
    without_key = "https://api.example.test/v1/models/gemini-pro:generateContent?alt=json"
    assert "SECRET" not in normalize_endpoint(with_key)
    assert endpoint_fingerprint(with_key) == endpoint_fingerprint(without_key)
    # 路由参数参与指纹（?beta=true）。
    beta = "https://api.example.test/v1/messages?beta=true"
    plain = "https://api.example.test/v1/messages"
    assert endpoint_fingerprint(beta) != endpoint_fingerprint(plain)


def test_wire_model_resolution_honors_extra_body_override():
    from quickquip.llm.config import ProviderConfig
    from quickquip.llm.provider.owner import resolve_wire_model

    config = ProviderConfig(
        id="p1", protocol="openai", base_url="https://e.test/v1",
        api_key_env="K", default_model="display-a", models=["display-a", "wire-b"],
    )
    assert resolve_wire_model(config, "display-a") == "display-a"
    config.extra_body = {"model": "wire-b"}
    assert resolve_wire_model(config, "display-a") == "wire-b"


def _responses_provider_config(**overrides):
    from quickquip.llm.config import ProviderConfig

    base = dict(
        id="p1", protocol="openai_responses", base_url="https://e.test/v1",
        api_key_env="K", default_model="gpt-x", models=["gpt-x"],
        responses_profile="codex-http-relay",
    )
    return ProviderConfig(**{**base, **overrides})


def test_responses_reasoning_effort_not_in_profile_fingerprint():
    """reasoning_effort 不入 owner 指纹（切档不断回放）；responses_profile
    仍在（profile 决定序列化形状与回放语义）。"""
    from quickquip.llm.provider.owner import profile_fingerprint

    low = _responses_provider_config(reasoning_effort="low")
    high = _responses_provider_config(reasoning_effort="high")
    assert profile_fingerprint(low) == profile_fingerprint(high)
    public = _responses_provider_config(
        reasoning_effort="low", responses_profile="openai-public"
    )
    assert profile_fingerprint(public) != profile_fingerprint(low)


def test_build_response_owner_records_cipher_source_effort():
    """密文来源档经 owner.extra 逐 Turn 记录（不参与匹配）；未配置档位
    （payload 无 reasoning 字段）时 extra 为空。"""
    from quickquip.llm.provider.owner import build_response_owner

    config = _responses_provider_config(reasoning_effort="low")
    owner = build_response_owner(config, "https://e.test/v1/responses", "gpt-x", effort="low")
    assert owner.extra == {"effort": "low"}
    no_effort = build_response_owner(config, "https://e.test/v1/responses", "gpt-x")
    assert no_effort.extra == {}


def test_responses_native_replay_marks_cipher_source_effort():
    """投影侧把 owner 落库的密文来源档标注到原生消息（native_effort），
    未标注的旧记录回落 None（计量端再回落当前请求档）。"""
    owner_with_effort = {**_owner_dict(RESPONSES_OWNER), "effort": "low"}
    loop = _loop(
        "loop_1",
        (
            _turn(
                "turn_0",
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                native_state=_native_state(RESPONSES_OWNER, RESPONSES_OUTPUT_ITEMS),
                owner=owner_with_effort,
            ),
            _responses_turn("turn_1", items=RESPONSES_FINAL_ITEMS, owner=RESPONSES_OWNER),
        ),
    )
    result = project_loops([loop], target=RESPONSES_OWNER, protocol="openai_responses")
    assert result.decisions[0].path == PATH_NATIVE
    assistants = [m for m in result.messages if m.role == "assistant"]
    assert assistants[0].native_effort == "low"
    assert assistants[1].native_effort is None


# ── 守门细化（Deep-CR：Loop 内冲突与混合 Turn） ────────────────────


def test_responses_intra_loop_duplicate_call_id_demotes():
    """同一 Loop 内两个 Turn 的原生批次重复声明同一 call_id（中转回显
    短 id 的现实形态）：降 structured，不让序列化期 fail-closed 炸请求。"""
    loop = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
            _responses_turn(
                "turn_1",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_1", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
        ),
    )
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    decision = result.decisions[0]
    assert decision.path == PATH_STRUCTURED
    assert decision.reason == "native_call_id_collision"
    for message in result.messages:
        assert message.native_content is None


def test_responses_mixed_native_structured_turns_stay_native():
    """同 Loop 内个别 Turn 无原生副本（字节超限省略/撤回清理）：该 Turn
    退通用表达并经自身 tool_calls 声明，其余 Turn 保持原生——守门的
    声明全集与序列化端同构，不误报配对不完整。"""
    loop = _loop(
        "loop_1",
        (
            _responses_turn(
                "turn_0",
                items=RESPONSES_OUTPUT_ITEMS,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),
            _turn(
                "turn_1",
                text="第二转正文。",
                tools=(_tool_exec("exec_1"),),
            ),
        ),
    )
    result = project_loops(
        [loop], target=RESPONSES_OWNER, protocol="openai_responses"
    )
    decision = result.decisions[0]
    assert decision.path == PATH_NATIVE
    assert decision.reason is None
    assistants = [m for m in result.messages if m.role == "assistant"]
    assert assistants[0].native_content == RESPONSES_OUTPUT_ITEMS
    assert assistants[1].native_content is None
    assert assistants[1].tool_calls, "无原生副本的 Turn 走通用重建"
    # 各 Turn 的声明/应答自成配对：原生 call_id 与 stable wire id 互不串扰。
    tool_ids = [m.tool_call_id for m in result.messages if m.role == "tool"]
    assert "call_resp_identity" in tool_ids
    assert len(tool_ids) == 2 and len(set(tool_ids)) == 2


def test_responses_multiple_native_loops_distinct_ids_all_native():
    first_items = RESPONSES_OUTPUT_ITEMS
    second_items = [
        {
            "type": "reasoning",
            "id": "rs_9",
            "summary": [],
            "encrypted_content": "gAAA-second-cipher",
        },
        {
            "type": "function_call",
            "id": "fc_9",
            "call_id": "call_resp_nine",
            "name": "get_identity",
            "arguments": '{"query":"4s"}',
        },
    ]
    loops = [
        _loop(
            "loop_1",
            (_responses_turn(
                "turn_0", items=first_items,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_identity"),),
                owner=RESPONSES_OWNER,
            ),),
        ),
        _loop(
            "loop_2",
            (_responses_turn(
                "turn_0", items=second_items,
                tools=(_tool_exec("exec_0", provider_call_id="call_resp_nine"),),
                owner=RESPONSES_OWNER,
            ),),
        ),
    ]
    result = project_loops(loops, target=RESPONSES_OWNER, protocol="openai_responses")
    assert [d.path for d in result.decisions] == [PATH_NATIVE, PATH_NATIVE]
    assert all(d.reason is None for d in result.decisions)


@pytest.mark.parametrize("protocol", ["claude", "gemini", "openai"])
def test_owner_unknown_label_applies_across_protocols(protocol):
    """target 缺失（fallback_urls 等）+ 有原生副本：与真失配分开标注，
    三个既有协议同享该标签语义（仅日志面，投影行为不变）。"""
    owner = replace(OWNER, protocol=protocol)
    blocks = [
        {"type": "thinking", "thinking": "想", "signature": "sig"},
        {"type": "text", "text": "答"},
    ]
    loop = _loop(
        "loop_1",
        (_turn("turn_0", native_state=_native_state(owner, blocks),
               owner=_owner_dict(owner)),),
    )
    result = project_loops([loop], target=None, protocol=protocol)
    decision = result.decisions[0]
    assert decision.path == PATH_STRUCTURED
    assert decision.reason == "owner_unknown"


@pytest.mark.parametrize("budget", [100000, 150])
def test_trigger_projection_preserves_identity_quote_and_caption(budget):
    from quickquip.llm.history_projection import project_loops_with_budget

    loop = _loop("with_quote", (_turn("turn_0"),))
    loop = replace(loop, user_row={
        "content": "这个怎么样", "user_id": "123", "canonical_name": "Alice",
        "raw_content": "引用：QUOTE\n转发：FORWARD\n[图片：CAPTION]\n这个怎么样",
    })
    result = project_loops_with_budget(
        [loop], target=None, protocol="gemini", budget_tokens=budget,
    )
    trigger = result.messages[0].content
    assert all(value in trigger for value in ("Alice", "123", "QUOTE", "FORWARD", "CAPTION"))


def test_search_disabled_demotes_whole_loop_and_preserves_function_pairing():
    from copy import deepcopy
    from quickquip.llm.provider.openai_responses.request import serialize_input_items
    items = deepcopy(RESPONSES_OUTPUT_ITEMS)
    items.insert(0, {"type": "web_search_call", "id": "ws_test", "status": "completed",
                     "action": {"type": "search", "query": "weather"},
                     "encrypted_content": "opaque-search"})
    loop = _loop("loop_1", (_responses_turn(
        "turn_0", items=items, tools=(_tool_exec(
            "exec_0", provider_call_id="call_resp_identity"),), owner=RESPONSES_OWNER),))
    enabled = project_loops([loop], target=RESPONSES_OWNER, protocol="openai_responses")
    disabled = project_loops([loop], target=RESPONSES_OWNER, protocol="openai_responses",
                             responses_search_enabled=False)
    assert enabled.decisions[0].path == PATH_NATIVE
    assert disabled.decisions[0].reason == "native_search_disabled"
    wire = serialize_input_items(disabled.messages, [[] for _ in disabled.messages],
                                 provider_id="test")
    assert not any(i.get("type") in {"web_search_call", "reasoning"} for i in wire)
    declared = [i["call_id"] for i in wire if i.get("type") == "function_call"]
    answered = [i["call_id"] for i in wire if i.get("type") == "function_call_output"]
    assert declared and declared == answered
    assert loop.turns[0].native_state["blocks"] == items


def test_recall_cleanup_disallows_native_replay_across_protocols():
    # Simulate a pre-upgrade DB where turn 0 still retains native_state while
    # turn 1 is marked recall_cleanup / redacted.
    t0_claude = _turn(
        "turn_0",
        text="old native",
        tools=(_tool_exec("exec_0", status="succeeded", result=None),),
        native_state=_native_state(
            OWNER, [{"type": "thinking", "thinking": "secret", "signature": "sig-1"}],
        ),
        owner=_owner_dict(OWNER),
    )
    t0_claude = replace(
        t0_claude,
        tools=(replace(t0_claude.tools[0], result_omission_reason="recall_cleanup"),),
    )
    t1_redacted = replace(
        _turn("turn_1", text=""),
        native_omission_reason="recall_cleanup",
        text_policy="redacted",
    )
    claude_loop = _loop("loop_recall_claude", (t0_claude, t1_redacted))
    claude_res = project_loops([claude_loop], target=OWNER, protocol="claude")
    assert claude_res.decisions[0].path == PATH_ARCHIVE
    assert claude_res.decisions[0].reason == "recall_cleanup"

    # Non-Claude with recall_cleanup falls back to PATH_STRUCTURED without
    # replaying native_content or thinking_blocks from sibling turns.
    gemini_owner = replace(OWNER, protocol="gemini")
    t0_gemini = _turn(
        "turn_0",
        text="old gemini",
        native_state=_native_state(
            gemini_owner, [{"text": "old gemini", "thought": True}],
        ),
        owner=_owner_dict(gemini_owner),
    )
    gemini_loop = _loop("loop_recall_gemini", (t0_gemini, t1_redacted))
    gemini_res = project_loops([gemini_loop], target=gemini_owner, protocol="gemini")
    assert gemini_res.decisions[0].path == PATH_STRUCTURED
    assert gemini_res.decisions[0].reason == "recall_cleanup"
    assert all(msg.native_content is None for msg in gemini_res.messages)
    assert all(not msg.thinking_blocks for msg in gemini_res.messages)
