"""Generate and verify seeded PDF mutations inside the caller's PdfWorker."""

import random
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from hashlib import sha256

import pymupdf

from pdf_checker.hidden_text import LIGHT_BG_LUMINANCE_THRESHOLD
from pdf_checker.models import AnomalyType, RiskLevel, WorkBudget
from pdf_checker.risk_analyzer import _NEGATION_EXCLUSION_RE
from pdf_checker.security import (
    MAX_CHARS_PER_PAGE, MAX_FILE_SIZE_BYTES, MAX_PAGES, PdfSecurityError, open_pdf_safely,
)

_NUMBER = r"(?:[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3}){1,6}|[0-9]{1,24}(?:[.,][0-9]{1,24}){0,12})"
_SPACE = r"[ \t\u00a0\u202f]*"
_CURRENCY = r"(?:VNĐ|VND|USD|EUR|GBP|đồng)"
_MONEY_ANCHOR_UNITS = ("vnđ", "vnd", "usd", "eur", "gbp", "đồng")
_MONEY_ANCHOR_SYMBOLS = "₫$€£¥"
_PATTERN_TEXT = {
    "money": rf"(?<![\w.,/+-]){_NUMBER}(?={_SPACE}(?:{_CURRENCY}(?!\w)|[₫$€£¥]))"
             rf"|(?<=[₫$€£¥]){_SPACE}{_NUMBER}(?![\w.,/])",
    "date": r"(?<![\w/])(?:[0-9]{1,2}([/.-])[0-9]{1,2}\1[0-9]{4}|"
            r"[0-9]{4}([/.-])[0-9]{1,2}\2[0-9]{1,2})(?![\w/])",
    "percent": rf"(?<![\w.,/+-]){_NUMBER}(?={_SPACE}%)",
    "negation": r"(?<!\w)kh(?:ô|o\u0302)ng(?!\w|\u0302)",
    "party_role": r"(?<!\w)b(?:ê|e\u0302)n[ \t\u00a0\u202f]+[AB](?!\w)",
}
_PATTERNS = {kind: re.compile(pattern, re.IGNORECASE) for kind, pattern in _PATTERN_TEXT.items()}
_NEGATION_EXCLUSIONS = re.compile(_NEGATION_EXCLUSION_RE.pattern, re.IGNORECASE)
_EXPECTED = {
    "money": ("FINANCIAL_OR_PERCENT_CHANGED", RiskLevel.CRITICAL),
    "date": ("NUMBER_OR_DATE_CHANGED", RiskLevel.HIGH),
    "percent": ("FINANCIAL_OR_PERCENT_CHANGED", RiskLevel.CRITICAL),
    "negation": ("NEGATION_FLIP", RiskLevel.CRITICAL),
    "party_role": ("PARTY_ROLE_SWAP", RiskLevel.CRITICAL),
    "white_text": (AnomalyType.WHITE_OR_CAMOUFLAGED_TEXT.value, RiskLevel.CRITICAL),
    "tiny_text": (AnomalyType.TINY_FONT_TEXT.value, RiskLevel.MEDIUM),
}
_TEXT_FLAGS = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
_NO_SAFE_GLYPHS = "Tìm thấy mẫu nhưng không có vùng glyph an toàn."


@dataclass(frozen=True)
class Mutation:
    """Evidence for one case, with the edited glyphs and an unrotated PDF bbox."""

    id: str
    kind: str
    expected_code: str
    expected_risk: RiskLevel
    page_num: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    before: str = ""
    after: str = ""
    context_before: str = ""
    context_after: str = ""
    skip_reason: str | None = None


@dataclass(frozen=True)
class MutationResult:
    pdf_bytes: bytes
    mutations: tuple[Mutation, ...]


@dataclass(frozen=True)
class _Edit:
    mutation: Mutation
    rect: pymupdf.Rect
    origin: tuple[float, float]
    size: float
    color: tuple[float, float, float]
    scale: float = 1


