"""表情包三档衍生图生成：原件校验、VLM 静态预览与 Web Admin 轻量缩略图。"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps, features

from quickquip.common.animated_media import (
    STICKER_BUDGET,
    AnimatedBudgetExceeded,
    AnimatedDecodeBudget,
    is_animated_image_bytes,
    render_animated_collage,
    render_first_frame_jpeg,
    scan_animated_header,
)
from quickquip.common.image_safety import (
    DEFAULT_MAX_IMAGE_BYTES,
    inspect_image_bytes,
)
from quickquip.stickers.hash_util import (
    compute_dhash_from_image,
    compute_first_frame_dhash,
    flatten_image_to_white_rgb,
    sha256_hex,
)

STATIC_PREVIEW_MAX_EDGE = 384
THUMB_MAX_EDGE = 192
_JPEG_QUALITY = 82
_WEBP_QUALITY = 78

_FORMAT_TO_EXT: dict[str, str] = {
    "PNG": "png",
    "JPEG": "jpg",
    "WEBP": "webp",
    "GIF": "gif",
}


@dataclass(frozen=True, slots=True)
class PreparedMediaAssets:
    sha256: str
    dhash: str
    first_frame_dhash: str
    file_ext: str
    mime_type: str
    byte_size: int
    width: int
    height: int
    is_animated: bool
    frame_count: int
    preview_truncated: bool
    original_bytes: bytes
    preview_jpeg: bytes
    thumb_bytes: bytes
    thumb_ext: str  # "webp" | "jpg"


def render_static_thumb(raw: bytes, *, max_edge: int = THUMB_MAX_EDGE) -> tuple[bytes, str]:
    """生成 Web Admin 网格专用静态首帧缩略图（≤192×192，优先 WebP 回落 JPEG）。"""
    with Image.open(BytesIO(raw)) as img:
        img.seek(0)
        transposed = ImageOps.exif_transpose(img)
        has_alpha = (
            transposed.mode in ("RGBA", "LA")
            or transposed.info.get("transparency") is not None
        )
        if features.check("webp"):
            target = transposed.convert("RGBA" if has_alpha else "RGB")
            target.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            buf = BytesIO()
            target.save(buf, format="WEBP", quality=_WEBP_QUALITY, method=4)
            return buf.getvalue(), "webp"

        rgb = flatten_image_to_white_rgb(transposed)
        rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        buf = BytesIO()
        rgb.save(buf, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
        return buf.getvalue(), "jpg"


def prepare_sticker_media(
    raw: bytes,
    *,
    allow_truncated_animated: bool = False,
    budget: AnimatedDecodeBudget = STICKER_BUDGET,
) -> PreparedMediaAssets:
    """校验原始图片字节并一次性产出三档存储所需全部元数据与衍生字节。

    - 静图：生成 ≤384×384 白底 JPEG 预览 + ≤192×192 静态缩略图；
    - 预算内动图：走零解码预扫 + Pillow 13 单遍采样生成 2×2/3×3 带角标 JPEG，
      同步取中位帧计算动图 dHash 与首帧 dHash；
    - 超预算动图：``allow_truncated_animated=False`` 抛出 ``AnimatedBudgetExceeded``；
      ``True``（Web Admin 手工上传豁免）降级生成首帧 JPEG 预览（``preview_truncated=True``）。
    """
    verified = inspect_image_bytes(
        raw,
        max_bytes=min(budget.max_file_bytes, DEFAULT_MAX_IMAGE_BYTES),
        verify=True,
    )
    file_ext = _FORMAT_TO_EXT.get(verified.format, "")
    if not file_ext:
        raise ValueError(f"unsupported sticker image format: {verified.format}")

    digest = sha256_hex(raw)
    thumb_bytes, thumb_ext = render_static_thumb(raw)
    first_dhash = compute_first_frame_dhash(raw)

    if is_animated_image_bytes(raw):
        try:
            header = scan_animated_header(raw, budget=budget)
        except AnimatedBudgetExceeded:
            if not allow_truncated_animated:
                raise
            preview_jpeg = render_first_frame_jpeg(raw, max_edge=STATIC_PREVIEW_MAX_EDGE)
            return PreparedMediaAssets(
                sha256=digest,
                dhash=first_dhash,
                first_frame_dhash=first_dhash,
                file_ext=file_ext,
                mime_type=verified.mime_type,
                byte_size=len(raw),
                width=verified.width,
                height=verified.height,
                is_animated=True,
                frame_count=0,
                preview_truncated=True,
                original_bytes=raw,
                preview_jpeg=preview_jpeg,
                thumb_bytes=thumb_bytes,
                thumb_ext=thumb_ext,
            )

        if header.is_animated:
            try:
                collage = render_animated_collage(
                    raw,
                    budget=budget,
                    include_median_frame=True,
                )
            except AnimatedBudgetExceeded:
                if not allow_truncated_animated:
                    raise
                preview_jpeg = render_first_frame_jpeg(raw, max_edge=STATIC_PREVIEW_MAX_EDGE)
                return PreparedMediaAssets(
                    sha256=digest,
                    dhash=first_dhash,
                    first_frame_dhash=first_dhash,
                    file_ext=file_ext,
                    mime_type=verified.mime_type,
                    byte_size=len(raw),
                    width=header.width,
                    height=header.height,
                    is_animated=True,
                    frame_count=header.frame_count,
                    preview_truncated=True,
                    original_bytes=raw,
                    preview_jpeg=preview_jpeg,
                    thumb_bytes=thumb_bytes,
                    thumb_ext=thumb_ext,
                )

            median_dhash = (
                compute_dhash_from_image(collage.median_frame_rgb)
                if collage.median_frame_rgb is not None
                else first_dhash
            )
            return PreparedMediaAssets(
                sha256=digest,
                dhash=median_dhash,
                first_frame_dhash=first_dhash,
                file_ext=file_ext,
                mime_type=verified.mime_type,
                byte_size=len(raw),
                width=header.width,
                height=header.height,
                is_animated=True,
                frame_count=header.frame_count,
                preview_truncated=False,
                original_bytes=raw,
                preview_jpeg=collage.jpeg_bytes,
                thumb_bytes=thumb_bytes,
                thumb_ext=thumb_ext,
            )

    # 静态图（含单帧 GIF / 静态 WebP）
    preview_jpeg = render_first_frame_jpeg(raw, max_edge=STATIC_PREVIEW_MAX_EDGE)
    return PreparedMediaAssets(
        sha256=digest,
        dhash=first_dhash,
        first_frame_dhash=first_dhash,
        file_ext=file_ext,
        mime_type=verified.mime_type,
        byte_size=len(raw),
        width=verified.width,
        height=verified.height,
        is_animated=False,
        frame_count=1,
        preview_truncated=False,
        original_bytes=raw,
        preview_jpeg=preview_jpeg,
        thumb_bytes=thumb_bytes,
        thumb_ext=thumb_ext,
    )


__all__ = [
    "PreparedMediaAssets",
    "STATIC_PREVIEW_MAX_EDGE",
    "THUMB_MAX_EDGE",
    "prepare_sticker_media",
    "render_static_thumb",
]
