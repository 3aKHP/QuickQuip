"""阶段 D 集成测试：Loop 投影历史、预算门禁、撤回/清空/归档领域操作。"""
from __future__ import annotations

from pathlib import Path

import pytest

from plugins.llm_runtime import LLMService
from quickquip.llm.provider import LLMRequest, LLMResponse
from tests.fixtures.configs import write_llm_config_bundle


async def test_frozen_tool_history_rebuilds_after_recall(tmp_path, patch_provider_builder):
    from quickquip.llm.epoch import EpochKey

    service = _store_service(tmp_path)
    _seed_loop_with_turn(service.store, text="RECALL_SENTINEL", qq_id="recall-sentinel")
    requests = []

    class Client:
        async def complete(self, request):
            requests.append(request)
            return LLMResponse(text="next answer", model=request.model)

    patch_provider_builder(lambda provider: Client())
    async def ask():
        await service.generate_reply(group_id=1001, user_id="4004", sender_name="B", prompt="next")

    await ask()
    settings = service.get_chat_settings(1001)
    key = EpochKey("1001", settings.provider_id, requests[0].model)
    first_epoch = service._epochs.current_id(key)
    assert any("RECALL_SENTINEL" in m.content for m in requests[0].messages)
    assert service.delete_message_from_context("1001", "recall-sentinel")
    await ask()
    assert service._epochs.current_id(key) != first_epoch
    assert not any("RECALL_SENTINEL" in m.content for m in requests[-1].messages)


def test_context_limit_keeps_latest_complete_loop_and_retention_advances(tmp_path):
    from quickquip.llm.epoch import EpochKey

    service = _store_service(tmp_path)
    _, record = _seed_loop_with_turn(service.store)
    loop = service.store.load_closed_loops("1001")[0]
    assert service.store.align_history_anchor("1001", record.message_row_id) == loop.anchor_row_id
    key = EpochKey("1001", "openai-main", "gpt-main")
    service._epochs.maybe_advance(
        key, store=service.store, params=service.config.resolve_epoch_params(),
    )
    previous = service._epochs.current_id(key)
    service.config.runtime.agent_record_max_bytes_per_scope = 1
    service.maintain_agent_retention("1001")
    assert not service.store.load_closed_loops("1001")
    assert service._epochs.current_anchor(key) > record.message_row_id
    assert service._epochs.current_id(key) != previous


def test_oversized_latest_loop_remains_complete_without_repeated_epoch_resets(tmp_path):
    from quickquip.llm.epoch import EpochKey, EpochParams

    service = _store_service(tmp_path)
    handle, _ = _seed_loop_with_turn(service.store)
    with service.store._connect() as conn:
        conn.executemany(
            "INSERT INTO conversation_messages "
            "(group_id, role, content, agent_loop_id, created_at) "
            "VALUES ('1001', 'assistant', 'continued answer', ?, '2026-01-01')",
            [(handle.loop_id,)] * 1024,
        )
    key = EpochKey("1001", "openai-main", "gpt-main")
    params = EpochParams(context_tokens=100, hot_target_tokens=100, cap_tokens=200)
    service._epochs.maybe_advance(key, store=service.store, params=params)
    epoch_id = service._epochs.current_id(key)
    anchor = service._epochs.current_anchor(key)
    rows = service.store.list_conversation_messages_since("1001", anchor, limit=None)
    assert len(rows) == 1026
    assert rows[0]["role"] == "user"
    assert service._epochs.maybe_advance(key, store=service.store, params=params) is None
    assert service._epochs.force_advance_to_hot(key, store=service.store, params=params) is None
    assert service._epochs.current_id(key) == epoch_id


async def test_long_completion_refreshes_epoch_activity_even_on_error(
    tmp_path, patch_provider_builder,
):
    from quickquip.llm.epoch import EpochKey
    from quickquip.llm.provider import LLMProviderError

    service = _store_service(tmp_path)
    now = [1000.0]
    service._epochs._clock = lambda: now[0]
    requests = []

    class Client:
        async def complete(self, request):
            requests.append(request)
            now[0] += 600
            raise LLMProviderError("synthetic failure")

    patch_provider_builder(lambda provider: Client())
    await service.generate_reply(group_id=1001, user_id="4004", sender_name="B", prompt="next")
    settings = service.get_chat_settings(1001)
    key = EpochKey("1001", settings.provider_id, requests[0].model)
    state = next(s for s in service._epochs.snapshot() if s["model"] == key.model)
    assert state["last_activity_at"] == 1600


