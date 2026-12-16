"""Static, security, accessibility, and schema-alignment tests for the offline Web UI."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonMetadata,
    ComparisonReport,
    DiffChange,
    DiffTokenOp,
    ExtractionMethod,
    HiddenTextAnomaly,
    OcrMode,
    PageDiffSummary,
    RiskLevel,
    RiskSummary,
    SimilarityMetrics,
    VERDICT_LABELS,
    Verdict,
    VisualPageResult,
    VisualScope,
)

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "pdf_checker" / "static"
INDEX_HTML = STATIC_DIR / "index.html"
STYLES_CSS = STATIC_DIR / "styles.css"
APP_JS = STATIC_DIR / "app.js"


class _HtmlInspector(HTMLParser):
    """Lightweight stdlib HTML parser collecting tags, attributes, IDs, and script bodies."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.ids: set[str] = set()
        self.duplicate_ids: list[str] = []
        self.script_tags: list[tuple[dict[str, str | None], str]] = []
        self._in_script: bool = False
        self._current_script_attrs: dict[str, str | None] = {}
        self._current_script_body: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {name.lower(): value for name, value in attrs}
        self.tags.append((tag.lower(), attr_map))
        el_id = attr_map.get("id")
        if el_id:
            if el_id in self.ids:
                self.duplicate_ids.append(el_id)
            self.ids.add(el_id)
        if tag.lower() == "script":
            self._in_script = True
            self._current_script_attrs = attr_map
            self._current_script_body = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._current_script_body.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self.script_tags.append(
                (self._current_script_attrs, "".join(self._current_script_body))
            )
            self._in_script = False
            self._current_script_attrs = {}
            self._current_script_body = []


@pytest.fixture(scope="module")
def assets() -> dict[str, str]:
    """Read all three static frontend assets as UTF-8 strings."""
    return {
        "html": INDEX_HTML.read_text(encoding="utf-8"),
        "css": STYLES_CSS.read_text(encoding="utf-8"),
        "js": APP_JS.read_text(encoding="utf-8"),
    }


@pytest.fixture(scope="module")
def parsed_html(assets: dict[str, str]) -> _HtmlInspector:
    """Parse index.html once for structural and accessibility assertions."""
    inspector = _HtmlInspector()
    inspector.feed(assets["html"])
    inspector.close()
    return inspector


def test_required_static_assets_exist_and_non_empty() -> None:
    """All three static assets must exist in src/pdf_checker/static/ and contain content."""
    for asset_path in (INDEX_HTML, STYLES_CSS, APP_JS):
        assert asset_path.is_file(), f"Missing static asset: {asset_path}"
        content = asset_path.read_text(encoding="utf-8")
        assert len(content.strip()) > 200, f"Static asset appears empty/incomplete: {asset_path}"


@pytest.mark.parametrize("asset_key", ["html", "css", "js"])
def test_100_percent_offline_no_external_urls(assets: dict[str, str], asset_key: str) -> None:
    """No external http(s) URLs, CDNs, or protocol-relative asset links may exist."""
    text = assets[asset_key]
    assert not re.search(r"https?://", text, re.IGNORECASE), (
        f"Found external http(s) URL in {asset_key}"
    )
    assert not re.search(r"""(?:src|href|url)\s*(?:=|\()\s*['"]?//""", text, re.IGNORECASE), (
        f"Found protocol-relative external URL in {asset_key}"
    )
    if asset_key == "css":
        assert "@import" not in text.lower(), "CSS must not use @import"
        assert not re.search(r"url\s*\(", text, re.IGNORECASE), "CSS must not reference external url(...)"


