from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from quickquip.llm.epoch import EpochKey, EpochManager
from quickquip.llm.image_preprocessor import ImageDescription
from quickquip.llm.provider import LLMGeneratedImage, LLMProviderError, LLMResponse
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts.agent_records import HistoryMutation
from quickquip.llm.tools import LLMInlineImage, LLMToolCall, LLMToolOutput
from tests.fixtures.provider_stubs import StubProviderClient, StubToolCallingProviderClient


async def _reply(service, **overrides):
    args = dict(group_id=1001, user_id=2002, sender_name="user", prompt="hello")
    args.update(overrides)
    return await service.generate_reply(**args)


async def test_chat_identity_survives_rounds_model_persona_idle_crop_and_restart(
    llm_service, patch_provider_builder,
):
    now = [0.0]
    llm_service._epochs = EpochManager(clock=lambda: now[0])
    llm_service.config.runtime = replace(
        llm_service.config.runtime,
        epoch_cold_idle_seconds=1, epoch_cold_trigger_tokens=100, epoch_cold_target_tokens=50,
    )
    stub = StubProviderClient()
    patch_provider_builder(lambda provider: stub)
    await _reply(llm_service)
    original = stub.last_request.session
    original_epoch = stub.last_request.epoch_id
    await _reply(llm_service)
    assert stub.last_request.epoch_id == original_epoch
    for _ in range(8):
        llm_service.store.append_conversation_message("1001", "u", "user", "context " * 40)
        llm_service.store.append_conversation_message("1001", None, "assistant", "answer " * 40)
    key = EpochKey("1001", "openai-main", "gpt-test")
    old_anchor = llm_service._epochs.current_anchor(key)
    now[0] = 10.0
    await _reply(llm_service, user_id=2003)
    assert llm_service._epochs.current_anchor(key) > old_anchor
    assert stub.last_request.epoch_id != original_epoch
    assert stub.last_request.session == original
    llm_service.set_group_model(1001, "openai-main", "gpt-alt")
    llm_service.set_group_persona(1001, "default")
    await _reply(llm_service)
    assert stub.last_request.session == original
    llm_service.set_group_enabled(1001, False)
    await _reply(llm_service)
    assert llm_service.store.get_chat_session("1001") == original
    llm_service.set_group_enabled(1001, True)
    before_restart = stub.last_request.epoch_id
    llm_service.store = LLMStore(llm_service.store.path)
    llm_service._epochs = EpochManager(clock=lambda: now[0])
    await _reply(llm_service)
    assert stub.last_request.epoch_id != before_restart
    assert stub.last_request.session == original
    llm_service.clear_context(1001)
    await _reply(llm_service)
    assert stub.last_request.session != original


async def test_tool_continuation_keeps_the_frozen_identity(
    llm_service, patch_provider_builder,
):
    stub = StubToolCallingProviderClient()
    patch_provider_builder(lambda provider: stub)
    await _reply(llm_service)
    assert len(stub.requests) >= 2
    identity = llm_service.store.get_chat_session("1001")
    assert all(request.session == identity for request in stub.requests)
    assert len({request.epoch_id for request in stub.requests}) == 1
    assert stub.requests[0].epoch_id is not None


async def test_clear_during_legacy_model_call_drops_late_reply(
    llm_service, patch_provider_builder,
):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    class Client:
        async def complete(self, request):
            requests.append(request)
            started.set()
            await release.wait()
            return LLMResponse(text="late answer", model=request.model)

    patch_provider_builder(lambda provider: Client())
    task = asyncio.create_task(_reply(llm_service, store_user_message=False))
    await asyncio.wait_for(started.wait(), 5)
    original = requests[0].session
    llm_service.clear_context(1001)
    release.set()
    result = await task
    assert result["reply"] == ""
    assert result["cancelled_reason"] == "session_invalidated"
    assert llm_service.store.count_conversation_messages("1001") == 0
    assert llm_service.store.get_chat_session("1001") is None
    replacement, _ = llm_service.store.get_or_create_chat_session("1001")
    assert replacement != original


async def test_clear_during_preprocessing_prevents_main_dispatch(
    llm_service, patch_provider_builder,
):
    started, release = asyncio.Event(), asyncio.Event()
    observed = []

    class Preprocessor:
        async def describe_images(self, urls, *, session=None, epoch_id=None):
            observed.append(session)
            started.set()
            await release.wait()
            return [ImageDescription(url, "description", True) for url in urls]

    stub = StubProviderClient()
    patch_provider_builder(lambda provider: stub)
    llm_service.config.providers["openai-main"].non_vision_models.append("gpt-test")
    llm_service.image_preprocessor = Preprocessor()
    task = asyncio.create_task(_reply(llm_service, image_urls=["https://example.test/a.png"]))
    await asyncio.wait_for(started.wait(), 5)
    assert observed == [llm_service.store.get_chat_session("1001")]
    llm_service.clear_context(1001)
    release.set()
    result = await task
    assert result["cancelled_reason"] == "session_invalidated"
    assert stub.last_request is None


