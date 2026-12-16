"""Pure-Python OOXML (.docx) reading-order extractor and XML forensic scanner.

Uses only the Python standard library (``zipfile`` + ``xml.etree.ElementTree``)
with strict trust-boundary validation from :mod:`pdf_checker.security` and
reused Unicode/color forensic helpers from :mod:`pdf_checker.hidden_text`.
Never reads or decompresses ``word/media/*`` binary entries.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import PurePosixPath
from typing import Any

from pdf_checker.extractor import normalize_content_text, normalize_strict_text
from pdf_checker.hidden_text import (
    BIDI_OVERRIDE_CHARS,
    HIDDEN_TASK_WORK_LIMIT,
    INVISIBLE_UNICODE_CHARS,
    MAX_ANOMALIES_PER_CATEGORY_PER_PAGE,
    TINY_FONT_HIGH_PT,
    TINY_FONT_MEDIUM_PT,
    is_near_white_color,
    sanitize_snippet,
    scan_text_unicode_anomalies,
)
from pdf_checker.models import (
    AnomalyType,
    DocumentSide,
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
    HiddenTextAnomaly,
    PdfLink,
    RiskLevel,
    WorkBudget,
)
from pdf_checker.security import (
    DEFAULT_DOCX_FILENAME,
    DOCX_MAX_XML_DEPTH,
    DOCX_MAX_XML_NODES,
    MAX_DOCX_UNCOMPRESSED_BYTES,
    MAX_FILE_SIZE_BYTES,
    MAX_TOTAL_CHARS,
    PdfSecurityError,
    open_docx_zip_safely,
    parse_ooxml_xml_safely,
    read_docx_zip_member_limited,
    sanitize_filename,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
O_NS = "urn:schemas-microsoft-com:office:office"
V_NS = "urn:schemas-microsoft-com:vml"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"

DOCX_CAMOUFLAGE_CHANNEL_TOLERANCE: int = 15
DOCX_DARK_BG_LUMINANCE_THRESHOLD: float = 128.0
DOCX_FORENSIC_WORK_LIMIT: int = HIDDEN_TASK_WORK_LIMIT
DOCX_MAX_STYLE_INHERITANCE_DEPTH: int = 32
DOCX_MAX_DOM_DEPTH: int = DOCX_MAX_XML_DEPTH
WHITE_BG_RGB: int = 0xFFFFFF

_ALL_SPECIAL_FORMAT_CHARS: frozenset[str] = BIDI_OVERRIDE_CHARS | INVISIBLE_UNICODE_CHARS
_HEX_RGB_RE = re.compile(r"^#?([0-9a-fA-F]{6})\Z")
_HEADER_FOOTER_PATH_RE = re.compile(r"^word/(?:header|footer)[^/]*\.xml\Z", re.IGNORECASE)
_PAGE_FIELD_RE = re.compile(r"^\s*(?:PAGE|NUMPAGES|SECTIONPAGES)\b", re.IGNORECASE)
_EXTERNAL_FIELD_RE = re.compile(
    r"^\s*(INCLUDETEXT|INCLUDEPICTURE|DDEAUTO|DDE|LINK|IMPORT)\b",
    re.IGNORECASE,
)
_HYPERLINK_FIELD_RE = re.compile(
    r'^\s*HYPERLINK\s+(?:"([^"]+)"|(\S+))',
    re.IGNORECASE,
)
_EXTERNAL_URL_SCHEME_RE = re.compile(r"^(?:https?|ftp|mailto|file):|^\\\\", re.IGNORECASE)
_LVL_PLACEHOLDER_RE = re.compile(r"%([1-9])")

_SKIPPED_NOTE_TYPES: frozenset[str] = frozenset(
    {"separator", "continuationseparator", "continuationnotice"}
)

_HIGHLIGHT_RGB: dict[str, int] = {
    "black": 0x000000,
    "blue": 0x0000FF,
    "cyan": 0x00FFFF,
    "darkblue": 0x000080,
    "darkcyan": 0x008080,
    "darkgray": 0x808080,
    "darkgreen": 0x008000,
    "darkmagenta": 0x800080,
    "darkred": 0x800000,
    "darkyellow": 0x808000,
    "green": 0x00FF00,
    "lightgray": 0xC0C0C0,
    "magenta": 0xFF00FF,
    "red": 0xFF0000,
    "white": 0xFFFFFF,
    "yellow": 0xFFFF00,
}

_DEFAULT_THEME_RGB: dict[str, int] = {
    "background1": 0xFFFFFF,
    "lt1": 0xFFFFFF,
    "background2": 0xE7E6E6,
    "lt2": 0xE7E6E6,
    "text1": 0x000000,
    "dk1": 0x000000,
    "text2": 0x44546A,
    "dk2": 0x44546A,
}

_ROMAN_NUMERALS: tuple[tuple[int, str], ...] = (
    (1000, "M"),
    (900, "CM"),
    (500, "D"),
    (400, "CD"),
    (100, "C"),
    (90, "XC"),
    (50, "L"),
    (40, "XL"),
    (10, "X"),
    (9, "IX"),
    (5, "V"),
    (4, "IV"),
    (1, "I"),
)

_BULLET_GLYPHS_TO_NORMALIZE: frozenset[str] = frozenset(
    {"\u2022", "\u25cf", "\u25cb", "\u25aa", "\u25ab", "\u25a0", "\u25a1", "\u25c6", "\u2756", "\u27a2", "o", "\u00b7"}
)

_PUA_BULLET_CHAR_MAP: dict[str, str] = {
    "\uf02d": "\u2212",  # Symbol font minus / dash bullet (matches Word-to-PDF export '−')
}

_DOCX_ANOMALY_TRUNCATION_LABELS: dict[AnomalyType, str] = {
    AnomalyType.DOCX_TRACK_CHANGES: "Track Changes trong Word",
    AnomalyType.DOCX_HIDDEN_COMMENT: "Ghi chú ẩn trong Word (comments.xml)",
    AnomalyType.DOCX_VANISHED_TEXT: "Chữ ẩn trong Word (w:vanish / webHidden)",
    AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT: "Chữ trắng / Ngụy trang nền trong Word",
    AnomalyType.TINY_FONT_TEXT: "Cỡ chữ siêu nhỏ trong Word",
    AnomalyType.INVISIBLE_UNICODE: "Ký tự Unicode vô hình trong Word",
    AnomalyType.BIDI_OVERRIDE: "Ký tự đảo hướng Bidi trong Word",
    AnomalyType.HOMOGLYPH_CHAR: "Ký tự đồng hình giả mạo trong Word",
    AnomalyType.OFF_PAGE_TEXT: "Văn bản ngoài lề trang trong Word",
    AnomalyType.INVISIBLE_RENDER_MODE: "Chế độ hiển thị ẩn trong Word",
}


@dataclass(frozen=True, slots=True)
class DocxExtractionResult:
    """Structured result of OOXML extraction and forensic inspection."""

    document: ExtractedDocument
    anomalies: list[HiddenTextAnomaly]
    has_page_number_field: bool = False
    external_links: list[str] = field(default_factory=list)

    @property
    def hidden_text_incomplete(self) -> bool:
        """Expose the document's hidden-text completeness flag directly on the result."""
        return self.document.hidden_text_incomplete


@dataclass(frozen=True, slots=True)
class _RelInfo:
    rel_id: str
    rel_type: str
    target: str
    target_mode: str


@dataclass(slots=True)
class _RunStyleProps:
    vanish: bool | None = None
    web_hidden: bool | None = None
    color_rgb: int | None = None
    color_auto: bool = False
    shd_rgb: int | None = None
    highlight_rgb: int | None = None
    size_pt: float | None = None


@dataclass(frozen=True, slots=True)
class _EffectiveRunProps:
    vanish: bool
    web_hidden: bool
    color_rgb: int | None
    bg_rgb: int
    has_explicit_bg: bool
    size_pt: float | None


@dataclass(slots=True)
class _StyleDef:
    style_id: str
    style_type: str
    based_on: str | None
    is_default: bool
    run_props: _RunStyleProps
    para_shd_rgb: int | None
    table_shd_rgb: int | None
    num_id: str | None
    ilvl: int | None


@dataclass(slots=True)
class _NumLevelDef:
    ilvl: int
    start: int = 1
    num_fmt: str = "decimal"
    lvl_text: str = "%1."
    lvl_restart: int | None = None
    suff: str = "tab"


@dataclass(slots=True)
class _FieldFrame:
    in_instr: bool = True
    instr_parts: list[str] = field(default_factory=list)
    instr_inspected: bool = False
    is_page_field: bool = False


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _attr(elem: ET.Element, local_name: str, preferred_ns: str = W_NS) -> str | None:
    key = f"{{{preferred_ns}}}{local_name}"
    val = elem.attrib.get(key)
    if val is not None:
        return val
    direct = elem.attrib.get(local_name)
    if direct is not None:
        return direct
    for k, v in elem.attrib.items():
        if _local_name(k) == local_name:
            return v
    return None


def _child_by_local(elem: ET.Element, local_name: str) -> ET.Element | None:
    for child in elem:
        if _local_name(child.tag) == local_name:
            return child
    return None


def _children_by_local(elem: ET.Element, local_name: str) -> list[ET.Element]:
    return [child for child in elem if _local_name(child.tag) == local_name]


def _parse_toggle(elem: ET.Element | None) -> bool | None:
    """Parse OOXML boolean toggle element (<w:vanish/> -> True, w:val='0'/'false' -> False)."""
    if elem is None:
        return None
    raw = _attr(elem, "val")
    if raw is None:
        return True
    lowered = raw.strip().lower()
    if lowered in {"0", "false", "off", "none"}:
        return False
    if lowered in {"1", "true", "on"}:
        return True
    return True


