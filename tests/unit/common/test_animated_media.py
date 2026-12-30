"""动图零解码预扫、Pillow 13 disposal=2 合成、动态 WebP 静态化与预算熔断测试。"""

from __future__ import annotations

from io import BytesIO
import struct

from PIL import Image, features
import pytest

from quickquip.common.animated_media import (
    AnimatedBudgetExceeded,
    AnimatedDecodeBudget,
    is_animated_image_bytes,
    is_animated_webp_bytes,
    render_animated_collage,
    scan_animated_header,
)
from quickquip.llm.provider.media_guard import (
    _transcode_cache,
    guard_inline_media,
)


def _make_disposal2_transparent_gif() -> bytes:
    """构造 3 帧透明 GIF（disposal=2）：帧 0 在 (10,10) 画绿块，帧 1/2 该处透明。"""
    f0 = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    for x in range(5, 30):
        for y in range(5, 30):
            f0.putpixel((x, y), (0, 220, 0, 255))

    f1 = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    for x in range(45, 75):
        for y in range(45, 75):
            f1.putpixel((x, y), (220, 0, 0, 255))

    f2 = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    for x in range(25, 55):
        for y in range(25, 55):
            f2.putpixel((x, y), (0, 0, 220, 255))

    buf = BytesIO()
    f0.save(
        buf,
        format="GIF",
        save_all=True,
        append_images=[f1, f2],
        duration=[120, 120, 120],
        disposal=2,
        loop=0,
    )
    return buf.getvalue()


def _make_multi_frame_gif(
    frame_count: int, *, size: tuple[int, int] = (72, 72), duration: int = 100
) -> bytes:
    frames = [
        Image.new("RGB", size, ((i * 37) % 240 + 10, (i * 53) % 240 + 10, (i * 71) % 240 + 10))
        for i in range(frame_count)
    ]
    buf = BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=duration,
        loop=0,
    )
    return buf.getvalue()


def _make_animated_webp(
    frame_count: int = 4, *, size: tuple[int, int] = (80, 80), duration: int = 120
) -> bytes:
    frames = [
        Image.new("RGBA", size, ((i * 60) % 250, 120, 200 - i * 20, 255))
        for i in range(frame_count)
    ]
    buf = BytesIO()
    frames[0].save(
        buf,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=duration,
        loop=0,
    )
    return buf.getvalue()


def test_disposal2_gif_has_no_ghosting_in_collage():
    raw = _make_disposal2_transparent_gif()
    result = render_animated_collage(raw)
    assert result.frame_count == 3
    assert (result.grid_cols, result.grid_rows) == (3, 1)

    with Image.open(BytesIO(result.jpeg_bytes)) as collage:
        # 帧 1 落在第 2 格（x ∈ [256, 512)），对应原图 (15, 15) 的位置在白底上应为纯白，
        # 不得残留帧 0 的绿色像素。
        cell2_top_left_area = collage.getpixel((256 + 48, 48))
        r, g, b = cell2_top_left_area
        assert r > 235 and g > 235 and b > 235, f"unexpected ghosting pixel: {(r, g, b)}"


def test_long_gif_upgrades_to_3x3_and_zero_duration_does_not_divide_by_zero():
    raw_long = _make_multi_frame_gif(45, size=(64, 64), duration=0)
    header = scan_animated_header(raw_long)
    assert header.frame_count == 45
    assert header.total_duration_ms == 0

    result = render_animated_collage(raw_long, include_median_frame=True)
    assert (result.grid_cols, result.grid_rows) == (3, 3)
    assert len(result.sampled_indices) == 9
    assert result.median_frame_rgb is not None


def test_animated_header_budget_rejects_excessive_frames_and_pixels():
    raw = _make_multi_frame_gif(20, size=(64, 64), duration=80)
    tight_frames = AnimatedDecodeBudget(max_frames=10)
    with pytest.raises(AnimatedBudgetExceeded):
        scan_animated_header(raw, budget=tight_frames)

    tight_pixels = AnimatedDecodeBudget(max_total_decoded_pixels=64 * 64 * 5)
    with pytest.raises(AnimatedBudgetExceeded):
        scan_animated_header(raw, budget=tight_pixels)

    # 2048x2048 合成单帧 GIF 头应被默认 4_194_304 像素上限放行
    header_2048 = (
        b"GIF89a"
        + struct.pack("<HHBBB", 2048, 2048, 0, 0, 0)
        + b"\x2c"
        + struct.pack("<HHHHB", 0, 0, 2048, 2048, 0)
        + b"\x02\x00\x3b"
    )
    info = scan_animated_header(header_2048)
    assert (info.width, info.height) == (2048, 2048)


@pytest.mark.skipif(not features.check("webp"), reason="Pillow webp unavailable")
def test_animated_webp_detected_and_staticized_in_media_guard():
    raw = _make_animated_webp(frame_count=4, size=(96, 96), duration=150)
    assert is_animated_webp_bytes(raw) is True
    assert is_animated_image_bytes(raw) is True

    header = scan_animated_header(raw)
    assert header.format == "WEBP"
    assert header.is_animated is True
    assert header.frame_count == 4
    assert header.total_duration_ms == 600

    _transcode_cache.clear()
    kept_collage, dropped = guard_inline_media(
        [("anim.webp", raw, "image/webp")],
        0,
        animated_collage_enabled=True,
    )
    assert dropped == []
    assert kept_collage[0].media_type == "image/jpeg"

    # 切换关闭拼图开关时缓存键隔离且仍强制静态化（绝不透传动态 WebP）
    kept_first, dropped2 = guard_inline_media(
        [("anim.webp", raw, "image/webp")],
        0,
        animated_collage_enabled=False,
    )
    assert dropped2 == []
    assert kept_first[0].media_type == "image/png"
    assert kept_first[0].data != raw


def test_duplicate_animated_media_deduped_under_tightening_budget():
    raw_gif = _make_multi_frame_gif(4, size=(96, 96), duration=120)
    other_png_buf = BytesIO()
    Image.new("RGB", (32, 32), (10, 120, 200)).save(other_png_buf, format="PNG")
    other_png = other_png_buf.getvalue()

    _transcode_cache.clear()
    # 先测出单张拼图体积，设总预算仅能容纳 1 张拼图 + 1 张小 PNG（不足以容纳 2 张拼图）
    single_kept, _ = guard_inline_media([("probe.gif", raw_gif, "image/gif")], 0)
    assert single_kept[0].media_type == "image/jpeg"
    collage_size = len(single_kept[0].data)
    tight_budget = collage_size + len(other_png) + 128

    kept, dropped = guard_inline_media(
        [
            ("first.gif", raw_gif, "image/gif"),
            ("dup.gif", raw_gif, "image/gif"),
            ("tail.png", other_png, "image/png"),
        ],
        tight_budget,
        animated_collage_enabled=True,
    )
    assert [item.label for item in kept] == ["first.gif", "tail.png"]
    assert dropped == ["dup.gif"]
