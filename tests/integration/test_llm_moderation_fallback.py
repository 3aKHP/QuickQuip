from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from quickquip.common.recent_message_buffer import RecentMessageBuffer
from quickquip.llm.provider import LLMProviderError, LLMResponse
from quickquip.llm.service_parts.images import ImagePreprocessingOutcome
from quickquip.llm.tools import LLMToolCall
from tests.fixtures.provider_stubs import StubImagePreprocessor

GROUP = 1001
PROVIDER = "openai-main"
MODEL = "gpt-test"
OLD_IMAGE = "https://media.test/old.png"
CURRENT_IMAGE = "https://media.test/current.png"


def rejection(marker="request_rejected"):
    return LLMProviderError(
        f'HTTP 403 {{"error":{{"code":"{marker}","request_id":"synthetic-moderation-id"}}}}',
        status_code=403, http_reject=True,
    )


def tool_response():
    return LLMResponse(
        text="", model=MODEL, finish_reason="tool_calls",
        tool_calls=[LLMToolCall(
            id="test-call", name="member_profile",
            arguments_json='{"action":"lookup","query":"Test"}',
        )],
    )


@pytest.fixture
def scene(llm_service, patch_provider_builder, monkeypatch):
    buffer = RecentMessageBuffer(ttl_seconds=3600)
    llm_service.bind_recent_message_buffer(buffer)
    monkeypatch.setattr(llm_service.config.runtime, "recent_context_floor_seconds", 30)
    monkeypatch.setattr("quickquip.common.recent_message_buffer.time", lambda: 1000.0)
    client = AsyncMock()
    patch_provider_builder(lambda _: client)
    return llm_service, buffer, client.complete


async def reply(service, **kwargs):
    return await service.generate_reply(
        group_id=GROUP, user_id=2002, sender_name="Test", prompt="Question",
        trigger_auto_memory=False, **kwargs,
    )


def mock_identity_tool(service):
    execute = AsyncMock(return_value="Test identity")
    spec = service.tool_registry.get_specs(["member_profile"])[0]
    service.tool_registry.register(spec, execute)
    return execute


async def test_success_strips_scene_reuses_recorder_and_admits_immediate_new_messages(scene):
    service, buffer, complete = scene
    buffer.add_message(GROUP, "u", "Test", "", "old scene", message_id="old", now_ts=995)
    safe = LLMResponse(text="Safe reply", model=MODEL)
    responses = iter([rejection(), tool_response(), safe, safe])

    async def respond(_request):
        response = next(responses)
        if isinstance(response, LLMProviderError):
            buffer.add_message(GROUP, "u", "Test", "", "new scene", now_ts=1000)
            raise response
        return response

    complete.side_effect = respond
    execute = mock_identity_tool(service)

    result = await reply(service, message_id="trigger", quoted_text="Keep this quote")

    assert result["reply"] == "Safe reply"
    assert complete.await_count == 3
    initial, retry, continuation = [call.args[0] for call in complete.await_args_list]
    assert initial.tools == retry.tools == continuation.tools
    assert initial.system_prompt == retry.system_prompt == continuation.system_prompt
    assert "【现场】" in initial.messages[-1].content
    assert "old scene" in initial.messages[-1].content
    assert "【现场】" not in retry.messages[-1].content
    assert "old scene" not in retry.messages[-1].content
    assert retry.messages[-1].content.count("Question") == 1
    assert "Keep this quote" in retry.messages[-1].content
    assert execute.await_count == 1
    assert set(execute.await_args.args[1].memory_sources) == {"trigger"}
    with service.store._connect() as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT status FROM agent_loops"
        )] == [("completed",)]
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) == 995

    assert (await reply(service))["reply"] == "Safe reply"
    tail = complete.await_args.args[0].messages[-1].content
    assert "new scene" in tail
    assert "old scene" not in tail


@pytest.mark.parametrize("vision", [True, False])
async def test_retry_removes_recent_image_or_caption_but_keeps_prompt_media(scene, vision):
    service, buffer, complete = scene
    if not vision:
        service.config.providers[PROVIDER].non_vision_models.append(MODEL)
        service.image_preprocessor = StubImagePreprocessor()
    buffer.add_message(GROUP, "u", "Test", "", "old scene", image_urls=[OLD_IMAGE], now_ts=900)
    buffer.note_patch_served(GROUP, now_ts=920)
    safe = LLMResponse(text="Safe reply", model=MODEL)
    complete.side_effect = [rejection(), safe, safe]

    result = await reply(service, image_urls=[CURRENT_IMAGE], include_recent_images=True)

    assert result["reply"] == "Safe reply"
    first, retry = [call.args[0].messages[-1] for call in complete.await_args_list]
    assert "【现场】" not in first.content
    if vision:
        assert first.image_urls == [CURRENT_IMAGE, OLD_IMAGE]
        assert retry.image_urls == [CURRENT_IMAGE]
    else:
        assert OLD_IMAGE in first.content
        assert OLD_IMAGE not in retry.content
        assert CURRENT_IMAGE in retry.content
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) == 900

    assert (await reply(service, include_recent_images=True))["reply"] == "Safe reply"
    subsequent = complete.await_args.args[0].messages[-1]
    assert OLD_IMAGE not in subsequent.image_urls and OLD_IMAGE not in subsequent.content


