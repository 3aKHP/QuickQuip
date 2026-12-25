"""Unit tests for quickquip.common.image_safety."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image
import pytest

from quickquip.common.image_safety import (
    ImageValidationError,
    MAX_IMAGE_DIMENSION,
    MAX_SAFE_PIXELS,
    inspect_image_bytes,
)


def _image_bytes(fmt: str = "PNG", size: tuple[int, int] = (8, 8)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(buf, format=fmt)
    return buf.getvalue()


def test_pillow_max_image_pixels_configured():
    assert Image.MAX_IMAGE_PIXELS == MAX_SAFE_PIXELS == 20_000_000
    assert MAX_IMAGE_DIMENSION == 16_384


def test_inspect_image_bytes_valid_formats():
    for fmt, expected_mime in (
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        ("WEBP", "image/webp"),
        ("GIF", "image/gif"),
    ):
        verified = inspect_image_bytes(_image_bytes(fmt))
        assert verified.format == fmt
        assert verified.mime_type == expected_mime
        assert verified.width == 8
        assert verified.height == 8


def test_inspect_image_bytes_preserves_tall_phone_screenshot():
    tall_png = _image_bytes("PNG", (1080, 15000))
    verified = inspect_image_bytes(tall_png, max_bytes=None)
    assert verified.width == 1080
    assert verified.height == 15000


def test_inspect_image_bytes_blocks_dimension_and_pixel_bombs():
    gif = bytearray(_image_bytes("GIF", (4, 4)))
    gif[6:10] = (9450).to_bytes(2, "little") + (9450).to_bytes(2, "little")
    with pytest.raises(ImageValidationError):
        inspect_image_bytes(bytes(gif))

    wide_gif = bytearray(_image_bytes("GIF", (4, 4)))
    wide_gif[6:10] = (20000).to_bytes(2, "little") + (10).to_bytes(2, "little")
    with pytest.raises(ImageValidationError):
        inspect_image_bytes(bytes(wide_gif))


def test_inspect_image_bytes_rejects_empty_oversize_and_disallowed_mime():
    with pytest.raises(ImageValidationError):
        inspect_image_bytes(b"")
    with pytest.raises(ImageValidationError):
        inspect_image_bytes(_image_bytes("PNG"), max_bytes=4)
    with pytest.raises(ImageValidationError):
        inspect_image_bytes(_image_bytes("PNG"), allowed_mimes=("image/jpeg",))
    with pytest.raises(ImageValidationError):
        inspect_image_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")


def test_image_safety_never_mutates_warnings_filter():
    src = Path("src/quickquip/common/image_safety.py").read_text(encoding="utf-8")
    assert "catch_warnings" not in src
    assert "simplefilter" not in src
