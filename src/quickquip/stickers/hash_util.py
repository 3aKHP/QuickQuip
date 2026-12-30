"""表情包内容哈希、白底铺平 64-bit dHash 与分级 media_key 提取。"""

from __future__ import annotations

import hashlib
from io import BytesIO
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from PIL import Image, ImageOps

_MD5_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])")
_VOLATILE_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "rkey",
        "sig",
        "sign",
        "expire",
        "expires",
        "token",
        "t",
        "ts",
        "timestamp",
        "nonce",
    }
)
_QPIC_HOST_SUFFIXES: tuple[str, ...] = (".qpic.cn", "qpic.cn")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def flatten_image_to_white_rgb(image: Image.Image) -> Image.Image:
    """将含透明通道或调色板透明的图像平铺至纯白背景，避免黑描边表情退化为黑块。"""
    rgba = image.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.getchannel("A"))
    return background


def compute_dhash_from_image(image: Image.Image) -> str:
    """对单帧 Pillow 图像计算白底规范化后的 9×8 灰度 64-bit dHash（16 位小写 hex）。"""
    rgb = flatten_image_to_white_rgb(image)
    gray = rgb.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    getter = getattr(gray, "get_flattened_data", gray.getdata)
    pixels = list(getter())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | int(pixels[offset + col] > pixels[offset + col + 1])
    return f"{bits:016x}"


def compute_first_frame_dhash(raw: bytes) -> str:
    """提取图像首帧（静图先做 EXIF 方向校正）并计算 64-bit dHash。"""
    with Image.open(BytesIO(raw)) as img:
        img.seek(0)
        transposed = ImageOps.exif_transpose(img)
        return compute_dhash_from_image(transposed)


def hamming_distance(left: str, right: str) -> int:
    """计算两个 16 位十六进制 64-bit dHash 的汉明距离；非法输入返回 64。"""
    if not left or not right or len(left) != 16 or len(right) != 16:
        return 64
    try:
        xor_val = int(left, 16) ^ int(right, 16)
    except ValueError:
        return 64
    return xor_val.bit_count()


def extract_media_key(
    url: str = "",
    *,
    segment_type: str = "image",
    file_value: str = "",
    emoji_id: str = "",
    emoji_package_id: str = "",
) -> str:
    """按分级策略提取下载前稳定去重键；无法构造稳定键时返回空串 ``""``。

    分级顺序：
    1. QQ URL 查询参数中的非空 ``fileid`` → ``fileid:<val>``
    2. 商城表情（``mface``）或含 ``emoji_id`` → ``mface:<pkg or "0">:<emoji_id>``
    3. ``qpic.cn`` 路径或 ``data.file`` 中的 32 位十六进制 MD5 → ``qpicmd5:<md5>``
    4. 其他 HTTP(S) URL 剥离易变鉴权查询参数后的内容哈希 → ``urlhash:<sha256[:24]>``
    """
    clean_url = str(url or "").strip()
    parsed = None
    if clean_url:
        try:
            parsed = urlsplit(clean_url)
        except ValueError:
            parsed = None

    if parsed is not None and parsed.query:
        for key, value in parse_qsl(parsed.query, keep_blank_values=False):
            if key.lower() == "fileid":
                val = value.strip()
                if val and len(val) <= 256:
                    return f"fileid:{val}"

    clean_emoji_id = str(emoji_id or "").strip()
    if clean_emoji_id and (segment_type == "mface" or str(emoji_package_id or "").strip()):
        pkg = str(emoji_package_id or "").strip() or "0"
        return f"mface:{pkg}:{clean_emoji_id}"

    # 尝试从 qpic 路径或 file 字段提取 32 位 MD5
    host = (parsed.hostname or "").lower() if parsed is not None else ""
    if parsed is not None and any(host == s or host.endswith(s) for s in _QPIC_HOST_SUFFIXES):
        match = _MD5_RE.search(parsed.path or "")
        if match:
            return f"qpicmd5:{match.group(1).lower()}"

    clean_file = str(file_value or "").strip()
    if clean_file and not clean_file.startswith(("http://", "https://", "base64://")):
        match = _MD5_RE.search(clean_file)
        if match:
            return f"qpicmd5:{match.group(1).lower()}"

    if parsed is not None and parsed.scheme in ("http", "https") and parsed.hostname:
        kept_query = sorted(
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in _VOLATILE_QUERY_KEYS
        )
        normalized_url = urlunsplit(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path,
                urlencode(kept_query),
                "",
            )
        )
        digest = hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()[:24]
        return f"urlhash:{digest}"

    return ""


__all__ = [
    "compute_dhash_from_image",
    "compute_first_frame_dhash",
    "extract_media_key",
    "flatten_image_to_white_rgb",
    "hamming_distance",
    "sha256_hex",
]
