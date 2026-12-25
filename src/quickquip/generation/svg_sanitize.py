"""SVG 输入清洗与静态预检（基于真实 XML/expat 解析器）。

对 LLM 产出的 SVG 做渲染前的严格 XML 解析、硬约束校验与惰性内容剥离：
- 通过 expat 处理器禁用 DOCTYPE / ENTITY / 外部实体 / Notation 声明，
  并以有界 TreeBuilder 限制嵌套深度与总元素数量；
- 按 XML 本地名（剥离命名空间前缀、忽略大小写）匹配标签与属性；
- 移除危险或可触发本地/外部资源读取的标签（script/foreignObject/image/iframe/
  object/embed/audio/video），移除所有 ``on*`` 事件属性，仅保留 ``#`` 开头的
  文内 ``href`` 引用，并校验 ``style`` 属性与 ``<style>`` 元素中的 ``url(...)``
  与 ``@import``；
- 校验滤镜数值参数（支持科学计数法、多值 ``stdDeviation`` / ``baseFrequency``
  与百分比区域）以及 ``viewBox`` 有限正数约束；
- 通过 XML 树提取 ``<text>`` / ``<tspan>`` / ``<textPath>`` / ``<title>`` /
  ``<desc>`` 可见文本，合并同一文本容器内的行内节点，避免 ``<tspan>`` 拆分绕过敏感词检查。
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from xml.parsers import expat

MAX_SVG_BYTES = 64 * 1024
MAX_VIEWBOX_SIZE = 2048
DEFAULT_VIEWBOX_SIZE = 512
MAX_NESTING_DEPTH = 2000
MAX_ELEMENTS = 5000
MAX_NUM_OCTAVES = 4
MAX_STD_DEVIATION = 50.0
MIN_BASE_FREQUENCY = 0.001
MAX_FILTER_REGION_RATIO = 3.0
MAX_FILTER_REGION_ABS = 8192.0

_NS_SEP = "\x01"
_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"

ET.register_namespace("", _SVG_NS)
ET.register_namespace("xlink", _XLINK_NS)

_STRIPPED_ELEMENTS = frozenset({
    "script",
    "foreignobject",
    "image",
    "iframe",
    "object",
    "embed",
    "audio",
    "video",
})
_TEXT_CONTAINER_ELEMENTS = frozenset({"text", "title", "desc"})
_INLINE_TEXT_ELEMENTS = frozenset({"tspan", "textpath"})
_NUMBER_SPLIT_RE = re.compile(r"[,\s]+")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class SvgSanitizeError(ValueError):
    """SVG 未通过静态预检（原因见消息，可直接回传给模型自修重试）。"""


def _local_name(tag_or_attr: str) -> str:
    if "}" in tag_or_attr:
        tag_or_attr = tag_or_attr.rsplit("}", 1)[1]
    return tag_or_attr.lower()


def _to_clark(name: str) -> str:
    if _NS_SEP in name:
        ns, local = name.split(_NS_SEP, 1)
        return f"{{{ns}}}{local}"
    return name


class _BoundedTreeBuilder:
    """带嵌套深度与元素总数上限的 ElementTree 构建器。"""

    def __init__(self, *, max_depth: int = MAX_NESTING_DEPTH, max_elements: int = MAX_ELEMENTS):
        self._inner = ET.TreeBuilder()
        self._depth = 0
        self._count = 0
        self._max_depth = max_depth
        self._max_elements = max_elements

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        self._depth += 1
        if self._depth > self._max_depth:
            raise SvgSanitizeError(f"元素嵌套深度超过 {self._max_depth}")
        self._count += 1
        if self._count > self._max_elements:
            raise SvgSanitizeError(f"元素数量超过上限（{self._max_elements}）")
        self._inner.start(tag, attrs)

    def end(self, tag: str) -> None:
        self._depth = max(0, self._depth - 1)
        self._inner.end(tag)

    def data(self, text: str) -> None:
        self._inner.data(text)

    def close(self) -> ET.Element:
        return self._inner.close()


def _reject_xml_declaration(*_args, **_kwargs) -> None:
    raise SvgSanitizeError("不允许 DOCTYPE / ENTITY / 外部实体声明")


def _parse_svg_root(svg: str) -> ET.Element:
    """用受限 expat 解析 SVG；禁止所有 DTD / 实体 / 外部引用。"""
    if len(svg.encode("utf-8")) > MAX_SVG_BYTES:
        raise SvgSanitizeError(f"SVG 超过大小上限（{MAX_SVG_BYTES // 1024}KB）")
    builder = _BoundedTreeBuilder()
    parser = expat.ParserCreate(encoding="utf-8", namespace_separator=_NS_SEP)
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _reject_xml_declaration
    parser.EntityDeclHandler = _reject_xml_declaration
    parser.UnparsedEntityDeclHandler = _reject_xml_declaration
    parser.NotationDeclHandler = _reject_xml_declaration
    parser.ExternalEntityRefHandler = _reject_xml_declaration

    def _on_start(name: str, attrs: dict[str, str]) -> None:
        clark_attrs = {_to_clark(k): v for k, v in attrs.items()}
        builder.start(_to_clark(name), clark_attrs)

    def _on_end(name: str) -> None:
        builder.end(_to_clark(name))

    parser.StartElementHandler = _on_start
    parser.EndElementHandler = _on_end
    parser.CharacterDataHandler = builder.data

    try:
        parser.Parse(svg.encode("utf-8"), True)
        root = builder.close()
    except SvgSanitizeError:
        raise
    except (expat.ExpatError, ET.ParseError, ValueError) as exc:
        raise SvgSanitizeError(f"SVG XML 解析失败（可能存在未闭合标签或语法错误）：{exc}") from exc

    if root is None or _local_name(root.tag) != "svg":
        raise SvgSanitizeError("SVG 根节点必须是 <svg>")
    return root


def _is_css_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("-", "_") or ord(ch) >= 0x80


def _consume_css_escape(
    text: str, idx: int, length: int, *, context: str
) -> tuple[str, int]:
    """Decode one CSS backslash escape starting at ``text[idx] == '\\\\'``."""
    if idx + 1 >= length:
        raise SvgSanitizeError(f"{context} 存在悬空的转义反斜杠")
    nxt = text[idx + 1]
    if nxt == "\n":
        return "", idx + 2
    if nxt in _HEX_DIGITS:
        end = idx + 1
        while end < length and end < idx + 7 and text[end] in _HEX_DIGITS:
            end += 1
        code = int(text[idx + 1:end], 16)
        if end < length and text[end] in " \t\n":
            end += 1
        if 0 < code <= 0x10FFFF and not (0xD800 <= code <= 0xDFFF):
            return chr(code), end
        return "\ufffd", end
    return nxt, idx + 2


def _skip_css_ws_and_comments(
    text: str, idx: int, length: int, *, context: str
) -> int:
    while idx < length:
        if text[idx] in " \t\n":
            idx += 1
        elif text.startswith("/*", idx):
            end = text.find("*/", idx + 2)
            if end < 0:
                raise SvgSanitizeError(f"{context} 存在未闭合的注释")
            idx = end + 2
        else:
            break
    return idx


def _consume_css_string(
    text: str, idx: int, length: int, *, context: str
) -> tuple[str, int]:
    """Consume a single/double quoted CSS string in one pass without re-scanning."""
    quote = text[idx]
    idx += 1
    buf: list[str] = []
    while idx < length:
        ch = text[idx]
        if ch == "\\":
            decoded, idx = _consume_css_escape(text, idx, length, context=context)
            buf.append(decoded)
        elif ch == quote:
            return "".join(buf), idx + 1
        elif ch == "\n":
            raise SvgSanitizeError(f"{context} 字符串存在未转义换行")
        else:
            buf.append(ch)
            idx += 1
    raise SvgSanitizeError(f"{context} 存在未闭合的字符串")


def _consume_css_ident(
    text: str, idx: int, length: int, *, context: str
) -> tuple[str, int]:
    buf: list[str] = []
    while idx < length:
        ch = text[idx]
        if _is_css_ident_char(ch):
            buf.append(ch)
            idx += 1
        elif ch == "\\":
            decoded, idx = _consume_css_escape(text, idx, length, context=context)
            buf.append(decoded)
        else:
            break
    return "".join(buf), idx


def _consume_css_url_arg(
    text: str, idx: int, length: int, *, context: str
) -> tuple[str, int]:
    """Consume the argument of ``url(...)`` starting immediately after ``(``."""
    idx = _skip_css_ws_and_comments(text, idx, length, context=context)
    if idx >= length:
        raise SvgSanitizeError(f"{context} 存在未闭合的 url(...) 引用")
    if text[idx] in ('"', "'"):
        target, idx = _consume_css_string(text, idx, length, context=context)
        idx = _skip_css_ws_and_comments(text, idx, length, context=context)
        if idx >= length or text[idx] != ")":
            raise SvgSanitizeError(f"{context} 存在格式非法的 url(...) 引用")
        return target, idx + 1
    buf: list[str] = []
    saw_ws = False
    while idx < length:
        ch = text[idx]
        if ch == ")":
            return "".join(buf), idx + 1
        if ch in " \t\n":
            saw_ws = True
            idx = _skip_css_ws_and_comments(text, idx, length, context=context)
            continue
        if saw_ws or ch in ('"', "'", "("):
            raise SvgSanitizeError(f"{context} 存在格式非法的 url(...) 引用")
        if ch == "\\":
            decoded, idx = _consume_css_escape(text, idx, length, context=context)
            buf.append(decoded)
        else:
            buf.append(ch)
            idx += 1
    raise SvgSanitizeError(f"{context} 存在未闭合的 url(...) 引用")


def _validate_css(css: str, *, context: str) -> None:
    """Single-pass quote-aware CSS tokenizer blocking ``@import`` and non-``#`` ``url(...)``."""
    text = css.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    idx = 0
    length = len(text)
    prev_at = False
    while idx < length:
        ch = text[idx]
        if ch in " \t\n":
            prev_at = False
            idx += 1
            continue
        if text.startswith("/*", idx):
            end = text.find("*/", idx + 2)
            if end < 0:
                raise SvgSanitizeError(f"{context} 存在未闭合的注释")
            prev_at = False
            idx = end + 2
            continue
        if ch in ('"', "'"):
            _, idx = _consume_css_string(text, idx, length, context=context)
            prev_at = False
            continue
        if ch == "@":
            prev_at = True
            idx += 1
            continue
        if _is_css_ident_char(ch) or ch == "\\":
            ident, idx = _consume_css_ident(text, idx, length, context=context)
            lowered = ident.lower()
            if prev_at and lowered == "import":
                raise SvgSanitizeError(f"{context} 不允许 @import 规则")
            if lowered == "url" and idx < length and text[idx] == "(":
                target, idx = _consume_css_url_arg(text, idx + 1, length, context=context)
                if not target.strip().startswith("#"):
                    raise SvgSanitizeError(f"{context} 不允许非文内片段的 url(...) 引用")
            prev_at = False
            continue
        prev_at = False
        idx += 1


def _parse_finite_float(raw: str, label: str) -> float:
    text = raw.strip()
    try:
        value = float(text)
    except ValueError as exc:
        raise SvgSanitizeError(f"{label} 不是有效数字：{raw!r}") from exc
    if not math.isfinite(value):
        raise SvgSanitizeError(f"{label} 必须是有限数字：{raw!r}")
    return value


def _parse_number_list(raw: str, label: str) -> list[float]:
    parts = [p for p in _NUMBER_SPLIT_RE.split(raw.strip()) if p]
    if not parts:
        raise SvgSanitizeError(f"{label} 不能为空")
    return [_parse_finite_float(part, label) for part in parts]


def _check_element_filter_params(elem: ET.Element, local_tag: str) -> None:
    filter_units = "objectBoundingBox"
    if local_tag == "filter":
        for k, v in elem.attrib.items():
            if _local_name(k) == "filterunits":
                filter_units = v.strip()
                break
    for attr_name, raw_value in elem.attrib.items():
        local_attr = _local_name(attr_name)
        if local_attr == "numoctaves":
            val = _parse_finite_float(raw_value, "feTurbulence numOctaves")
            if val < 0 or val > MAX_NUM_OCTAVES:
                raise SvgSanitizeError(
                    f"feTurbulence numOctaves 必须在 0 到 {MAX_NUM_OCTAVES:g} 之间"
                )
        elif local_attr == "stddeviation":
            for val in _parse_number_list(raw_value, "feGaussianBlur stdDeviation"):
                if val < 0 or val > MAX_STD_DEVIATION:
                    raise SvgSanitizeError(
                        f"feGaussianBlur stdDeviation 不能超过 {MAX_STD_DEVIATION:g}"
                    )
        elif local_attr == "basefrequency":
            for val in _parse_number_list(raw_value, "feTurbulence baseFrequency"):
                if val < 0 or (0 < val < MIN_BASE_FREQUENCY):
                    raise SvgSanitizeError(
                        f"feTurbulence baseFrequency 不能低于 {MIN_BASE_FREQUENCY}"
                    )
        elif local_tag == "filter" and local_attr in ("x", "y", "width", "height"):
            _check_filter_region_attr(local_attr, raw_value, filter_units=filter_units)


def _check_filter_region_attr(
    attr_name: str, raw_value: str, *, filter_units: str = "objectBoundingBox"
) -> None:
    text = raw_value.strip()
    if text.endswith("%"):
        value = _parse_finite_float(text[:-1], f"filter {attr_name}")
        if abs(value) > MAX_FILTER_REGION_RATIO * 100:
            raise SvgSanitizeError(
                f"filter {attr_name} 区域不能超过 {MAX_FILTER_REGION_RATIO * 100:.0f}%"
            )
        return
    value = _parse_finite_float(text, f"filter {attr_name}")
    if filter_units == "userSpaceOnUse":
        if abs(value) > MAX_FILTER_REGION_ABS:
            raise SvgSanitizeError(
                f"filter {attr_name} 区域不能超过 {MAX_FILTER_REGION_ABS:g}"
            )
        return
    if abs(value) > MAX_FILTER_REGION_RATIO:
        raise SvgSanitizeError(
            f"filter {attr_name} 区域不能超过 {MAX_FILTER_REGION_RATIO:g}"
        )


def _sanitize_element(elem: ET.Element) -> None:
    """递归清洗节点树：剥离禁用子元素、事件属性、外链 href 与危险样式。"""
    local_tag = _local_name(elem.tag)
    if local_tag == "style":
        if len(elem):
            raise SvgSanitizeError("<style> 内不允许嵌套元素")
        style_text = "".join(elem.itertext())
        if style_text:
            _validate_css(style_text, context="<style>")

    _check_element_filter_params(elem, local_tag)

    for attr_name in list(elem.attrib):
        local_attr = _local_name(attr_name)
        value = elem.attrib[attr_name]
        if local_attr.startswith("on") or local_attr == "src":
            del elem.attrib[attr_name]
            continue
        if local_attr == "href":
            if not value.strip().startswith("#"):
                del elem.attrib[attr_name]
            continue
        if local_attr == "style":
            _validate_css(value, context="style 属性")
            continue
        low = value.lower()
        if any(tok in low for tok in ("url", "import", "\\", "@", "/*")):
            _validate_css(value, context=f"{local_attr} 属性")

    for child in list(elem):
        if _local_name(child.tag) in _STRIPPED_ELEMENTS:
            elem.remove(child)
            continue
        _sanitize_element(child)


def sanitize_svg(svg: str) -> str:
    """对渲染前的 SVG 做严格 XML 解析、硬约束检查与惰性内容剥离。"""
    root = _parse_svg_root(svg)
    _sanitize_element(root)
    return ET.tostring(root, encoding="unicode")


def _extract_viewbox_raw(root: ET.Element) -> str | None:
    for attr_name, value in root.attrib.items():
        if _local_name(attr_name) == "viewbox":
            return value
    return None


def parse_viewbox(svg: str) -> tuple[int, int]:
    """从 viewBox 推导输出尺寸（宽高上限 MAX_VIEWBOX_SIZE，缺失回退正方形缺省值）。"""
    root = _parse_svg_root(svg)
    raw = _extract_viewbox_raw(root)
    if raw is None:
        return DEFAULT_VIEWBOX_SIZE, DEFAULT_VIEWBOX_SIZE
    parts = [p for p in _NUMBER_SPLIT_RE.split(raw.strip()) if p]
    if len(parts) != 4:
        raise SvgSanitizeError('viewBox 格式不正确，应为 "minX minY width height"')
    try:
        width, height = float(parts[2]), float(parts[3])
    except ValueError as exc:
        raise SvgSanitizeError("viewBox 宽高不是有效数字") from exc
    if not (math.isfinite(width) and math.isfinite(height)):
        raise SvgSanitizeError("viewBox 宽高必须是有限数字")
    if width <= 0 or height <= 0:
        raise SvgSanitizeError("viewBox 宽高必须为正数")
    if width > MAX_VIEWBOX_SIZE or height > MAX_VIEWBOX_SIZE:
        raise SvgSanitizeError(f"viewBox 宽高不能超过 {MAX_VIEWBOX_SIZE}")
    return max(1, round(width)), max(1, round(height))


def lenient_viewbox(svg: str) -> tuple[int, int] | None:
    """宽容模式尺寸解析：无效/超限时钳制到上限或返回 None，供 harden=False 使用。"""
    try:
        root = _parse_svg_root(svg)
    except SvgSanitizeError:
        return None
    raw = _extract_viewbox_raw(root)
    if raw is None:
        return None
    parts = [p for p in _NUMBER_SPLIT_RE.split(raw.strip()) if p]
    if len(parts) != 4:
        return None
    try:
        width, height = float(parts[2]), float(parts[3])
    except ValueError:
        return None
    if not (math.isfinite(width) and math.isfinite(height)):
        return None
    if width <= 0 or height <= 0:
        return None
    width = max(1, min(MAX_VIEWBOX_SIZE, round(width)))
    height = max(1, min(MAX_VIEWBOX_SIZE, round(height)))
    return width, height


def strip_root_size_attrs(svg: str) -> str:
    """剥离根节点 <svg> 的 width/height 属性，只保留 viewBox。"""
    root = _parse_svg_root(svg)
    for attr_name in list(root.attrib):
        if _local_name(attr_name) in ("width", "height"):
            del root.attrib[attr_name]
    return ET.tostring(root, encoding="unicode")


def _collect_text_recursive(elem: ET.Element, buf: list[str]) -> None:
    local_tag = _local_name(elem.tag)
    if local_tag in _STRIPPED_ELEMENTS:
        return
    if elem.text:
        buf.append(elem.text)
    for child in elem:
        if _local_name(child.tag) not in _STRIPPED_ELEMENTS:
            _collect_text_recursive(child, buf)
        if child.tail:
            buf.append(child.tail)


def extract_visible_text(svg: str) -> str:
    """通过 XML 树提取 <text>/<tspan>/<textPath>/<title>/<desc> 的可见文本。

    同一 <text>/<title>/<desc> 容器内的 <tspan>/<textPath> 会直接拼接，
    防止通过拆分标签绕过敏感词扫描。
    """
    root = _parse_svg_root(svg)
    chunks: list[str] = []

    def _walk(elem: ET.Element) -> None:
        local_tag = _local_name(elem.tag)
        if local_tag in _STRIPPED_ELEMENTS:
            return
        if local_tag in _TEXT_CONTAINER_ELEMENTS:
            buf: list[str] = []
            _collect_text_recursive(elem, buf)
            merged = "".join(buf).strip()
            if merged:
                chunks.append(merged)
            return
        if local_tag in _INLINE_TEXT_ELEMENTS:
            buf = []
            _collect_text_recursive(elem, buf)
            merged = "".join(buf).strip()
            if merged:
                chunks.append(merged)
            return
        for child in elem:
            _walk(child)

    _walk(root)
    return "\n".join(chunks)