def test_csp_strict_no_inline_scripts_handlers_or_styles(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """index.html must comply with CSP script-src 'self' (no inline JS or event handlers)."""
    assert len(parsed_html.script_tags) == 1, "Expected exactly one external local <script> tag"
    script_attrs, script_body = parsed_html.script_tags[0]
    assert script_attrs.get("src") == "/static/app.js"
    assert script_body.strip() == "", "Inline <script> body is forbidden by CSP script-src 'self'"

    stylesheet_links = [
        attrs for tag, attrs in parsed_html.tags if tag == "link" and attrs.get("rel") == "stylesheet"
    ]
    assert len(stylesheet_links) == 1
    assert stylesheet_links[0].get("href") == "/static/styles.css"

    for tag, attrs in parsed_html.tags:
        for attr_name in attrs:
            assert not attr_name.startswith("on"), (
                f"Inline event handler '{attr_name}' on <{tag}> violates CSP"
            )
            assert attr_name != "style", (
                f"Inline style attribute on <{tag}> should be moved to styles.css"
            )

    assert not re.search(r"javascript:", assets["html"], re.IGNORECASE)


def test_xss_safe_dom_patterns_in_app_js(assets: dict[str, str]) -> None:
    """app.js must strictly avoid unsafe HTML injection sinks and use safe DOM APIs."""
    js = assets["js"]
    forbidden_patterns = [
        (r"\.innerHTML\b", "innerHTML"),
        (r"\.outerHTML\b", "outerHTML"),
        (r"\.insertAdjacentHTML\b", "insertAdjacentHTML"),
        (r"\bdocument\.write(?:ln)?\s*\(", "document.write"),
        (r"\beval\s*\(", "eval"),
        (r"\bnew\s+Function\s*\(", "new Function"),
        (r"\bDOMParser\b", "DOMParser"),
    ]
    for pattern, label in forbidden_patterns:
        assert not re.search(pattern, js), f"Forbidden XSS-prone sink '{label}' found in app.js"

    assert "textContent" in js, "app.js must render dynamic strings using textContent"
    assert "createTextNode" in js, "app.js must render text diff tokens using createTextNode"
    assert "replaceChildren" in js, "app.js should clear DOM containers safely with replaceChildren()"
    assert "data:image/png;base64," in js and "BASE64_RE" in js, (
        "app.js must validate base64 PNG strings before constructing data URLs"
    )


def test_html_ids_are_unique_and_all_js_and_aria_references_resolve(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Every byId(...) call in app.js and every for/aria reference in index.html must exist."""
    assert parsed_html.duplicate_ids == [], f"Duplicate HTML IDs found: {parsed_html.duplicate_ids}"

    js_ids = set(re.findall(r"""byId\(\s*["']([^"']+)["']\s*\)""", assets["js"]))
    assert len(js_ids) >= 30, "Expected app.js to wire up core interactive DOM elements"
    missing_from_html = sorted(js_ids - parsed_html.ids)
    assert missing_from_html == [], f"app.js references missing HTML IDs: {missing_from_html}"

    for tag, attrs in parsed_html.tags:
        for ref_attr in ("for", "aria-controls", "aria-labelledby", "aria-describedby"):
            ref_val = attrs.get(ref_attr)
            if ref_val:
                for token in ref_val.split():
                    assert token in parsed_html.ids, (
                        f"<{tag} {ref_attr}='{ref_val}'> references missing ID '{token}'"
                    )


def test_vietnamese_ui_copy_states_and_tabs(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify Vietnamese legal UI copy, 4 UI states, verdict banners, KPIs, and 4 tabs."""
    html = assets["html"]
    js = assets["js"]
    combined = html + "\n" + js

    html_tags = [attrs for tag, attrs in parsed_html.tags if tag == "html"]
    assert html_tags and html_tags[0].get("lang") == "vi"

    for verdict_enum, label in VERDICT_LABELS.items():
        assert verdict_enum.value in js, f"Verdict enum {verdict_enum.value} missing from app.js"
        assert label in js, f"Vietnamese verdict label '{label}' missing from app.js"

    required_copy = [
        "Double Check PDF",
        "Bản PDF Gốc",
        "Bản PDF Nhà cung cấp gửi lại",
        "Bắt đầu đối chiếu",
        "Giống nhau tuyệt đối (Strict)",
        "Giống nhau nội dung (Normalized)",
        "Tải báo cáo HTML",
        "Tải JSON",
        "Thay đổi &amp; Rủi ro",
        "So sánh từng ký tự",
        "Đối chiếu trực quan",
        "Chữ ẩn &amp; Unicode",
    ]
    for snippet in required_copy:
        assert snippet in combined, f"Expected Vietnamese UI copy missing: {snippet}"

    # Verify all 4 UI states exist in HTML
    for state_id in ("state-empty", "state-loading", "state-error", "report-workspace"):
        assert state_id in parsed_html.ids, f"Missing UI state container #{state_id}"

    # Verify all 4 interactive tabs and tabpanels exist
    for tab_id, panel_id in (
        ("tab-changes", "panel-changes"),
        ("tab-char-diff", "panel-char-diff"),
        ("tab-visual", "panel-visual"),
        ("tab-anomalies", "panel-anomalies"),
    ):
        assert tab_id in parsed_html.ids
        assert panel_id in parsed_html.ids


def test_accessibility_semantics_and_responsive_styles(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify semantic landmarks, ARIA roles, keyboard focus styling, and responsive breakpoints."""
    tag_names = {tag for tag, _ in parsed_html.tags}
    for landmark in ("header", "main", "footer", "section", "form"):
        assert landmark in tag_names, f"Missing semantic landmark <{landmark}>"

    roles = {attrs.get("role") for _, attrs in parsed_html.tags if attrs.get("role")}
    for required_role in ("tablist", "tab", "tabpanel", "status", "alert", "dialog"):
        assert required_role in roles, f"Missing ARIA role='{required_role}'"

    tab_elements = [attrs for _, attrs in parsed_html.tags if attrs.get("role") == "tab"]
    assert len(tab_elements) == 4
    for tab_attrs in tab_elements:
        assert "aria-selected" in tab_attrs
        assert "aria-controls" in tab_attrs

    css = assets["css"]
    assert ":focus-visible" in css, "CSS must define accessible :focus-visible outlines"
    assert "@media (max-width: 1024px)" in css, "CSS must define tablet responsive breakpoint"
    assert "@media (max-width: 680px)" in css, "CSS must define mobile responsive breakpoint"
    assert "-apple-system" in css and "sans-serif" in css, "CSS must use offline system font stack"


def test_backend_api_and_pydantic_schema_alignment(assets: dict[str, str]) -> None:
    """Verify 100% alignment with backend REST endpoints and Pydantic v2 models."""
    js = assets["js"]
    html = assets["html"]

    # REST API endpoints from spec.md Section 6
    for endpoint in ("/api/health", "/api/compare", "/api/visual-page", "/api/report/html"):
        assert endpoint in js, f"API endpoint '{endpoint}' missing from app.js"

    # Multipart upload & request parameters
    for param in (
        "original_file",
        "modified_file",
        "ocr_mode",
        "ocr_lang",
        "visual_scope",
        "visual_dpi",
        "page_original",
        "page_modified",
        "dpi",
    ):
        assert param in js, f"API request parameter '{param}' missing from app.js"

    # Health response fields
    for health_field in ("version", "tesseract_available", "tesseract_languages"):
        assert health_field in js, f"/api/health field '{health_field}' missing from app.js"

    # Core Pydantic model field names consumed by app.js
    model_fields_to_verify = (
        set(ComparisonReport.model_fields.keys())
        | set(ComparisonMetadata.model_fields.keys())
        | set(SimilarityMetrics.model_fields.keys())
        | set(RiskSummary.model_fields.keys())
        | {
            "page_original",
            "page_modified",
            "status",
            "strict_similarity",
            "normalized_similarity",
            "exact_match",
            "change_count",
            "deleted_chars",
            "inserted_chars",
            "extraction_method_original",
            "extraction_method_modified",
            "inline_tokens",
        }
        | {
            "id",
            "change_type",
            "original_text",
            "modified_text",
            "context_before",
            "context_after",
            "tokens",
            "risk_level",
            "risk_codes",
            "risk_reasons",
        }
        | set(HiddenTextAnomaly.model_fields.keys())
        | set(VisualPageResult.model_fields.keys())
    )
    # Verify exact membership in PageDiffSummary and DiffChange models
    assert {"inline_tokens", "extraction_method_original", "extraction_method_modified"}.issubset(
        set(PageDiffSummary.model_fields.keys())
    )
    assert {"risk_codes", "risk_reasons", "tokens", "change_type"}.issubset(
        set(DiffChange.model_fields.keys())
    )

    for field_name in sorted(model_fields_to_verify):
        if field_name in {"slot_index", "ocr_lang"}:
            # ocr_lang is sent in request; slot_index is derived from page_diffs index
            continue
        assert field_name in js, f"Backend model field '{field_name}' not handled in app.js"

    # All backend Enum values handled across HTML + JS
    combined = html + "\n" + js
    for enum_cls in (
        OcrMode,
        VisualScope,
        ExtractionMethod,
        RiskLevel,
        ChangeType,
        DiffTokenOp,
        AnomalyType,
        Verdict,
    ):
        for member in enum_cls:
            assert member.value in combined, (
                f"Enum value {enum_cls.__name__}.{member.name} ('{member.value}') missing in UI"
            )
