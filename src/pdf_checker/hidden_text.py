"""Forensic hidden-text and deceptive-character detector for PDF contracts."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

import pymupdf

from pdf_checker.models import (
    AnomalyType,
    DocumentSide,
    ExtractedDocument,
    ExtractedPage,
    ExtractionMethod,
    HiddenTextAnomaly,
    RiskLevel,
    TextSpan,
    WorkBudget,
)
from pdf_checker.security import compute_render_scale, open_pdf_safely

WHITE_RGB_THRESHOLD: int = 240
LIGHT_BG_LUMINANCE_THRESHOLD: float = 225.0
TINY_FONT_HIGH_PT: float = 2.0
TINY_FONT_MEDIUM_PT: float = 4.0
OFF_PAGE_TOLERANCE_PT: float = 1.0
BG_SAMPLE_DPI: int = 72
INVISIBLE_OPACITY_THRESHOLD: float = 0.01
CLUSTER_GAP_CHARS: int = 60
CONTEXT_RADIUS_CHARS: int = 36
MAX_SNIPPET_LENGTH: int = 160
MAX_ANOMALIES_PER_CATEGORY_PER_PAGE: int = 200
HIDDEN_PAGE_WORK_LIMIT = 8_000_000
HIDDEN_TASK_WORK_LIMIT = 40_000_000

BIDI_OVERRIDE_CHARS: frozenset[str] = frozenset(
    {
        "\u202a",  # LEFT-TO-RIGHT EMBEDDING
        "\u202b",  # RIGHT-TO-LEFT EMBEDDING
        "\u202c",  # POP DIRECTIONAL FORMATTING
        "\u202d",  # LEFT-TO-RIGHT OVERRIDE
        "\u202e",  # RIGHT-TO-LEFT OVERRIDE
        "\u2066",  # LEFT-TO-RIGHT ISOLATE
        "\u2067",  # RIGHT-TO-LEFT ISOLATE
        "\u2068",  # FIRST STRONG ISOLATE
        "\u2069",  # POP DIRECTIONAL ISOLATE
    }
)

INVISIBLE_UNICODE_CHARS: frozenset[str] = frozenset(
    {
        "\u200b",  # ZERO WIDTH SPACE
        "\u200c",  # ZERO WIDTH NON-JOINER
        "\u200d",  # ZERO WIDTH JOINER
        "\u200e",  # LEFT-TO-RIGHT MARK
        "\u200f",  # RIGHT-TO-LEFT MARK
        "\u2060",  # WORD JOINER
        "\ufeff",  # ZERO WIDTH NO-BREAK SPACE / BOM
        "\u00ad",  # SOFT HYPHEN
    }
)

CYRILLIC_CONFUSABLES: dict[str, str] = {
    "\u0430": "a",  # а
    "\u0435": "e",  # е
    "\u0456": "i",  # і
    "\u043e": "o",  # о
    "\u0440": "p",  # р
    "\u0441": "c",  # с
    "\u0445": "x",  # х
    "\u0443": "y",  # у
    "\u0455": "s",  # ѕ
    "\u0458": "j",  # ј
    "\u04bb": "h",  # һ
    "\u04cf": "l",  # ӏ
    "\u0410": "A",  # А
    "\u0412": "B",  # В
    "\u0415": "E",  # Е
    "\u041a": "K",  # К
    "\u041c": "M",  # М
    "\u041d": "H",  # Н
    "\u041e": "O",  # О
    "\u0420": "P",  # Р
    "\u0421": "C",  # С
    "\u0422": "T",  # Т
    "\u0425": "X",  # Х
    "\u0405": "S",  # Ѕ
    "\u0406": "I",  # І
    "\u0408": "J",  # Ј
    "\u04ae": "Y",  # Ү
}

GREEK_CONFUSABLES: dict[str, str] = {
    "\u03b1": "a",  # α
    "\u03b2": "b",  # β
    "\u03b5": "e",  # ε
    "\u03b9": "i",  # ι
    "\u03bf": "o",  # ο
    "\u03c1": "p",  # ρ
    "\u03bd": "v",  # ν
    "\u03ba": "k",  # κ
    "\u03c4": "t",  # τ
    "\u03c5": "u",  # υ
    "\u03c7": "x",  # χ
    "\u0391": "A",  # Α
    "\u0392": "B",  # Β
    "\u0395": "E",  # Ε
    "\u0396": "Z",  # Ζ
    "\u0397": "H",  # Η
    "\u0399": "I",  # Ι
    "\u039a": "K",  # Κ
    "\u039c": "M",  # Μ
    "\u039d": "N",  # Ν
    "\u039f": "O",  # Ο
    "\u03a1": "P",  # Ρ
    "\u03a4": "T",  # Τ
    "\u03a5": "Y",  # Υ
    "\u03a7": "X",  # Χ
}

_ALL_SPECIAL_FORMAT_CHARS: frozenset[str] = BIDI_OVERRIDE_CHARS | INVISIBLE_UNICODE_CHARS
_TOKEN_RE = re.compile(r"\S+")
_ASCII_ALNUM_RE = re.compile(r"^[A-Za-z0-9]$")


@dataclass(frozen=True)
class _HomoglyphHit:
    index: int
    char: str
    lookalike: str
    script: str


def format_codepoint(ch: str) -> str:
    """Format a single Unicode character as U+XXXX (uppercase hex, min 4 digits)."""
    return f"U+{ord(ch):04X}"


def is_near_white_color(color: int, threshold: int = WHITE_RGB_THRESHOLD) -> bool:
    """Return True if a 24-bit 0xRRGGBB color has all channels >= threshold."""
    clamped = int(color) & 0xFFFFFF
    red = (clamped >> 16) & 0xFF
    green = (clamped >> 8) & 0xFF
    blue = clamped & 0xFF
    return red >= threshold and green >= threshold and blue >= threshold


def _normalize_bbox(bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = bbox
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _round_bbox(bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = _normalize_bbox(bbox)
    return (round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2))


def is_bbox_off_page(
    bbox: tuple[float, float, float, float],
    page_rect: tuple[float, float, float, float],
    tolerance: float = OFF_PAGE_TOLERANCE_PT,
) -> bool:
    """Return True if bbox lies completely outside page_rect beyond tolerance (in pt)."""
    x0, y0, x1, y1 = _normalize_bbox(bbox)
    px0, py0, px1, py1 = _normalize_bbox(page_rect)
    return (
        x1 < px0 - tolerance
        or x0 > px1 + tolerance
        or y1 < py0 - tolerance
        or y0 > py1 + tolerance
    )


def _is_latin_letter(ch: str) -> bool:
    """Return True for ASCII or Unicode Latin letters (including Vietnamese diacritics)."""
    code = ord(ch)
    if (0x41 <= code <= 0x5A) or (0x61 <= code <= 0x7A):
        return True
    if code < 0x80:
        return False
    if not ch.isalpha():
        return False
    return "LATIN" in unicodedata.name(ch, "")


def _is_ascii_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _is_cyrillic_or_greek_letter(ch: str) -> bool:
    code = ord(ch)
    return (0x0400 <= code <= 0x052F) or (0x0370 <= code <= 0x03FF)


def lookup_homoglyph(ch: str) -> tuple[str, str] | None:
    """Return (ascii_lookalike, script_label) if ch is a deceptive homoglyph, else None."""
    if ch in CYRILLIC_CONFUSABLES:
        return (CYRILLIC_CONFUSABLES[ch], "Cyrillic")
    if ch in GREEK_CONFUSABLES:
        return (GREEK_CONFUSABLES[ch], "Greek")

    code = ord(ch)
    if (0xFF10 <= code <= 0xFF19) or (0xFF21 <= code <= 0xFF3A) or (0xFF41 <= code <= 0xFF5A):
        normalized = unicodedata.normalize("NFKC", ch)
        if _ASCII_ALNUM_RE.match(normalized):
            return (normalized, "Fullwidth")

    if 0x1D400 <= code <= 0x1D7FF:
        normalized = unicodedata.normalize("NFKC", ch)
        if _ASCII_ALNUM_RE.match(normalized):
            return (normalized, "Mathematical")

    return None


def _sanitize_snippet(text: str, max_len: int = MAX_SNIPPET_LENGTH) -> str:
    """Make invisible/Bidi chars explicit as [U+XXXX] and bound snippet length safely."""
    parts: list[str] = []
    for ch in text:
        if ch in _ALL_SPECIAL_FORMAT_CHARS:
            parts.append(f"[{format_codepoint(ch)}]")
        elif ch in ("\r", "\n", "\t"):
            parts.append(" ")
        else:
            parts.append(ch)
    collapsed = re.sub(r" {2,}", " ", "".join(parts)).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


def _extract_context_snippet(text: str, start: int, end: int) -> str:
    """Extract a readable single-line snippet surrounding text[start:end]."""
    win_start = max(0, start - CONTEXT_RADIUS_CHARS)
    win_end = min(len(text), end + CONTEXT_RADIUS_CHARS)
    line_start = text.rfind("\n", max(0, win_start - 1), start)
    line_end = text.find("\n", end, win_end + 1)
    prefix = "..." if line_start == -1 and win_start > 0 else ""
    suffix = "..." if line_end == -1 and win_end < len(text) else ""
    if line_start != -1:
        win_start = line_start + 1
    if line_end != -1:
        win_end = line_end
    return _sanitize_snippet(prefix + text[win_start:win_end] + suffix)


def _span_key(text: str, bbox: tuple[float, float, float, float]) -> tuple[str, float, float, float, float]:
    x0, y0, x1, y1 = _normalize_bbox(bbox)
    return (text.strip(), round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1))


def _bboxes_overlap(
    bbox_a: tuple[float, float, float, float],
    bbox_b: tuple[float, float, float, float],
) -> bool:
    ax0, ay0, ax1, ay1 = _normalize_bbox(bbox_a)
    bx0, by0, bx1, by1 = _normalize_bbox(bbox_b)
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(1e-6, (ax1 - ax0) * (ay1 - ay0))
    area_b = max(1e-6, (bx1 - bx0) * (by1 - by0))
    return inter / min(area_a, area_b) >= 0.5


def _collect_page_spans(
    fitz_page: pymupdf.Page,
    extracted_page: ExtractedPage,
    page_rect: tuple[float, float, float, float],
) -> list[TextSpan]:
    """Combine extracted spans with any off-page (or missing digital) spans from fitz_page."""
    spans: list[TextSpan] = list(extracted_page.spans)
    seen = {_span_key(s.text, s.bbox) for s in spans if s.text.strip()}

    # If the page was OCR'd, avoid injecting underlying image/OCR layer spans unless off-page.
    include_on_page_fallback = (
        len(spans) == 0 and extracted_page.extraction_method != ExtractionMethod.OCR
    )

    try:
        raw_dict = fitz_page.get_text(
            "dict",
            sort=True,
            flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
            clip=pymupdf.INFINITE_RECT(),
        )
    except Exception:
        return spans

    for block in raw_dict.get("blocks", ()):
        if block.get("type", 0) != 0:
            continue
        for line in block.get("lines", ()):
            for raw_span in line.get("spans", ()):
                text = str(raw_span.get("text", ""))
                if not text.strip():
                    continue
                raw_bbox = raw_span.get("bbox")
                if not raw_bbox or len(raw_bbox) != 4:
                    continue
                bbox = (
                    float(raw_bbox[0]),
                    float(raw_bbox[1]),
                    float(raw_bbox[2]),
                    float(raw_bbox[3]),
                )
                is_off = is_bbox_off_page(bbox, page_rect)
                if not is_off and not include_on_page_fallback:
                    continue
                key = _span_key(text, bbox)
                if key in seen:
                    continue
                seen.add(key)
                color_val = int(raw_span.get("color", 0)) & 0xFFFFFF
                size_val = max(0.0, float(raw_span.get("size", 0.0)))
                spans.append(
                    TextSpan(
                        text=text,
                        bbox=bbox,
                        size=size_val,
                        color=color_val,
                        font=str(raw_span.get("font", "")),
                        flags=int(raw_span.get("flags", 0)),
                        render_mode=None,
                    )
                )
    return spans


def _sample_region_luminance(
    pix: pymupdf.Pixmap,
    page_rect: pymupdf.Rect,
    scale: float,
    bbox: tuple[float, float, float, float],
    budget: WorkBudget,
) -> float | None:
    """Compute mean grayscale luminance (0..255) under bbox from a rendered page pixmap."""
    if pix.width <= 0 or pix.height <= 0 or scale <= 0.0:
        return None

    x0, y0, x1, y1 = _normalize_bbox(bbox)
    ix0 = max(x0, float(page_rect.x0))
    iy0 = max(y0, float(page_rect.y0))
    ix1 = min(x1, float(page_rect.x1))
    iy1 = min(y1, float(page_rect.y1))
    if ix1 <= ix0 or iy1 <= iy0:
        return None

    px0 = max(0, min(pix.width - 1, int(math.floor((ix0 - float(page_rect.x0)) * scale))))
    py0 = max(0, min(pix.height - 1, int(math.floor((iy0 - float(page_rect.y0)) * scale))))
    px1 = max(px0 + 1, min(pix.width, int(math.ceil((ix1 - float(page_rect.x0)) * scale))))
    py1 = max(py0 + 1, min(pix.height, int(math.ceil((iy1 - float(page_rect.y0)) * scale))))

    if not budget.consume((px1 - px0) * (py1 - py0)):
        return None
    mv = pix.samples_mv
    stride = pix.stride
    total = 0
    count = 0
    for row_y in range(py0, py1):
        row_offset = row_y * stride
        row_slice = mv[row_offset + px0 : row_offset + px1]
        total += sum(row_slice)
        count += len(row_slice)
    if count == 0:
        return None
    return total / count


def _collect_invisible_trace_spans(
    fitz_page: pymupdf.Page,
    budget: WorkBudget,
) -> list[tuple[str, tuple[float, float, float, float], str]]:
    """Extract invisible (Tr=3 or zero-opacity) text runs directly from PyMuPDF texttrace."""
    if not budget.consume(1):
        return []
    if not hasattr(fitz_page, "get_texttrace"):
        budget.incomplete = True
        return []
    try:
        traces = fitz_page.get_texttrace()
    except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
        budget.incomplete = True
        return []

    visible_bboxes: list[tuple[float, float, float, float]] = []
    tr3_entries: list[tuple[str, tuple[float, float, float, float]]] = []
    zero_opacity_entries: list[tuple[str, tuple[float, float, float, float]]] = []

    for trace in traces:
        chars = trace.get("chars")
        if not budget.consume(1 + len(chars or ())):
            break
        if not chars:
            continue
        text = "".join(chr(int(ch[0])) for ch in chars if isinstance(ch[0], int) and 0 <= ch[0] <= 0x10FFFF)
        if not text.strip():
            continue
        raw_bbox = trace.get("bbox")
        if not raw_bbox or len(raw_bbox) != 4:
            continue
        bbox = (
            float(raw_bbox[0]),
            float(raw_bbox[1]),
            float(raw_bbox[2]),
            float(raw_bbox[3]),
        )
        trace_type = trace.get("type")
        opacity = trace.get("opacity")
        opacity_val = 1.0 if opacity is None else float(opacity)

        if trace_type == 3:
            tr3_entries.append((text, bbox))
        elif trace_type in (0, 1):
            if opacity_val <= INVISIBLE_OPACITY_THRESHOLD:
                zero_opacity_entries.append((text, bbox))
            else:
                visible_bboxes.append(bbox)

    results: list[tuple[str, tuple[float, float, float, float], str]] = []
    for text, bbox in tr3_entries:
        results.append((text, bbox, "Tr 3"))

    for text, bbox in zero_opacity_entries:
        for vis_bbox in visible_bboxes:
            if not budget.consume(1):
                return results
            if _bboxes_overlap(bbox, vis_bbox):
                break
        else:
            results.append((text, bbox, "opacity 0%"))

    return results


def _cluster_local_slice(text: str, start: int, end: int) -> str:
    window_start = max(0, start - 6)
    window_end = min(len(text), end + 6)
    line_start = text.rfind("\n", window_start, start) + 1
    line_end = text.find("\n", end, window_end)
    if line_end == -1:
        line_end = window_end
    return text[max(line_start, window_start) : line_end]


def _find_span_bbox_for_cluster(
    spans: list[TextSpan],
    target_chars: set[str],
    cluster_slice: str,
    budget: WorkBudget,
) -> tuple[float, float, float, float] | None:
    if cluster_slice:
        for span in spans:
            if not budget.consume(1 + len(span.text) + len(cluster_slice)):
                return None
            if cluster_slice in span.text:
                return _round_bbox(span.bbox)
    for span in spans:
        if not budget.consume(1 + len(target_chars) * len(span.text)):
            return None
        if any(ch in span.text for ch in target_chars):
            return _round_bbox(span.bbox)
    return None


def _cluster_positions(
    text: str,
    positions: list[int],
    max_gap: int = CLUSTER_GAP_CHARS,
) -> list[list[int]]:
    if not positions:
        return []
    clusters: list[list[int]] = [[positions[0]]]
    for pos in positions[1:]:
        prev = clusters[-1][-1]
        if (pos - prev <= max_gap) and ("\n" not in text[prev:pos]):
            clusters[-1].append(pos)
        else:
            clusters.append([pos])
    return clusters


def _scan_special_unicode(
    text: str,
    target_chars: frozenset[str],
    *,
    anomaly_type: AnomalyType,
    risk_level: RiskLevel,
    spans: list[TextSpan],
    page_num: int | None,
    document_side: DocumentSide,
    budget: WorkBudget,
) -> list[dict[str, object]]:
    """Scan page text for Bidi override or invisible Unicode characters, clustered cleanly."""
    if not text or not budget.consume(len(text)):
        return []
    positions = [idx for idx, ch in enumerate(text) if ch in target_chars]
    if not positions or not budget.consume(len(text) + len(positions)):
        return []

    findings: list[dict[str, object]] = []
    for cluster in _cluster_positions(text, positions):
        if budget.incomplete or len(findings) >= MAX_ANOMALIES_PER_CATEGORY_PER_PAGE:
            break
        start = cluster[0]
        end = cluster[-1] + 1
        if not budget.consume(2 * (end - start + 2 * CONTEXT_RADIUS_CHARS)):
            break
        seen_cps: list[str] = []
        found_chars: set[str] = set()
        for idx in cluster:
            ch = text[idx]
            found_chars.add(ch)
            cp = format_codepoint(ch)
            if cp not in seen_cps:
                seen_cps.append(cp)

        count = len(cluster)
        cp_summary = ", ".join(seen_cps[:8])
        if len(seen_cps) > 8:
            cp_summary += f" (+{len(seen_cps) - 8} mã khác)"

        if anomaly_type == AnomalyType.BIDI_OVERRIDE:
            description = (
                f"Phát hiện {count} ký tự điều khiển đảo chiều Bidi ({cp_summary}) "
                "có thể đánh lừa hiển thị số tiền hoặc nội dung điều khoản."
            )
        else:
            description = (
                f"Phát hiện {count} ký tự Unicode vô hình / zero-width ({cp_summary}) "
                "được chèn ẩn trong văn bản."
            )

        local_slice = _cluster_local_slice(text, start, end)
        findings.append(
            {
                "document_side": document_side,
                "page_num": page_num,
                "anomaly_type": anomaly_type,
                "risk_level": risk_level,
                "description": description,
                "snippet": _extract_context_snippet(text, start, end),
                "codepoints": seen_cps,
                "bbox": _find_span_bbox_for_cluster(spans, found_chars, local_slice, budget),
            }
        )
    return findings


def _scan_homoglyphs(
    text: str,
    *,
    spans: list[TextSpan],
    page_num: int | None,
    document_side: DocumentSide,
    budget: WorkBudget,
) -> list[dict[str, object]]:
    """Detect mixed-script Cyrillic, Greek, Fullwidth, and Mathematical homoglyphs."""
    if not text or not budget.consume(len(text)):
        return []

    latin_letter_count = 0
    ascii_digit_count = 0
    non_confusable_cyrillic_or_greek = 0

    for ch in text:
        if _is_latin_letter(ch):
            latin_letter_count += 1
        elif _is_ascii_digit(ch):
            ascii_digit_count += 1
        elif _is_cyrillic_or_greek_letter(ch) and lookup_homoglyph(ch) is None:
            non_confusable_cyrillic_or_greek += 1

    has_latin_or_digit_context = (latin_letter_count + ascii_digit_count) > 0
    predominantly_latin = latin_letter_count > non_confusable_cyrillic_or_greek

    if not has_latin_or_digit_context or not budget.consume(2 * len(text)):
        return []

    hits: list[_HomoglyphHit] = []
    for match in _TOKEN_RE.finditer(text):
        token = match.group(0)
        token_start = match.start()

        token_has_latin_or_digit = False
        token_has_non_confusable_foreign = False
        token_confusables: list[_HomoglyphHit] = []

        for offset, ch in enumerate(token):
            if _is_latin_letter(ch) or _is_ascii_digit(ch):
                token_has_latin_or_digit = True
                continue
            confusable = lookup_homoglyph(ch)
            if confusable is not None:
                lookalike, script = confusable
                token_confusables.append(
                    _HomoglyphHit(
                        index=token_start + offset,
                        char=ch,
                        lookalike=lookalike,
                        script=script,
                    )
                )
            elif _is_cyrillic_or_greek_letter(ch):
                token_has_non_confusable_foreign = True

        if not token_confusables:
            continue

        for hit in token_confusables:
            if hit.script in ("Fullwidth", "Mathematical"):
                # Fullwidth/Mathematical lookalikes in a Latin/Vietnamese/digit document are suspicious.
                hits.append(hit)
            elif token_has_latin_or_digit:
                # Confusable directly mixed inside a Latin/Vietnamese/numeric token.
                hits.append(hit)
            elif predominantly_latin and not token_has_non_confusable_foreign:
                # Pure-confusable token (e.g. Cyrillic "аео" or Greek "Α") in a Latin/Vietnamese doc.
                hits.append(hit)

    if not hits or not budget.consume(len(text) + 3 * len(hits)):
        return []

    hit_by_index = {hit.index: hit for hit in hits}
    positions = [hit.index for hit in hits]
    findings: list[dict[str, object]] = []

    for cluster in _cluster_positions(text, positions):
        if budget.incomplete or len(findings) >= MAX_ANOMALIES_PER_CATEGORY_PER_PAGE:
            break
        start = cluster[0]
        end = cluster[-1] + 1
        if not budget.consume(2 * (end - start + 2 * CONTEXT_RADIUS_CHARS)):
            break
        seen_cps: list[str] = []
        detail_parts: list[str] = []
        seen_chars: set[str] = set()

        for idx in cluster:
            hit = hit_by_index[idx]
            if hit.char not in seen_chars:
                seen_chars.add(hit.char)
                cp = format_codepoint(hit.char)
                seen_cps.append(cp)
                if len(detail_parts) < 8:
                    detail_parts.append(
                        f"'{hit.char}' ({cp}, {hit.script} -> giống '{hit.lookalike}')"
                    )

        detail_str = ", ".join(detail_parts)
        if len(seen_cps) > 8:
            detail_str += f" (+{len(seen_cps) - 8} ký tự khác)"

        description = (
            f"Phát hiện ký tự đồng hình (homoglyph) lẫn trong văn bản Latin/Việt: {detail_str}."
        )
        local_slice = _cluster_local_slice(text, start, end)
        findings.append(
            {
                "document_side": document_side,
                "page_num": page_num,
                "anomaly_type": AnomalyType.HOMOGLYPH_CHAR,
                "risk_level": RiskLevel.HIGH,
                "description": description,
                "snippet": _extract_context_snippet(text, start, end),
                "codepoints": seen_cps,
                "bbox": _find_span_bbox_for_cluster(spans, seen_chars, local_slice, budget),
            }
        )

    return findings


def sanitize_snippet(text: str, max_len: int = MAX_SNIPPET_LENGTH) -> str:
    """Make invisible/Bidi chars explicit as [U+XXXX] and bound snippet length safely."""
    return _sanitize_snippet(text, max_len=max_len)


def scan_text_unicode_anomalies(
    text: str,
    *,
    document_side: DocumentSide,
    page_num: int | None = 1,
    spans: list[TextSpan] | None = None,
    budget: WorkBudget | None = None,
) -> list[dict[str, object]]:
    """Run Bidi override, invisible Unicode, and homoglyph scans on extracted text."""
    if document_side not in ("original", "modified"):
        raise ValueError(f"Invalid document_side: {document_side!r}")
    if page_num is not None and page_num < 1:
        raise ValueError(f"Invalid page_num: {page_num!r}")
    if not text:
        return []

    effective_spans = spans if spans is not None else []
    effective_budget = budget if budget is not None else WorkBudget(HIDDEN_PAGE_WORK_LIMIT)

    findings: list[dict[str, object]] = []
    findings.extend(
        _scan_special_unicode(
            text,
            BIDI_OVERRIDE_CHARS,
            anomaly_type=AnomalyType.BIDI_OVERRIDE,
            risk_level=RiskLevel.CRITICAL,
            spans=effective_spans,
            page_num=page_num,
            document_side=document_side,
            budget=effective_budget,
        )
    )
    findings.extend(
        _scan_special_unicode(
            text,
            INVISIBLE_UNICODE_CHARS,
            anomaly_type=AnomalyType.INVISIBLE_UNICODE,
            risk_level=RiskLevel.HIGH,
            spans=effective_spans,
            page_num=page_num,
            document_side=document_side,
            budget=effective_budget,
        )
    )
    findings.extend(
        _scan_homoglyphs(
            text,
            spans=effective_spans,
            page_num=page_num,
            document_side=document_side,
            budget=effective_budget,
        )
    )
    return findings


def detect_anomalies(
    data: bytes,
    extracted: ExtractedDocument,
    document_side: DocumentSide,
    *,
    _task_budget: WorkBudget | None = None,
) -> list[HiddenTextAnomaly]:
    """Inspect a PDF document for hidden text, invisible layers, and Unicode deception.

    Checks:
      1. White / near-white text over light rendered backgrounds (CRITICAL), while
         ignoring legitimate white text rendered on dark headers/backgrounds.
      2. Microscopic / tiny font spans (<2pt HIGH, 2..4pt MEDIUM).
      3. Off-page / clipped text spans lying completely outside page bounds (HIGH).
      4. Invisible render mode (Tr 3 / 0% opacity) on non-OCR digital pages (HIGH).
      5. Bidi override / isolate characters (CRITICAL) and zero-width / invisible Unicode (HIGH).
      6. Mixed-script Cyrillic, Greek, Fullwidth, and Mathematical homoglyphs (HIGH).
    """
    if document_side not in ("original", "modified"):
        raise ValueError(f"Invalid document_side: {document_side!r}")

    doc = open_pdf_safely(data, filename=extracted.filename)
    task_budget = _task_budget or WorkBudget(HIDDEN_TASK_WORK_LIMIT)
    raw_findings: list[dict[str, object]] = []
    try:
        for extracted_page in extracted.pages:
            page_num = extracted_page.page_num
            if page_num < 1 or page_num > doc.page_count:
                continue

            fitz_page = doc[page_num - 1]
            page_budget = WorkBudget(HIDDEN_PAGE_WORK_LIMIT, task_budget)
            page_rect_obj = fitz_page.rect
            page_rect = (
                float(page_rect_obj.x0),
                float(page_rect_obj.y0),
                float(page_rect_obj.x1),
                float(page_rect_obj.y1),
            )

            spans = _collect_page_spans(fitz_page, extracted_page, page_rect)
            is_ocr_page = extracted_page.extraction_method == ExtractionMethod.OCR

            # Lazy 72 DPI grayscale rasterization ONLY if a candidate near-white on-page span exists.
            gray_pix: pymupdf.Pixmap | None = None
            render_scale: float = 1.0

            white_count = 0
            tiny_count = 0
            off_page_count = 0
            invisible_render_count = 0
            reported_invisible_entries: list[tuple[str, tuple[float, float, float, float]]] = []

            for span in spans:
                stripped = span.text.strip()
                if not stripped:
                    continue

                rounded_bbox = _round_bbox(span.bbox)
                off_page = is_bbox_off_page(span.bbox, page_rect)

                # 1. White / camouflaged text on light background
                if (
                    not off_page
                    and not (is_ocr_page and span.render_mode == 3)
                    and is_near_white_color(span.color)
                    and white_count < MAX_ANOMALIES_PER_CATEGORY_PER_PAGE
                    and not page_budget.incomplete
                ):
                    if gray_pix is None:
                        render_scale = compute_render_scale(
                            BG_SAMPLE_DPI,
                            float(page_rect_obj.width),
                            float(page_rect_obj.height),
                        )
                        gray_pix = fitz_page.get_pixmap(
                            matrix=pymupdf.Matrix(render_scale, render_scale),
                            colorspace=pymupdf.csGRAY,
                            alpha=False,
                        )
                    mean_lum = _sample_region_luminance(
                        gray_pix, page_rect_obj, render_scale, span.bbox, page_budget
                    )
                    if mean_lum is not None and mean_lum >= LIGHT_BG_LUMINANCE_THRESHOLD:
                        white_count += 1
                        raw_findings.append(
                            {
                                "document_side": document_side,
                                "page_num": page_num,
                                "anomaly_type": AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT,
                                "risk_level": RiskLevel.CRITICAL,
                                "description": (
                                    f"Phát hiện chữ màu trắng/gần trắng (#{span.color:06X}) "
                                    f"trên nền sáng (độ sáng trung bình {mean_lum:.0f}/255)."
                                ),
                                "snippet": _sanitize_snippet(stripped),
                                "codepoints": [],
                                "bbox": rounded_bbox,
                            }
                        )

                # 2. Microscopic / tiny font (<4.0pt; HIGH if <2.0pt else MEDIUM)
                if (
                    0.0 < span.size < TINY_FONT_MEDIUM_PT
                    and tiny_count < MAX_ANOMALIES_PER_CATEGORY_PER_PAGE
                ):
                    tiny_count += 1
                    risk = (
                        RiskLevel.HIGH
                        if span.size < TINY_FONT_HIGH_PT
                        else RiskLevel.MEDIUM
                    )
                    raw_findings.append(
                        {
                            "document_side": document_side,
                            "page_num": page_num,
                            "anomaly_type": AnomalyType.TINY_FONT_TEXT,
                            "risk_level": risk,
                            "description": (
                                f"Phát hiện văn bản cỡ chữ siêu nhỏ ({span.size:.2f} pt < 4.0 pt), "
                                "khó quan sát bằng mắt thường."
                            ),
                            "snippet": _sanitize_snippet(stripped),
                            "codepoints": [],
                            "bbox": rounded_bbox,
                        }
                    )

                # 3. Off-page / clipped text completely outside page bounds
                if off_page and off_page_count < MAX_ANOMALIES_PER_CATEGORY_PER_PAGE:
                    off_page_count += 1
                    raw_findings.append(
                        {
                            "document_side": document_side,
                            "page_num": page_num,
                            "anomaly_type": AnomalyType.OFF_PAGE_TEXT,
                            "risk_level": RiskLevel.HIGH,
                            "description": (
                                "Phát hiện văn bản nằm hoàn toàn ngoài khung trang PDF "
                                f"(bbox={rounded_bbox}, trang={page_rect[2]:.0f}x{page_rect[3]:.0f} pt)."
                            ),
                            "snippet": _sanitize_snippet(stripped),
                            "codepoints": [],
                            "bbox": rounded_bbox,
                        }
                    )

                # 4a. Invisible render mode from extracted span metadata (non-OCR pages only)
                if (
                    not is_ocr_page
                    and span.render_mode == 3
                    and invisible_render_count < MAX_ANOMALIES_PER_CATEGORY_PER_PAGE
                ):
                    invisible_render_count += 1
                    reported_invisible_entries.append((stripped, rounded_bbox))
                    raw_findings.append(
                        {
                            "document_side": document_side,
                            "page_num": page_num,
                            "anomaly_type": AnomalyType.INVISIBLE_RENDER_MODE,
                            "risk_level": RiskLevel.HIGH,
                            "description": (
                                "Phát hiện lớp văn bản ẩn sử dụng chế độ hiển thị vô hình "
                                "(render mode Tr 3) trên trang PDF văn bản số."
                            ),
                            "snippet": _sanitize_snippet(stripped),
                            "codepoints": [],
                            "bbox": rounded_bbox,
                        }
                    )

            # Release pixmap explicitly before moving on.
            gray_pix = None

            # 4b. Invisible render mode directly via PyMuPDF texttrace (catches Tr=3 / 0% opacity
            # even if upstream extractor did not populate span.render_mode).
            if (
                not is_ocr_page and not page_budget.incomplete
                and invisible_render_count < MAX_ANOMALIES_PER_CATEGORY_PER_PAGE
            ):
                for trace_text, trace_bbox, mode_label in _collect_invisible_trace_spans(fitz_page, page_budget):
                    if invisible_render_count >= MAX_ANOMALIES_PER_CATEGORY_PER_PAGE:
                        break
                    stripped_trace = trace_text.strip()
                    if not stripped_trace:
                        continue
                    if reported_invisible_entries and not page_budget.consume(len(reported_invisible_entries)):
                        break
                    rounded_trace_bbox = _round_bbox(trace_bbox)
                    is_duplicate = any(
                        (
                            prev_text == stripped_trace
                            or _bboxes_overlap(prev_bbox, rounded_trace_bbox)
                        )
                        for prev_text, prev_bbox in reported_invisible_entries
                    )
                    if is_duplicate:
                        continue
                    invisible_render_count += 1
                    reported_invisible_entries.append((stripped_trace, rounded_trace_bbox))
                    raw_findings.append(
                        {
                            "document_side": document_side,
                            "page_num": page_num,
                            "anomaly_type": AnomalyType.INVISIBLE_RENDER_MODE,
                            "risk_level": RiskLevel.HIGH,
                            "description": (
                                "Phát hiện lớp văn bản ẩn sử dụng chế độ hiển thị vô hình "
                                f"({mode_label}) trên trang PDF văn bản số."
                            ),
                            "snippet": _sanitize_snippet(stripped_trace),
                            "codepoints": [],
                            "bbox": rounded_trace_bbox,
                        }
                    )

            # 5 & 6. Unicode deception checks on page raw_text (fallback to span text if raw_text empty).
            scan_text = extracted_page.raw_text
            if not scan_text and spans and page_budget.consume(sum(1 + len(span.text) for span in spans)):
                scan_text = "\n".join(s.text for s in spans)

            raw_findings.extend(
                scan_text_unicode_anomalies(
                    scan_text,
                    document_side=document_side,
                    page_num=page_num,
                    spans=spans,
                    budget=page_budget,
                )
            )
            if page_budget.incomplete:
                extracted.hidden_text_incomplete = True
                extracted_page.warnings.append(f"Page {page_num}: hidden-text inspection incomplete.")
    finally:
        doc.close()

    return [
        HiddenTextAnomaly(id=f"anom-{idx:04d}", **finding)
        for idx, finding in enumerate(raw_findings, start=1)
    ]


__all__ = [
    "BG_SAMPLE_DPI",
    "BIDI_OVERRIDE_CHARS",
    "CYRILLIC_CONFUSABLES",
    "GREEK_CONFUSABLES",
    "INVISIBLE_UNICODE_CHARS",
    "LIGHT_BG_LUMINANCE_THRESHOLD",
    "OFF_PAGE_TOLERANCE_PT",
    "TINY_FONT_HIGH_PT",
    "TINY_FONT_MEDIUM_PT",
    "WHITE_RGB_THRESHOLD",
    "detect_anomalies",
    "format_codepoint",
    "is_bbox_off_page",
    "is_near_white_color",
    "lookup_homoglyph",
    "sanitize_snippet",
    "scan_text_unicode_anomalies",
]