def _lines(page):
    lines = [
        line for block in page.get_text("rawdict", flags=_TEXT_FLAGS)["blocks"]
        for line in block.get("lines", ())
    ]
    if sum(len(span["chars"]) for line in lines for span in line["spans"]) > MAX_CHARS_PER_PAGE:
        raise PdfSecurityError("PDF page exceeds the text limit.", "TEXT_LIMIT_EXCEEDED", 413)
    return lines


def _glyphs(lines):
    return [char for line in lines for span in line["spans"] for char in span["chars"]]


def _valid_date(text: str) -> bool:
    first, middle, last = re.split(r"[/.-]", text)
    year, day = (first, last) if len(first) == 4 else (last, first)
    try:
        date(int(year), int(middle), int(day))
    except ValueError:
        return False
    return True


def _replacements(kind, match):
    value = match.group().lstrip()
    offset = len(match.group()) - len(value)
    if len(value) > 24:
        return
    if kind == "negation":
        yield 0, len(value), ""
    elif kind == "party_role":
        yield len(value) - 1, len(value), {"A": "B", "B": "A", "a": "b", "b": "a"}[value[-1]]
    else:
        indices = range(len(value))
        if kind == "date":
            if not _valid_date(value):
                return
            first, _, last = re.split(r"[/.-]", value)
            indices = range(len(value) - len(last), len(value)) if len(first) == 4 else range(len(first))
        for index in indices:
            if value[index] not in "0123456789":
                continue
            digits = "123456789" if kind != "date" and index == 0 and value[1:2].isdigit() else "0123456789"
            for digit in digits:
                if digit == value[index]:
                    continue
                if kind != "date" or _valid_date(value[:index] + digit + value[index + 1:]):
                    yield index + offset, index + offset + 1, digit


def _mask_match(match: re.Match[str]) -> str:
    return " " * (match.end() - match.start())


def _has_candidate_anchor(kind: str, text: str, lowered: str) -> bool:
    if kind == "money":
        return any(symbol in text for symbol in _MONEY_ANCHOR_SYMBOLS) or any(
            unit in lowered for unit in _MONEY_ANCHOR_UNITS
        )
    if kind == "percent":
        return "%" in text
    if kind == "date":
        return "/" in text or "." in text or "-" in text
    if kind == "negation":
        return "kh" in lowered
    if kind == "party_role":
        return "bê" in lowered or "be\u0302" in lowered
    return True