def _store_service(tmp_path: Path) -> LLMService:
    paths = write_llm_config_bundle(tmp_path)
    return LLMService(**paths)


def _seed_loop_with_turn(
    store, scope="1001", *, text="工具轮正文", qq_id="qq-1", tool_names=("get_identity",),
    native_blocks=None, owner=None,
):
    """落一个已关闭的带工具 Loop，返回 (handle-like ids, turn_row_id)。"""
    from quickquip.llm.agent_records import (
        DeliveryKind,
        DeliveryPlanItem,
        TextPolicy,
        ToolDeclarationRecord,
        ToolResultRecord,
        TriggerKind,
        TurnOutputStatus,
        TurnResponseRecord,
    )
    from quickquip.llm.store_parts.agent_records import (
        UserTriggerPayload,
    )

    handle = store.begin_loop(
        scope, 0, TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(user_id="2002", sender_name="镜子", content="查一下镜子是谁"),
    )
    turn_id = "turn_seed_0"
    record = store.commit_turn(
        handle,
        TurnResponseRecord(
            text=text,
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="tool_calls",
            owner=owner,
            native_state={"version": 1, "blocks": native_blocks} if native_blocks else None,
            parts=(
                {"type": "text_ref", "start": 0, "end": len(text), "origin": "model"},
                *({"type": "tool_ref", "execution_id": f"exec_seed_{i}"}
                  for i in range(len(tool_names))),
            ),
        ),
        [
            ToolDeclarationRecord(
                execution_id=f"exec_seed_{i}", call_index=i, provider_call_id=f"call_seed_{i}",
                tool_name=name, arguments_json='{"query":"镜子"}',
                arguments_omission_reason=None,
            )
            for i, name in enumerate(tool_names)
        ],
        [
            DeliveryPlanItem(
                delivery_id="dlv_seed_0", kind=DeliveryKind.TEXT_CHUNK, turn_id=turn_id,
                chunk_index=0, source_start=0, source_end=len(text),
            )
        ],
        turn_id=turn_id,
    )
    for i in range(len(tool_names)):
        store.mark_tool_started(handle, f"exec_seed_{i}")
        store.finish_tool(
            handle, f"exec_seed_{i}",
            ToolResultRecord(content="镜子是群友。", is_error=False, original_bytes=18),
        )
    attempt = store.start_delivery(handle, "dlv_seed_0")
    from quickquip.llm.agent_records import DeliveryReceipt, DeliveryStatus

    store.finish_delivery(attempt, DeliveryReceipt(status=DeliveryStatus.SENT, message_id=qq_id))
    store.close_loop(
        handle,
        __import__("quickquip.llm.agent_records", fromlist=["LoopStatus"]).LoopStatus.COMPLETED,
        None,
    )
    return handle, record


# ── 投影历史接入主链路 ─────────────────────────────────────────────


async def test_tool_loop_history_replays_with_tool_facts(tmp_path: Path, patch_provider_builder):
    service = _store_service(tmp_path)
    _seed_loop_with_turn(service.store)

    captured: list[LLMRequest] = []

    class SecondRoundClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            captured.append(request)
            return LLMResponse(text="基于历史工具事实回答。", model=request.model)

    patch_provider_builder(lambda provider: SecondRoundClient())
    await service.generate_reply(
        group_id=1001, user_id="4004", sender_name="4s", prompt="所以结论是？",
    )

    request = captured[0]
    roles = [m.role for m in request.messages]
    assert "tool" in roles  # 历史中的工具事实进入下次请求（§11.2 五轮主例断言面）
    tool_message = next(m for m in request.messages if m.role == "tool")
    assert "镜子是群友" in tool_message.content
    assistant_with_calls = [
        m for m in request.messages if m.role == "assistant" and m.tool_calls
    ]
    assert assistant_with_calls, "历史投影必须带工具调用声明"
    # user 触发与工具配对：call id 一致。
    call = assistant_with_calls[0].tool_calls[0]
    assert any(m.tool_call_id == call.id for m in request.messages if m.role == "tool")


# ── 撤回（§9.2） ──────────────────────────────────────────────────


async def test_reply_crop_detaches_turn_and_preserves_session_and_tool_evidence(tmp_path):
    service = _store_service(tmp_path)
    handle, _ = _seed_loop_with_turn(service.store)
    store = service.store
    identity, generation = store.get_or_create_chat_session("1001")
    store.append_session_reply("1001", identity, generation, user_message=None,
                               assistant_text="retained reply", keep_last=1)
    assert [row["content"] for row in store.list_recent_conversation_messages("1001", 10)] == [
        "retained reply"
    ]
    loop = store.load_closed_loops("1001")[0]
    assert loop.loop_id == handle.loop_id
    assert loop.turns[0].message_row_id is None
    assert loop.turns[0].tools[0].result["content"] == "镜子是群友。"
    assert loop.turns[0].deliveries[0].qq_message_ids == ("qq-1",)
    assert store.get_chat_session("1001") == identity