def _parse_hex_rgb(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.strip()
    lowered = cleaned.lower()
    if lowered in {"auto", "nil", "none", ""}:
        return None
    match = _HEX_RGB_RE.match(cleaned)
    if match is None:
        return None
    return int(match.group(1), 16)


def _rgb_luminance(rgb: int) -> float:
    clamped = int(rgb) & 0xFFFFFF
    red = (clamped >> 16) & 0xFF
    green = (clamped >> 8) & 0xFF
    blue = clamped & 0xFF
    return 0.299 * red + 0.587 * green + 0.114 * blue


def _colors_match_within_tolerance(
    fg_rgb: int,
    bg_rgb: int,
    tolerance: int = DOCX_CAMOUFLAGE_CHANNEL_TOLERANCE,
) -> bool:
    fr, fg, fb = (fg_rgb >> 16) & 0xFF, (fg_rgb >> 8) & 0xFF, fg_rgb & 0xFF
    br, bg, bb = (bg_rgb >> 16) & 0xFF, (bg_rgb >> 8) & 0xFF, bg_rgb & 0xFF
    return abs(fr - br) <= tolerance and abs(fg - bg) <= tolerance and abs(fb - bb) <= tolerance


def _parse_shd_rgb(shd_elem: ET.Element | None, theme_colors: dict[str, int]) -> int | None:
    if shd_elem is None:
        return None
    shd_val = (_attr(shd_elem, "val") or "").strip().lower()
    if shd_val == "nil":
        return None
    # For solid shading, Word uses w:color as the effective background fill.
    if shd_val == "solid":
        solid_rgb = _parse_hex_rgb(_attr(shd_elem, "color"))
        if solid_rgb is not None:
            return solid_rgb
    fill_rgb = _parse_hex_rgb(_attr(shd_elem, "fill"))
    if fill_rgb is not None:
        return fill_rgb
    theme_fill = (_attr(shd_elem, "themeFill") or "").strip().lower()
    if theme_fill and theme_fill in theme_colors:
        return theme_colors[theme_fill]
    return None


def _parse_half_points(elem: ET.Element | None) -> float | None:
    if elem is None:
        return None
    raw = _attr(elem, "val")
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val <= 0.0:
        return None
    return val / 2.0


def _parse_rpr(rpr_elem: ET.Element | None, theme_colors: dict[str, int]) -> _RunStyleProps:
    props = _RunStyleProps()
    if rpr_elem is None:
        return props

    vanish_el = _child_by_local(rpr_elem, "vanish")
    if vanish_el is not None:
        props.vanish = _parse_toggle(vanish_el)

    web_hidden_el = _child_by_local(rpr_elem, "webHidden")
    if web_hidden_el is not None:
        props.web_hidden = _parse_toggle(web_hidden_el)

    color_el = _child_by_local(rpr_elem, "color")
    if color_el is not None:
        raw_val = (_attr(color_el, "val") or "").strip()
        if raw_val.lower() == "auto":
            props.color_auto = True
            props.color_rgb = None
        else:
            parsed = _parse_hex_rgb(raw_val)
            if parsed is not None:
                props.color_rgb = parsed
                props.color_auto = False
            else:
                theme_color = (_attr(color_el, "themeColor") or "").strip().lower()
                if theme_color and theme_color in theme_colors:
                    props.color_rgb = theme_colors[theme_color]
                    props.color_auto = False

    shd_el = _child_by_local(rpr_elem, "shd")
    if shd_el is not None:
        shd_rgb = _parse_shd_rgb(shd_el, theme_colors)
        if shd_rgb is not None:
            props.shd_rgb = shd_rgb

    highlight_el = _child_by_local(rpr_elem, "highlight")
    if highlight_el is not None:
        hl_name = (_attr(highlight_el, "val") or "").strip().lower()
        if hl_name in _HIGHLIGHT_RGB:
            props.highlight_rgb = _HIGHLIGHT_RGB[hl_name]

    sz_pt = _parse_half_points(_child_by_local(rpr_elem, "sz"))
    if sz_pt is None:
        sz_pt = _parse_half_points(_child_by_local(rpr_elem, "szCs"))
    if sz_pt is not None:
        props.size_pt = sz_pt

    return props


def _merge_run_props(base: _RunStyleProps, overlay: _RunStyleProps) -> _RunStyleProps:
    merged = _RunStyleProps(
        vanish=base.vanish,
        web_hidden=base.web_hidden,
        color_rgb=base.color_rgb,
        color_auto=base.color_auto,
        shd_rgb=base.shd_rgb,
        highlight_rgb=base.highlight_rgb,
        size_pt=base.size_pt,
    )
    if overlay.vanish is not None:
        merged.vanish = overlay.vanish
    if overlay.web_hidden is not None:
        merged.web_hidden = overlay.web_hidden
    if overlay.color_auto:
        merged.color_auto = True
        merged.color_rgb = None
    elif overlay.color_rgb is not None:
        merged.color_rgb = overlay.color_rgb
        merged.color_auto = False
    if overlay.shd_rgb is not None:
        merged.shd_rgb = overlay.shd_rgb
    if overlay.highlight_rgb is not None:
        merged.highlight_rgb = overlay.highlight_rgb
    if overlay.size_pt is not None:
        merged.size_pt = overlay.size_pt
    return merged


def _parse_num_pr(ppr_elem: ET.Element | None) -> tuple[str | None, int | None]:
    if ppr_elem is None:
        return None, None
    num_pr = _child_by_local(ppr_elem, "numPr")
    if num_pr is None:
        return None, None
    num_id_el = _child_by_local(num_pr, "numId")
    ilvl_el = _child_by_local(num_pr, "ilvl")
    num_id = (_attr(num_id_el, "val") or "").strip() if num_id_el is not None else None
    ilvl: int | None = None
    if ilvl_el is not None:
        raw_ilvl = (_attr(ilvl_el, "val") or "").strip()
        try:
            parsed_ilvl = int(raw_ilvl)
            if 0 <= parsed_ilvl <= 8:
                ilvl = parsed_ilvl
        except ValueError:
            ilvl = None
    return (num_id or None), ilvl


def _parse_theme_colors(theme_root: ET.Element | None) -> dict[str, int]:
    colors = dict(_DEFAULT_THEME_RGB)
    if theme_root is None:
        return colors
    for elem in theme_root.iter():
        if _local_name(elem.tag) != "clrScheme":
            continue
        for child in elem:
            slot = _local_name(child.tag).lower()
            srgb = _child_by_local(child, "srgbClr")
            sys_clr = _child_by_local(child, "sysClr")
            rgb: int | None = None
            if srgb is not None:
                rgb = _parse_hex_rgb(_attr(srgb, "val", preferred_ns=A_NS))
            elif sys_clr is not None:
                rgb = _parse_hex_rgb(_attr(sys_clr, "lastClr", preferred_ns=A_NS))
            if rgb is not None:
                colors[slot] = rgb
                if slot == "lt1":
                    colors["background1"] = rgb
                elif slot == "lt2":
                    colors["background2"] = rgb
                elif slot == "dk1":
                    colors["text1"] = rgb
                elif slot == "dk2":
                    colors["text2"] = rgb
        break
    return colors


class _StyleResolver:
    """Resolves OOXML style inheritance for run visibility, color, shading, font size, and numbering."""

    def __init__(
        self,
        styles_root: ET.Element | None,
        theme_colors: dict[str, int],
        doc_bg_rgb: int | None = None,
    ) -> None:
        self._theme_colors = theme_colors
        self._doc_bg_rgb = doc_bg_rgb
        self._default_run = _RunStyleProps()
        self._default_para_shd: int | None = None
        self._styles: dict[str, _StyleDef] = {}
        self._default_para_style_id: str | None = None
        self._default_char_style_id: str | None = None
        self._resolved_run_cache: dict[str, _RunStyleProps] = {}
        self._resolved_para_shd_cache: dict[str, int | None] = {}
        self._resolved_table_shd_cache: dict[str, int | None] = {}
        self._resolved_num_cache: dict[str, tuple[str | None, int | None]] = {}

        if styles_root is None:
            return

        doc_defaults = _child_by_local(styles_root, "docDefaults")
        if doc_defaults is not None:
            rpr_default = _child_by_local(doc_defaults, "rPrDefault")
            if rpr_default is not None:
                self._default_run = _parse_rpr(_child_by_local(rpr_default, "rPr"), theme_colors)
            ppr_default = _child_by_local(doc_defaults, "pPrDefault")
            if ppr_default is not None:
                ppr_el = _child_by_local(ppr_default, "pPr")
                if ppr_el is not None:
                    self._default_para_shd = _parse_shd_rgb(_child_by_local(ppr_el, "shd"), theme_colors)

        for style_el in _children_by_local(styles_root, "style"):
            style_id = (_attr(style_el, "styleId") or "").strip()
            if not style_id:
                continue
            style_type = (_attr(style_el, "type") or "paragraph").strip().lower()
            is_default = (_attr(style_el, "default") or "").strip().lower() in {"1", "true"}
            based_on_el = _child_by_local(style_el, "basedOn")
            based_on = (_attr(based_on_el, "val") or "").strip() if based_on_el is not None else None
            # In styles.xml, direct <w:style>/<w:rPr> applies to runs using that paragraph/character style.
            run_props = _parse_rpr(_child_by_local(style_el, "rPr"), theme_colors)
            ppr_el = _child_by_local(style_el, "pPr")
            para_shd = _parse_shd_rgb(_child_by_local(ppr_el, "shd"), theme_colors) if ppr_el is not None else None
            tbl_pr_el = _child_by_local(style_el, "tblPr")
            table_shd = (
                _parse_shd_rgb(_child_by_local(tbl_pr_el, "shd"), theme_colors) if tbl_pr_el is not None else None
            )
            num_id, ilvl = _parse_num_pr(ppr_el)

            self._styles[style_id] = _StyleDef(
                style_id=style_id,
                style_type=style_type,
                based_on=based_on or None,
                is_default=is_default,
                run_props=run_props,
                para_shd_rgb=para_shd,
                table_shd_rgb=table_shd,
                num_id=num_id,
                ilvl=ilvl,
            )
            if is_default and style_type == "paragraph" and self._default_para_style_id is None:
                self._default_para_style_id = style_id
            elif is_default and style_type == "character" and self._default_char_style_id is None:
                self._default_char_style_id = style_id

    def _style_chain(self, style_id: str | None) -> list[_StyleDef]:
        if not style_id or style_id not in self._styles:
            return []
        chain: list[_StyleDef] = []
        visited: set[str] = set()
        curr: str | None = style_id
        while curr and curr not in visited and len(chain) < DOCX_MAX_STYLE_INHERITANCE_DEPTH:
            visited.add(curr)
            style_def = self._styles.get(curr)
            if style_def is None:
                break
            chain.append(style_def)
            curr = style_def.based_on
        chain.reverse()  # Base ancestor first, most-specific style last.
        return chain

    def _resolve_style_run_props(self, style_id: str | None) -> _RunStyleProps:
        if not style_id:
            return _RunStyleProps()
        cached = self._resolved_run_cache.get(style_id)
        if cached is not None:
            return cached
        merged = _RunStyleProps()
        for style_def in self._style_chain(style_id):
            merged = _merge_run_props(merged, style_def.run_props)
        self._resolved_run_cache[style_id] = merged
        return merged

    def resolve_para_shd(self, p_style_id: str | None) -> int | None:
        eff_id = p_style_id or self._default_para_style_id
        if not eff_id:
            return self._default_para_shd
        if eff_id in self._resolved_para_shd_cache:
            return self._resolved_para_shd_cache[eff_id]
        shd = self._default_para_shd
        for style_def in self._style_chain(eff_id):
            if style_def.para_shd_rgb is not None:
                shd = style_def.para_shd_rgb
        self._resolved_para_shd_cache[eff_id] = shd
        return shd

    def resolve_table_shd(self, tbl_style_id: str | None) -> int | None:
        if not tbl_style_id:
            return None
        if tbl_style_id in self._resolved_table_shd_cache:
            return self._resolved_table_shd_cache[tbl_style_id]
        shd: int | None = None
        for style_def in self._style_chain(tbl_style_id):
            if style_def.table_shd_rgb is not None:
                shd = style_def.table_shd_rgb
        self._resolved_table_shd_cache[tbl_style_id] = shd
        return shd

    def resolve_para_numbering(self, p_style_id: str | None) -> tuple[str | None, int | None]:
        eff_id = p_style_id or self._default_para_style_id
        if not eff_id:
            return None, None
        if eff_id in self._resolved_num_cache:
            return self._resolved_num_cache[eff_id]
        num_id: str | None = None
        ilvl: int | None = None
        for style_def in self._style_chain(eff_id):
            if style_def.num_id is not None:
                num_id = style_def.num_id
            if style_def.ilvl is not None:
                ilvl = style_def.ilvl
        result = (num_id, ilvl)
        self._resolved_num_cache[eff_id] = result
        return result

    def resolve_run(
        self,
        rpr_elem: ET.Element | None,
        *,
        p_style_id: str | None,
        para_bg_rgb: int | None,
        container_bg_rgb: int | None,
    ) -> _EffectiveRunProps:
        # Precedence: docDefaults -> paragraph style -> character style -> direct rPr.
        # Deliberately excludes paragraph-mark <w:pPr>/<w:rPr> per OOXML specification.
        eff = _merge_run_props(_RunStyleProps(), self._default_run)
        eff_p_style = p_style_id or self._default_para_style_id
        if eff_p_style:
            eff = _merge_run_props(eff, self._resolve_style_run_props(eff_p_style))

        r_style_id: str | None = None
        if rpr_elem is not None:
            r_style_el = _child_by_local(rpr_elem, "rStyle")
            if r_style_el is not None:
                r_style_id = (_attr(r_style_el, "val") or "").strip() or None
        if r_style_id:
            eff = _merge_run_props(eff, self._resolve_style_run_props(r_style_id))
        elif self._default_char_style_id:
            eff = _merge_run_props(eff, self._resolve_style_run_props(self._default_char_style_id))

        direct = _parse_rpr(rpr_elem, self._theme_colors)
        eff = _merge_run_props(eff, direct)

        # Effective background shading precedence:
        # run shd -> run highlight -> paragraph shd -> cell/table shd -> doc background -> white.
        explicit_bg = (
            eff.shd_rgb
            if eff.shd_rgb is not None
            else (
                eff.highlight_rgb
                if eff.highlight_rgb is not None
                else (
                    para_bg_rgb
                    if para_bg_rgb is not None
                    else (
                        container_bg_rgb
                        if container_bg_rgb is not None
                        else self._doc_bg_rgb
                    )
                )
            )
        )
        bg_rgb = explicit_bg if explicit_bg is not None else WHITE_BG_RGB

        return _EffectiveRunProps(
            vanish=bool(eff.vanish),
            web_hidden=bool(eff.web_hidden),
            color_rgb=None if eff.color_auto else eff.color_rgb,
            bg_rgb=bg_rgb,
            has_explicit_bg=explicit_bg is not None,
            size_pt=eff.size_pt,
        )


def _format_roman(value: int, *, lowercase: bool) -> str:
    if value <= 0 or value >= 4000:
        return str(value)
    out: list[str] = []
    remaining = value
    for numeral_val, symbol in _ROMAN_NUMERALS:
        while remaining >= numeral_val:
            out.append(symbol)
            remaining -= numeral_val
    result = "".join(out)
    return result.lower() if lowercase else result


def _format_letter(value: int, *, lowercase: bool) -> str:
    if value <= 0:
        return str(value)
    idx = (value - 1) % 26
    repeat = (value - 1) // 26 + 1
    ch = chr((ord("a") if lowercase else ord("A")) + idx)
    return ch * repeat


def _normalize_bullet_text(lvl_text: str) -> str:
    stripped = lvl_text.strip()
    if not stripped:
        return "•"
    if len(stripped) == 1 and stripped in _PUA_BULLET_CHAR_MAP:
        return _PUA_BULLET_CHAR_MAP[stripped]
    if any(0xE000 <= ord(ch) <= 0xF8FF for ch in stripped):
        return "•"
    if len(stripped) == 1 and stripped in _BULLET_GLYPHS_TO_NORMALIZE:
        return "•"
    return stripped


class NumberingResolver:
    """Resolves Word automatic list numbering from ``word/numbering.xml``."""

    def __init__(self, numbering_root: ET.Element | None) -> None:
        self._abstract_levels: dict[str, dict[int, _NumLevelDef]] = {}
        self._num_to_abstract: dict[str, str] = {}
        self._num_overrides: dict[str, dict[int, tuple[int | None, _NumLevelDef | None]]] = {}
        self._counters: dict[str, dict[int, int]] = {}

        if numbering_root is None:
            return

        for abs_el in _children_by_local(numbering_root, "abstractNum"):
            abs_id = (_attr(abs_el, "abstractNumId") or "").strip()
            if not abs_id:
                continue
            levels: dict[int, _NumLevelDef] = {}
            for lvl_el in _children_by_local(abs_el, "lvl"):
                parsed = self._parse_lvl(lvl_el)
                if parsed is not None:
                    levels[parsed.ilvl] = parsed
            self._abstract_levels[abs_id] = levels

        for num_el in _children_by_local(numbering_root, "num"):
            num_id = (_attr(num_el, "numId") or "").strip()
            abs_ref_el = _child_by_local(num_el, "abstractNumId")
            abs_id = (_attr(abs_ref_el, "val") or "").strip() if abs_ref_el is not None else ""
            if not num_id or not abs_id:
                continue
            self._num_to_abstract[num_id] = abs_id
            overrides: dict[int, tuple[int | None, _NumLevelDef | None]] = {}
            for ov_el in _children_by_local(num_el, "lvlOverride"):
                raw_ilvl = (_attr(ov_el, "ilvl") or "").strip()
                try:
                    ilvl = int(raw_ilvl)
                except ValueError:
                    continue
                start_ov_el = _child_by_local(ov_el, "startOverride")
                start_ov: int | None = None
                if start_ov_el is not None:
                    try:
                        start_ov = int((_attr(start_ov_el, "val") or "").strip())
                    except ValueError:
                        start_ov = None
                lvl_override_el = _child_by_local(ov_el, "lvl")
                lvl_override = self._parse_lvl(lvl_override_el) if lvl_override_el is not None else None
                overrides[ilvl] = (start_ov, lvl_override)
            if overrides:
                self._num_overrides[num_id] = overrides

    @staticmethod
    def _parse_lvl(lvl_el: ET.Element) -> _NumLevelDef | None:
        raw_ilvl = (_attr(lvl_el, "ilvl") or "").strip()
        try:
            ilvl = int(raw_ilvl)
        except ValueError:
            return None
        if not (0 <= ilvl <= 8):
            return None

        start = 1
        start_el = _child_by_local(lvl_el, "start")
        if start_el is not None:
            try:
                start = int((_attr(start_el, "val") or "1").strip())
            except ValueError:
                start = 1

        fmt_el = _child_by_local(lvl_el, "numFmt")
        num_fmt = (_attr(fmt_el, "val") or "decimal").strip() if fmt_el is not None else "decimal"

        text_el = _child_by_local(lvl_el, "lvlText")
        lvl_text = _attr(text_el, "val") if text_el is not None else None
        if lvl_text is None:
            lvl_text = "•" if num_fmt == "bullet" else f"%{ilvl + 1}."

        restart_el = _child_by_local(lvl_el, "lvlRestart")
        lvl_restart: int | None = None
        if restart_el is not None:
            try:
                lvl_restart = int((_attr(restart_el, "val") or "").strip())
            except ValueError:
                lvl_restart = None

        suff_el = _child_by_local(lvl_el, "suff")
        suff = (_attr(suff_el, "val") or "tab").strip().lower() if suff_el is not None else "tab"

        return _NumLevelDef(
            ilvl=ilvl,
            start=start,
            num_fmt=num_fmt,
            lvl_text=lvl_text,
            lvl_restart=lvl_restart,
            suff=suff,
        )

    def _get_level_def(self, num_id: str, ilvl: int) -> _NumLevelDef | None:
        abs_id = self._num_to_abstract.get(num_id)
        if abs_id is None:
            return None
        base_def = self._abstract_levels.get(abs_id, {}).get(ilvl)
        override = self._num_overrides.get(num_id, {}).get(ilvl)
        if override is None:
            return base_def
        start_ov, lvl_ov = override
        effective = lvl_ov if lvl_ov is not None else base_def
        if effective is None:
            return None
        if start_ov is not None:
            return _NumLevelDef(
                ilvl=effective.ilvl,
                start=start_ov,
                num_fmt=effective.num_fmt,
                lvl_text=effective.lvl_text,
                lvl_restart=effective.lvl_restart,
                suff=effective.suff,
            )
        return effective

    @staticmethod
    def _format_counter(value: int, num_fmt: str) -> str:
        if num_fmt == "decimal":
            return str(value)
        if num_fmt == "decimalZero":
            return f"{value:02d}" if 0 <= value < 10 else str(value)
        if num_fmt == "lowerLetter":
            return _format_letter(value, lowercase=True)
        if num_fmt == "upperLetter":
            return _format_letter(value, lowercase=False)
        if num_fmt == "lowerRoman":
            return _format_roman(value, lowercase=True)
        if num_fmt == "upperRoman":
            return _format_roman(value, lowercase=False)
        if num_fmt == "none":
            return ""
        return str(value)

    def next_prefix(self, num_id: str, ilvl: int) -> str:
        """Advance counters for ``(num_id, ilvl)`` and return formatted list prefix."""
        if not num_id or num_id == "0":
            return ""
        level_def = self._get_level_def(num_id, ilvl)
        if level_def is None:
            return ""

        counters = self._counters.setdefault(num_id, {})

        # Ensure higher levels referenced by %1..%9 have been initialized if never seen.
        for higher in range(ilvl):
            if higher not in counters:
                higher_def = self._get_level_def(num_id, higher)
                counters[higher] = higher_def.start if higher_def is not None else 1

        if ilvl not in counters:
            counters[ilvl] = level_def.start
        else:
            counters[ilvl] += 1

        # Reset deeper levels unless lvlRestart explicitly disables restart (0).
        for deeper in list(counters.keys()):
            if deeper > ilvl:
                deeper_def = self._get_level_def(num_id, deeper)
                if deeper_def is None or deeper_def.lvl_restart != 0:
                    del counters[deeper]

        if level_def.num_fmt == "none":
            return ""

        if level_def.num_fmt == "bullet":
            rendered = _normalize_bullet_text(level_def.lvl_text)
        else:
            def _replace(match: re.Match[str]) -> str:
                ref_ilvl = int(match.group(1)) - 1
                ref_def = self._get_level_def(num_id, ref_ilvl)
                ref_fmt = ref_def.num_fmt if ref_def is not None else "decimal"
                ref_val = counters.get(ref_ilvl, ref_def.start if ref_def is not None else 1)
                return self._format_counter(ref_val, ref_fmt)

            rendered = _LVL_PLACEHOLDER_RE.sub(_replace, level_def.lvl_text)

        if not rendered:
            return ""
        if level_def.suff == "nothing" or rendered[-1].isspace():
            return rendered
        return f"{rendered} "


def _rels_path_for(part_path: str) -> str:
    posix = PurePosixPath(part_path)
    parent = "" if str(posix.parent) == "." else f"{posix.parent}/"
    return f"{parent}_rels/{posix.name}.rels"


def _resolve_package_target(base_part: str, target: str) -> str | None:
    cleaned = target.strip().replace("\\", "/")
    if not cleaned:
        return None
    if cleaned.startswith("/"):
        raw_parts = cleaned.lstrip("/").split("/")
    else:
        base_parent = PurePosixPath(base_part).parent
        parent_str = "" if str(base_parent) == "." else str(base_parent)
        raw_parts = ([p for p in parent_str.split("/") if p] if parent_str else []) + cleaned.split("/")

    resolved: list[str] = []
    for part in raw_parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not resolved:
                return None
            resolved.pop()
        else:
            resolved.append(part)
    return "/".join(resolved) if resolved else None


def _is_forbidden_binary_part(lower_path: str) -> bool:
    """Ensure media/binary payloads are never read or decompressed."""
    return (
        lower_path.startswith("word/media/")
        or lower_path.startswith("word/embeddings/")
        or not (lower_path.endswith(".xml") or lower_path.endswith(".rels"))
    )


def _is_macro_content_type(content_type: str) -> bool:
    lowered = content_type.lower()
    return "macroenabled" in lowered or "vbaproject" in lowered or "vbadata" in lowered


def _parse_relationships(rels_root: ET.Element | None) -> dict[str, _RelInfo]:
    rels: dict[str, _RelInfo] = {}
    if rels_root is None:
        return rels
    for elem in rels_root:
        if _local_name(elem.tag) != "Relationship":
            continue
        rel_id = (elem.attrib.get("Id") or "").strip()
        rel_type = (elem.attrib.get("Type") or "").strip()
        target = (elem.attrib.get("Target") or "").strip()
        target_mode = (elem.attrib.get("TargetMode") or "Internal").strip()
        if rel_id:
            rels[rel_id] = _RelInfo(
                rel_id=rel_id,
                rel_type=rel_type,
                target=target,
                target_mode=target_mode,
            )
    return rels


def _extract_hyperlink_from_instr(instr: str) -> str | None:
    match = _HYPERLINK_FIELD_RE.match(instr)
    if match is None:
        return None
    candidate = (match.group(1) or match.group(2) or "").strip()
    if not candidate or candidate.startswith("\\"):
        # Switch like \l "bookmark" is an internal anchor, not an external URL.
        if not candidate.startswith("\\\\"):
            return None
    if _EXTERNAL_URL_SCHEME_RE.match(candidate):
        return candidate
    return None


class _DocxForensicParser:
    """Stateful single-pass extractor + forensic inspector for an open OOXML ZipFile."""

    def __init__(
        self,
        zf: zipfile.ZipFile,
        *,
        safe_name: str,
        document_side: DocumentSide,
        max_total_chars: int,
        forensic_budget: WorkBudget,
    ) -> None:
        self.zf = zf
        self.safe_name = safe_name
        self.document_side = document_side
        self.max_total_chars = max_total_chars
        self.byte_budget = WorkBudget(MAX_DOCX_UNCOMPRESSED_BYTES)
        self.xml_node_budget = WorkBudget(DOCX_MAX_XML_NODES)
        self.forensic_budget = forensic_budget

        self.name_map: dict[str, zipfile.ZipInfo] = {
            info.filename.lower(): info for info in zf.infolist() if not info.is_dir()
        }
        self.warnings: list[str] = []
        self.interactive_flags: set[str] = set()
        self.raw_findings: list[dict[str, Any]] = []
        self.category_counts: dict[AnomalyType, int] = {}
        self.truncated_category_counts: dict[AnomalyType, int] = {}
        self.external_links_ordered: list[str] = []
        self._external_links_seen: set[str] = set()
        self.has_page_number_field: bool = False
        self.extraction_incomplete: bool = False
        self.hidden_text_incomplete: bool = False
        self.link_inspection_complete: bool = True

        self._style_resolver = _StyleResolver(None, dict(_DEFAULT_THEME_RGB))
        self._numbering = NumberingResolver(None)
        self._forensic_extra_texts: list[str] = []
        self._total_chars: int = 0
        self._rels_cache: dict[str, dict[str, _RelInfo]] = {}
        self._inspected_rels_parts: set[str] = set()

    def _charge(self, work: int = 1) -> bool:
        if not self.forensic_budget.consume(work):
            self.hidden_text_incomplete = True
            return False
        return True

    def _record_chars(self, text: str) -> None:
        self._total_chars += len(text)
        if self._total_chars > self.max_total_chars:
            raise PdfSecurityError(
                f"Document '{self.safe_name}' exceeds maximum total text limit of "
                f"{self.max_total_chars} characters.",
                error_code="TEXT_LIMIT_EXCEEDED",
                status_code=413,
            )

    def _read_xml_part(self, part_path: str) -> ET.Element | None:
        lower = part_path.lower()
        if _is_forbidden_binary_part(lower):
            return None
        info = self.name_map.get(lower)
        if info is None:
            return None
        raw = read_docx_zip_member_limited(self.zf, info, budget=self.byte_budget)
        return parse_ooxml_xml_safely(raw, part_name=info.filename, node_budget=self.xml_node_budget)

    def _load_and_inspect_rels_part(
        self,
        rels_part_path: str,
        *,
        part_label: str | None = None,
    ) -> dict[str, _RelInfo]:
        lower = rels_part_path.lower()
        cached = self._rels_cache.get(lower)
        if cached is not None:
            return cached
        rels_root = self._read_xml_part(rels_part_path)
        rels = _parse_relationships(rels_root)
        self._rels_cache[lower] = rels
        if rels_root is not None and lower not in self._inspected_rels_parts:
            self._inspected_rels_parts.add(lower)
            self._inspect_rels_for_security(rels, part_label=part_label or rels_part_path)
        return rels

    def _read_rels_for(self, part_path: str) -> dict[str, _RelInfo]:
        return self._load_and_inspect_rels_part(_rels_path_for(part_path), part_label=part_path)

    def _scan_remaining_rels(self) -> None:
        """Scan every remaining *.rels archive member under WorkBudget for external/embedded risks."""
        for lower, info in sorted(self.name_map.items()):
            if not lower.endswith(".rels") or lower in self._inspected_rels_parts:
                continue
            if not self._charge(1):
                self.link_inspection_complete = False
                self.interactive_flags.add("Unverified OOXML relationships (work budget exceeded)")
                break
            self._load_and_inspect_rels_part(info.filename, part_label=info.filename)

    def _add_external_link(self, url: str) -> None:
        cleaned = url.strip()
        if not cleaned:
            return
        if cleaned not in self._external_links_seen:
            self._external_links_seen.add(cleaned)
            self.external_links_ordered.append(cleaned)

    def _reserve_category_slot(self, anomaly_type: AnomalyType) -> bool:
        count = self.category_counts.get(anomaly_type, 0)
        if count >= MAX_ANOMALIES_PER_CATEGORY_PER_PAGE:
            self.hidden_text_incomplete = True
            self.truncated_category_counts[anomaly_type] = (
                self.truncated_category_counts.get(anomaly_type, 0) + 1
            )
            return False
        self.category_counts[anomaly_type] = count + 1
        return True

    def _add_finding(
        self,
        *,
        anomaly_type: AnomalyType,
        risk_level: RiskLevel,
        description: str,
        snippet: str,
        codepoints: list[str] | None = None,
    ) -> None:
        if not self._reserve_category_slot(anomaly_type):
            return
        self.raw_findings.append(
            {
                "document_side": self.document_side,
                "page_num": 1,
                "anomaly_type": anomaly_type,
                "risk_level": risk_level,
                "description": description,
                "snippet": sanitize_snippet(snippet),
                "codepoints": codepoints or [],
                "bbox": None,
            }
        )

    def _inspect_package_metadata(self) -> tuple[str, int]:
        """Inspect [Content_Types].xml, _rels/.rels, and ZIP entry names (never reading media)."""
        # Count images strictly from ZIP metadata without opening/decompressing word/media/*.
        media_count = sum(1 for lower in self.name_map if lower.startswith("word/media/"))

        # Detect embedded OLE / ActiveX ZIP entries purely from directory listing.
        for lower, info in self.name_map.items():
            if lower.startswith("word/embeddings/"):
                self.interactive_flags.add(f"Embedded OLE object ({info.filename})")
            elif lower.startswith("word/activex/"):
                self.interactive_flags.add(f"ActiveX control ({info.filename})")

        ct_root = self._read_xml_part("[Content_Types].xml")
        if ct_root is not None:
            for elem in ct_root.iter():
                ctype = (elem.attrib.get("ContentType") or "").strip()
                if not ctype:
                    continue
                if _is_macro_content_type(ctype):
                    raise PdfSecurityError(
                        f"File '{self.safe_name}' contains macros (.docm/VBA) and is rejected for security reasons.",
                        error_code="MACRO_ENABLED_DOCX",
                        status_code=422,
                    )
                low_ct = ctype.lower()
                if "oleobject" in low_ct:
                    self.interactive_flags.add("Embedded OLE object (Content_Types)")
                elif "activex" in low_ct:
                    self.interactive_flags.add("ActiveX control (Content_Types)")

        # Locate main document part via _rels/.rels.
        main_part = "word/document.xml"
        root_rels = self._parse_root_rels()
        for rel in root_rels.values():
            if rel.target_mode.lower() == "external":
                continue
            if rel.rel_type.lower().endswith("/officedocument"):
                resolved = _resolve_package_target("", rel.target)
                if resolved and resolved.lower() in self.name_map:
                    main_part = self.name_map[resolved.lower()].filename
                    break

        return main_part, media_count

    def _parse_root_rels(self) -> dict[str, _RelInfo]:
        return self._load_and_inspect_rels_part("_rels/.rels", part_label="_rels/.rels")

    def _inspect_rels_for_security(self, rels: dict[str, _RelInfo], *, part_label: str) -> None:
        for rel in rels.values():
            low_type = rel.rel_type.lower()
            if rel.target_mode.lower() == "external":
                self._inspect_external_rel(rel, part_label=part_label)
            elif low_type.endswith("/afchunk") or low_type.endswith("/altchunk"):
                self.interactive_flags.add(f"Embedded altChunk/aFChunk ({rel.target[:120]})")
                self.warnings.append(
                    f"DOCX contains embedded altChunk/aFChunk relationship in {part_label}: {rel.target[:120]}"
                )
            elif low_type.endswith("/oleobject") or low_type.endswith("/package"):
                self.interactive_flags.add(f"Embedded OLE object ({rel.target})")
            elif low_type.endswith("/control"):
                self.interactive_flags.add(f"ActiveX control ({rel.target})")

    def _inspect_external_rel(self, rel: _RelInfo, *, part_label: str) -> None:
        low_type = rel.rel_type.lower()
        target = rel.target.strip()
        if low_type.endswith("/hyperlink"):
            # Standard clickable hyperlink: track for link comparison only, safe for conversion.
            if target:
                self._add_external_link(target)
        elif low_type.endswith("/attachedtemplate"):
            self.interactive_flags.add(f"External attached template ({target[:120]})")
            self.warnings.append(
                f"DOCX references an external attached template in {part_label}: {target[:120]}"
            )
        elif low_type.endswith("/afchunk") or low_type.endswith("/altchunk"):
            self.interactive_flags.add(f"External altChunk/aFChunk ({target[:120]})")
            self.warnings.append(
                f"DOCX references an external altChunk/aFChunk in {part_label}: {target[:120]}"
            )
        elif low_type.endswith("/oleobject") or low_type.endswith("/package"):
            self.interactive_flags.add(f"External linked OLE object ({target[:120]})")
        elif low_type.endswith("/image") or low_type.endswith("/subdocument") or low_type.endswith("/frame"):
            kind = low_type.rsplit("/", 1)[-1]
            self.interactive_flags.add(f"External linked {kind} ({target[:120]})")
        elif low_type.endswith("/externallink") or low_type.endswith("/externallinkpath"):
            kind = rel.rel_type.rsplit("/", 1)[-1]
            self.interactive_flags.add(f"External linked {kind} ({target[:120]})")
        else:
            kind = rel.rel_type.rsplit("/", 1)[-1] or "resource"
            self.interactive_flags.add(f"External linked {kind} ({target[:120]})")

    def _flag_alt_chunk(self, elem: ET.Element, *, rels: dict[str, _RelInfo]) -> None:
        r_id = _attr(elem, "id", preferred_ns=R_NS)
        rel = rels.get(r_id) if r_id else None
        if rel is not None and rel.target.strip():
            prefix = "External" if rel.target_mode.lower() == "external" else "Embedded"
            detail = rel.target.strip()[:120]
        else:
            prefix = "Embedded"
            detail = r_id or "w:altChunk"
        self.interactive_flags.add(f"{prefix} altChunk/aFChunk ({detail})")
        self.warnings.append(f"DOCX contains w:altChunk element ({detail}).")

    def _scan_property_revisions(
        self,
        prop_elem: ET.Element | None,
        *,
        parent_tag: str,
        context_text: str = "",
        depth: int = 0,
    ) -> None:
        """Flag Track Changes revisions on property/row containers (trPr, pPr, rPr, tblPr, tcPr, sectPr)."""
        if prop_elem is None or depth > 4:
            return
        for child in prop_elem:
            if not self._charge(1):
                self.hidden_text_incomplete = True
                break
            lname = _local_name(child.tag)
            if lname in {"ins", "del"}:
                tag_path = f"{parent_tag}/w:{lname}"
                snippet = context_text.strip() or f"<{tag_path}>"
                self._record_property_track_change(child, tag_label=tag_path, snippet=snippet)
            elif lname.endswith("PrChange") or lname in {
                "tblGridChange",
                "numberingChange",
                "cellIns",
                "cellDel",
                "cellMerge",
            }:
                tag_label = f"w:{lname}"
                snippet = context_text.strip() or f"<{tag_label}>"
                self._record_property_track_change(child, tag_label=tag_label, snippet=snippet)
            elif lname in {"rPr", "sectPr", "numPr"} and parent_tag == "w:pPr":
                self._scan_property_revisions(
                    child,
                    parent_tag=f"{parent_tag}/w:{lname}",
                    context_text=context_text,
                    depth=depth + 1,
                )

    def _record_property_track_change(
        self,
        elem: ET.Element,
        *,
        tag_label: str,
        snippet: str,
    ) -> None:
        author = (_attr(elem, "author") or "").strip()
        date = (_attr(elem, "date") or "").strip()
        meta_parts: list[str] = []
        if author:
            meta_parts.append(f"tác giả: {author}")
        if date:
            meta_parts.append(f"ngày: {date}")
        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
        self._add_finding(
            anomaly_type=AnomalyType.DOCX_TRACK_CHANGES,
            risk_level=RiskLevel.HIGH,
            description=(
                f"Phát hiện Track Changes cấp thuộc tính/hàng ({tag_label}){meta} "
                "chưa được chốt sạch trong tệp Word (.docx)."
            ),
            snippet=snippet,
        )

    def _inspect_field_instr(self, instr: str, *, field_frame: _FieldFrame | None = None) -> bool:
        """Analyze a Word field instruction. Returns True if it is a page-number field."""
        stripped = instr.strip()
        if not stripped:
            return False

        is_page = bool(_PAGE_FIELD_RE.match(stripped))
        if is_page:
            self.has_page_number_field = True
            if field_frame is not None:
                field_frame.is_page_field = True
            return True

        url = _extract_hyperlink_from_instr(stripped)
        if url:
            self._add_external_link(url)

        ext_match = _EXTERNAL_FIELD_RE.match(stripped)
        if ext_match is not None:
            field_kind = ext_match.group(1).upper()
            self.interactive_flags.add(f"External/dynamic Word field ({field_kind})")
            self.warnings.append(
                f"DOCX contains dynamic external field instruction ({field_kind}): {sanitize_snippet(stripped, 100)}"
            )
        return False

    def _extract_block_container(
        self,
        container: ET.Element,
        *,
        rels: dict[str, _RelInfo],
        container_bg_rgb: int | None,
        in_header_footer: bool,
        use_numbering: bool,
        depth: int,
    ) -> list[str]:
        if depth > DOCX_MAX_DOM_DEPTH or not self._charge(1):
            self.extraction_incomplete = True
            return []

        blocks: list[str] = []
        field_stack: list[_FieldFrame] = []

        for child in container:
            if not self._charge(1):
                self.extraction_incomplete = True
                break
            lname = _local_name(child.tag)

            if lname == "p":
                para_blocks = self._extract_paragraph(
                    child,
                    rels=rels,
                    container_bg_rgb=container_bg_rgb,
                    in_header_footer=in_header_footer,
                    use_numbering=use_numbering,
                    field_stack=field_stack,
                    depth=depth + 1,
                )
                blocks.extend(para_blocks)
            elif lname == "tbl":
                tbl_text = self._extract_table(
                    child,
                    rels=rels,
                    parent_bg_rgb=container_bg_rgb,
                    in_header_footer=in_header_footer,
                    use_numbering=use_numbering,
                    depth=depth + 1,
                )
                if tbl_text:
                    blocks.append(tbl_text)
            elif lname == "sdt":
                sdt_content = _child_by_local(child, "sdtContent")
                if sdt_content is not None:
                    blocks.extend(
                        self._extract_block_container(
                            sdt_content,
                            rels=rels,
                            container_bg_rgb=container_bg_rgb,
                            in_header_footer=in_header_footer,
                            use_numbering=use_numbering,
                            depth=depth + 1,
                        )
                    )
            elif lname in {"ins", "moveTo"}:
                ins_blocks = self._extract_block_container(
                    child,
                    rels=rels,
                    container_bg_rgb=container_bg_rgb,
                    in_header_footer=in_header_footer,
                    use_numbering=use_numbering,
                    depth=depth + 1,
                )
                ins_text = "\n".join(b for b in ins_blocks if b)
                if ins_text.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in ins_text):
                    self._record_track_change(child, kind="insert", text=ins_text)
                blocks.extend(ins_blocks)
            elif lname in {"del", "moveFrom"}:
                del_text = self._collect_deleted_subtree_text(child, depth=depth + 1)
                if del_text.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in del_text):
                    self._record_track_change(child, kind="delete", text=del_text)
            elif lname == "AlternateContent":
                chosen = _children_by_local(child, "Choice")
                targets = chosen if chosen else _children_by_local(child, "Fallback")
                for branch in targets:
                    blocks.extend(
                        self._extract_block_container(
                            branch,
                            rels=rels,
                            container_bg_rgb=container_bg_rgb,
                            in_header_footer=in_header_footer,
                            use_numbering=use_numbering,
                            depth=depth + 1,
                        )
                    )
            elif lname in {"customXml", "smartTag"}:
                blocks.extend(
                    self._extract_block_container(
                        child,
                        rels=rels,
                        container_bg_rgb=container_bg_rgb,
                        in_header_footer=in_header_footer,
                        use_numbering=use_numbering,
                        depth=depth + 1,
                    )
                )
            elif lname == "altChunk":
                self._flag_alt_chunk(child, rels=rels)
            elif lname == "sectPr":
                self._scan_property_revisions(child, parent_tag="w:sectPr")

        return blocks

    def _extract_table(
        self,
        tbl_elem: ET.Element,
        *,
        rels: dict[str, _RelInfo],
        parent_bg_rgb: int | None,
        in_header_footer: bool,
        use_numbering: bool,
        depth: int,
    ) -> str:
        if depth > DOCX_MAX_DOM_DEPTH or not self._charge(1):
            self.extraction_incomplete = True
            return ""

        tbl_pr = _child_by_local(tbl_elem, "tblPr")
        tbl_bg_rgb = parent_bg_rgb
        if tbl_pr is not None:
            self._scan_property_revisions(tbl_pr, parent_tag="w:tblPr")
            tbl_style_el = _child_by_local(tbl_pr, "tblStyle")
            tbl_style_id = (_attr(tbl_style_el, "val") or "").strip() if tbl_style_el is not None else None
            style_shd = self._style_resolver.resolve_table_shd(tbl_style_id)
            if style_shd is not None:
                tbl_bg_rgb = style_shd
            direct_shd = _parse_shd_rgb(_child_by_local(tbl_pr, "shd"), self._style_resolver._theme_colors)
            if direct_shd is not None:
                tbl_bg_rgb = direct_shd

        tbl_grid = _child_by_local(tbl_elem, "tblGrid")
        if tbl_grid is not None:
            self._scan_property_revisions(tbl_grid, parent_tag="w:tblGrid")

        rows_out: list[str] = []
        for row_elem in self._iter_table_rows(tbl_elem, depth=depth + 1):
            if not self._charge(1):
                self.extraction_incomplete = True
                break
            tr_pr = _child_by_local(row_elem, "trPr")
            row_cells: list[str] = []
            col_idx = 0
            for tc_elem in self._iter_row_cells(row_elem, depth=depth + 2):
                if not self._charge(1):
                    self.extraction_incomplete = True
                    break
                tc_pr = _child_by_local(tc_elem, "tcPr")
                grid_span = 1
                is_vmerge_continue = False
                cell_bg_rgb = tbl_bg_rgb

                if tc_pr is not None:
                    grid_span_el = _child_by_local(tc_pr, "gridSpan")
                    if grid_span_el is not None:
                        try:
                            parsed_span = int((_attr(grid_span_el, "val") or "1").strip())
                            if parsed_span >= 1:
                                grid_span = parsed_span
                        except ValueError:
                            grid_span = 1

                    vmerge_el = _child_by_local(tc_pr, "vMerge")
                    if vmerge_el is not None:
                        vmerge_val = (_attr(vmerge_el, "val") or "continue").strip().lower()
                        if vmerge_val != "restart":
                            is_vmerge_continue = True

                    cell_shd = _parse_shd_rgb(_child_by_local(tc_pr, "shd"), self._style_resolver._theme_colors)
                    if cell_shd is not None:
                        cell_bg_rgb = cell_shd

                cell_blocks = self._extract_block_container(
                    tc_elem,
                    rels=rels,
                    container_bg_rgb=cell_bg_rgb,
                    in_header_footer=in_header_footer,
                    use_numbering=use_numbering,
                    depth=depth + 3,
                )
                cell_text = "\n".join(b for b in cell_blocks if b)
                if tc_pr is not None:
                    self._scan_property_revisions(tc_pr, parent_tag="w:tcPr", context_text=cell_text)
                col_idx += grid_span

                # Skip empty continuation cells of vertically merged ranges; preserve if non-empty.
                if is_vmerge_continue and not cell_text.strip():
                    continue
                if cell_text.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in cell_text):
                    row_cells.append(cell_text)

            if tr_pr is not None:
                self._scan_property_revisions(tr_pr, parent_tag="w:trPr", context_text=" ".join(row_cells))

            if row_cells:
                rows_out.append("\t".join(row_cells))

        return "\n".join(rows_out)

    def _iter_table_rows(self, elem: ET.Element, *, depth: int) -> list[ET.Element]:
        if depth > DOCX_MAX_DOM_DEPTH:
            return []
        rows: list[ET.Element] = []
        for child in elem:
            lname = _local_name(child.tag)
            if lname == "tr":
                rows.append(child)
            elif lname == "sdt":
                sdt_content = _child_by_local(child, "sdtContent")
                if sdt_content is not None:
                    rows.extend(self._iter_table_rows(sdt_content, depth=depth + 1))
            elif lname in {"ins", "moveTo"}:
                sub_rows = self._iter_table_rows(child, depth=depth + 1)
                rows.extend(sub_rows)
                row_text = self._collect_plain_subtree_text(child, depth=depth + 1)
                if row_text.strip():
                    self._record_track_change(child, kind="insert", text=row_text)
            elif lname in {"del", "moveFrom"}:
                del_text = self._collect_deleted_subtree_text(child, depth=depth + 1)
                if del_text.strip():
                    self._record_track_change(child, kind="delete", text=del_text)
        return rows

    def _iter_row_cells(self, row_elem: ET.Element, *, depth: int) -> list[ET.Element]:
        if depth > DOCX_MAX_DOM_DEPTH:
            return []
        cells: list[ET.Element] = []
        for child in row_elem:
            lname = _local_name(child.tag)
            if lname == "tc":
                cells.append(child)
            elif lname == "sdt":
                sdt_content = _child_by_local(child, "sdtContent")
                if sdt_content is not None:
                    cells.extend(self._iter_row_cells(sdt_content, depth=depth + 1))
            elif lname in {"customXml", "smartTag"}:
                cells.extend(self._iter_row_cells(child, depth=depth + 1))
        return cells

    def _extract_paragraph(
        self,
        p_elem: ET.Element,
        *,
        rels: dict[str, _RelInfo],
        container_bg_rgb: int | None,
        in_header_footer: bool,
        use_numbering: bool,
        field_stack: list[_FieldFrame],
        depth: int,
    ) -> list[str]:
        if depth > DOCX_MAX_DOM_DEPTH or not self._charge(1):
            self.extraction_incomplete = True
            return []

        ppr_el = _child_by_local(p_elem, "pPr")
        p_style_id: str | None = None
        para_bg_rgb: int | None = None
        direct_num_id: str | None = None
        direct_ilvl: int | None = None

        if ppr_el is not None:
            p_style_el = _child_by_local(ppr_el, "pStyle")
            if p_style_el is not None:
                p_style_id = (_attr(p_style_el, "val") or "").strip() or None
            para_bg_rgb = _parse_shd_rgb(_child_by_local(ppr_el, "shd"), self._style_resolver._theme_colors)
            direct_num_id, direct_ilvl = _parse_num_pr(ppr_el)

        if para_bg_rgb is None:
            para_bg_rgb = self._style_resolver.resolve_para_shd(p_style_id)

        eff_num_id: str | None = None
        eff_ilvl: int = 0
        if use_numbering:
            style_num_id, style_ilvl = self._style_resolver.resolve_para_numbering(p_style_id)
            if direct_num_id is not None:
                eff_num_id = direct_num_id
                eff_ilvl = direct_ilvl if direct_ilvl is not None else (style_ilvl or 0)
            elif style_num_id is not None:
                eff_num_id = style_num_id
                eff_ilvl = direct_ilvl if direct_ilvl is not None else (style_ilvl or 0)

        visible_parts: list[str] = []
        hf_static_parts: list[str] = []
        textbox_blocks: list[str] = []

        # Coalescing buffers for adjacent forensic runs inside the same paragraph.
        vanished_buf: list[str] = []
        white_buf: list[tuple[int, int, str]] = []  # (fg_rgb, bg_rgb, text)
        tiny_buf: list[tuple[float, str]] = []  # (size_pt, text)

        def _flush_vanished() -> None:
            if not vanished_buf:
                return
            joined = "".join(vanished_buf)
            vanished_buf.clear()
            if joined.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in joined):
                self._forensic_extra_texts.append(joined)
                self._add_finding(
                    anomaly_type=AnomalyType.DOCX_VANISHED_TEXT,
                    risk_level=RiskLevel.CRITICAL,
                    description=(
                        "Phát hiện văn bản ẩn bằng thuộc tính XML w:vanish / w:webHidden "
                        "trong tệp Word (.docx)."
                    ),
                    snippet=joined,
                )

        def _flush_white() -> None:
            if not white_buf:
                return
            fg_rgb, bg_rgb, _ = white_buf[0]
            joined = "".join(t for _, _, t in white_buf)
            white_buf.clear()
            if joined.strip():
                self._add_finding(
                    anomaly_type=AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
                    risk_level=RiskLevel.CRITICAL,
                    description=(
                        f"Phát hiện chữ màu trắng/trùng màu nền trong Word (.docx) "
                        f"(chữ #{fg_rgb:06X} trên nền #{bg_rgb:06X})."
                    ),
                    snippet=joined,
                )

        def _flush_tiny() -> None:
            if not tiny_buf:
                return
            min_pt = min(pt for pt, _ in tiny_buf)
            joined = "".join(t for _, t in tiny_buf)
            tiny_buf.clear()
            if joined.strip():
                risk = RiskLevel.HIGH if min_pt < TINY_FONT_HIGH_PT else RiskLevel.MEDIUM
                self._add_finding(
                    anomaly_type=AnomalyType.TINY_FONT_TEXT,
                    risk_level=risk,
                    description=(
                        f"Phát hiện văn bản cỡ chữ siêu nhỏ trong Word (.docx) "
                        f"({min_pt:.2f} pt < {TINY_FONT_MEDIUM_PT:.1f} pt), khó quan sát bằng mắt thường."
                    ),
                    snippet=joined,
                )

        def _flush_all_buffers() -> None:
            _flush_vanished()
            _flush_white()
            _flush_tiny()

        def _walk_inline(
            parent: ET.Element,
            *,
            in_simple_page_field: bool,
            cur_depth: int,
        ) -> None:
            if cur_depth > DOCX_MAX_DOM_DEPTH or not self._charge(1):
                self.extraction_incomplete = True
                return

            for child in parent:
                if not self._charge(1):
                    self.extraction_incomplete = True
                    break
                lname = _local_name(child.tag)

                if lname == "pPr":
                    # Paragraph properties (including paragraph-mark <w:pPr>/<w:rPr>/<w:vanish/>)
                    # must NEVER be processed as run content or hide paragraph runs.
                    continue

                if lname == "r":
                    self._process_run(
                        child,
                        rels=rels,
                        p_style_id=p_style_id,
                        para_bg_rgb=para_bg_rgb,
                        container_bg_rgb=container_bg_rgb,
                        in_header_footer=in_header_footer,
                        in_simple_page_field=in_simple_page_field,
                        field_stack=field_stack,
                        visible_parts=visible_parts,
                        hf_static_parts=hf_static_parts,
                        textbox_blocks=textbox_blocks,
                        vanished_buf=vanished_buf,
                        white_buf=white_buf,
                        tiny_buf=tiny_buf,
                        flush_vanished=_flush_vanished,
                        flush_white=_flush_white,
                        flush_tiny=_flush_tiny,
                        depth=cur_depth + 1,
                    )
                elif lname == "hyperlink":
                    r_id = _attr(child, "id", preferred_ns=R_NS)
                    if r_id and r_id in rels:
                        rel = rels[r_id]
                        if rel.target_mode.lower() == "external" and rel.target.strip():
                            self._add_external_link(rel.target)
                    _walk_inline(child, in_simple_page_field=in_simple_page_field, cur_depth=cur_depth + 1)
                elif lname == "fldSimple":
                    instr = _attr(child, "instr") or ""
                    is_page = self._inspect_field_instr(instr)
                    _walk_inline(
                        child,
                        in_simple_page_field=(in_simple_page_field or is_page),
                        cur_depth=cur_depth + 1,
                    )
                elif lname in {"ins", "moveTo"}:
                    _flush_all_buffers()
                    before_len = len(visible_parts)
                    _walk_inline(child, in_simple_page_field=in_simple_page_field, cur_depth=cur_depth + 1)
                    _flush_all_buffers()
                    inserted_text = "".join(visible_parts[before_len:])
                    if inserted_text.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in inserted_text):
                        self._record_track_change(child, kind="insert", text=inserted_text)
                elif lname in {"del", "moveFrom"}:
                    _flush_all_buffers()
                    deleted_text = self._collect_deleted_subtree_text(child, depth=cur_depth + 1)
                    if deleted_text.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in deleted_text):
                        self._record_track_change(child, kind="delete", text=deleted_text)
                elif lname == "sdt":
                    sdt_content = _child_by_local(child, "sdtContent")
                    if sdt_content is not None:
                        _walk_inline(
                            sdt_content,
                            in_simple_page_field=in_simple_page_field,
                            cur_depth=cur_depth + 1,
                        )
                elif lname == "AlternateContent":
                    chosen = _children_by_local(child, "Choice")
                    targets = chosen if chosen else _children_by_local(child, "Fallback")
                    for branch in targets:
                        _walk_inline(
                            branch,
                            in_simple_page_field=in_simple_page_field,
                            cur_depth=cur_depth + 1,
                        )
                elif lname in {"smartTag", "customXml", "ruby", "rubyBase"}:
                    _walk_inline(child, in_simple_page_field=in_simple_page_field, cur_depth=cur_depth + 1)
                elif lname in {"object", "control"}:
                    self._flag_embedded_object(child, rels=rels)
                elif lname == "altChunk":
                    self._flag_alt_chunk(child, rels=rels)

        _walk_inline(p_elem, in_simple_page_field=False, cur_depth=depth + 1)
        _flush_all_buffers()

        result_blocks: list[str] = []
        raw_para_text = "".join(hf_static_parts if in_header_footer else visible_parts)
        full_visible_para = "".join(visible_parts)

        if ppr_el is not None:
            self._scan_property_revisions(ppr_el, parent_tag="w:pPr", context_text=full_visible_para)

        if in_header_footer and full_visible_para.strip():
            # Ensure even PAGE-field-adjacent header/footer text gets Unicode deception scans.
            self._forensic_extra_texts.append(full_visible_para)

        if raw_para_text.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in raw_para_text):
            prefix = ""
            if use_numbering and eff_num_id and eff_num_id != "0":
                prefix = self._numbering.next_prefix(eff_num_id, eff_ilvl)
            final_line = f"{prefix}{raw_para_text}" if prefix else raw_para_text
            self._record_chars(final_line)
            result_blocks.append(final_line)

        for tb in textbox_blocks:
            if tb.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in tb):
                result_blocks.append(tb)

        return result_blocks

    def _process_run(
        self,
        r_elem: ET.Element,
        *,
        rels: dict[str, _RelInfo],
        p_style_id: str | None,
        para_bg_rgb: int | None,
        container_bg_rgb: int | None,
        in_header_footer: bool,
        in_simple_page_field: bool,
        field_stack: list[_FieldFrame],
        visible_parts: list[str],
        hf_static_parts: list[str],
        textbox_blocks: list[str],
        vanished_buf: list[str],
        white_buf: list[tuple[int, int, str]],
        tiny_buf: list[tuple[float, str]],
        flush_vanished: Any,
        flush_white: Any,
        flush_tiny: Any,
        depth: int,
    ) -> None:
        rpr_el = _child_by_local(r_elem, "rPr")
        props = self._style_resolver.resolve_run(
            rpr_el,
            p_style_id=p_style_id,
            para_bg_rgb=para_bg_rgb,
            container_bg_rgb=container_bg_rgb,
        )

        run_text_pieces: list[str] = []
        is_hidden_run = props.vanish or props.web_hidden

        for child in r_elem:
            if not self._charge(1):
                self.extraction_incomplete = True
                break
            lname = _local_name(child.tag)

            if lname == "rPr":
                continue

            if lname == "fldChar":
                ftype = (_attr(child, "fldCharType") or "").strip().lower()
                if ftype == "begin":
                    field_stack.append(_FieldFrame())
                elif ftype == "separate":
                    if field_stack:
                        top = field_stack[-1]
                        top.in_instr = False
                        if not top.instr_inspected:
                            self._inspect_field_instr("".join(top.instr_parts), field_frame=top)
                            top.instr_inspected = True
                elif ftype == "end":
                    if field_stack:
                        top = field_stack.pop()
                        if not top.instr_inspected:
                            self._inspect_field_instr("".join(top.instr_parts), field_frame=top)
                            top.instr_inspected = True
                continue

            if lname in {"instrText", "delInstrText"}:
                instr_chunk = child.text or ""
                if field_stack:
                    field_stack[-1].instr_parts.append(instr_chunk)
                elif instr_chunk.strip():
                    self._inspect_field_instr(instr_chunk)
                continue

            # Ignore text inside complex field instructions (between begin and separate).
            in_field_instr = any(frame.in_instr for frame in field_stack)

            if lname == "t":
                if not in_field_instr and child.text:
                    run_text_pieces.append(child.text)
            elif lname == "tab":
                if not in_field_instr:
                    run_text_pieces.append("\t")
            elif lname in {"br", "cr"}:
                if not in_field_instr:
                    run_text_pieces.append("\n")
            elif lname == "noBreakHyphen":
                if not in_field_instr:
                    run_text_pieces.append("-")
            elif lname == "softHyphen":
                if not in_field_instr:
                    run_text_pieces.append("\u00ad")
            elif lname == "sym":
                if not in_field_instr:
                    hex_char = (_attr(child, "char") or "").strip()
                    if hex_char:
                        try:
                            code = int(hex_char, 16)
                            if 0x20 <= code <= 0x10FFFF:
                                run_text_pieces.append(chr(code))
                        except ValueError:
                            pass
            elif lname in {"drawing", "pict", "AlternateContent"}:
                self._extract_graphics_and_textboxes(
                    child,
                    rels=rels,
                    container_bg_rgb=container_bg_rgb,
                    in_header_footer=in_header_footer,
                    textbox_blocks=textbox_blocks,
                    depth=depth + 1,
                )
            elif lname in {"object", "control"}:
                self._flag_embedded_object(child, rels=rels)

        run_text = "".join(run_text_pieces)
        if rpr_el is not None:
            self._scan_property_revisions(rpr_el, parent_tag="w:rPr", context_text=run_text)
        if not run_text:
            return

        if is_hidden_run:
            flush_white()
            flush_tiny()
            vanished_buf.append(run_text)
            return

        # Visible run: flush any pending vanished text buffer and emit into reading order.
        flush_vanished()
        visible_parts.append(run_text)

        in_page_field = in_simple_page_field or any(frame.is_page_field for frame in field_stack)
        if in_header_footer and not in_page_field:
            hf_static_parts.append(run_text)

        # Forensic check 1: white / near-white on non-dark bg OR camouflaged matching shading.
        is_camouflaged = False
        if props.color_rgb is not None:
            bg_lum = _rgb_luminance(props.bg_rgb)
            if is_near_white_color(props.color_rgb) and bg_lum >= DOCX_DARK_BG_LUMINANCE_THRESHOLD:
                is_camouflaged = True
            elif props.has_explicit_bg and _colors_match_within_tolerance(props.color_rgb, props.bg_rgb):
                is_camouflaged = True

        if is_camouflaged and props.color_rgb is not None:
            if white_buf and (white_buf[0][0] != props.color_rgb or white_buf[0][1] != props.bg_rgb):
                flush_white()
            white_buf.append((props.color_rgb, props.bg_rgb, run_text))
        elif run_text.strip():
            flush_white()

        # Forensic check 2: tiny font (<4.0pt).
        if props.size_pt is not None and 0.0 < props.size_pt < TINY_FONT_MEDIUM_PT:
            cur_high = props.size_pt < TINY_FONT_HIGH_PT
            if tiny_buf and ((tiny_buf[0][0] < TINY_FONT_HIGH_PT) != cur_high):
                flush_tiny()
            tiny_buf.append((props.size_pt, run_text))
        elif run_text.strip():
            flush_tiny()

    def _extract_graphics_and_textboxes(
        self,
        elem: ET.Element,
        *,
        rels: dict[str, _RelInfo],
        container_bg_rgb: int | None,
        in_header_footer: bool,
        textbox_blocks: list[str],
        depth: int,
    ) -> None:
        """Walk DrawingML/VML respecting mc:Choice over mc:Fallback to extract w:txbxContent once."""
        if depth > DOCX_MAX_DOM_DEPTH or not self._charge(1):
            self.extraction_incomplete = True
            return

        lname = _local_name(elem.tag)
        if lname == "AlternateContent":
            chosen = _children_by_local(elem, "Choice")
            targets = chosen if chosen else _children_by_local(elem, "Fallback")
            for branch in targets:
                self._extract_graphics_and_textboxes(
                    branch,
                    rels=rels,
                    container_bg_rgb=container_bg_rgb,
                    in_header_footer=in_header_footer,
                    textbox_blocks=textbox_blocks,
                    depth=depth + 1,
                )
            return

        if lname == "txbxContent":
            tb_lines = self._extract_block_container(
                elem,
                rels=rels,
                container_bg_rgb=container_bg_rgb,
                in_header_footer=in_header_footer,
                use_numbering=True,
                depth=depth + 1,
            )
            textbox_blocks.extend(tb_lines)
            return

        if lname in {"object", "OLEObject", "control"}:
            self._flag_embedded_object(elem, rels=rels)
            return

        if lname == "hlinkClick":
            r_id = _attr(elem, "id", preferred_ns=R_NS)
            if r_id and r_id in rels:
                rel = rels[r_id]
                if rel.target_mode.lower() == "external" and rel.target.strip():
                    self._add_external_link(rel.target)

        for child in elem:
            self._extract_graphics_and_textboxes(
                child,
                rels=rels,
                container_bg_rgb=container_bg_rgb,
                in_header_footer=in_header_footer,
                textbox_blocks=textbox_blocks,
                depth=depth + 1,
            )

    def _flag_embedded_object(self, elem: ET.Element, *, rels: dict[str, _RelInfo]) -> None:
        lname = _local_name(elem.tag)
        if lname == "control":
            name = (_attr(elem, "name") or "ActiveX").strip()
            self.interactive_flags.add(f"ActiveX control ({name})")
            return

        # Inspect nested o:OLEObject for ProgID / r:id.
        prog_id = _attr(elem, "ProgID")
        r_id = _attr(elem, "id", preferred_ns=R_NS)
        if prog_id is None and r_id is None:
            for sub in elem.iter():
                if _local_name(sub.tag) == "OLEObject":
                    prog_id = _attr(sub, "ProgID")
                    r_id = _attr(sub, "id", preferred_ns=R_NS)
                    break
        target = rels[r_id].target if (r_id and r_id in rels) else None
        detail = prog_id or target or "OLEObject"
        self.interactive_flags.add(f"Embedded OLE object ({detail})")

    def _collect_deleted_subtree_text(self, elem: ET.Element, *, depth: int) -> str:
        if depth > DOCX_MAX_DOM_DEPTH or not self._charge(1):
            return ""
        parts: list[str] = []
        for sub in elem.iter():
            if not self._charge(1):
                break
            lname = _local_name(sub.tag)
            if lname in {"delText", "t"} and sub.text:
                parts.append(sub.text)
            elif lname == "tab":
                parts.append("\t")
            elif lname in {"br", "cr"}:
                parts.append("\n")
        return "".join(parts)

    def _collect_plain_subtree_text(self, elem: ET.Element, *, depth: int) -> str:
        if depth > DOCX_MAX_DOM_DEPTH or not self._charge(1):
            return ""
        parts: list[str] = []
        for sub in elem.iter():
            if not self._charge(1):
                break
            lname = _local_name(sub.tag)
            if lname == "t" and sub.text:
                parts.append(sub.text)
            elif lname == "tab":
                parts.append("\t")
            elif lname in {"br", "cr"}:
                parts.append("\n")
        return "".join(parts)

    def _record_track_change(self, elem: ET.Element, *, kind: str, text: str) -> None:
        author = (_attr(elem, "author") or "").strip()
        date = (_attr(elem, "date") or "").strip()
        meta_parts: list[str] = []
        if author:
            meta_parts.append(f"tác giả: {author}")
        if date:
            meta_parts.append(f"ngày: {date}")
        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
        if kind == "insert":
            action = "Track Changes chèn nội dung (w:ins)"
        else:
            action = "Track Changes xóa nội dung (w:del)"
        self._add_finding(
            anomaly_type=AnomalyType.DOCX_TRACK_CHANGES,
            risk_level=RiskLevel.HIGH,
            description=f"Phát hiện {action}{meta} chưa được chốt sạch trong tệp Word (.docx).",
            snippet=text,
        )

    def run(self) -> DocxExtractionResult:
        main_part, media_count = self._inspect_package_metadata()
        doc_rels = self._read_rels_for(main_part)

        # Discover auxiliary XML parts via document relationships (with standard fallbacks).
        part_by_suffix: dict[str, list[str]] = {}
        for rel in doc_rels.values():
            if rel.target_mode.lower() == "external":
                continue
            resolved = _resolve_package_target(main_part, rel.target)
            if not resolved or resolved.lower() not in self.name_map:
                continue
            canonical = self.name_map[resolved.lower()].filename
            suffix = rel.rel_type.lower().rsplit("/", 1)[-1]
            part_by_suffix.setdefault(suffix, []).append(canonical)

        def _first_part(suffix: str, fallback: str) -> str | None:
            found = part_by_suffix.get(suffix)
            if found:
                return found[0]
            if fallback.lower() in self.name_map:
                return self.name_map[fallback.lower()].filename
            return None

        # Load theme, document root, styles, numbering, settings.
        theme_part = _first_part("theme", "word/theme/theme1.xml")
        theme_root = self._read_xml_part(theme_part) if theme_part else None
        theme_colors = _parse_theme_colors(theme_root)

        doc_root = self._read_xml_part(main_part)
        if doc_root is None:
            raise PdfSecurityError(
                f"DOCX archive '{self.safe_name}' is missing readable '{main_part}'.",
                error_code="CORRUPT_DOCX",
                status_code=400,
            )

        doc_bg_rgb: int | None = None
        bg_el = _child_by_local(doc_root, "background")
        if bg_el is not None:
            doc_bg_rgb = _parse_hex_rgb(_attr(bg_el, "color"))

        styles_part = _first_part("styles", "word/styles.xml")
        styles_root = self._read_xml_part(styles_part) if styles_part else None
        self._style_resolver = _StyleResolver(styles_root, theme_colors, doc_bg_rgb=doc_bg_rgb)

        numbering_part = _first_part("numbering", "word/numbering.xml")
        numbering_root = self._read_xml_part(numbering_part) if numbering_part else None
        self._numbering = NumberingResolver(numbering_root)

        settings_part = _first_part("settings", "word/settings.xml")
        if settings_part:
            self._read_rels_for(settings_part)

        # 1. Extract main body in reading order.
        body_el = _child_by_local(doc_root, "body")
        body_blocks: list[str] = []
        if body_el is not None:
            body_blocks = self._extract_block_container(
                body_el,
                rels=doc_rels,
                container_bg_rgb=None,
                in_header_footer=False,
                use_numbering=True,
                depth=1,
            )

        # 2. Extract footnotes & endnotes (excluding separator/continuationSeparator).
        for suffix, fallback, item_tag in (
            ("footnotes", "word/footnotes.xml", "footnote"),
            ("endnotes", "word/endnotes.xml", "endnote"),
        ):
            note_part = _first_part(suffix, fallback)
            if not note_part:
                continue
            note_rels = self._read_rels_for(note_part)
            note_root = self._read_xml_part(note_part)
            if note_root is None:
                continue
            for note_el in _children_by_local(note_root, item_tag):
                note_type = (_attr(note_el, "type") or "").strip().lower()
                if note_type in _SKIPPED_NOTE_TYPES:
                    continue
                note_blocks = self._extract_block_container(
                    note_el,
                    rels=note_rels,
                    container_bg_rgb=None,
                    in_header_footer=False,
                    use_numbering=True,
                    depth=1,
                )
                body_blocks.extend(note_blocks)

        # 3. Extract headers & footers into separate list + run full forensics & link checks.
        hf_parts_ordered: list[str] = []
        hf_seen: set[str] = set()
        for suffix in ("header", "footer"):
            for part_name in part_by_suffix.get(suffix, ()):
                low = part_name.lower()
                if low not in hf_seen:
                    hf_seen.add(low)
                    hf_parts_ordered.append(part_name)
        for lower, info in sorted(self.name_map.items()):
            if _HEADER_FOOTER_PATH_RE.match(lower) and lower not in hf_seen:
                hf_seen.add(lower)
                hf_parts_ordered.append(info.filename)

        headers_footers_out: list[str] = []
        hf_lines_seen: set[str] = set()
        for hf_part in hf_parts_ordered:
            hf_rels = self._read_rels_for(hf_part)
            hf_root = self._read_xml_part(hf_part)
            if hf_root is None:
                continue
            hf_blocks = self._extract_block_container(
                hf_root,
                rels=hf_rels,
                container_bg_rgb=None,
                in_header_footer=True,
                use_numbering=False,
                depth=1,
            )
            for block in hf_blocks:
                for line in block.splitlines():
                    norm_line = normalize_content_text(line)
                    if norm_line and any(ch.isalnum() for ch in norm_line) and norm_line not in hf_lines_seen:
                        hf_lines_seen.add(norm_line)
                        headers_footers_out.append(norm_line)

        # 4. Inspect comments.xml (hidden comments -> DOCX_HIDDEN_COMMENT MEDIUM + forensics).
        comments_part = _first_part("comments", "word/comments.xml")
        if comments_part:
            comment_rels = self._read_rels_for(comments_part)
            comments_root = self._read_xml_part(comments_part)
            if comments_root is not None:
                for comment_el in _children_by_local(comments_root, "comment"):
                    if not self._charge(1):
                        self.hidden_text_incomplete = True
                        break
                    comment_blocks = self._extract_block_container(
                        comment_el,
                        rels=comment_rels,
                        container_bg_rgb=None,
                        in_header_footer=False,
                        use_numbering=False,
                        depth=1,
                    )
                    comment_text = "\n".join(b for b in comment_blocks if b)
                    if comment_text.strip() or any(ch in _ALL_SPECIAL_FORMAT_CHARS for ch in comment_text):
                        self._forensic_extra_texts.append(comment_text)
                        author = (_attr(comment_el, "author") or "").strip()
                        date = (_attr(comment_el, "date") or "").strip()
                        meta_parts: list[str] = []
                        if author:
                            meta_parts.append(f"tác giả: {author}")
                        if date:
                            meta_parts.append(f"ngày: {date}")
                        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
                        self._add_finding(
                            anomaly_type=AnomalyType.DOCX_HIDDEN_COMMENT,
                            risk_level=RiskLevel.MEDIUM,
                            description=(
                                f"Phát hiện bình luận ẩn (comments.xml){meta} còn lưu trong tệp Word (.docx)."
                            ),
                            snippet=comment_text,
                        )

        # 4b. Scan all remaining *.rels archive members (e.g., styles/webSettings/charts/customXml).
        self._scan_remaining_rels()

        raw_text = normalize_strict_text("\n".join(b for b in body_blocks if b))
        normalized_text = normalize_content_text(raw_text)

        # 5. Reuse hidden_text.py Unicode deception scanner (Bidi, Invisible Unicode, Homoglyphs)
        # across main body + footnotes/endnotes AND non-body parts (headers/footers/comments/vanished).
        unicode_scan_targets: list[str] = []
        if raw_text:
            unicode_scan_targets.append(raw_text)
        if self._forensic_extra_texts:
            unicode_scan_targets.append("\n".join(self._forensic_extra_texts))

        for scan_text in unicode_scan_targets:
            if self.forensic_budget.incomplete:
                self.hidden_text_incomplete = True
                break
            unicode_findings = scan_text_unicode_anomalies(
                scan_text,
                document_side=self.document_side,
                page_num=1,
                spans=[],
                budget=self.forensic_budget,
            )
            for finding in unicode_findings:
                atype = finding["anomaly_type"]
                if isinstance(atype, AnomalyType) and not self._reserve_category_slot(atype):
                    continue
                self.raw_findings.append(finding)

        for atype, truncated_count in self.truncated_category_counts.items():
            if truncated_count <= 0:
                continue
            kept = self.category_counts.get(atype, 0)
            total = kept + truncated_count
            label = _DOCX_ANOMALY_TRUNCATION_LABELS.get(atype, atype.value)
            self.warnings.append(
                f"Đã đạt ngưỡng hiển thị tối đa {MAX_ANOMALIES_PER_CATEGORY_PER_PAGE} mục cho {label} "
                f"(tổng cộng phát hiện {total} mục, đã lược bớt {truncated_count} mục — "
                "vui lòng kiểm tra toàn bộ thay đổi trực tiếp trong Microsoft Word)."
            )

        if self.forensic_budget.incomplete:
            self.hidden_text_incomplete = True
            self.link_inspection_complete = False
            self.warnings.append("DOCX forensic inspection incomplete (work budget exceeded).")

        pdf_links = [
            PdfLink(
                fingerprint=sha256(f"URI:{url}".encode("utf-8", errors="backslashreplace")).hexdigest(),
                description=f"URI {url[:170]}",
            )
            for url in self.external_links_ordered
        ]

        extraction_method = (
            ExtractionMethod.DIGITAL if raw_text.strip() else ExtractionMethod.EMPTY
        )
        page = ExtractedPage(
            page_num=1,
            width=0.0,
            height=0.0,
            raw_text=raw_text,
            normalized_text=normalized_text,
            extraction_method=extraction_method,
            spans=[],
            image_count=media_count,
            warnings=[],
            incomplete=self.extraction_incomplete,
            ocr_status="not_required",
            links=pdf_links,
        )

        document = ExtractedDocument(
            filename=self.safe_name,
            page_count=1,
            pages=[page],
            warnings=list(self.warnings),
            incomplete=self.extraction_incomplete,
            hidden_text_incomplete=self.hidden_text_incomplete,
            interactive_content=sorted(self.interactive_flags),
            link_inspection_complete=self.link_inspection_complete,
            source_format="docx",
            docx_headers_footers=headers_footers_out,
        )

        anomalies = [
            HiddenTextAnomaly(id=f"anom-{idx:04d}", **finding)
            for idx, finding in enumerate(self.raw_findings, start=1)
        ]

        return DocxExtractionResult(
            document=document,
            anomalies=anomalies,
            has_page_number_field=self.has_page_number_field,
            external_links=list(self.external_links_ordered),
        )


