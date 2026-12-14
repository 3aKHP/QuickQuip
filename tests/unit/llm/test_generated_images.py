"""模型产出图片收集器：外发通道接入、独立字节上限、异步压缩、数量上限、限流与丢弃留痕。"""
from __future__ import annotations

import base64
from io import BytesIO
import random

from PIL import Image, features

from quickquip.llm.generated_images import (
    DROP_REASON_OUTBOUND_CAP,
    DROP_REASON_OVERSIZE,
    DROP_REASON_RATE_LIMITED,
    MAX_GENERATED_IMAGE_BYTES,
    collect_generated_images,
)
from quickquip.llm.provider import LLMGeneratedImage, LLMResponse
from quickquip.llm.tools import (
    LLMInlineImage,
    MAX_OUTBOUND_TOOL_IMAGES,
    ToolExecutionContext,
)


def _context(**overrides) -> ToolExecutionContext:
    fields = {
        "group_id": 10086,
        "user_id": 42,
        "sender_name": "tester",
        "provider_id": "fake",
        "model": "m",
    }
    fields.update(overrides)
    return ToolExecutionContext(**fields)


def _image_response(count: int) -> LLMResponse:
    return LLMResponse(
        text="",
        model="m",
        generated_images=[
            LLMGeneratedImage(
                data=base64.b64encode(f"img-{i}".encode()),
                media_type="image/png",
                source="responses.image_generation",
            )
            for i in range(count)
        ],
    )


def _noise_png(width: int = 420, height: int = 420, *, alpha: bool = False, seed: int = 7) -> bytes:
    rng = random.Random(seed)
    channels = 4 if alpha else 3
    raw = bytearray(rng.randbytes(width * height * channels))
    if alpha:
        for i in range(3, len(raw), 4):
            raw[i] = 128 if (i // 4) % 2 == 0 else 255
    mode = "RGBA" if alpha else "RGB"
    img = Image.frombytes(mode, (width, height), bytes(raw))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def test_collect_appends_all_images_within_limits(monkeypatch):
    from quickquip.llm import generated_images

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *a, **k: True)
    context = _context()
    appended = await collect_generated_images(_image_response(2), context)
    assert appended == 2
    assert context.generated_image_drops == []
    assert [img.source_label for img in context.outbound_images] == [
        "responses.image_generation",
        "responses.image_generation",
    ]
    assert context.outbound_images[0].data == base64.b64encode(b"img-0")


async def test_collect_allows_images_up_to_8mib_without_reencode(monkeypatch):
    from quickquip.llm import generated_images

    assert MAX_GENERATED_IMAGE_BYTES == 8 * 1024 * 1024
    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *a, **k: True)
    context = _context()
    payload = b"p" * (4_700_000)
    response = LLMResponse(
        text="",
        model="m",
        generated_images=[
            LLMGeneratedImage(
                data=payload, media_type="image/png", source="responses.image_generation"
            )
        ],
    )
    assert await collect_generated_images(response, context) == 1
    assert context.outbound_images[0].data == payload
    assert context.outbound_images[0].media_type == "image/png"
    assert context.generated_image_drops == []


async def test_collect_respects_outbound_cap_and_records_drop(monkeypatch):
    from quickquip.llm import generated_images

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *a, **k: True)
    context = _context()
    context.outbound_images.extend(
        LLMInlineImage(data=b"x", media_type="image/png", source_label="seed")
        for _ in range(MAX_OUTBOUND_TOOL_IMAGES)
    )
    appended = await collect_generated_images(_image_response(1), context)
    assert appended == 0
    assert len(context.outbound_images) == MAX_OUTBOUND_TOOL_IMAGES
    assert context.generated_image_drops == [DROP_REASON_OUTBOUND_CAP]


async def test_collect_stops_when_rate_limited_and_records_drop(monkeypatch):
    from quickquip.llm import generated_images

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *a, **k: False)
    context = _context()
    appended = await collect_generated_images(_image_response(3), context)
    assert appended == 0
    assert context.outbound_images == []
    assert context.generated_image_drops == [DROP_REASON_RATE_LIMITED]


async def test_collect_noop_without_images():
    context = _context()
    assert await collect_generated_images(LLMResponse(text="没图", model="m"), context) == 0
    assert context.outbound_images == []
    assert context.generated_image_drops == []


async def test_collect_compresses_oversize_opaque_png_to_jpeg(monkeypatch):
    from quickquip.llm import generated_images

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *a, **k: True)
    raw_png = _noise_png(480, 480, alpha=False, seed=19)
    cap = 220_000
    assert len(raw_png) > cap
    monkeypatch.setattr(generated_images, "MAX_GENERATED_IMAGE_BYTES", cap)

    context = _context()
    response = LLMResponse(
        text="",
        model="m",
        generated_images=[
            LLMGeneratedImage(
                data=raw_png, media_type="image/png", source="responses.image_generation"
            )
        ],
    )
    assert await collect_generated_images(response, context) == 1
    assert context.generated_image_drops == []
    out = context.outbound_images[0]
    assert out.media_type == "image/jpeg"
    assert len(out.data) <= cap
    with Image.open(BytesIO(out.data)) as img:
        assert img.format == "JPEG"


async def test_collect_compresses_oversize_transparent_png_to_webp(monkeypatch):
    from quickquip.llm import generated_images

    if not features.check("webp"):
        return
    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *a, **k: True)
    raw_png = _noise_png(480, 480, alpha=True, seed=23)
    cap = 350_000
    assert len(raw_png) > cap
    monkeypatch.setattr(generated_images, "MAX_GENERATED_IMAGE_BYTES", cap)

    context = _context()
    response = LLMResponse(
        text="",
        model="m",
        generated_images=[
            LLMGeneratedImage(
                data=raw_png, media_type="image/png", source="responses.image_generation"
            )
        ],
    )
    assert await collect_generated_images(response, context) == 1
    assert context.generated_image_drops == []
    out = context.outbound_images[0]
    assert out.media_type == "image/webp"
    assert len(out.data) <= cap
    with Image.open(BytesIO(out.data)) as img:
        assert img.format == "WEBP"
        assert img.mode == "RGBA"


async def test_collect_drops_uncompressible_oversize_bytes_and_records_reason(monkeypatch):
    from quickquip.llm import generated_images

    monkeypatch.setattr(generated_images, "generated_image_allowed", lambda *a, **k: True)
    monkeypatch.setattr(generated_images, "MAX_GENERATED_IMAGE_BYTES", 8)
    context = _context()
    big = LLMGeneratedImage(
        data=b"x" * 16, media_type="image/png", source="responses.image_generation"
    )
    ok = LLMGeneratedImage(
        data=b"x" * 4, media_type="image/png", source="responses.image_generation"
    )
    response = LLMResponse(text="", model="m", generated_images=[big, ok])
    assert await collect_generated_images(response, context) == 1
    assert context.outbound_images[0].data == b"x" * 4
    assert context.generated_image_drops == [DROP_REASON_OVERSIZE]
