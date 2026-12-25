"""Bounded retrieval of untrusted search-result images using pinned public IPs."""

from __future__ import annotations

import asyncio
import base64
import binascii

from quickquip.common.http_client import (
    ResponseTooLargeError,
    SafeHttpError,
    UnsafeRedirectError,
    UnsafeUrlError,
    UnsupportedContentTypeError,
    afetch_untrusted_bytes,
)
from quickquip.common.image_safety import (
    DEFAULT_ALLOWED_IMAGE_MIMES,
    DEFAULT_MAX_IMAGE_BYTES,
    ImageValidationError,
    inspect_image_bytes,
)

MAX_IMAGE_BYTES = DEFAULT_MAX_IMAGE_BYTES
ALLOWED_MIME = set(DEFAULT_ALLOWED_IMAGE_MIMES)


def validate_image(data: bytes, mime: str) -> tuple[bytes, str]:
    normalized = mime.split(";", 1)[0].strip().lower()
    if normalized not in ALLOWED_MIME:
        raise ValueError("不支持的图片格式或大小")
    try:
        verified = inspect_image_bytes(
            data,
            allowed_mimes=ALLOWED_MIME,
            max_bytes=MAX_IMAGE_BYTES,
            verify=True,
        )
    except ImageValidationError as exc:
        raise ValueError(str(exc)) from exc
    return data, verified.mime_type


def image_urls(text: str, results: list[dict]) -> list[str]:
    _ = text
    urls = []
    for row in results:
        if not isinstance(row, dict):
            continue
        for key in ("image_url", "thumbnail_url"):
            value = row.get(key)
            if isinstance(value, str) and value:
                urls.append(value)
    return list(dict.fromkeys(urls))[:3]


async def fetch_image(url: str) -> tuple[bytes, str]:
    """Never send provider credentials, follow unchecked redirects or resolve twice."""
    if not isinstance(url, str) or not url:
        raise ValueError("不支持的图片地址")
    try:
        async with asyncio.timeout(20):
            if url.startswith("data:image/"):
                if "," not in url:
                    raise ValueError("图片数据格式或大小无效")
                header, encoded = url.split(",", 1)
                if ";base64" not in header or len(encoded) > MAX_IMAGE_BYTES * 2:
                    raise ValueError("图片数据格式或大小无效")
                try:
                    data = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise ValueError("图片数据格式或大小无效") from exc
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("图片过大")
                mime = header[5:].split(";", 1)[0].strip().lower()
                return await asyncio.to_thread(validate_image, data, mime)

            response = await afetch_untrusted_bytes(
                url,
                allowed_content_types=ALLOWED_MIME,
                max_redirects=3,
                max_bytes=MAX_IMAGE_BYTES,
                timeout=15.0,
                wall_timeout=20.0,
            )
            return await asyncio.to_thread(validate_image, response.body, response.media_type)
    except TimeoutError as exc:
        raise ValueError("图片下载超时") from exc
    except ResponseTooLargeError as exc:
        raise ValueError("图片过大") from exc
    except UnsupportedContentTypeError as exc:
        raise ValueError("搜索媒体不是支持的图片格式") from exc
    except UnsafeRedirectError as exc:
        raise ValueError(f"图片重定向不安全：{exc}") from exc
    except UnsafeUrlError as exc:
        raise ValueError(f"图片地址不安全：{exc}") from exc
    except SafeHttpError as exc:
        raise ValueError(f"图片下载失败：{exc}") from exc