async def test_delete_assistant_keeps_detached_redacted_turn(tmp_path):
    service = _store_service(tmp_path)
    _, record = _seed_loop_with_turn(service.store)
    assert service.store.delete_turn_by_message_row("1001", record.message_row_id)
    turn = service.store.load_closed_loops("1001")[0].turns[0]
    assert turn.message_row_id is None
    assert turn.text == "" and turn.parts == ()
    assert turn.text_policy == "redacted"
    assert turn.tools[0].result is None and turn.tools[0].arguments_json is None
    assert turn.deliveries == ()


async def test_recall_by_qq_id_masks_chunk_and_clears_evidence(tmp_path: Path):
    service = _store_service(tmp_path)
    _seed_loop_with_turn(service.store, text="这一段会被撤回。", qq_id="qq-9")

    hit = service.delete_message_from_context("1001", "qq-9")
    assert hit is True

    store = service.store
    with store._connect() as conn:
        row = conn.execute(
            "SELECT content FROM conversation_messages "
            "WHERE agent_loop_id IS NOT NULL AND role='assistant'"
        ).fetchone()
        delivery = conn.execute(
            "SELECT recall_status FROM agent_deliveries WHERE delivery_id='dlv_seed_0'"
        ).fetchone()
        execution = conn.execute(
            "SELECT result_json, result_omission_reason FROM agent_tool_executions "
            "WHERE execution_id='exec_seed_0'"
        ).fetchone()
    assert "▇" in row["content"]  # 等 code point 遮蔽，保留坐标
    assert delivery["recall_status"] == "recalled"
    assert execution["result_json"] is None  # 工具证据清理
    assert execution["result_omission_reason"] == "recall_cleanup"
    # 重复 recall 幂等：不再命中。
    assert service.delete_message_from_context("1001", "qq-9") is True  # 已 recalled，仍算命中定位


async def test_recall_user_trigger_deletes_whole_loop(tmp_path: Path):
    service = _store_service(tmp_path)
    handle, record = _seed_loop_with_turn(service.store)

    hit = service.delete_message_from_context("1001", "trigger-nonexistent")
    assert hit is False
    # 用 user 行 message_id 触发整 Loop 删除（§9.3）。
    with service.store._connect() as conn:
        anchor = conn.execute(
            "SELECT id FROM conversation_messages WHERE role='user' AND agent_loop_id=?",
            (handle.loop_id,),
        ).fetchone()["id"]
        conn.execute(
            "UPDATE conversation_messages SET message_id='trigger-1' WHERE id=?", (anchor,)
        )
        conn.commit()
    assert service.delete_message_from_context("1001", "trigger-1") is True
    loops = service.store.load_closed_loops("1001")
    assert loops == []


# ── 清空（§9.3） ──────────────────────────────────────────────────


async def test_clear_context_purges_loops_and_bumps_generation(tmp_path: Path):
    service = _store_service(tmp_path)
    _seed_loop_with_turn(service.store)
    service.clear_group_context(1001)

    store = service.store
    assert store.load_closed_loops("1001") == []
    generation, _ = store.agent_scope_state("1001")
    assert generation == 1
    with store._connect() as conn:
        orphans = conn.execute(
            "SELECT COUNT(*) c FROM agent_turns t "
            "LEFT JOIN agent_loops l ON l.loop_id=t.loop_id WHERE l.loop_id IS NULL"
        ).fetchone()["c"]
    assert orphans == 0  # 侧表无孤儿（阶段 B 验收面）


# ── 私聊归档（§9.4） ──────────────────────────────────────────────


async def test_private_archive_roundtrip_migrates_loops(tmp_path: Path):
    service = _store_service(tmp_path)
    service.set_chat_enabled(4004, True, chat_type="private")
    handle, record = _seed_loop_with_turn(service.store, scope="private:4004")

    result = service.end_private_session(4004, save=True)
    assert result["archive_number"] == 1
    store = service.store
    migrated = store.load_closed_loops("archive:4004:1")
    assert len(migrated) == 1
    assert migrated[0].loop_id == handle.loop_id  # Loop ID 不变
    with store._connect() as conn:
        stray = conn.execute(
            "SELECT COUNT(*) c FROM conversation_messages WHERE group_id='private:4004'"
        ).fetchone()["c"]
    assert stray == 0

    resume = service.resume_private_session(4004, 1)
    assert resume["archive_number"] == 1
    restored = store.load_closed_loops("private:4004")
    assert len(restored) == 1
    assert restored[0].turns[0].text == migrated[0].turns[0].text


