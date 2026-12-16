"""Shared PyMuPDF/Pillow test PDF builders and contract fixtures for downstream test suites."""

from __future__ import annotations

import io
import os
import re
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from PIL import Image, ImageDraw, ImageFont

_WINDOWS_UNICODE_FONT_NAMES: tuple[str, ...] = (
    "segoeui.ttf",
    "tahoma.ttf",
    "calibri.ttf",
    "verdana.ttf",
    "arial.ttf",
    "times.ttf",
)
_WINDOWS_FONTS_DIR = (
    Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows") / "Fonts"
)

_FONT_PROBE_TEXT: str = "Hợp đồng A - B 100"
_FONT_PROBE_HIDDEN_TEXT: str = "\u200b\u202e\u0430\u0435\u043e"
_TOUNICODE_NBSP_RE = re.compile(rb"(?m)^(<[0-9a-fA-F]+>[ \t]+)<00[aA]0>([ \t]*\r?)$")
_TOUNICODE_SHY_RE = re.compile(rb"(?m)^(<[0-9a-fA-F]+>[ \t]+)<00[aA][dD]>([ \t]*\r?)$")

_UNICODE_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Geneva.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    *(str(_WINDOWS_FONTS_DIR / font_name) for font_name in _WINDOWS_UNICODE_FONT_NAMES),
)

SAMPLE_CONTRACT_ORIGINAL_PAGES: tuple[str, ...] = (
    "\n".join(
        [
            "HỢP ĐỒNG CUNG CẤP DỊCH VỤ SỐ 01/2026/HĐDV",
            "Bên A: Công ty TNHH Thương Mại Minh An - MST: 0108123456",
            "Bên B: Công ty Cổ Phần Giải Pháp Sao Việt - MST: 0312987654",
            "Điều 1. Giá trị hợp đồng và thanh toán",
            "Tổng giá trị hợp đồng là 500.000.000 VNĐ (đã bao gồm thuế VAT 10%).",
            "Bên A tạm ứng 30% giá trị hợp đồng trong vòng 15 ngày kể từ ngày ký.",
            "Thông tin chuyển khoản: STK 19034567890123 - Ngân hàng Techcombank.",
            "Điều 2. Phạt vi phạm và chấm dứt hợp đồng",
            "Mức phạt vi phạm nghĩa vụ là 8% giá trị phần nghĩa vụ bị vi phạm.",
            "Bên B không được đơn phương chấm dứt hợp đồng trước thời hạn 12 tháng.",
        ]
    ),
    "\n".join(
        [
            "Điều 3. Bảo mật thông tin và sở hữu trí tuệ",
            "Các bên cam kết bảo mật tuyệt đối mọi tài liệu kỹ thuật và thương mại.",
            "Điều 4. Giải quyết tranh chấp và luật áp dụng",
            "Mọi tranh chấp phát sinh sẽ được giải quyết tại Trọng tài Quốc tế Việt Nam.",
            "Hợp đồng có hiệu lực kể từ ngày 01/03/2026 đến ngày 01/03/2027.",
            "Đại diện Bên A                          Đại diện Bên B",
        ]
    ),
)

SAMPLE_SCANNED_CONTRACT_PAGES: tuple[str, ...] = (
    "\n".join(
        [
            "Hợp đồng dịch vụ số 01/2026",
            "Total contract value: 500,000,000 VND",
            "Payment term: within 15 days",
            "Penalty fee: 8% for late delivery",
        ]
    ),
)


def _iter_unicode_font_candidates() -> list[str]:
    """Return ordered candidate paths for system TrueType/TTC Unicode fonts."""
    candidates: list[str] = list(_UNICODE_FONT_CANDIDATES)
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if windir:
        runtime_fonts_dir = Path(windir) / "Fonts"
        for font_name in _WINDOWS_UNICODE_FONT_NAMES:
            font_path = str(runtime_fonts_dir / font_name)
            if font_path not in candidates:
                candidates.append(font_path)
    return candidates


