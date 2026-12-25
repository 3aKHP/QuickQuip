"""Thread-safe image validation guarding against decompression bombs and MIME spoofing.

Configures ``Image.MAX_IMAGE_PIXELS`` once at import time and checks image
dimensions, total pixels, and format allowlists lazily before calling
``verify()`` or decoding pixels. Never mutates the process-global ``warnings``
filter state.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, UnidentifiedImageError

MAX_SAFE_PIXELS = 20_000_000
MAX_IMAGE_DIMENSION = 16_384
DEFAULT_MAX_IMAGE_BYTES = 5 * 1024 * 1024

Image.MAX_IMAGE_PIXELS = MAX_SAFE_PIXELS

FORMAT_TO_MIME: dict[str, str] = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}
DEFAULT_ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset(FORMAT_TO_MIME.values())


class ImageValidationError(ValueError):
    """Raised when untrusted image bytes fail size, dimension, format, or integrity checks."""


@dataclass(frozen=True, slots=True)
class VerifiedImage:
    width: int
    height: int
    format: str
    mime_type: str


def inspect_image_bytes(
    data: bytes,
    *,
    allowed_mimes: Iterable[str] = DEFAULT_ALLOWED_IMAGE_MIMES,
    max_bytes: int | None = DEFAULT_MAX_IMAGE_BYTES,
    max_pixels: int = MAX_SAFE_PIXELS,
    max_dimension: int = MAX_IMAGE_DIMENSION,
    verify: bool = True,
) -> VerifiedImage:
    """Validate image bytes lazily before decoding or transcoding.

    Checks byte bounds (when ``max_bytes`` is set), image dimensions, pixel
    count, and detected format against ``allowed_mimes``. When ``verify=True``,
    runs Pillow's structural ``image.verify()`` pass.
    """
    if not data:
        raise ImageValidationError("image data is empty")
    if max_bytes is not None and len(data) > max_bytes:
        raise ImageValidationError(f"image exceeds maximum size of {max_bytes} bytes")

    allowed = {item.strip().lower() for item in allowed_mimes}
    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                raise ImageValidationError("image dimensions are invalid")
            if width > max_dimension or height > max_dimension:
                raise ImageValidationError(
                    f"image dimension {width}x{height} exceeds limit {max_dimension}"
                )
            if width * height > max_pixels:
                raise ImageValidationError(
                    f"image pixel count {width * height} exceeds limit {max_pixels}"
                )
            fmt = (image.format or "").upper()
            mime_type = FORMAT_TO_MIME.get(fmt, "")
            if not mime_type or mime_type not in allowed:
                raise ImageValidationError(f"unsupported image format: {fmt or 'unknown'}")
            if verify:
                image.verify()
    except ImageValidationError:
        raise
    except (
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
    ) as exc:
        raise ImageValidationError(f"invalid image payload: {exc}") from exc

    return VerifiedImage(width=width, height=height, format=fmt, mime_type=mime_type)


__all__ = [
    "DEFAULT_ALLOWED_IMAGE_MIMES",
    "DEFAULT_MAX_IMAGE_BYTES",
    "FORMAT_TO_MIME",
    "ImageValidationError",
    "MAX_IMAGE_DIMENSION",
    "MAX_SAFE_PIXELS",
    "VerifiedImage",
    "inspect_image_bytes",
]