# ── 预算门禁（§8.3） ──────────────────────────────────────────────


async def test_request_budget_gate_blocks_oversized_input(
    tmp_path: Path, patch_provider_builder, monkeypatch
):
    service = _store_service(tmp_path)

    called = {"count": 0}

    class NeverClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            called["count"] += 1
            return LLMResponse(text="不应到达", model=request.model)

    patch_provider_builder(lambda provider: NeverClient())
    monkeypatch.setattr(service.config.runtime, "request_input_token_budget", 200)

    result = await service.generate_reply(
        group_id=1001, user_id="2002", sender_name="镜子",
        prompt="长" * 900,
    )
    assert called["count"] == 0  # 预算门禁先于 provider
    assert "上下文" in result["reply"]
    assert result["llm_used"] is False


def test_config_parses_budget_and_retention_fields(tmp_path: Path):
    from tests.fixtures.configs import MIN_LLM_CONFIG_TOML

    toml = MIN_LLM_CONFIG_TOML.replace(
        "tool_max_rounds = 2",
        "tool_max_rounds = 2\nrequest_input_token_budget = 50000\nagent_record_retention_days = 14",
    )
    paths = write_llm_config_bundle(tmp_path, config_toml=toml)
    service = LLMService(**paths)
    assert service.config.runtime.request_input_token_budget == 50000
    assert service.config.runtime.agent_record_retention_days == 14


@pytest.mark.parametrize("protocol", ["openai", "claude", "gemini", "openai_responses"])
async def test_retired_discovery_names_and_old_mcp_alias_replay_without_execution(
    llm_service, monkeypatch, patch_provider_builder, protocol,
):
    from dataclasses import asdict, replace

    from quickquip.llm.provider import build_provider_client
    from quickquip.llm.tools import LLMToolSpec

    names = ("tool_search", "tool_list", "mcp_tavily_tavily_search")
    base = llm_service.config.providers["openai-main"]
    provider = replace(base, protocol=protocol, fingerprint_runtime=None, stream_enabled=False)
    llm_service.config = replace(llm_service.config, providers={base.id: provider})
    if protocol == "claude":
        from quickquip.llm.provider.owner import build_response_owner, primary_endpoint_url

        owner = build_response_owner(provider, primary_endpoint_url(provider, base.default_model),
                                     base.default_model)
        blocks = [{"type": "tool_use", "id": f"call_seed_{i}", "name": name, "input": {}}
                  for i, name in enumerate(names)]
        _seed_loop_with_turn(
            llm_service.store, tool_names=names, native_blocks=blocks, owner=asdict(owner),
        )
    else:
        _seed_loop_with_turn(llm_service.store, tool_names=names)
    monkeypatch.setenv(base.api_key_env, "fixture-key")
    executed = []

    for name in names:
        llm_service.tool_registry.register(
            LLMToolSpec(name, "historical", {"type": "object"}),
            lambda args, ctx, name=name: executed.append(name),
        )
    payloads = []

    class Client:
        async def complete(self, request):
            wire_client = build_provider_client(provider)
            _, _, payload = await wire_client._build_request_parts(request)
            payloads.append(payload)
            return LLMResponse(text="续答", model=request.model)

    patch_provider_builder(lambda _provider: Client())
    await llm_service.generate_reply(group_id=1001, user_id=2003, sender_name="A", prompt="继续")
    assert not executed and len(payloads) == 1
    payload = payloads[0]
    if protocol == "openai":
        messages = payload["messages"]
        calls = [(call["id"], call["function"]["name"])
                 for message in messages for call in message.get("tool_calls", [])]
        replies = [message["tool_call_id"] for message in messages if message["role"] == "tool"]
    elif protocol == "claude":
        blocks = [block for message in payload["messages"] if isinstance(message["content"], list)
                  for block in message["content"]]
        calls = [(block["id"], block["name"]) for block in blocks if block["type"] == "tool_use"]
        replies = [block["tool_use_id"] for block in blocks if block["type"] == "tool_result"]
    elif protocol == "gemini":
        parts = [part for content in payload["contents"] for part in content["parts"]]
        calls = [(part["functionCall"]["id"], part["functionCall"]["name"])
                 for part in parts if "functionCall" in part]
        replies = [part["functionResponse"]["id"] for part in parts if "functionResponse" in part]
    else:
        calls = [(item["call_id"], item["name"]) for item in payload["input"]
                 if item.get("type") == "function_call"]
        replies = [item["call_id"] for item in payload["input"]
                   if item.get("type") == "function_call_output"]
    assert [name for _, name in calls] == list(names)
    assert [call_id for call_id, _ in calls] == replies


