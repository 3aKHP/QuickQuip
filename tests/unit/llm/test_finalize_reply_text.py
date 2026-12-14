"""finalize_reply_text 的空正文语义：占位文本、丢图原因文案与 allow_empty 开关。"""
from __future__ import annotations

from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.generated_images import (
    DROP_REASON_OUTBOUND_CAP,
    DROP_REASON_OVERSIZE,
    DROP_REASON_RATE_LIMITED,
)
from quickquip.llm.provider import LLMResponse
from quickquip.llm.reply_chain import (
    EMPTY_REPLY_PLACEHOLDER,
    GENERATED_IMAGE_CAP_PLACEHOLDER,
    GENERATED_IMAGE_OVERSIZE_PLACEHOLDER,
    GENERATED_IMAGE_RATE_LIMITED_PLACEHOLDER,
    finalize_reply_text,
    resolve_empty_reply_placeholder,
)


def _finalize(
    response: LLMResponse,
    *,
    allow_empty: bool = False,
    empty_placeholder: str = EMPTY_REPLY_PLACEHOLDER,
) -> str:
    return finalize_reply_text(
        response,
        provider_id="fake",
        model="m",
        sensitive=SensitiveFilter(),
        scope_key="scope",
        allow_empty=allow_empty,
        empty_placeholder=empty_placeholder,
    )


def test_empty_text_gets_placeholder_by_default():
    text = _finalize(LLMResponse(text="", model="m"))
    assert text == EMPTY_REPLY_PLACEHOLDER


def test_allow_empty_preserves_empty_text():
    response = LLMResponse(text="", model="m")
    assert _finalize(response, allow_empty=True) == ""


def test_custom_empty_placeholder_overrides_default_when_empty():
    response = LLMResponse(text="", model="m")
    assert (
        _finalize(response, empty_placeholder=GENERATED_IMAGE_OVERSIZE_PLACEHOLDER)
        == GENERATED_IMAGE_OVERSIZE_PLACEHOLDER
    )
    assert (
        _finalize(
            response,
            allow_empty=True,
            empty_placeholder=GENERATED_IMAGE_OVERSIZE_PLACEHOLDER,
        )
        == ""
    )


def test_resolve_empty_reply_placeholder_maps_drop_reasons_with_priority():
    assert resolve_empty_reply_placeholder() == EMPTY_REPLY_PLACEHOLDER
    assert (
        resolve_empty_reply_placeholder([DROP_REASON_OVERSIZE])
        == GENERATED_IMAGE_OVERSIZE_PLACEHOLDER
    )
    assert (
        resolve_empty_reply_placeholder([DROP_REASON_RATE_LIMITED])
        == GENERATED_IMAGE_RATE_LIMITED_PLACEHOLDER
    )
    assert (
        resolve_empty_reply_placeholder([DROP_REASON_OUTBOUND_CAP])
        == GENERATED_IMAGE_CAP_PLACEHOLDER
    )
    assert (
        resolve_empty_reply_placeholder([DROP_REASON_RATE_LIMITED, DROP_REASON_OVERSIZE])
        == GENERATED_IMAGE_OVERSIZE_PLACEHOLDER
    )