def get_unsafe_conversion_reasons(docx_result: DocxExtractionResult) -> list[str]:
    """Return Vietnamese reasons why a DOCX is unsafe to open in Word COM / LibreOffice.

    Returns an empty list for clean DOCX files or documents containing only standard
    clickable hyperlinks (``.../relationships/hyperlink`` or ``HYPERLINK`` fields).
    """
    reasons: list[str] = []
    seen: set[str] = set()

    def _add(reason: str) -> None:
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)

    for flag in docx_result.document.interactive_content:
        low = flag.lower()
        if low.startswith("external attached template"):
            _add(
                f"Tệp Word tham chiếu mẫu tài liệu ngoài (attachedTemplate): {flag}. "
                "Không mở tự động bằng Word/LibreOffice để ngăn tải tài nguyên từ xa."
            )
        elif "altchunk" in low or "afchunk" in low:
            _add(
                f"Tệp Word chứa khối nội dung nhúng altChunk/aFChunk ({flag}). "
                "Không mở tự động bằng Word/LibreOffice vì có thể nạp HTML/RTF/MHTML/DOCX ngoài."
            )
        elif low.startswith("external/dynamic word field"):
            _add(
                f"Tệp Word chứa trường động/liên kết ngoài nguy hiểm ({flag}) "
                "có thể tự động nạp dữ liệu hoặc kích hoạt DDE khi chuyển đổi."
            )
        elif low.startswith("external linked "):
            _add(
                f"Tệp Word chứa tài nguyên liên kết ngoài tự động nạp ({flag}) "
                "có nguy cơ gửi yêu cầu mạng ngoài khi mở bằng Word/LibreOffice."
            )
        elif "ole object" in low:
            _add(
                f"Tệp Word chứa đối tượng nhúng OLE ({flag}) "
                "không an toàn để mở tự động bằng Word/LibreOffice."
            )
        elif "activex" in low:
            _add(
                f"Tệp Word chứa điều khiển ActiveX ({flag}) "
                "không an toàn để mở tự động bằng Word/LibreOffice."
            )
        else:
            _add(
                f"Tệp Word chứa thành phần nhúng/tương tác không an toàn cho chuyển đổi tự động: {flag}."
            )

    return reasons