async def test_store_failure_stops_dispatch_and_empty_input_does_not_allocate(
    llm_service, patch_provider_builder,
):
    stub = StubProviderClient()
    patch_provider_builder(lambda provider: stub)
    await _reply(llm_service, prompt="")
    assert llm_service.store.get_chat_session("1001") is None
    llm_service.store._unavailable = True
    result = await _reply(llm_service)
    assert result["llm_used"] is False
    assert "存储" in result["reply"]
    assert stub.last_request is None


async def test_archive_inflight_loop_and_resume_do_not_block_next_round(
    llm_service, patch_provider_builder,
):
    started, release = asyncio.Event(), asyncio.Event()

    class Client:
        async def complete(self, request):
            started.set()
            await release.wait()
            return LLMResponse(text="late", model=request.model)

    llm_service.start_private_session(2002)
    original = llm_service.store.get_chat_session("private:2002")
    patch_provider_builder(lambda provider: Client())
    args = dict(user_id=2002, sender_name="user", prompt="hello")
    task = asyncio.create_task(llm_service.generate_private_reply(**args))
    await asyncio.wait_for(started.wait(), 5)
    archived = llm_service.end_private_session(2002)
    assert archived["archive_number"] == 1
    with llm_service.store._connect() as conn:
        pending = conn.execute(
            "SELECT COUNT(*) FROM agent_loops WHERE closed_at IS NULL",
        ).fetchone()
        assert pending[0] == 0
    llm_service.resume_private_session(2002, 1)
    assert llm_service.store.get_chat_session("private:2002") == original
    release.set()
    assert (await task)["cancelled_reason"] == "session_invalidated"
    stub = StubProviderClient()
    patch_provider_builder(lambda provider: stub)
    result = await llm_service.generate_private_reply(**args)
    assert "stub::" in result["reply"]
    assert stub.last_request.session == original
    assert llm_service._scope_gate.bypassed_count == 0


@pytest.mark.parametrize("error_type", [LLMProviderError, RuntimeError])
@pytest.mark.parametrize("mutation", ["none", "clear", "recall"])
async def test_failed_continuation_only_returns_images_for_current_session(
    llm_service, patch_provider_builder, monkeypatch, error_type, mutation,
):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    monkeypatch.setattr(
        "quickquip.llm.generated_images.generated_image_allowed", lambda *args: True,
    )

    class Client:
        async def complete(self, request):
            calls.append(request)
            if len(calls) == 1:
                return LLMResponse(
                    text="", model=request.model,
                    generated_images=[
                        LLMGeneratedImage(data=b"synthetic-image", media_type="image/png"),
                    ],
                    tool_calls=[LLMToolCall(
                        "lookup", "member_profile", '{"action":"lookup","query":"user"}'
                    )],
                )
            started.set()
            await release.wait()
            raise error_type("synthetic upstream failure")

    patch_provider_builder(lambda provider: Client())
    task = asyncio.create_task(_reply(llm_service))
    await asyncio.wait_for(started.wait(), 5)
    if mutation == "clear":
        llm_service.clear_context(1001)
    elif mutation == "recall":
        llm_service._bump_scope_generation("1001", HistoryMutation.RECALL)
    release.set()
    result = await task
    if mutation != "none":
        assert result["cancelled_reason"] == "session_invalidated"
        assert result["reply"] == ""
        assert not result.get("images")
    else:
        assert "synthetic upstream failure" in result["reply"]
        assert len(result["images"]) == 1
    with llm_service.store._connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM agent_loops WHERE closed_at IS NULL",
        ).fetchone()[0] == 0
    patch_provider_builder(lambda provider: StubProviderClient())
    assert "stub::" in (await _reply(llm_service))["reply"]
    assert llm_service._scope_gate.bypassed_count == 0


@pytest.mark.parametrize("pause_at", ["tool", "image_description"])
async def test_archive_during_tool_processing_drops_late_results(
    llm_service, patch_provider_builder, pause_at,
):
    started, release = asyncio.Event(), asyncio.Event()
    descriptions = []

    async def handler(arguments, context):
        if pause_at == "tool":
            started.set()
            await release.wait()
        return LLMToolOutput(
            "late tool result", images=[LLMInlineImage(b"image", "image/png", "tool-image")],
        )

    class Preprocessor:
        async def describe_inline_images(self, images, *, session=None, epoch_id=None):
            descriptions.append(session)
            if pause_at == "image_description":
                started.set()
                await release.wait()
            return [
                ImageDescription(image.source_label, "late description", True) for image in images
            ]

    spec = llm_service.tool_registry.get_specs(["member_profile"])[0]
    llm_service.tool_registry.register(spec, handler)
    llm_service.config.providers["openai-main"].non_vision_models.append("gpt-test")
    llm_service.image_preprocessor = Preprocessor()
    stub = StubToolCallingProviderClient()
    patch_provider_builder(lambda provider: stub)
    llm_service.start_private_session(2002)
    task = asyncio.create_task(llm_service.generate_private_reply(
        user_id=2002, sender_name="user", prompt="hello",
    ))
    await asyncio.wait_for(started.wait(), 5)
    llm_service.end_private_session(2002)
    release.set()
    result = await task
    assert result["cancelled_reason"] == "session_invalidated"
    assert len(stub.requests) == 1
    assert len(descriptions) == (0 if pause_at == "tool" else 1)
    with llm_service.store._connect() as conn:
        row = conn.execute("SELECT status, result_json FROM agent_tool_executions").fetchone()
    assert row["status"] == "indeterminate"
    assert row["result_json"] is None


