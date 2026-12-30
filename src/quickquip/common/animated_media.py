"""动图安全检测、零像素解码块头预扫与 Pillow 13 单遍时序拼图器。

同时服务于表情包子系统（VLM 预览图 + 缩略图 + 中位帧 dHash）与主对话
``media_guard``（GIF 与动态 WebP 静态化）。

核心安全与兼容性原则：
1. **严禁直接访问 GIF ``img.n_frames``**：Pass 1 在 ``Image.open()`` 之前
   直接扫描 GIF / WebP 原始二进制块头，验证画布与局部帧边界、帧数、累计
   解码像素与墙钟 deadline，阻断超高帧数自旋与超大画布 C 内存预分配。
2. **严禁维护外部持久 RGBA 叠印画布**：Pillow 13 的 ``GifImagePlugin`` 与
   ``WebPImagePlugin`` 在顺序迭代 ``ImageSequence.Iterator`` 时内部已完成
   disposal 清除与合成；Pass 2 单遍推进至最大目标帧即停，直接消费已合成帧
   并立即缩放至单格缩略图，释放全尺寸缓冲。
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import struct
import time

from PIL import Image, ImageDraw, ImageOps, ImageSequence, ImageStat, UnidentifiedImageError

from quickquip.common.image_safety import (
    DEFAULT_MAX_IMAGE_BYTES,
    ImageValidationError,
    inspect_image_bytes,
)

_GIF_MAGIC = (b"GIF87a", b"GIF89a")
_CELL_SIZE = 256
_JPEG_QUALITY = 82


class AnimatedMediaError(ValueError):
    """动图解析失败基类。"""


class AnimatedBudgetExceeded(AnimatedMediaError):
    """动图超出帧数、分辨率、累计像素或墙钟解码预算。"""


@dataclass(frozen=True, slots=True)
class AnimatedDecodeBudget:
    max_file_bytes: int = DEFAULT_MAX_IMAGE_BYTES
    max_frame_dimension: int = 2048
    max_frame_pixels: int = 4_194_304  # 2048 * 2048
    max_frames: int = 600
    max_total_decoded_pixels: int = 80_000_000
    wall_timeout_seconds: float = 1.5


STICKER_BUDGET = AnimatedDecodeBudget(
    max_file_bytes=5 * 1024 * 1024,
    max_frame_dimension=2048,
    max_frame_pixels=4_194_304,
    max_frames=600,
    max_total_decoded_pixels=80_000_000,
    wall_timeout_seconds=1.5,
)

MEDIA_GUARD_BUDGET = AnimatedDecodeBudget(
    max_file_bytes=5 * 1024 * 1024,
    max_frame_dimension=2048,
    max_frame_pixels=4_194_304,
    max_frames=300,
    max_total_decoded_pixels=40_000_000,
    wall_timeout_seconds=0.8,
)


@dataclass(frozen=True, slots=True)
class AnimatedHeaderInfo:
    format: str  # "GIF" | "WEBP"
    width: int
    height: int
    frame_count: int
    durations_ms: tuple[int, ...]
    total_duration_ms: int
    is_animated: bool


@dataclass(frozen=True, slots=True)
class AnimatedCollageResult:
    jpeg_bytes: bytes
    width: int
    height: int
    frame_count: int
    total_duration_ms: int
    sampled_indices: tuple[int, ...]
    grid_cols: int
    grid_rows: int
    median_frame_rgb: Image.Image | None = None


def is_gif_bytes(raw: bytes) -> bool:
    return raw[:6] in _GIF_MAGIC


def is_webp_bytes(raw: bytes) -> bool:
    return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"


def is_animated_webp_bytes(raw: bytes) -> bool:
    """零解码检查 WebP 是否包含动画标志位（VP8X bit 1）或 ANIM/ANMF 块。"""
    if not is_webp_bytes(raw):
        return False
    pos = 12
    end = len(raw)
    while pos + 8 <= end:
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", raw, pos + 4)[0]
        payload_start = pos + 8
        payload_end = payload_start + chunk_size
        if payload_end > end:
            break
        if chunk_id == b"VP8X" and chunk_size >= 10:
            flags = raw[payload_start]
            if flags & 0x02:
                return True
        elif chunk_id in (b"ANIM", b"ANMF"):
            return True
        pos = payload_end + (chunk_size & 1)
    return False


def is_animated_image_bytes(raw: bytes) -> bool:
    """快速判定原始字节是否为动图（GIF 或动态 WebP），不依赖完整解码。"""
    if is_gif_bytes(raw):
        return True
    if is_animated_webp_bytes(raw):
        return True
    return False


def _check_frame_bounds(
    width: int,
    height: int,
    budget: AnimatedDecodeBudget,
    *,
    context: str,
) -> None:
    if width <= 0 or height <= 0:
        raise AnimatedMediaError(f"{context}: invalid frame dimensions {width}x{height}")
    if width > budget.max_frame_dimension or height > budget.max_frame_dimension:
        raise AnimatedBudgetExceeded(
            f"{context}: frame dimension {width}x{height} exceeds {budget.max_frame_dimension}"
        )
    if width * height > budget.max_frame_pixels:
        raise AnimatedBudgetExceeded(
            f"{context}: frame pixels {width * height} exceeds {budget.max_frame_pixels}"
        )


def _skip_gif_subblocks(raw: bytes, pos: int) -> int:
    end = len(raw)
    while pos < end:
        block_size = raw[pos]
        pos += 1
        if block_size == 0:
            return pos
        pos += block_size
        if pos > end:
            raise AnimatedMediaError("GIF: truncated sub-block")
    raise AnimatedMediaError("GIF: unterminated sub-block")


def _scan_gif_header(
    raw: bytes,
    budget: AnimatedDecodeBudget,
    deadline: float,
) -> AnimatedHeaderInfo:
    if len(raw) < 13 or not is_gif_bytes(raw):
        raise AnimatedMediaError("GIF: invalid header")
    canvas_w, canvas_h, packed = struct.unpack_from("<HHB", raw, 6)
    _check_frame_bounds(canvas_w, canvas_h, budget, context="GIF canvas")

    pos = 13
    if packed & 0x80:
        gct_size = 3 * (1 << ((packed & 0x07) + 1))
        pos += gct_size
        if pos > len(raw):
            raise AnimatedMediaError("GIF: truncated global color table")

    max_w = canvas_w
    max_h = canvas_h
    durations: list[int] = []
    pending_delay_ms = 0
    total_pixels = 0
    end = len(raw)

    while pos < end:
        if time.monotonic() > deadline:
            raise AnimatedBudgetExceeded("GIF header scan exceeded wall timeout")
        sentinel = raw[pos]
        pos += 1
        if sentinel == 0x3B:  # Trailer
            break
        if sentinel == 0x21:  # Extension
            if pos >= end:
                break
            label = raw[pos]
            pos += 1
            if label == 0xF9:  # Graphic Control Extension
                if pos + 6 > end or raw[pos] != 4:
                    pos = _skip_gif_subblocks(raw, pos)
                else:
                    delay_cs = struct.unpack_from("<H", raw, pos + 2)[0]
                    pending_delay_ms = delay_cs * 10
                    pos += 6  # size(1) + 4 bytes + terminator(1)
            else:
                pos = _skip_gif_subblocks(raw, pos)
            continue
        if sentinel == 0x2C:  # Image Descriptor
            if pos + 9 > end:
                raise AnimatedMediaError("GIF: truncated image descriptor")
            left, top, fw, fh, img_packed = struct.unpack_from("<HHHHB", raw, pos)
            pos += 9
            eff_w = max(max_w, left + fw)
            eff_h = max(max_h, top + fh)
            _check_frame_bounds(eff_w, eff_h, budget, context="GIF frame")
            max_w = eff_w
            max_h = eff_h

            if img_packed & 0x80:
                lct_size = 3 * (1 << ((img_packed & 0x07) + 1))
                pos += lct_size
                if pos > end:
                    raise AnimatedMediaError("GIF: truncated local color table")
            if pos >= end:
                raise AnimatedMediaError("GIF: missing LZW minimum code size")
            pos += 1  # LZW minimum code size
            pos = _skip_gif_subblocks(raw, pos)

            durations.append(pending_delay_ms)
            pending_delay_ms = 0
            if len(durations) > budget.max_frames:
                raise AnimatedBudgetExceeded(
                    f"GIF frame count exceeds limit {budget.max_frames}"
                )
            total_pixels += max_w * max_h
            if total_pixels > budget.max_total_decoded_pixels:
                raise AnimatedBudgetExceeded(
                    f"GIF total decoded pixels exceed limit {budget.max_total_decoded_pixels}"
                )
            continue
        # Tolerate trailing zero padding or unknown single byte before EOF.
        if sentinel == 0x00:
            continue
        break

    if not durations:
        raise AnimatedMediaError("GIF: no image frames found")
    return AnimatedHeaderInfo(
        format="GIF",
        width=max_w,
        height=max_h,
        frame_count=len(durations),
        durations_ms=tuple(durations),
        total_duration_ms=sum(durations),
        is_animated=len(durations) > 1,
    )


def _scan_webp_header(
    raw: bytes,
    budget: AnimatedDecodeBudget,
    deadline: float,
) -> AnimatedHeaderInfo:
    if not is_webp_bytes(raw):
        raise AnimatedMediaError("WEBP: invalid header")
    pos = 12
    end = len(raw)
    canvas_w = 0
    canvas_h = 0
    has_anim_flag = False
    durations: list[int] = []
    total_pixels = 0

    while pos + 8 <= end:
        if time.monotonic() > deadline:
            raise AnimatedBudgetExceeded("WEBP header scan exceeded wall timeout")
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", raw, pos + 4)[0]
        payload_start = pos + 8
        payload_end = payload_start + chunk_size
        if payload_end > end:
            raise AnimatedMediaError("WEBP: truncated chunk")

        if chunk_id == b"VP8X":
            if chunk_size < 10:
                raise AnimatedMediaError("WEBP: invalid VP8X chunk")
            flags = raw[payload_start]
            has_anim_flag = bool(flags & 0x02)
            canvas_w = int.from_bytes(raw[payload_start + 4 : payload_start + 7], "little") + 1
            canvas_h = int.from_bytes(raw[payload_start + 7 : payload_start + 10], "little") + 1
            _check_frame_bounds(canvas_w, canvas_h, budget, context="WEBP canvas")
        elif chunk_id == b"ANMF":
            if chunk_size < 16:
                raise AnimatedMediaError("WEBP: invalid ANMF chunk")
            fx = int.from_bytes(raw[payload_start : payload_start + 3], "little") * 2
            fy = int.from_bytes(raw[payload_start + 3 : payload_start + 6], "little") * 2
            fw = int.from_bytes(raw[payload_start + 6 : payload_start + 9], "little") + 1
            fh = int.from_bytes(raw[payload_start + 9 : payload_start + 12], "little") + 1
            dur = int.from_bytes(raw[payload_start + 12 : payload_start + 15], "little")
            eff_w = max(canvas_w, fx + fw)
            eff_h = max(canvas_h, fy + fh)
            _check_frame_bounds(eff_w, eff_h, budget, context="WEBP frame")
            if canvas_w == 0:
                canvas_w = eff_w
                canvas_h = eff_h
            durations.append(dur)
            if len(durations) > budget.max_frames:
                raise AnimatedBudgetExceeded(
                    f"WEBP frame count exceeds limit {budget.max_frames}"
                )
            total_pixels += canvas_w * canvas_h
            if total_pixels > budget.max_total_decoded_pixels:
                raise AnimatedBudgetExceeded(
                    f"WEBP total decoded pixels exceed limit {budget.max_total_decoded_pixels}"
                )
        pos = payload_end + (chunk_size & 1)

    if durations:
        return AnimatedHeaderInfo(
            format="WEBP",
            width=canvas_w,
            height=canvas_h,
            frame_count=len(durations),
            durations_ms=tuple(durations),
            total_duration_ms=sum(durations),
            is_animated=len(durations) > 1 or has_anim_flag,
        )

    # Static WebP fallback: inspect dimensions lazily without full decode.
    verified = inspect_image_bytes(
        raw,
        allowed_mimes=("image/webp",),
        max_bytes=budget.max_file_bytes,
        verify=False,
    )
    return AnimatedHeaderInfo(
        format="WEBP",
        width=verified.width,
        height=verified.height,
        frame_count=1,
        durations_ms=(0,),
        total_duration_ms=0,
        is_animated=False,
    )


def scan_animated_header(
    raw: bytes,
    *,
    budget: AnimatedDecodeBudget = STICKER_BUDGET,
    deadline: float | None = None,
) -> AnimatedHeaderInfo:
    """Pass 1：零像素解码扫描 GIF / WebP 块头并强制执行联合算力预算。"""
    if not raw:
        raise AnimatedMediaError("empty media payload")
    if len(raw) > budget.max_file_bytes:
        raise AnimatedBudgetExceeded(
            f"animated media exceeds {budget.max_file_bytes} bytes"
        )
    effective_deadline = (
        time.monotonic() + budget.wall_timeout_seconds if deadline is None else deadline
    )
    if is_gif_bytes(raw):
        return _scan_gif_header(raw, budget, effective_deadline)
    if is_webp_bytes(raw):
        return _scan_webp_header(raw, budget, effective_deadline)
    raise AnimatedMediaError("unsupported animated media format")


def _pick_sample_indices(
    durations_ms: tuple[int, ...],
    *,
    target_count: int,
    ratios: tuple[float, ...],
) -> tuple[int, ...]:
    n = len(durations_ms)
    if n <= 0:
        return ()
    if n <= target_count:
        return tuple(range(n))

    total_ms = sum(max(0, d) for d in durations_ms)
    chosen: list[int] = []
    if total_ms > 0:
        cumulative: list[int] = []
        acc = 0
        for d in durations_ms:
            acc += max(1, d)
            cumulative.append(acc)
        total_acc = cumulative[-1]
        for ratio in ratios:
            target_t = ratio * total_acc
            idx = 0
            for i, c in enumerate(cumulative):
                if c >= target_t:
                    idx = i
                    break
            else:
                idx = n - 1
            chosen.append(idx)
    else:
        # 缺失或全 0 帧延时：按帧索引等距采样，避免除零。
        for ratio in ratios:
            idx = min(n - 1, max(0, round(ratio * (n - 1))))
            chosen.append(idx)

    # 保持严格单调去重；不足时向相邻空位补齐。
    unique: list[int] = []
    for idx in chosen:
        candidate = idx
        while unique and candidate <= unique[-1] and candidate < n - 1:
            candidate += 1
        if candidate not in unique:
            unique.append(candidate)
    if len(unique) < min(target_count, n):
        for i in range(n):
            if i not in unique:
                unique.append(i)
            if len(unique) >= min(target_count, n):
                break
        unique.sort()
    return tuple(unique[:target_count])


def _choose_grid_layout(header: AnimatedHeaderInfo) -> tuple[int, int, tuple[int, ...]]:
    n = header.frame_count
    if n <= 1:
        return 1, 1, (0,)
    if n == 2:
        return 2, 1, (0, 1)
    if n == 3:
        return 3, 1, (0, 1, 2)
    is_long = n > 40 or header.total_duration_ms > 4000
    if not is_long:
        indices = _pick_sample_indices(
            header.durations_ms,
            target_count=4,
            ratios=(0.10, 0.40, 0.70, 0.95),
        )
        return 2, 2, indices

    ratios_9 = (0.05, 0.17, 0.29, 0.41, 0.53, 0.65, 0.77, 0.89, 0.97)
    indices = _pick_sample_indices(header.durations_ms, target_count=9, ratios=ratios_9)
    if len(indices) >= 9:
        return 3, 3, indices[:9]
    if len(indices) >= 6:
        return 3, 2, indices[:6]
    return 2, 2, indices[:4]


def _pick_median_index(header: AnimatedHeaderInfo) -> int:
    n = header.frame_count
    if n <= 1:
        return 0
    if header.total_duration_ms > 0:
        half = header.total_duration_ms * 0.5
        acc = 0
        for idx, dur in enumerate(header.durations_ms):
            acc += max(0, dur)
            if acc >= half:
                return idx
    return n // 2


def _flatten_to_white_rgb(frame: Image.Image) -> Image.Image:
    rgba = frame.convert("RGBA")
    bg = Image.new("RGB", rgba.size, (255, 255, 255))
    bg.paste(rgba, mask=rgba.getchannel("A"))
    return bg


def _is_nearly_blank(rgb: Image.Image) -> bool:
    """检测是否接近纯白或纯黑空帧（用于跳过首帧黑屏/淡入占位）。"""
    stat = ImageStat.Stat(rgb)
    max_stddev = max(stat.stddev)
    if max_stddev >= 4.0:
        return False
    mean_avg = sum(stat.mean) / 3.0
    return mean_avg <= 12.0 or mean_avg >= 243.0


def _fit_cell(rgb: Image.Image, cell_size: int = _CELL_SIZE) -> Image.Image:
    tile = Image.new("RGB", (cell_size, cell_size), (255, 255, 255))
    resized = ImageOps.contain(rgb, (cell_size, cell_size), Image.Resampling.LANCZOS)
    offset = ((cell_size - resized.width) // 2, (cell_size - resized.height) // 2)
    tile.paste(resized, offset)
    return tile


def _draw_index_badge(tile: Image.Image, number: int) -> None:
    draw = ImageDraw.Draw(tile)
    label = str(number)
    box_w = 22 if number < 10 else 28
    box_h = 20
    draw.rectangle((4, 4, 4 + box_w, 4 + box_h), fill=(20, 20, 20))
    draw.text((10, 8), label, fill=(255, 255, 255))


def render_animated_collage(
    raw: bytes,
    *,
    budget: AnimatedDecodeBudget = STICKER_BUDGET,
    include_median_frame: bool = False,
    cell_size: int = _CELL_SIZE,
) -> AnimatedCollageResult:
    """Pass 1 块头预扫 + Pass 2 Pillow 13 单遍采样生成静态带角标时序拼图 JPEG。"""
    deadline = time.monotonic() + budget.wall_timeout_seconds
    header = scan_animated_header(raw, budget=budget, deadline=deadline)
    cols, rows, base_indices = _choose_grid_layout(header)
    median_index = _pick_median_index(header) if include_median_frame else -1

    # 允许首采样帧在检测到近乎纯黑/纯白时向后顺延最多 3 帧（不越过次帧）。
    first_idx = base_indices[0]
    next_limit = (
        base_indices[1] - 1 if len(base_indices) > 1 else header.frame_count - 1
    )
    first_max_shift = min(first_idx + 3, max(first_idx, next_limit))

    remaining_targets = set(base_indices[1:])
    max_needed = max(
        first_max_shift,
        max(base_indices),
        median_index if include_median_frame else 0,
    )

    sampled_tiles: dict[int, Image.Image] = {}
    actual_first_idx = first_idx
    first_locked = False
    median_rgb: Image.Image | None = None

    try:
        with Image.open(BytesIO(raw)) as img:
            for idx, frame in enumerate(ImageSequence.Iterator(img)):
                if time.monotonic() > deadline:
                    raise AnimatedBudgetExceeded("animated frame decode exceeded wall timeout")
                fw, fh = frame.size
                _check_frame_bounds(fw, fh, budget, context="decoded frame")

                rgb_frame: Image.Image | None = None

                if not first_locked and first_idx <= idx <= first_max_shift:
                    rgb_frame = _flatten_to_white_rgb(frame)
                    if not _is_nearly_blank(rgb_frame) or idx == first_max_shift:
                        sampled_tiles[0] = _fit_cell(rgb_frame, cell_size)
                        actual_first_idx = idx
                        first_locked = True
                    elif 0 not in sampled_tiles:
                        sampled_tiles[0] = _fit_cell(rgb_frame, cell_size)
                        actual_first_idx = idx

                if idx in remaining_targets:
                    if rgb_frame is None:
                        rgb_frame = _flatten_to_white_rgb(frame)
                    slot = base_indices.index(idx)
                    sampled_tiles[slot] = _fit_cell(rgb_frame, cell_size)

                if include_median_frame and idx == median_index:
                    if rgb_frame is None:
                        rgb_frame = _flatten_to_white_rgb(frame)
                    median_rgb = rgb_frame.copy()

                if idx >= max_needed:
                    break
    except AnimatedMediaError:
        raise
    except (
        ImageValidationError,
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
    ) as exc:
        raise AnimatedMediaError(f"animated decode failed: {exc}") from exc

    if not sampled_tiles:
        raise AnimatedMediaError("no frames extracted from animated image")

    ordered_slots = sorted(sampled_tiles)
    canvas = Image.new("RGB", (cols * cell_size, rows * cell_size), (255, 255, 255))
    for draw_pos, slot in enumerate(ordered_slots):
        tile = sampled_tiles[slot]
        _draw_index_badge(tile, draw_pos + 1)
        col = draw_pos % cols
        row = draw_pos // cols
        canvas.paste(tile, (col * cell_size, row * cell_size))

    buf = BytesIO()
    canvas.save(buf, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
    actual_indices = (actual_first_idx, *base_indices[1:])
    return AnimatedCollageResult(
        jpeg_bytes=buf.getvalue(),
        width=canvas.width,
        height=canvas.height,
        frame_count=header.frame_count,
        total_duration_ms=header.total_duration_ms,
        sampled_indices=actual_indices[: len(ordered_slots)],
        grid_cols=cols,
        grid_rows=rows,
        median_frame_rgb=median_rgb,
    )


def extract_first_frame_png(raw: bytes) -> bytes | None:
    """将动图（GIF 或动态 WebP）安全提取首帧为静态 PNG（保透明通道）。"""
    try:
        inspect_image_bytes(
            raw,
            allowed_mimes=("image/gif", "image/webp"),
            max_bytes=None,
            verify=True,
        )
        with Image.open(BytesIO(raw)) as img:
            img.seek(0)
            has_alpha = (
                img.mode in ("RGBA", "LA")
                or img.info.get("transparency") is not None
            )
            frame = img.convert("RGBA" if has_alpha else "RGB")
            buf = BytesIO()
            frame.save(buf, format="PNG")
            return buf.getvalue()
    except (
        ImageValidationError,
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
    ):
        return None


def render_first_frame_jpeg(raw: bytes, *, max_edge: int = 384) -> bytes:
    """提取任意合法图片（含超预算长动图）的首帧并缩放为白底静态 JPEG。"""
    inspect_image_bytes(raw, max_bytes=None, verify=False)
    with Image.open(BytesIO(raw)) as img:
        img.seek(0)
        transposed = ImageOps.exif_transpose(img)
        rgb = _flatten_to_white_rgb(transposed)
    rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    buf = BytesIO()
    rgb.save(buf, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
    return buf.getvalue()


__all__ = [
    "AnimatedBudgetExceeded",
    "AnimatedCollageResult",
    "AnimatedDecodeBudget",
    "AnimatedHeaderInfo",
    "AnimatedMediaError",
    "MEDIA_GUARD_BUDGET",
    "STICKER_BUDGET",
    "extract_first_frame_png",
    "is_animated_image_bytes",
    "is_animated_webp_bytes",
    "is_gif_bytes",
    "is_webp_bytes",
    "render_animated_collage",
    "render_first_frame_jpeg",
    "scan_animated_header",
]
