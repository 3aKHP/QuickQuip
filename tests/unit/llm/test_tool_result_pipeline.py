from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from quickquip.common.sensitive_filter import SCRUB_PLACEHOLDER
from quickquip.llm.provider import LLMRequest
from quickquip.llm.tool_result_pipeline import ToolResultPipeline, _TOOL_RESULT_BLOCK_REPLACEMENT
from quickquip.llm.tools import LLMInlineImage, LLMToolCall, LLMToolResult
from tests.fixtures.sensitive_filter import make_sensitive_filter


@pytest.fixture
def tool_result_pipeline(tmp_path, monkeypatch):
    sensitive = make_sensitive_filter(tmp_path, "block", "foob")
    monkeypatch.setattr(
        "quickquip.llm.tool_result_pipeline._get_sensitive_filter", lambda: sensitive,
    )
    request = LLMRequest("model", "", [], None, 100)
    pipeline = ToolResultPipeline(
        provider=SimpleNamespace(non_vision_models=[]), request=request,
        context=SimpleNamespace(model="model", chat_scope="group:test"),
    )
    pipeline.begin_round()
    return pipeline


@pytest.mark.parametrize("content", ["", "Clean body.", "A longer clean body. " * 20])
async def test_metadata_hits_preserve_clean_content_and_images(
    tool_result_pipeline, content, caplog,
):
    call = LLMToolCall("call", "search", "{}")
    image = LLMInlineImage(b"image", "image/png")
    metadata = {"pages": [{"title": "Mixed Case (FoOb)", "nested": {"FOOB": 123}}]}
    original = LLMToolResult(call.id, call.name, content, [image], search_metadata=metadata)

    result = await tool_result_pipeline.process_result(call, original)

    assert result.content == content
    assert result.images == [image]
    assert not result.is_error
    assert result.search_metadata == {
        "pages": [{"title": f"Mixed Case ({SCRUB_PLACEHOLDER})",
                   "nested": {SCRUB_PLACEHOLDER: 123}}],
    }
    assert metadata["pages"][0]["title"] == "Mixed Case (FoOb)"
    assert "sensitive_filter[tool_result:search]" in caplog.text
    assert "foob" not in caplog.text.lower()


@pytest.mark.parametrize("wrap_array", [False, True])
async def test_blocked_json_is_scrubbed_as_decoded_strings(tool_result_pipeline, wrap_array):
    call = LLMToolCall("call", "fetch", "{}")
    unchanged_text = 'Case  Matters. "Quoted", with a newline.\n' * 6
    payload = {"FOOB": ['Before "foob"\nAfter', unchanged_text], SCRUB_PLACEHOLDER: 42}
    encoded = json.dumps([payload] if wrap_array else payload).replace("foob", r"f\u006fob")
    metadata = {"title": "FoOb", "number": 7}
    original = LLMToolResult(call.id, call.name, encoded, search_metadata=metadata)

    result = await tool_result_pipeline.process_result(call, original)

    assert result.is_error
    expected = {
        f"{SCRUB_PLACEHOLDER} (2)": [f'Before "{SCRUB_PLACEHOLDER}"\nAfter', unchanged_text],
        SCRUB_PLACEHOLDER: 42,
    }
    assert json.loads(result.content) == ([expected] if wrap_array else expected)
    assert result.search_metadata == {"title": SCRUB_PLACEHOLDER, "number": 7}


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("FoOb", _TOOL_RESULT_BLOCK_REPLACEMENT),
        ("FoOb " * 6 + "Clean tail. " * 20, _TOOL_RESULT_BLOCK_REPLACEMENT),
        ("MiXeD Case\n" * 20 + "  FoOb  End", "MiXeD Case\n" * 20 + f"  {SCRUB_PLACEHOLDER}  End"),
    ],
)
async def test_content_hits_keep_existing_thresholds(tool_result_pipeline, content, expected):
    call = LLMToolCall("call", "fetch", "{}")
    original = LLMToolResult(call.id, call.name, content, [LLMInlineImage(b"image")])

    result = await tool_result_pipeline.process_result(call, original)

    assert result.content == expected
    assert result.is_error
    assert not result.images


async def test_json_overwritten_value_cannot_bypass_filter(tool_result_pipeline):
    call = LLMToolCall("call", "fetch", "{}")
    clean = "Visible text " * 20
    content = '{"body": "FoOb", "body": ' + json.dumps(clean) + "}"

    result = await tool_result_pipeline.process_result(
        call, LLMToolResult(call.id, call.name, content),
    )

    assert result.is_error
    assert json.loads(result.content) == {"body": clean}