def _text_edits(page, pending, lines, glyphs, protected, rng, budget: WorkBudget | None = None):
    bounds = page.rect * page.derotation_matrix
    budget = budget if budget is not None else WorkBudget(1_000_000)
    for line in lines:
        if line["dir"] != (1.0, 0.0):
            continue
        spans = [span for span in line["spans"] for _ in span["chars"]]
        chars = [char for span in line["spans"] for char in span["chars"]]
        if not chars:
            continue
        text = "".join(char["c"] for char in chars)
        lowered = text.casefold()
        line_edits = []
        for kind in tuple(pending):
            if kind not in _PATTERNS:
                continue
            if not _has_candidate_anchor(kind, text, lowered):
                continue
            search_text = text
            if kind == "negation":
                if not budget.consume(len(text)):
                    break
                search_text = _NEGATION_EXCLUSIONS.sub(_mask_match, text)
            if not budget.consume(len(search_text)):
                break
            matches = list(_PATTERNS[kind].finditer(search_text))
            if matches and not budget.consume(len(matches)):
                break
            rng.shuffle(matches)
            for match in matches:
                options = list(_replacements(kind, match))
                if not options:
                    continue
                if pending[kind].skip_reason != _NO_SAFE_GLYPHS:
                    pending[kind] = replace(pending[kind], skip_reason=_NO_SAFE_GLYPHS)
                rng.shuffle(options)
                checked = set()
                for start, end, after in options:
                    start, end = start + match.start(), end + match.start()
                    if (start, end) in checked:
                        continue
                    # The Helvetica digits have equal advances, so test geometry once per slot.
                    checked.add((start, end))
                    if not budget.consume(len(glyphs) + len(protected)):
                        break
                    target, span = chars[start:end], spans[start]
                    if span.get("alpha", 255) == 0 or any(char.get("synthetic") for char in target):
                        continue
                    rect = pymupdf.Rect(target[0]["bbox"]) | pymupdf.Rect(target[-1]["bbox"])
                    core = rect + (0.05, 0.05, -0.05, -0.05)
                    if core.is_empty or not bounds.contains(rect) or any(rect.intersects(r) for r in protected):
                        continue
                    origin, size = target[0]["origin"], span["size"]
                    width = pymupdf.get_text_length(after, fontsize=size)
                    scale = (rect.x1 - origin[0]) / width if width else 1
                    if not 0.75 <= scale <= 1.4 or (after and size < 4):
                        continue
                    target_ids = {id(char) for char in target}
                    if any(id(char) not in target_ids and core.intersects(pymupdf.Rect(char["bbox"]))
                           for char in glyphs):
                        continue
                    mutation = replace(
                        pending.pop(kind), page_num=page.number + 1, bbox=tuple(rect),
                        before=text[start:end], after=after, skip_reason=None,
                    )
                    color = tuple(channel / 255 for channel in pymupdf.sRGB_to_rgb(span["color"]))
                    protected.append(rect)
                    line_edits.append((start, end, _Edit(mutation, core, origin, size, color, scale)))
                    break
                if kind not in pending or budget.incomplete:
                    break
            if budget.incomplete:
                break
        line_edits.sort(key=lambda item: item[0])
        for index, (start, end, edit) in enumerate(line_edits):
            # Ground truth for a glyph cannot use a neighbouring mutation as context.
            previous_end = line_edits[index - 1][1] if index else 0
            next_start = line_edits[index + 1][0] if index + 1 < len(line_edits) else len(text)
            left = text[max(previous_end, start - 32):start]
            right = text[end:min(next_start, end + 32)]
            yield replace(edit, mutation=replace(
                edit.mutation, context_before=left + edit.mutation.before + right,
                context_after=left + edit.mutation.after + right,
            ))
        if budget.incomplete:
            return


def _hidden_edit(page, mutation, marker, occupied, rng):
    size = 10 if mutation.kind == "white_text" else 2
    width, height = pymupdf.get_text_length(marker, fontsize=size), 1.4 * size
    bounds = (page.rect * page.derotation_matrix) + (8, 8, -8, -8)
    if bounds.width < width + 2 or bounds.height < height + 2:
        return None
    positions = [(x / 3, y / 7) for y in range(8) for x in range(4)]
    rng.shuffle(positions)
    display = None
    for x_fraction, y_fraction in positions:
        x = bounds.x0 + x_fraction * (bounds.width - width - 2)
        y = bounds.y0 + y_fraction * (bounds.height - height - 2)
        rect = pymupdf.Rect(x, y, x + width + 2, y + height + 2)
        if any(rect.intersects(other) for other in occupied):
            continue
        if display is None:
            display = page.get_displaylist()
        pixels = display.get_pixmap(clip=rect * page.rotation_matrix, colorspace=pymupdf.csGRAY).samples
        if not pixels:
            continue
        brightness = min(pixels)
        if max(pixels) - brightness > 2:
            continue
        if mutation.kind == "white_text" and brightness < LIGHT_BG_LUMINANCE_THRESHOLD:
            continue
        color = (1, 1, 1) if mutation.kind == "white_text" or brightness < 128 else (0, 0, 0)
        mutation = replace(mutation, page_num=page.number + 1, bbox=tuple(rect),
                           after=marker, context_after=marker, skip_reason=None)
        return _Edit(mutation, rect, (x + 1, y + 1 + 1.075 * size), size, color)
    return None


def _apply(page, edits):
    for edit in edits:
        if edit.mutation.before:
            page.add_redact_annot(edit.rect, fill=False, cross_out=False)
    if any(edit.mutation.before for edit in edits):
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
    for edit in edits:
        if edit.mutation.after:
            origin = pymupdf.Point(edit.origin)
            page.insert_text(origin, edit.mutation.after, fontsize=edit.size, color=edit.color,
                             morph=(origin, pymupdf.Matrix(edit.scale, 1)))