async def test_late_image_turn_cannot_replace_new_shared_surface(
    llm_service, patch_provider_builder,
):
    import asyncio
    from dataclasses import replace

    from quickquip.llm.epoch import EpochKey
    from quickquip.llm.image_preprocessor import ImageDescription

    started, released = asyncio.Event(), asyncio.Event()
    requests = []

    class Preprocessor:
        async def describe_images(self, urls, *, session=None, epoch_id=None):
            started.set()
            await released.wait()
            return [ImageDescription(url, "图片转述", True) for url in urls]

    class Client:
        async def complete(self, request):
            requests.append(request)
            return LLMResponse(text="回答", model=request.model)

    async def chat(user_id, **kwargs):
        return await llm_service.generate_reply(
            group_id=1001, user_id=user_id, sender_name="测试", prompt="测试问题",
            recent_messages=[], **kwargs,
        )

    patch_provider_builder(lambda provider: Client())
    service = llm_service
    service.config.providers["openai-main"].non_vision_models = ["gpt-test"]
    service.image_preprocessor = Preprocessor()
    await chat(2001)
    initial = requests[0]
    older = asyncio.create_task(chat(2002, image_urls=["https://example.test/image.png"]))
    try:
        await asyncio.wait_for(started.wait(), 3)
        service.config = replace(service.config, revision=2, tools=replace(
            service.config.tools, enabled=["draw_svg"],
        ))
        await chat(2003)
        newer = requests[1]
    finally:
        released.set()
        await asyncio.wait_for(older, 3)
    late = requests[2]
    assert len(requests) == 3
    assert "draw_svg" in {spec.name for spec in newer.tools}
    assert late.tools == initial.tools
    assert len({initial.epoch_id, newer.epoch_id, late.epoch_id}) == 3
    assert service._epochs.current_id(EpochKey("1001", "openai-main", "gpt-test")) == newer.epoch_id


async def test_budget_retry_reuses_frozen_tools_and_static_system(
    llm_service, patch_provider_builder, monkeypatch,
):
    from quickquip.llm.request_budget import RequestBudgetExceeded

    requests = []
    assemblies = []

    class Client:
        async def complete(self, request):
            requests.append(request)
            return LLMResponse(text="回答", model=request.model)

    def check(config, provider, request):
        assemblies.append(request)
        if len(assemblies) == 1:
            raise RequestBudgetExceeded("forced retry")

    llm_service.remember_memory("1001", "用于测试预算降级的记忆")
    patch_provider_builder(lambda _: Client())
    monkeypatch.setattr("quickquip.llm.service.enforce_request_budget", check)
    result = await llm_service.generate_reply(
        group_id=1001, user_id=2002, sender_name="测试", prompt="测试问题", recent_messages=[],
    )
    assert result["reply"] == "回答"
    assert len(assemblies) >= 2
    assert all(request.tools == assemblies[0].tools for request in [*assemblies, *requests])
    assert all(request.system_prompt == assemblies[0].system_prompt for request in requests)


