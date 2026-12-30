"""入站媒体元数据全链路透传（image/mface/quote/forward/buffer）与撤回点查测试。"""

from __future__ import annotations

from types import SimpleNamespace
import pytest

from quickquip.adapters.nonebot._forward import extract_forward_content_with_media
from quickquip.chat.archive import ChatArchive
from quickquip.common.recent_message_buffer import RecentMessageBuffer
from quickquip.llm.inputs import extract_llm_input
from quickquip.llm.rendering import render_message_for_llm


def test_mface_renders_placeholder_and_survives_recent_buffer():
    seg = {
        "type": "mface",
        "data": {
            "url": "https://gxh.vip.qq.com/club/item/parcel/item/12/raw300.gif",
            "emoji_id": "abcd1234",
            "emoji_package_id": "12",
            "summary": "[开心打滚]",
        },
    }
    rendered = render_message_for_llm(
        [seg],
        include_image_placeholder=True,
        message_id="msg_1",
        sender_id="10086",
    )
    assert rendered.text == "[商城表情]"
    assert len(rendered.image_urls) == 1
    assert len(rendered.media_candidates) == 1
    cand = rendered.media_candidates[0]
    assert cand.segment_type == "mface"
    assert cand.is_emoji_segment is True
    assert cand.media_key == "mface:12:abcd1234"
    assert cand.summary == "[开心打滚]"
    assert cand.message_id == "msg_1"
    assert cand.sender_id == "10086"

    buf = RecentMessageBuffer()
    buf.add_message(
        "g1",
        "10086",
        "小张",
        "小张",
        rendered.text,
        message_id="msg_1",
        image_urls=rendered.image_urls,
        media_candidates=[c.to_dict() for c in rendered.media_candidates],
    )
    recent = buf.list_recent("g1")
    assert len(recent) == 1
    assert recent[0]["text"] == "[商城表情]"
    assert recent[0]["media_candidates"][0]["media_key"] == "mface:12:abcd1234"


def test_extract_llm_input_preserves_quoted_message_id_and_media_candidates():
    reply = SimpleNamespace(
        message=[
            {
                "type": "image",
                "data": {
                    "url": "https://multimedia.nt.qq.com.cn/download?fileid=EhS999&rkey=xyz",
                    "sub_type": 1,
                    "summary": "[狗头]",
                },
            }
        ],
        raw_message=None,
        user_id=20002,
        sender=SimpleNamespace(card="老李", nickname="老李"),
        message_id="quoted_777",
    )
    settings = SimpleNamespace(allow_prefix=False, trigger_prefix="", allow_at=True)
    extracted = extract_llm_input(
        [
            {"type": "at", "data": {"qq": "99999"}},
            {"type": "text", "data": {"text": " 把这张存了"}},
        ],
        bot_self_id="99999",
        settings=settings,
        reply=reply,
        message_id="cur_888",
        sender_id="10001",
    )
    assert extracted is not None
    assert extracted.quoted_message_id == "quoted_777"
    assert len(extracted.quoted_media_candidates) == 1
    qcand = extracted.quoted_media_candidates[0]
    assert qcand.media_key == "fileid:EhS999"
    assert qcand.is_emoji_segment is True
    assert qcand.message_id == "quoted_777"
    assert qcand.sender_id == "20002"


@pytest.mark.asyncio
async def test_forward_extracts_media_candidates_with_node_sender():
    msg = [
        {
            "type": "forward",
            "data": {
                "id": "fwd_1",
                "content": [
                    {
                        "sender": {"user_id": "55555", "nickname": "阿花"},
                        "content": [
                            {
                                "type": "image",
                                "data": {
                                    "url": "https://multimedia.nt.qq.com.cn/download?fileid=EhSFwd&rkey=1",
                                    "subType": 1,
                                    "summary": "[笑死]",
                                },
                            }
                        ],
                    }
                ],
            },
        }
    ]
    text, urls, cands = await extract_forward_content_with_media(
        bot=None, message=msg, bot_self_id="99999"
    )
    assert "[图片]" in text
    assert len(urls) == 1
    assert len(cands) == 1
    assert cands[0].media_key == "fileid:EhSFwd"
    assert cands[0].is_emoji_segment is True
    assert cands[0].sender_id == "55555"


def test_chat_archive_is_recalled_point_lookup(tmp_path):
    archive = ChatArchive(tmp_path / "chat_archive.db")
    assert archive.is_recalled("10001", "m_100") is False
    archive.record_recall("10001", "m_100")
    assert archive.is_recalled("10001", "m_100") is True
    assert archive.is_recalled("10002", "m_100") is False
    assert archive.is_recalled("10001", "") is False
