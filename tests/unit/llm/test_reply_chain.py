import pytest

from quickquip.llm.reply_chain import (
    _EMPTY_FORWARD_TEXT_PROMPT,
    _EMPTY_IMAGE_PROMPT,
    _EMPTY_QUOTED_TEXT_PROMPT,
    build_raw_turn_text,
    normalize_turn_input,
)
from quickquip.llm.reply_types import ChatTurnRequest


def _normalize(**overrides):
    kwargs = {
        "chat_id": 1000000000,
        "chat_type": "group",
        "user_id": 123456,
        "sender_name": "测试用户",
        "prompt": "",
    }
    kwargs.update(overrides)
    return normalize_turn_input(ChatTurnRequest(**kwargs), max_prompt_chars=10000)


def test_quoted_text_without_current_text_gets_default_prompt():
    turn = _normalize(quoted_text="原文")

    assert turn.trimmed_prompt == _EMPTY_QUOTED_TEXT_PROMPT


@pytest.mark.parametrize(
    "overrides",
    [
        {"quoted_text": "[合并转发消息]", "forward_text": "1. 测试用户：第92章正文"},
        {"forward_text": "1. 测试用户：纯文字转发"},
    ],
    ids=["quoted-text-forward", "direct-text-forward"],
)
def test_text_forward_without_current_text_gets_default_prompt(overrides):
    turn = _normalize(**overrides)

    assert turn.trimmed_prompt == _EMPTY_FORWARD_TEXT_PROMPT


def test_image_only_message_keeps_default_image_prompt():
    turn = _normalize(image_urls=["https://example.test/current.png"])

    assert turn.trimmed_prompt == _EMPTY_IMAGE_PROMPT


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"prompt": "你怎么看？", "quoted_text": "原文"}, "你怎么看？"),
        (
            {
                "quoted_text": "原文",
                "image_urls": ["https://example.test/current.png"],
            },
            "",
        ),
        (
            {
                "quoted_text": "原文",
                "quoted_image_urls": ["https://example.test/quoted.png"],
            },
            "",
        ),
        (
            {
                "quoted_text": "[合并转发消息]",
                "forward_text": "1. 测试用户：[图片]",
                "forward_image_urls": ["https://example.test/fwd.png"],
            },
            "",
        ),
    ],
    ids=["additional-text", "current-image", "quoted-image", "forward-image"],
)
def test_non_quote_only_inputs_keep_prompt(overrides, expected):
    turn = _normalize(**overrides)

    assert turn.trimmed_prompt == expected


def test_build_raw_turn_text_omits_trailing_blank_line_when_prompt_empty():
    raw = build_raw_turn_text(
        "",
        quoted_text="[合并转发消息]",
        quoted_image_urls=[],
        forward_text="1. 测试用户：原文",
        forward_image_urls=[],
        image_descriptions=None,
    )

    assert raw == "[引用] [合并转发消息]\n1. 测试用户：原文"