async def test_delete_turn_clears_loop_wide_non_public_evidence_without_bumping_generation(
    tmp_path: Path,
):
    from quickquip.llm.agent_records import (
        DeliveryKind,
        DeliveryPlanItem,
        LoopStatus,
        TextPolicy,
        ToolDeclarationRecord,
        ToolResultRecord,
        TriggerKind,
        TurnOutputStatus,
        TurnResponseRecord,
    )
    from quickquip.llm.store_parts.agent_records import UserTriggerPayload

    service = _store_service(tmp_path)
    store = service.store
    gen_before, _ = store.agent_scope_state("1001")
    handle = store.begin_loop(
        "1001",
        gen_before,
        TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(user_id="4004", sender_name="4s", content="查两轮"),
    )
    t0 = store.commit_turn(
        handle,
        TurnResponseRecord(
            text="第一轮敏感回复",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="tool_calls",
            parts=(
                {"type": "text_ref", "start": 0, "end": 7, "origin": "model"},
                {"type": "tool_ref", "execution_id": "exec_lw_0"},
            ),
            native_state={
                "version": 1,
                "blocks": [{"type": "text", "text": "第一轮敏感回复"}],
            },
            owner={"provider_id": "p", "protocol": "claude", "wire_model": "m",
                   "display_model": "m", "endpoint_fingerprint": "ef",
                   "profile_fingerprint": "pf"},
        ),
        [
            ToolDeclarationRecord(
                execution_id="exec_lw_0",
                call_index=0,
                provider_call_id="call_lw_0",
                tool_name="search_web",
                arguments_json='{"q":"secret0"}',
                arguments_omission_reason=None,
            )
        ],
        [
            DeliveryPlanItem(
                delivery_id="dlv_lw_0",
                kind=DeliveryKind.TEXT_CHUNK,
                turn_id="turn_lw_0",
                chunk_index=0,
                source_start=0,
                source_end=7,
            )
        ],
        turn_id="turn_lw_0",
    )
    store.mark_tool_started(handle, "exec_lw_0")
    store.finish_tool(
        handle,
        "exec_lw_0",
        ToolResultRecord(content="RESULT_0", is_error=False, original_bytes=8),
    )

    store.commit_turn(
        handle,
        TurnResponseRecord(
            text="第二轮回复",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="tool_calls",
            parts=(
                {"type": "text_ref", "start": 0, "end": 5, "origin": "model"},
                {"type": "tool_ref", "execution_id": "exec_lw_1"},
            ),
            native_state={
                "version": 1,
                "blocks": [{"type": "text", "text": "第二轮回复"}],
            },
            owner={"provider_id": "p", "protocol": "claude", "wire_model": "m",
                   "display_model": "m", "endpoint_fingerprint": "ef",
                   "profile_fingerprint": "pf"},
            search_summary={
                "version": 1,
                "queries": ["secret query"],
                "sources": [{"title": "S", "url": "https://example.com/s"}],
            },
        ),
        [
            ToolDeclarationRecord(
                execution_id="exec_lw_1",
                call_index=0,
                provider_call_id="call_lw_1",
                tool_name="search_web",
                arguments_json='{"q":"secret1"}',
                arguments_omission_reason=None,
            )
        ],
        [],
        turn_id="turn_lw_1",
    )
    store.mark_tool_started(handle, "exec_lw_1")
    store.finish_tool(
        handle,
        "exec_lw_1",
        ToolResultRecord(content="RESULT_1", is_error=False, original_bytes=8),
    )
    store.close_loop(handle, LoopStatus.COMPLETED, None)

    assert store.delete_turn_by_message_row("1001", t0.message_row_id) is True

    gen_after, _ = store.agent_scope_state("1001")
    assert gen_after == gen_before

    loaded = store.load_closed_loops("1001")
    assert len(loaded) == 1
    turn0, turn1 = loaded[0].turns
    assert turn0.message_row_id is None
    assert turn0.text_policy == "redacted"
    assert turn0.parts == ()
    assert turn0.deliveries == ()
    # Sibling turn keeps its visible text while losing all non-public evidence.
    assert turn1.text == "第二轮回复"
    assert turn1.text_policy == "allowed"
    for turn in (turn0, turn1):
        assert turn.native_state is None
        assert turn.native_omission_reason == "recall_cleanup"
        assert turn.owner is None
        assert turn.presentation is None
        assert turn.search_summary is None
        assert turn.tools[0].arguments_json is None
        assert turn.tools[0].arguments_omission_reason == "recall_cleanup"
        assert turn.tools[0].result is None
        assert turn.tools[0].result_omission_reason == "recall_cleanup"
        assert turn.tools[0].outbound_media == []