def extract_docx_document(
    data: bytes,
    filename: str = DEFAULT_DOCX_FILENAME,
    *,
    document_side: DocumentSide = "original",
    max_bytes: int = MAX_FILE_SIZE_BYTES,
    max_total_chars: int | None = None,
    _task_budget: WorkBudget | None = None,
) -> DocxExtractionResult:
    """Validate, extract reading-order text, and run XML forensics on a ``.docx`` payload."""
    if document_side not in ("original", "modified"):
        raise ValueError(f"Invalid document_side: {document_side!r}")

    safe_name = sanitize_filename(filename)
    eff_max_total_chars = (
        MAX_TOTAL_CHARS if max_total_chars is None else max(1, int(max_total_chars))
    )
    forensic_budget = _task_budget or WorkBudget(DOCX_FORENSIC_WORK_LIMIT)

    zf = open_docx_zip_safely(data, filename=safe_name, max_bytes=max_bytes)
    try:
        parser = _DocxForensicParser(
            zf,
            safe_name=safe_name,
            document_side=document_side,
            max_total_chars=eff_max_total_chars,
            forensic_budget=forensic_budget,
        )
        return parser.run()
    finally:
        zf.close()


__all__ = [
    "DOCX_CAMOUFLAGE_CHANNEL_TOLERANCE",
    "DOCX_DARK_BG_LUMINANCE_THRESHOLD",
    "DOCX_FORENSIC_WORK_LIMIT",
    "DocxExtractionResult",
    "NumberingResolver",
    "extract_docx_document",
    "get_unsafe_conversion_reasons",
]