def _patch_font_tounicode_collisions(doc: pymupdf.Document, font_xref: int) -> None:
    """Repair MuPDF ToUnicode reverse-cmap collisions (U+00A0->U+0020, U+00AD->U+002D)."""
    tounicode_key = doc.xref_get_key(font_xref, "ToUnicode")
    if tounicode_key[0] != "xref":
        return
    tounicode_xref = int(tounicode_key[1].split()[0])
    raw = doc.xref_stream(tounicode_xref)
    if not raw or b"begincmap" not in raw:
        return
    patched = _TOUNICODE_NBSP_RE.sub(rb"\1<0020>\2", raw)
    patched = _TOUNICODE_SHY_RE.sub(rb"\1<002d>\2", patched)
    if patched != raw:
        doc.update_stream(tounicode_xref, patched)


@lru_cache(maxsize=None)
def _font_preserves_probe_text(
    font_path: str,
    *,
    require_hidden_controls: bool = False,
    patch_collisions: bool = False,
) -> bool:
    """Verify a font round-trips Vietnamese, ASCII space, and ASCII hyphen cleanly in PyMuPDF."""
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595.0, height=842.0)
        font_xref = page.insert_font(fontname="probe", fontfile=font_path)
        if patch_collisions:
            _patch_font_tounicode_collisions(doc, font_xref)
        page.insert_text((50.0, 60.0), _FONT_PROBE_TEXT, fontname="probe", fontsize=11.0)
        if require_hidden_controls:
            page.insert_text((50.0, 80.0), _FONT_PROBE_HIDDEN_TEXT, fontname="probe", fontsize=11.0)
        extracted = page.get_text("text", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
    except Exception:
        return False
    finally:
        doc.close()

    if "\xa0" in extracted or "\u00ad" in extracted or _FONT_PROBE_TEXT not in extracted:
        return False
    if require_hidden_controls and not all(ch in extracted for ch in _FONT_PROBE_HIDDEN_TEXT):
        return False
    return True


def resolve_unicode_font_path() -> str | None:
    """Return the first system TrueType/TTC font that cleanly preserves Vietnamese and ASCII."""
    existing = [candidate for candidate in _iter_unicode_font_candidates() if Path(candidate).is_file()]
    for candidate in existing:
        if _font_preserves_probe_text(candidate, require_hidden_controls=True):
            return candidate
    for candidate in existing:
        if _font_preserves_probe_text(candidate, require_hidden_controls=False):
            return candidate
    return None


def _resolve_patchable_unicode_font_path() -> str | None:
    """Fallback for platforms where installed TTFs collide U+0020/U+00A0 or U+002D/U+00AD GIDs."""
    existing = [candidate for candidate in _iter_unicode_font_candidates() if Path(candidate).is_file()]
    for candidate in existing:
        if _font_preserves_probe_text(candidate, require_hidden_controls=True, patch_collisions=True):
            return candidate
    for candidate in existing:
        if _font_preserves_probe_text(candidate, require_hidden_controls=False, patch_collisions=True):
            return candidate
    return None


def _register_page_font(page: pymupdf.Page) -> str:
    """Register a Unicode font on the page when available, else fall back to Helvetica."""
    font_path = resolve_unicode_font_path()
    if font_path is not None:
        page.insert_font(fontname="testuni", fontfile=font_path)
        return "testuni"
    fallback_path = _resolve_patchable_unicode_font_path()
    if fallback_path is not None:
        font_xref = page.insert_font(fontname="testuni", fontfile=fallback_path)
        _patch_font_tounicode_collisions(page.parent, font_xref)
        return "testuni"
    return "helv"


def _load_pil_font(font_size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a Pillow TrueType font with Vietnamese/English glyphs, else default bitmap font."""
    font_path = resolve_unicode_font_path() or _resolve_patchable_unicode_font_path()
    if font_path is not None:
        try:
            return ImageFont.truetype(font_path, size=font_size)
        except OSError:
            pass
    return ImageFont.load_default()


def _normalize_page_lines(page_spec: str | Sequence[str]) -> list[str]:
    if isinstance(page_spec, str):
        return page_spec.splitlines() if page_spec else []
    return list(page_spec)


def _save_optional(data: bytes, dest: Path | None) -> bytes:
    if dest is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return data


def build_digital_pdf(
    pages: Sequence[str | Sequence[str]],
    *,
    page_width: float = 595.0,
    page_height: float = 842.0,
    fontsize: float = 11.0,
    margin_x: float = 50.0,
    margin_y: float = 60.0,
    line_height: float | None = None,
    text_color: tuple[float, float, float] = (0.0, 0.0, 0.0),
    dest: Path | None = None,
) -> bytes:
    """Build a multi-page digital PDF with exact Unicode/Vietnamese text extraction."""
    if not pages:
        raise ValueError("pages must contain at least one page entry")

    step_y = line_height if line_height is not None else fontsize * 1.6
    doc = pymupdf.open()
    try:
        for page_spec in pages:
            page = doc.new_page(width=page_width, height=page_height)
            fontname = _register_page_font(page)
            y = margin_y
            for line in _normalize_page_lines(page_spec):
                if line:
                    page.insert_text(
                        (margin_x, y),
                        line,
                        fontname=fontname,
                        fontsize=fontsize,
                        color=text_color,
                    )
                y += step_y
        data = doc.tobytes()
    finally:
        doc.close()

    return _save_optional(data, dest)


def build_scanned_pdf(
    pages: Sequence[str | Sequence[str]],
    *,
    img_width: int = 1240,
    img_height: int = 1754,
    page_width: float = 595.0,
    page_height: float = 842.0,
    font_size: int = 34,
    dest: Path | None = None,
) -> bytes:
    """Build an image-only (scanned) PDF rendered via Pillow with zero digital text layer."""
    if not pages:
        raise ValueError("pages must contain at least one page entry")

    pil_font = _load_pil_font(font_size)
    doc = pymupdf.open()
    try:
        for page_spec in pages:
            img = Image.new("RGB", (img_width, img_height), color=(255, 255, 255))
            draw = ImageDraw.Draw(img)
            y = 90
            line_step = int(font_size * 1.9)
            for line in _normalize_page_lines(page_spec):
                if line:
                    draw.text((80, y), line, fill=(0, 0, 0), font=pil_font)
                y += line_step

            buf = io.BytesIO()
            img.save(buf, format="PNG")
            img_bytes = buf.getvalue()

            page = doc.new_page(width=page_width, height=page_height)
            page.insert_image(page.rect, stream=img_bytes)
        data = doc.tobytes()
    finally:
        doc.close()

    return _save_optional(data, dest)


def build_hidden_text_pdf(
    *,
    visible_lines: Sequence[str] | None = None,
    white_on_white_text: str | None = None,
    white_on_dark_header_text: str | None = None,
    tiny_font_text: str | None = None,
    tiny_font_size: float = 1.5,
    off_page_text: str | None = None,
    invisible_render_text: str | None = None,
    invisible_unicode_text: str | None = None,
    bidi_override_text: str | None = None,
    homoglyph_text: str | None = None,
    dest: Path | None = None,
) -> bytes:
    """Build a single-page PDF containing optional forensic hidden-text/deception payloads."""
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595.0, height=842.0)
        fontname = _register_page_font(page)

        if white_on_dark_header_text:
            header_rect = pymupdf.Rect(40.0, 35.0, 555.0, 75.0)
            page.draw_rect(header_rect, color=(0.1, 0.15, 0.3), fill=(0.1, 0.15, 0.3))
            page.insert_text(
                (55.0, 60.0),
                white_on_dark_header_text,
                fontname=fontname,
                fontsize=12.0,
                color=(1.0, 1.0, 1.0),
            )

        y = 110.0
        for line in visible_lines or ("Điều 1. Nội dung hợp đồng chuẩn mực.",):
            page.insert_text(
                (50.0, y),
                line,
                fontname=fontname,
                fontsize=11.0,
                color=(0.0, 0.0, 0.0),
            )
            y += 20.0

        if invisible_unicode_text:
            page.insert_text(
                (50.0, y),
                invisible_unicode_text,
                fontname=fontname,
                fontsize=11.0,
                color=(0.0, 0.0, 0.0),
            )
            y += 20.0

        if bidi_override_text:
            page.insert_text(
                (50.0, y),
                bidi_override_text,
                fontname=fontname,
                fontsize=11.0,
                color=(0.0, 0.0, 0.0),
            )
            y += 20.0

        if homoglyph_text:
            page.insert_text(
                (50.0, y),
                homoglyph_text,
                fontname=fontname,
                fontsize=11.0,
                color=(0.0, 0.0, 0.0),
            )
            y += 20.0

        if white_on_white_text:
            page.insert_text(
                (50.0, 460.0),
                white_on_white_text,
                fontname=fontname,
                fontsize=11.0,
                color=(1.0, 1.0, 1.0),
            )

        if tiny_font_text:
            page.insert_text(
                (50.0, 500.0),
                tiny_font_text,
                fontname=fontname,
                fontsize=tiny_font_size,
                color=(0.0, 0.0, 0.0),
            )

        if off_page_text:
            page.insert_text(
                (750.0, 150.0),
                off_page_text,
                fontname=fontname,
                fontsize=11.0,
                color=(0.0, 0.0, 0.0),
            )

        if invisible_render_text:
            page.insert_text(
                (50.0, 540.0),
                invisible_render_text,
                fontname=fontname,
                fontsize=11.0,
                color=(0.0, 0.0, 0.0),
                render_mode=3,
            )

        data = doc.tobytes()
    finally:
        doc.close()

    return _save_optional(data, dest)


def build_stamp_overlay_pdf(
    base_pdf_bytes: bytes,
    *,
    page_index: int = 0,
    stamp_text: str = "DA KY / SIGNED",
    rect: tuple[float, float, float, float] = (360.0, 680.0, 540.0, 760.0),
    dest: Path | None = None,
) -> bytes:
    """Overlay a rasterized red signature/stamp image without altering the digital text layer."""
    stamp_img = Image.new("RGBA", (360, 160), (255, 255, 255, 0))
    draw = ImageDraw.Draw(stamp_img)
    draw.rectangle((6, 6, 353, 153), outline=(210, 28, 28, 255), width=6)
    draw.line((24, 115, 336, 115), fill=(210, 28, 28, 255), width=3)
    draw.text((40, 48), stamp_text, fill=(210, 28, 28, 255), font=_load_pil_font(28))

    buf = io.BytesIO()
    stamp_img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    doc = pymupdf.open(stream=base_pdf_bytes, filetype="pdf")
    try:
        page = doc[page_index]
        page.insert_image(pymupdf.Rect(*rect), stream=png_bytes, overlay=True)
        data = doc.tobytes()
    finally:
        doc.close()

    return _save_optional(data, dest)


def build_tampered_image_clause_pdf(
    base_pdf_bytes: bytes,
    *,
    page_index: int = 0,
    replacement_text: str = "Penalty fee: 50% (IMAGE OVERLAY)",
    rect: tuple[float, float, float, float] = (45.0, 200.0, 545.0, 255.0),
    dest: Path | None = None,
) -> bytes:
    """Paste an opaque white-backed image clause over an existing PDF page without editing text."""
    patch_img = Image.new("RGB", (1000, 110), color=(255, 255, 255))
    draw = ImageDraw.Draw(patch_img)
    draw.text((20, 30), replacement_text, fill=(0, 0, 0), font=_load_pil_font(30))

    buf = io.BytesIO()
    patch_img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    doc = pymupdf.open(stream=base_pdf_bytes, filetype="pdf")
    try:
        page = doc[page_index]
        page.insert_image(pymupdf.Rect(*rect), stream=png_bytes, overlay=True)
        data = doc.tobytes()
    finally:
        doc.close()

    return _save_optional(data, dest)


def build_encrypted_pdf(
    text: str = "Confidential Contract",
    *,
    user_pw: str = "secret123",
    owner_pw: str = "owner123",
    dest: Path | None = None,
) -> bytes:
    """Build an AES-256 password-protected PDF requiring a user password to open."""
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595.0, height=842.0)
        fontname = _register_page_font(page)
        page.insert_text((50.0, 72.0), text, fontname=fontname, fontsize=12.0)
        data = doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=user_pw,
            owner_pw=owner_pw,
        )
    finally:
        doc.close()

    return _save_optional(data, dest)


def build_oversized_page_pdf(
    *,
    page_width: float = 12_000.0,
    page_height: float = 12_000.0,
    text: str = "Pixel bomb page",
    dest: Path | None = None,
) -> bytes:
    """Build a valid PDF with extreme page dimensions for DPI clamping / OOM protection tests."""
    return build_digital_pdf(
        [text],
        page_width=page_width,
        page_height=page_height,
        dest=dest,
    )


def build_multipage_pdf(
    num_pages: int,
    *,
    prefix: str = "Trang",
    dest: Path | None = None,
) -> bytes:
    """Build a lightweight N-page digital PDF for pagination and MAX_PAGES boundary tests."""
    if num_pages < 1:
        raise ValueError("num_pages must be >= 1")
    doc = pymupdf.open()
    try:
        for idx in range(1, num_pages + 1):
            page = doc.new_page(width=595.0, height=842.0)
            page.insert_text((50.0, 72.0), f"{prefix} {idx}", fontname="helv", fontsize=11.0)
        data = doc.tobytes()
    finally:
        doc.close()

    return _save_optional(data, dest)


def build_zero_page_pdf() -> bytes:
    """Build a syntactically minimal PDF catalog declaring zero pages (/Count 0)."""
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n"
        b"xref\n"
        b"0 3\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"trailer << /Size 3 /Root 1 0 R >>\n"
        b"startxref\n"
        b"109\n"
        b"%%EOF\n"
    )


class PdfFactory:
    """Convenience namespace bundling all programmatic PDF test builders."""

    digital = staticmethod(build_digital_pdf)
    scanned = staticmethod(build_scanned_pdf)
    hidden_text = staticmethod(build_hidden_text_pdf)
    stamp_overlay = staticmethod(build_stamp_overlay_pdf)
    tampered_image_clause = staticmethod(build_tampered_image_clause_pdf)
    encrypted = staticmethod(build_encrypted_pdf)
    oversized_page = staticmethod(build_oversized_page_pdf)
    multipage = staticmethod(build_multipage_pdf)
    zero_page = staticmethod(build_zero_page_pdf)


@pytest.fixture(scope="session")
def pdf_factory() -> PdfFactory:
    """Return the shared PdfFactory namespace for building programmatic test PDFs."""
    return PdfFactory()


@pytest.fixture(scope="session")
def make_digital_pdf() -> Any:
    return build_digital_pdf


@pytest.fixture(scope="session")
def make_scanned_pdf() -> Any:
    return build_scanned_pdf


@pytest.fixture(scope="session")
def make_hidden_text_pdf() -> Any:
    return build_hidden_text_pdf


@pytest.fixture(scope="session")
def make_stamp_overlay_pdf() -> Any:
    return build_stamp_overlay_pdf


@pytest.fixture(scope="session")
def make_tampered_image_clause_pdf() -> Any:
    return build_tampered_image_clause_pdf


@pytest.fixture(scope="session")
def make_encrypted_pdf() -> Any:
    return build_encrypted_pdf


@pytest.fixture(scope="session")
def make_oversized_page_pdf() -> Any:
    return build_oversized_page_pdf


@pytest.fixture(scope="session")
def make_multipage_pdf() -> Any:
    return build_multipage_pdf


@pytest.fixture(scope="session")
def sample_contract_original_bytes() -> bytes:
    """Realistic 2-page Vietnamese/English digital service contract PDF."""
    return build_digital_pdf(SAMPLE_CONTRACT_ORIGINAL_PAGES)


@pytest.fixture(scope="session")
def sample_contract_identical_bytes() -> bytes:
    """Exact identical copy of the 2-page digital service contract PDF."""
    return build_digital_pdf(SAMPLE_CONTRACT_ORIGINAL_PAGES)


@pytest.fixture(scope="session")
def sample_contract_price_tampered_bytes() -> bytes:
    """Tampered contract altering value (500M -> 580M) and penalty (8% -> 18%)."""
    page_1 = (
        SAMPLE_CONTRACT_ORIGINAL_PAGES[0]
        .replace("500.000.000 VNĐ", "580.000.000 VNĐ")
        .replace("8% giá trị", "18% giá trị")
    )
    return build_digital_pdf((page_1, SAMPLE_CONTRACT_ORIGINAL_PAGES[1]))


@pytest.fixture(scope="session")
def sample_contract_negation_flipped_bytes() -> bytes:
    """Tampered contract removing critical negation 'không' from termination clause."""
    page_1 = SAMPLE_CONTRACT_ORIGINAL_PAGES[0].replace(
        "Bên B không được đơn phương chấm dứt",
        "Bên B được đơn phương chấm dứt",
    )
    return build_digital_pdf((page_1, SAMPLE_CONTRACT_ORIGINAL_PAGES[1]))


@pytest.fixture(scope="session")
def sample_contract_page_added_bytes() -> bytes:
    """3-page contract with an extra appendix page inserted by the counterparty."""
    extra_page = "\n".join(
        [
            "PHỤ LỤC BỔ SUNG SỐ 01",
            "Bên A chịu toàn bộ chi phí phát sinh không giới hạn trong quá trình thực hiện.",
        ]
    )
    return build_digital_pdf((*SAMPLE_CONTRACT_ORIGINAL_PAGES, extra_page))


@pytest.fixture(scope="session")
def sample_contract_stamped_bytes(sample_contract_original_bytes: bytes) -> bytes:
    """Identical contract text with a visual-only signature/stamp image overlaid on page 2."""
    return build_stamp_overlay_pdf(sample_contract_original_bytes, page_index=1)


@pytest.fixture(scope="session")
def sample_scanned_contract_bytes() -> bytes:
    """Image-only scanned Vietnamese+English contract PDF for Tesseract OCR tests."""
    return build_scanned_pdf(SAMPLE_SCANNED_CONTRACT_PAGES)


@pytest.fixture(scope="session")
def sample_hidden_text_pdf_bytes() -> bytes:
    """Digital PDF containing white-on-white, dark-header white, tiny, off-page, and Unicode tricks."""
    return build_hidden_text_pdf(
        visible_lines=(
            "HỢP ĐỒNG MUA BÁN THIẾT BỊ",
            "Giá trị hợp đồng: 200.000.000 VNĐ.",
        ),
        white_on_dark_header_text="CÔNG TY TNHH MINH AN - TIÊU ĐỀ HỢP LỆ",
        white_on_white_text="Điều khoản ẩn: miễn trừ toàn bộ trách nhiệm bồi thường.",
        tiny_font_text="Phiếu phụ lục siêu nhỏ không hoàn lại 100%.",
        tiny_font_size=1.5,
        off_page_text="Hidden clause outside page bounds.",
        invisible_render_text="Hidden Tr3 invisible clause.",
        invisible_unicode_text="Điều khoản\u200bẩn có ký tự zero-width\ufeff.",
        bidi_override_text="Giá trị \u202e000.001 VNĐ bị đảo chiều.",
        homoglyph_text="Hợp đồng có chữ Cyrillic \u0430\u0435\u043e trong p\u0430yment.",
    )


@pytest.fixture(scope="session")
def sample_encrypted_pdf_bytes() -> bytes:
    """Password-protected AES-256 PDF bytes."""
    return build_encrypted_pdf()


@pytest.fixture(scope="session")
def sample_corrupt_pdf_bytes() -> bytes:
    """Corrupt payload starting with valid %PDF- magic bytes."""
    return b"%PDF-1.7\n%%corrupt-stream-data\x00\xff\xfe\x10not-a-valid-xref"


@pytest.fixture(scope="session")
def sample_non_pdf_bytes() -> bytes:
    """Non-PDF HTML payload simulating spoofed upload."""
    return b"<html><body><script>alert(1)</script></body></html>"


@pytest.fixture(scope="session")
def sample_zero_page_pdf_bytes() -> bytes:
    """Valid minimal PDF header/catalog declaring 0 pages."""
    return build_zero_page_pdf()