async def test_finish_tool_on_closed_loop_omits_body_and_media(tmp_path: Path):
    from quickquip.llm.agent_records import (
        LoopStatus,
        TextPolicy,
        ToolDeclarationRecord,
        ToolExecutionStatus,
        ToolResultRecord,
        TriggerKind,
        TurnOutputStatus,
        TurnResponseRecord,
    )
    from quickquip.llm.store_parts.agent_records import UserTriggerPayload

    service = _store_service(tmp_path)
    store = service.store
    gen, _ = store.agent_scope_state("1001")
    handle = store.begin_loop(
        "1001",
        gen,
        TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(user_id="4004", sender_name="4s", content="迟到工具"),
    )
    store.commit_turn(
        handle,
        TurnResponseRecord(
            text="等待工具",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="tool_calls",
            parts=({"type": "tool_ref", "execution_id": "exec_late_0"},),
        ),
        [
            ToolDeclarationRecord(
                execution_id="exec_late_0",
                call_index=0,
                provider_call_id="call_late_0",
                tool_name="fetch_page",
                arguments_json='{"url":"https://example.com"}',
                arguments_omission_reason=None,
            )
        ],
        [],
        turn_id="turn_late_0",
    )
    store.mark_tool_started(handle, "exec_late_0")
    store.close_loop(handle, LoopStatus.INTERRUPTED, "timeout")

    with store._connect() as conn:
        before_bytes = conn.execute(
            "SELECT record_bytes FROM agent_loops WHERE loop_id = ?", (handle.loop_id,)
        ).fetchone()["record_bytes"]

    store.finish_tool(
        handle,
        "exec_late_0",
        ToolResultRecord(
            content="LATE_SECRET_PAYLOAD",
            is_error=False,
            original_bytes=19,
            status=ToolExecutionStatus.SUCCEEDED,
        ),
        outbound_media=[{"kind": "image", "url": "https://example.com/late.png"}],
    )

    with store._connect() as conn:
        row = conn.execute(
            "SELECT status, result_json, outbound_media_json, result_omission_reason "
            "FROM agent_tool_executions WHERE execution_id = 'exec_late_0'"
        ).fetchone()
        after_bytes = conn.execute(
            "SELECT record_bytes FROM agent_loops WHERE loop_id = ?", (handle.loop_id,)
        ).fetchone()["record_bytes"]
    assert row["status"] == "succeeded"
    assert row["result_json"] is None
    assert row["outbound_media_json"] is None
    assert row["result_omission_reason"] == "late_completion"
    assert after_bytes == before_bytes


async def test_loops_with_tools_filters_by_scope_key(tmp_path: Path):
    service = _store_service(tmp_path)
    handle, _ = _seed_loop_with_turn(service.store)
    assert service.store.loops_with_tools("1001", [handle.loop_id]) == {handle.loop_id}
    assert service.store.loops_with_tools("9999", [handle.loop_id]) == set()


async def test_commit_turn_on_redacted_open_loop_omits_non_public_evidence(tmp_path: Path):
    import json
    from quickquip.llm.agent_records import (
        LoopStatus,
        TextPolicy,
        ToolDeclarationRecord,
        TriggerKind,
        TurnOutputStatus,
        TurnResponseRecord,
    )
    from quickquip.llm.store_parts.agent_records import UserTriggerPayload

    service = _store_service(tmp_path)
    store = service.store
    gen, _ = store.agent_scope_state("1001")
    handle = store.begin_loop(
        "1001",
        gen,
        TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(user_id="4004", sender_name="4s", content="开放撤回"),
    )
    t0 = store.commit_turn(
        handle,
        TurnResponseRecord(
            text="首轮回复",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="tool_calls",
            parts=({"type": "text_ref", "start": 0, "end": 4, "origin": "model"},),
        ),
        [],
        [],
        turn_id="turn_open_redacted_0",
    )
    assert store.delete_turn_by_message_row("1001", t0.message_row_id) is True

    store.commit_turn(
        handle,
        TurnResponseRecord(
            text="次轮回复",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="tool_calls",
            parts=(
                {"type": "text_ref", "start": 0, "end": 4, "origin": "model"},
                {"type": "native_ref", "index": 0},
                {"type": "tool_ref", "execution_id": "exec_open_redacted_1"},
            ),
            native_state={
                "version": 1,
                "blocks": [{"type": "text", "text": "SECRET_NATIVE"}],
            },
            owner={"provider_id": "p", "protocol": "claude", "wire_model": "m",
                   "display_model": "m", "endpoint_fingerprint": "ef",
                   "profile_fingerprint": "pf"},
            search_summary={
                "version": 1,
                "queries": ["SECRET_QUERY"],
                "sources": [{"title": "S", "url": "https://example.com/secret"}],
            },
        ),
        [
            ToolDeclarationRecord(
                execution_id="exec_open_redacted_1",
                call_index=0,
                provider_call_id="call_open_redacted_1",
                tool_name="search_web",
                arguments_json='{"q":"SECRET_ARG"}',
                arguments_omission_reason=None,
            )
        ],
        [],
        turn_id="turn_open_redacted_1",
    )
    store.close_loop(handle, LoopStatus.COMPLETED, None)

    with store._connect() as conn:
        t1 = conn.execute(
            "SELECT parts_json, native_state_json, native_omission_reason, "
            "owner_json, presentation_json, search_summary_json "
            "FROM agent_turns WHERE turn_id = 'turn_open_redacted_1'"
        ).fetchone()
        ex = conn.execute(
            "SELECT arguments_json, arguments_omission_reason "
            "FROM agent_tool_executions WHERE execution_id = 'exec_open_redacted_1'"
        ).fetchone()
    assert t1["native_state_json"] is None
    assert t1["native_omission_reason"] == "recall_cleanup"
    assert t1["owner_json"] is None
    assert t1["presentation_json"] is None
    assert t1["search_summary_json"] is None
    assert all(p["type"] != "native_ref" for p in json.loads(t1["parts_json"])["parts"])
    assert ex["arguments_json"] is None
    assert ex["arguments_omission_reason"] == "recall_cleanup"