async def test_rejected_retry_leaves_cutoff_untouched_and_records_failure(scene, caplog):
    service, buffer, complete = scene
    buffer.add_message(GROUP, "u", "Test", "", "old scene", now_ts=994)
    buffer.note_moderation_cutoff(GROUP, PROVIDER, 990)
    complete.side_effect = [rejection(), rejection()]

    result = await reply(service)

    assert complete.await_count == 2
    assert "上游内容审核拦截" in result["reply"]
    assert "synthetic-moderation-id" not in result["reply"]
    assert "synthetic-moderation-id" in caplog.text
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) == 990
    with service.store._connect() as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT status, terminal_reason FROM agent_loops"
        )] == [("failed", "provider_error")]


async def test_rejection_after_tool_execution_never_replays_tools(scene):
    service, buffer, complete = scene
    buffer.add_message(GROUP, "u", "Test", "", "old scene", now_ts=995)
    complete.side_effect = [tool_response(), rejection()]
    execute = mock_identity_tool(service)

    result = await reply(service)

    assert "上游内容审核拦截" in result["reply"]
    assert complete.await_count == 2
    assert execute.await_count == 1
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) is None


async def test_text_only_image_snapshot_is_not_scene_context(scene):
    service, buffer, complete = scene
    buffer.add_message(GROUP, "u", "Test", "", "old scene", now_ts=900)
    buffer.note_patch_served(GROUP, now_ts=920)
    complete.side_effect = rejection()

    result = await reply(service, include_recent_images=True)

    assert "上游内容审核拦截" in result["reply"]
    assert complete.await_count == 1
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) is None


@pytest.mark.parametrize("image_arg", ["quoted_image_urls", "forward_image_urls"])
async def test_quote_or_forward_image_alone_does_not_trigger_retry(scene, monkeypatch, image_arg):
    service, buffer, complete = scene
    buffer.add_message(GROUP, "u", "Test", "", "old text", now_ts=900)
    buffer.note_patch_served(GROUP, now_ts=920)
    complete.side_effect = [rejection(), LLMResponse(text="Safe reply", model=MODEL)]
    # Keep images in their source fields to exercise classification independently of preprocessing.
    monkeypatch.setattr(service, "_preprocess_images_for_model", AsyncMock(
        return_value=ImagePreprocessingOutcome(
            effective_image_urls=[],
            request_quoted_image_urls=[CURRENT_IMAGE] if image_arg == "quoted_image_urls" else [],
            request_forward_image_urls=[CURRENT_IMAGE] if image_arg == "forward_image_urls" else [],
            image_descriptions=[],
            is_non_vision=False,
        ),
    ))

    result = await reply(service, include_recent_images=True, **{image_arg: [CURRENT_IMAGE]})

    assert complete.await_count == 1
    message = complete.await_args.args[0].messages[-1]
    assert message.image_urls == [CURRENT_IMAGE]
    assert "【现场】" not in message.content
    assert "上游内容审核拦截" in result["reply"]
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) is None


async def test_explicit_scene_uses_model_patterns_without_poisoning_shared_buffer(scene):
    service, buffer, complete = scene
    service.config.providers[PROVIDER].model_parameters[MODEL] = {
        "moderation_rejection_patterns": ["custom rule"],
    }
    complete.side_effect = [rejection("custom rule"), LLMResponse(text="Safe reply", model=MODEL)]

    result = await reply(service, recent_messages=[{
        "user_id": "u", "sender_name": "Test", "text": "explicit scene", "created_at": 999,
    }])

    assert result["reply"] == "Safe reply"
    assert complete.await_count == 2
    assert "explicit scene" in complete.await_args_list[0].args[0].messages[-1].content
    assert "explicit scene" not in complete.await_args.args[0].messages[-1].content
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) is None


async def test_empty_model_patterns_skip_moderation_retry_with_scene_attached(scene):
    service, buffer, complete = scene
    service.config.providers[PROVIDER].model_parameters[MODEL] = {
        "moderation_rejection_patterns": [],
    }
    buffer.add_message(GROUP, "u", "Test", "", "old scene", now_ts=995)
    complete.side_effect = rejection()

    result = await reply(service)

    assert complete.await_count == 1
    assert "【现场】" in complete.await_args.args[0].messages[-1].content
    assert "HTTP 403" in result["reply"]
    assert "synthetic-moderation-id" not in result["reply"]
    assert buffer.get_moderation_cutoff(GROUP, PROVIDER) is None