@pytest.mark.parametrize("final_delivery_enabled", [False, True])
async def test_dropped_oversize_generated_image_returns_specific_notice_without_polluting_history(
    llm_service, patch_provider_builder, monkeypatch, final_delivery_enabled,
):
    from quickquip.llm import generated_images
    from quickquip.llm.reply_chain import (
        EMPTY_REPLY_PLACEHOLDER,
        GENERATED_IMAGE_OVERSIZE_PLACEHOLDER,
    )
    from tests.fixtures.agent_loop import CollectingSink

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *args: True)
    monkeypatch.setattr(generated_images, "MAX_GENERATED_IMAGE_BYTES", 8)
    llm_service.config.runtime.agent_delivery_final_enabled = final_delivery_enabled
    if final_delivery_enabled:
        llm_service.bind_delivery_sink(CollectingSink())

    class Client:
        async def complete(self, request):
            return LLMResponse(
                text="",
                model=request.model,
                generated_images=[
                    LLMGeneratedImage(
                        data=b"not-a-valid-image-payload",
                        media_type="image/png",
                        source="responses.image_generation",
                    )
                ],
            )

    patch_provider_builder(lambda provider: Client())
    result = await _reply(llm_service)
    assert result["reply"] == GENERATED_IMAGE_OVERSIZE_PLACEHOLDER
    assert result["reply"] != EMPTY_REPLY_PLACEHOLDER
    assert result.get("images") == []

    # 兜底提示文案不污染 Agent Loop 落库历史（助手行正文保持空串）
    with llm_service.store._connect() as conn:
        turn_row = conn.execute(
            "SELECT message_row_id, output_status FROM agent_turns ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assistant_rows = conn.execute(
            "SELECT content FROM conversation_messages WHERE role = 'assistant'"
        ).fetchall()
    assert turn_row["output_status"] == "no_visible_output"
    assert [row["content"] for row in assistant_rows] == [""]


async def test_rate_limited_generated_image_returns_rate_limit_notice(
    llm_service, patch_provider_builder, monkeypatch,
):
    from quickquip.llm import generated_images
    from quickquip.llm.reply_chain import GENERATED_IMAGE_RATE_LIMITED_PLACEHOLDER

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *args: False)

    class Client:
        async def complete(self, request):
            return LLMResponse(
                text="",
                model=request.model,
                generated_images=[
                    LLMGeneratedImage(
                        data=b"small",
                        media_type="image/png",
                        source="responses.image_generation",
                    )
                ],
            )

    patch_provider_builder(lambda provider: Client())
    result = await _reply(llm_service)
    assert result["reply"] == GENERATED_IMAGE_RATE_LIMITED_PLACEHOLDER
    assert result.get("images") == []


async def test_oversize_generated_image_compresses_and_delivers_without_placeholder(
    llm_service, patch_provider_builder, monkeypatch,
):
    import base64
    from io import BytesIO
    import random

    from PIL import Image

    from quickquip.llm import generated_images

    rng = random.Random(31)
    img = Image.frombytes("RGB", (480, 480), rng.randbytes(480 * 480 * 3))
    buf = BytesIO()
    img.save(buf, format="PNG")
    raw_png = buf.getvalue()
    cap = 220_000
    assert len(raw_png) > cap

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *args: True)
    monkeypatch.setattr(generated_images, "MAX_GENERATED_IMAGE_BYTES", cap)

    class Client:
        async def complete(self, request):
            return LLMResponse(
                text="",
                model=request.model,
                generated_images=[
                    LLMGeneratedImage(
                        data=raw_png,
                        media_type="image/png",
                        source="responses.image_generation",
                    )
                ],
            )

    patch_provider_builder(lambda provider: Client())
    result = await _reply(llm_service)
    assert result["reply"] == ""
    assert len(result["images"]) == 1
    decoded = base64.b64decode(result["images"][0])
    assert len(decoded) <= cap
    with Image.open(BytesIO(decoded)) as out:
        assert out.format == "JPEG"