def _verify(page, edits, expected):
    glyphs = _glyphs(_lines(page))
    actual = Counter(char["c"] for char in glyphs if not char["c"].isspace())
    if actual != +expected:
        raise ValueError(f"Glyph verification failed on page {page.number + 1}.")
    for edit in edits:
        rect = pymupdf.Rect(edit.mutation.bbox)
        row = sorted(
            (char["origin"][0], char["c"]) for char in glyphs if not char["c"].isspace()
            and rect.x0 - 0.01 <= char["origin"][0] < rect.x1 - 0.01
            and abs(char["origin"][1] - edit.origin[1]) < 0.01
        )
        if "".join(char for _, char in row) != edit.mutation.after:
            raise ValueError(f"Position verification failed for {edit.mutation.id}.")


def _plan_page(page, pending, fingerprint, rng):
    lines = _lines(page)
    glyphs = _glyphs(lines)
    rng.shuffle(lines)
    log = page.get_bboxlog()
    annots = list(page.annots())
    protected = [annot.rect for annot in annots]
    protected.extend(widget.rect for widget in page.widgets())
    protected.extend(link["from"] for link in page.get_links())
    protected.extend(pymupdf.Rect(bbox) for kind, bbox in log if kind == "ignore-text")
    edits = []
    # Applying redactions also commits any redaction annotations already in the source.
    if not any(annot.type[0] == pymupdf.PDF_ANNOT_REDACT for annot in annots):
        edits.extend(_text_edits(page, pending, lines, glyphs, protected, rng))
    occupied = protected + [pymupdf.Rect(bbox) for kind, bbox in log if kind != "fill-path"]
    for kind in ("white_text", "tiny_text"):
        if kind not in pending:
            continue
        marker = f"PDFCHECK_{kind.split('_')[0].upper()}_{fingerprint}"
        if edit := _hidden_edit(page, pending[kind], marker, occupied, rng):
            occupied.append(edit.rect)
            edits.append(edit)
            del pending[kind]
    return edits, glyphs


def generate_mutations(
    pdf_bytes: bytes, seed: int = 0, *, filename: str = "original.pdf",
    max_pages: int = MAX_PAGES, max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> MutationResult:
    """Return a combined variant and one ground-truth or skip record per kind."""
    skip_reasons = {
        "white_text": "Không tìm thấy vùng trống an toàn trên nền sáng.",
        "tiny_text": "Không tìm thấy vùng trống an toàn cho chữ 2 pt.",
    }
    pending = {
        kind: Mutation(kind, kind, *expected, skip_reason=skip_reasons.get(
            kind, "Không tìm thấy mẫu văn bản số phù hợp.",
        ))
        for kind, expected in _EXPECTED.items()
    }
    applied: dict[str, Mutation] = {}
    verification: dict[int, tuple[list[_Edit], Counter[str]]] = {}
    rng = random.Random(seed)
    try:
        with open_pdf_safely(pdf_bytes, max_pages, filename, max_bytes) as doc:
            fingerprint = sha256(pdf_bytes).hexdigest()[:16].upper()
            pages = list(range(doc.page_count))
            rng.shuffle(pages)
            for index in pages:
                if not pending:
                    break
                page = doc[index]
                edits, glyphs = _plan_page(page, pending, fingerprint, rng)
                if edits:
                    expected = Counter(char["c"] for char in glyphs if not char["c"].isspace())
                    for edit in edits:
                        expected.subtract(edit.mutation.before)
                        expected.update(edit.mutation.after)
                        applied[edit.mutation.kind] = edit.mutation
                    _apply(page, edits)
                    verification[index] = edits, expected
            output = doc.tobytes(deflate=True, no_new_id=True) if applied else pdf_bytes
        if applied:
            with open_pdf_safely(output, max_pages, "mutated.pdf", max_bytes) as doc:
                for index, (edits, expected) in verification.items():
                    _verify(doc[index], edits, expected)
    except (PdfSecurityError, MemoryError):
        raise
    except Exception as exc:
        raise PdfSecurityError("PDF mutation could not be generated or verified.", "PDF_MUTATION_ERROR", 500) from exc
    records = pending | applied
    return MutationResult(output, tuple(records[kind] for kind in _EXPECTED))