async def test_load_one_loop_masks_pre_upgrade_partially_cleaned_sibling_turn(tmp_path: Path):
    import json
    from quickquip.llm.agent_records import (
        LoopStatus,
        TextPolicy,
        ToolDeclarationRecord,
        ToolResultRecord,
        TriggerKind,
        TurnOutputStatus,
        TurnResponseRecord,
    )
    from quickquip.llm.history_projection import PATH_STRUCTURED, project_loops
    from quickquip.llm.store_parts.agent_records import UserTriggerPayload

    service = _store_service(tmp_path)
    store = service.store
    gen, _ = store.agent_scope_state("1001")
    handle = store.begin_loop(
        "1001",
        gen,
        TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(user_id="4004", sender_name="4s", content="旧库兼容"),
    )
    store.commit_turn(
        handle,
        TurnResponseRecord(
            text="兄弟轮",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="tool_calls",
            parts=(
                {"type": "text_ref", "start": 0, "end": 3, "origin": "model"},
                {"type": "tool_ref", "execution_id": "exec_legacy_sib_0"},
            ),
            native_state={
                "version": 1,
                "blocks": [{"type": "text", "text": "SIB_NATIVE"}],
            },
            owner={"provider_id": "p", "protocol": "gemini", "wire_model": "m",
                   "display_model": "m", "endpoint_fingerprint": "ef",
                   "profile_fingerprint": "pf"},
            search_summary={
                "version": 1,
                "queries": ["SIB_QUERY"],
                "sources": [{"title": "S", "url": "https://example.com/sib"}],
            },
        ),
        [
            ToolDeclarationRecord(
                execution_id="exec_legacy_sib_0",
                call_index=0,
                provider_call_id="call_legacy_sib_0",
                tool_name="search_web",
                arguments_json='{"q":"SIB_ARG"}',
                arguments_omission_reason=None,
            )
        ],
        [],
        turn_id="turn_legacy_sib_0",
    )
    store.mark_tool_started(handle, "exec_legacy_sib_0")
    store.finish_tool(
        handle,
        "exec_legacy_sib_0",
        ToolResultRecord(content="SIB_RESULT", is_error=False, original_bytes=10),
    )
    store.commit_turn(
        handle,
        TurnResponseRecord(
            text="被撤回轮",
            text_policy=TextPolicy.ALLOWED,
            output_status=TurnOutputStatus.VISIBLE,
            finish_reason="stop",
            parts=({"type": "text_ref", "start": 0, "end": 4, "origin": "model"},),
        ),
        [],
        [],
        turn_id="turn_legacy_sib_1",
    )
    store.close_loop(handle, LoopStatus.COMPLETED, None)

    # Simulate a pre-upgrade DB row where only turn 1 was marked redacted.
    with store._connect() as conn:
        conn.execute(
            "UPDATE agent_turns SET text_policy = 'redacted', "
            "native_omission_reason = 'recall_cleanup' "
            "WHERE turn_id = 'turn_legacy_sib_1'"
        )
        conn.commit()

    loop = store.load_closed_loops("1001")[0]
    sib = loop.turns[0]
    assert sib.native_state is None
    assert sib.native_omission_reason == "recall_cleanup"
    assert sib.owner is None
    assert sib.presentation is None
    assert sib.search_summary is None
    assert sib.tools[0].arguments_json is None
    assert sib.tools[0].arguments_omission_reason == "recall_cleanup"
    assert sib.tools[0].result is None
    assert sib.tools[0].result_omission_reason == "recall_cleanup"
    assert sib.tools[0].outbound_media == []

    projected = project_loops([loop], target=None, protocol="gemini")
    assert projected.decisions[0].path == PATH_STRUCTURED
    assert projected.decisions[0].reason == "recall_cleanup"
    assert all("SIB_RESULT" not in m.content for m in projected.messages)
    assert all("SIB_QUERY" not in m.content for m in projected.messages)
    assert all(
        "SIB_ARG" not in json.dumps(tc.arguments_json, ensure_ascii=False)
        for m in projected.messages
        for tc in m.tool_calls
    )
