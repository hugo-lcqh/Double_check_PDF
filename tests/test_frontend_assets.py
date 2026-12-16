"""Static, security, accessibility, and schema-alignment tests for the offline Web UI."""

from __future__ import annotations

import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from pdf_checker.api import HealthResponse
from pdf_checker.models import (
    AnomalyType,
    ChangeType,
    ComparisonChecks,
    ComparisonMetadata,
    ComparisonReport,
    DiffChange,
    DiffTokenOp,
    DocxMode,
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
from pdf_checker.security import DOCX_ERROR_STATUS_CODES, ERROR_STATUS_CODES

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
        "docx_mode",
        "page_original",
        "page_modified",
        "dpi",
        "preview_only",
    ):
        assert param in js, f"API request parameter '{param}' missing from app.js"

    # Health response fields
    for health_field in (
        "version",
        "tesseract_available",
        "tesseract_languages",
        "docx_converter_available",
        "docx_converter_engine",
    ):
        assert health_field in js, f"/api/health field '{health_field}' missing from app.js"
    assert {
        "version",
        "tesseract_available",
        "tesseract_languages",
        "docx_converter_available",
        "docx_converter_engine",
    }.issubset(set(HealthResponse.model_fields.keys()))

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
        DocxMode,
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

    assert "visual_diff_applicable" in ComparisonChecks.model_fields
    assert "visual_diff_applicable" in js
    assert "skipped_docx_source" in js


def test_word_docx_upload_accept_badges_swap_and_early_validation(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify Slot 1 accepts PDF+.docx, Slot 2 is PDF-only, swap disables on Word, and error codes map."""
    html = assets["html"]
    js = assets["js"]

    inputs_by_id = {
        attrs.get("id"): attrs for tag, attrs in parsed_html.tags if tag == "input" and attrs.get("id")
    }
    orig_accept = inputs_by_id["input-original"].get("accept") or ""
    for expected_token in (
        ".pdf",
        ".docx",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ):
        assert expected_token in orig_accept, f"Slot 1 input-original accept missing '{expected_token}'"

    mod_accept = inputs_by_id["input-modified"].get("accept") or ""
    assert ".pdf" in mod_accept
    assert ".docx" not in mod_accept, "Slot 2 input-modified must strictly accept PDF only"

    # Format badges in HTML & JS
    for badge_id in (
        "file-format-original",
        "file-format-modified",
        "file-chip-badge-original",
        "file-chip-badge-modified",
    ):
        assert badge_id in parsed_html.ids, f"Missing format badge element #{badge_id}"
    assert "WORD (.DOCX)" in js and "PDF" in js

    # select-docx-mode options match DocxMode enum 100%
    docx_select_match = re.search(
        r'<select id="select-docx-mode"[^>]*name="docx_mode"[^>]*>(.*?)</select>',
        html,
        re.DOTALL,
    )
    assert docx_select_match is not None, "Missing <select id='select-docx-mode' name='docx_mode'>"
    docx_options = set(re.findall(r'<option value="([^"]+)"', docx_select_match.group(1)))
    assert docx_options == {mode.value for mode in DocxMode}

    # Swap button disables when original is Word (.docx)
    assert "updateSwapButtonState" in js
    assert "isWordFile(state.files.original)" in js
    assert "btnSwap.disabled = true" in js

    # Early client-side validation for .doc, .docm, and Word dropped in slot 2
    assert 'ext === ".doc"' in js
    assert 'ext === ".docm"' in js
    assert "UNSUPPORTED_DOC_FORMAT" in js
    assert "MACRO_ENABLED_DOCX" in js
    assert "MODIFIED_MUST_BE_PDF" in js

    # All backend PDF and DOCX error codes have Vietnamese messages in ERROR_CODE_MESSAGES
    for code in (*ERROR_STATUS_CODES.keys(), *DOCX_ERROR_STATUS_CODES.keys()):
        assert code in js, f"Backend error code '{code}' missing from app.js ERROR_CODE_MESSAGES"


def test_header_health_ocr_priority_and_docx_converter_status(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify header prioritizes vie/eng OCR languages and displays Word converter capability."""
    js = assets["js"]

    assert 'PRIORITY_OCR_LANGS = ["vie", "eng"]' in js
    assert "formatOcrLanguagesSummary" in js
    assert "langs.slice(0, 4)" not in js, "Naive alphabetical slice(0, 4) for OCR languages must be removed"

    for pill_id in ("docx-converter-pill", "docx-converter-dot", "docx-converter-text"):
        assert pill_id in parsed_html.ids, f"Missing Word converter header status element #{pill_id}"

    for expected_key in (
        "docx_converter_available",
        "docx_converter_engine",
        "ms_word",
        "libreoffice",
        "Microsoft Word",
        "LibreOffice",
    ):
        assert expected_key in js, f"Missing Word converter status handling for '{expected_key}'"


def test_three_comparison_modes_word_anomalies_and_visual_preview_only(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify UI supports pdf_vs_pdf, docx_via_pdf, docx_vs_pdf, 3 Word anomalies, and preview_only."""
    html = assets["html"]
    js = assets["js"]

    # Mode badge and text-only explanation banners exist
    for el_id in ("verdict-mode-badge", "mode-info-banner", "visual-docx-note", "visual-legend", "visual-layout-group"):
        assert el_id in parsed_html.ids, f"Missing comparison mode UI container #{el_id}"

    for mode in ("pdf_vs_pdf", "docx_via_pdf", "docx_vs_pdf"):
        assert mode in js, f"ComparisonMode '{mode}' missing in app.js"

    # All 3 new Word AnomalyType options exist in HTML filter dropdown and JS label map
    anom_select_match = re.search(
        r'<select id="filter-anomaly-type"[^>]*>(.*?)</select>',
        html,
        re.DOTALL,
    )
    assert anom_select_match is not None
    anom_options = set(re.findall(r'<option value="([^"]+)"', anom_select_match.group(1)))
    expected_anomalies = {member.value for member in AnomalyType}
    assert expected_anomalies.issubset(anom_options), (
        f"Anomaly filter dropdown missing types: {sorted(expected_anomalies - anom_options)}"
    )
    for word_anom in (
        AnomalyType.DOCX_VANISHED_TEXT,
        AnomalyType.DOCX_TRACK_CHANGES,
        AnomalyType.DOCX_HIDDEN_COMMENT,
    ):
        assert word_anom.value in js, f"Word AnomalyType '{word_anom.value}' missing in app.js"

    # Visual tab sends preview_only=true for docx_vs_pdf and preview_only=false otherwise
    assert 'formData.append("preview_only", "true")' in js
    assert 'formData.append("preview_only", "false")' in js
    assert "Không áp dụng (bản gốc Word)" in js


def test_app_js_passes_node_syntax_check() -> None:
    """Validate app.js syntax with ``node --check`` whenever Node.js is available."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")
    proc = subprocess.run(
        [node_bin, "--check", str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"app.js failed node --check:\n{proc.stderr}"


def test_ux_fixes_static_contracts(assets: dict[str, str]) -> None:
    """Verify static contracts for UX-1, UX-2, UX-3, and UX-5 in app.js."""
    js = assets["js"]

    # UX-1: page slot resolution handles null sides and Font Drift
    assert "resolveSlotIndexForChange" in js
    assert "findSlotIndexForChange" in js

    # UX-2: jump-to-page resolves the matching hunk instead of hardcoding activeHunk = 0
    assert "findHunkIndexForChange" in js
    assert "const targetHunk = findHunkIndexForChange(" in js
    assert "state.charDiff.activeHunk = targetHunk;" in js

    # UX-3: visual tab badge computes on-demand count when visual_pages is empty
    assert "visualVerifiedClean" in js

    # UX-5: natural numeric ID sorting (no localeCompare on id) and batch pagination with safe DOM copy
    assert "parseChangeIdNumber" in js
    assert "compareChangeIds" in js
    assert "localeCompare" not in js
    assert "CHANGES_BATCH_SIZE" in js
    assert "Hiển thị thêm (còn " in js
    assert "Hiện tất cả" in js


def test_ux_fixes_runtime_behavior_in_node_vm(
    assets: dict[str, str],
    tmp_path: Path,
) -> None:
    """Execute app.js in Node VM against index.html DOM to verify UX-1, UX-2, UX-3, and UX-5."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlPath = process.argv[2];
const jsPath = process.argv[3];
const htmlText = fs.readFileSync(htmlPath, "utf8");
const jsCode = fs.readFileSync(jsPath, "utf8");

class ClassList {
  constructor(node) {
    this.node = node;
    this.set = new Set();
  }
  _syncFromString(str) {
    this.set = new Set(String(str || "").split(/\s+/).filter(Boolean));
  }
  add(...names) {
    names.forEach((n) => { if (n) this.set.add(n); });
  }
  remove(...names) {
    names.forEach((n) => this.set.delete(n));
  }
  contains(name) {
    return this.set.has(name);
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) { this.set.add(name); return true; }
    this.set.delete(name); return false;
  }
  toString() {
    return Array.from(this.set).join(" ");
  }
}

class MockNode {
  constructor(tagName) {
    this.tagName = String(tagName || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.classList = new ClassList(this);
    this.style = {};
    this._textContent = "";
    this.value = "";
    this.disabled = false;
    this.type = "";
    this.title = "";
    this.files = [];
    this.scrollIntoViewCalls = 0;
  }
  get id() { return this.attributes.get("id") || ""; }
  set id(val) {
    this.attributes.set("id", String(val));
    if (val) elementsById.set(String(val), this);
  }
  get className() { return this.classList.toString(); }
  set className(val) { this.classList._syncFromString(val); }
  get textContent() {
    if (this.children.length === 0) return this._textContent;
    return this.children.map((c) => c.textContent).join("");
  }
  set textContent(val) {
    this.children = [];
    this._textContent = val === null || val === undefined ? "" : String(val);
  }
  setAttribute(name, val) {
    const key = String(name);
    const s = String(val);
    this.attributes.set(key, s);
    if (key === "id") elementsById.set(s, this);
    if (key === "class") this.classList._syncFromString(s);
    if (key === "value") this.value = s;
  }
  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  removeAttribute(name) {
    this.attributes.delete(name);
  }
  appendChild(child) {
    if (child && child.isFragment) {
      child.children.slice().forEach((c) => this.appendChild(c));
      child.children = [];
      return child;
    }
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  append(...nodes) {
    nodes.forEach((n) => this.appendChild(n));
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._textContent = "";
    nodes.forEach((n) => this.appendChild(n));
  }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      this.parentNode = null;
    }
  }
  contains(target) {
    if (this === target) return true;
    return this.children.some((c) => c.contains && c.contains(target));
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(event) {
    const evt = Object.assign({
      target: this,
      preventDefault() {},
      stopPropagation() {},
    }, event);
    const list = this.listeners.get(evt.type) || [];
    list.forEach((fn) => fn.call(this, evt));
  }
  click() { this.dispatchEvent({ type: "click" }); }
  focus() { mockDocument.activeElement = this; }
  scrollIntoView() { this.scrollIntoViewCalls += 1; }
  _matches(selector) {
    if (selector.startsWith("#")) return this.id === selector.slice(1);
    if (selector.startsWith(".")) return this.classList.contains(selector.slice(1));
    const attrEq = /^\[([^=\]]+)="([^"]*)"\]$/.exec(selector);
    if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
    const attrOnly = /^\[([^\]]+)\]$/.exec(selector);
    if (attrOnly) return this.attributes.has(attrOnly[1]);
    return this.tagName === selector.toUpperCase();
  }
  querySelectorAll(selector) {
    const out = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (child.tagName && child._matches(selector)) out.push(child);
        if (child.children) visit(child);
      }
    };
    visit(this);
    return out;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

const elementsById = new Map();
const rootBody = new MockNode("body");

// Parse all tags with id/class/data-* from index.html so app.js finds every element
const tagRe = /<([a-zA-Z0-9-]+)([^>]*)>/g;
let m;
while ((m = tagRe.exec(htmlText)) !== null) {
  const tag = m[1].toLowerCase();
  if (tag === "html" || tag === "head" || tag === "meta" || tag === "link" || tag === "script" || tag === "title") {
    continue;
  }
  const attrStr = m[2];
  const node = new MockNode(tag);
  const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*"([^"]*)")?/g;
  let am;
  while ((am = attrRe.exec(attrStr)) !== null) {
    node.setAttribute(am[1], am[2] !== undefined ? am[2] : "");
  }
  if (tag === "input" && node.id === "input-ocr-lang" && !node.value) {
    node.value = "vie+eng";
  }
  if (tag === "select" && !node.value) {
    if (node.id === "select-ocr-mode") node.value = "auto";
    if (node.id === "select-visual-scope") node.value = "changed_only";
    if (node.id === "select-visual-dpi") node.value = "120";
    if (node.id === "select-docx-mode") node.value = "auto";
    if (node.id === "select-ondemand-dpi") node.value = "150";
  }
  rootBody.appendChild(node);
}

// Nest .warning-title inside #warnings-banner if present
const warningsBanner = elementsById.get("warnings-banner");
if (warningsBanner) {
  const wt = rootBody.querySelector(".warning-title");
  if (wt && wt.parentNode !== warningsBanner) {
    wt.remove();
    warningsBanner.appendChild(wt);
  }
}

const mockDocument = {
  readyState: "complete",
  activeElement: null,
  body: rootBody,
  getElementById(id) { return elementsById.get(id) || null; },
  createElement(tag) { return new MockNode(tag); },
  createTextNode(text) {
    const n = new MockNode("#text");
    n.textContent = text;
    return n;
  },
  createDocumentFragment() {
    const f = new MockNode("#fragment");
    f.isFragment = true;
    return f;
  },
  querySelectorAll(sel) { return rootBody.querySelectorAll(sel); },
  querySelector(sel) { return rootBody.querySelector(sel); },
  addEventListener() {},
};

let queuedReport = null;

class MockFormData {
  constructor() { this.entries = []; }
  append(k, v) { this.entries.push([k, v]); }
}
class MockAbortController {
  constructor() { this.signal = { aborted: false }; }
  abort() { this.signal.aborted = true; }
}

const sandbox = {
  document: mockDocument,
  window: {
    setInterval() { return 1; },
    clearInterval() {},
    setTimeout(fn) { fn(); return 1; },
  },
  FormData: MockFormData,
  AbortController: MockAbortController,
  Blob: class MockBlob {},
  URL: { createObjectURL() { return "blob:test"; }, revokeObjectURL() {} },
  fetch: async (url) => {
    if (url === "/api/health") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          version: "0.2.0",
          tesseract_available: true,
          tesseract_languages: ["eng", "vie"],
          docx_converter_available: true,
          docx_converter_engine: "ms_word",
        }),
      };
    }
    if (url === "/api/compare") {
      return {
        ok: true,
        status: 200,
        json: async () => queuedReport,
      };
    }
    throw new Error("Unexpected fetch: " + url);
  },
  console,
  Number,
  String,
  Array,
  Map,
  Set,
  Date,
  Math,
  RegExp,
  JSON,
  Boolean,
};
sandbox.window.document = mockDocument;
vm.createContext(sandbox);
vm.runInContext(jsCode, sandbox);

async function runWithReport(report, origName = "orig.pdf") {
  queuedReport = report;
  const origInput = elementsById.get("input-original");
  const modInput = elementsById.get("input-modified");
  origInput.files = [{ name: origName, size: 1024, type: origName.endsWith(".docx") ? "application/vnd.openxmlformats-officedocument.wordprocessingml.document" : "application/pdf" }];
  origInput.dispatchEvent({ type: "change" });
  modInput.files = [{ name: "mod.pdf", size: 1024, type: "application/pdf" }];
  modInput.dispatchEvent({ type: "change" });
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
}

function makeBaseReport(overrides) {
  return Object.assign({
    verdict: "REVIEW_REQUIRED",
    verdict_label: "CẦN RÀ SOÁT",
    verdict_summary: "Test summary",
    metadata: {
      compared_at: "2026-12-16T00:00:00Z",
      original_filename: "orig.pdf",
      modified_filename: "mod.pdf",
      original_page_count: 2,
      modified_page_count: 2,
      page_count_diff: 0,
      ocr_mode: "auto",
      ocr_lang: "vie+eng",
      ocr_used_pages: [],
      warnings: [],
      incomplete: false,
      comparison_mode: "pdf_vs_pdf",
      original_format: "pdf",
      modified_format: "pdf",
      docx_mode: "auto",
      docx_converter_engine: null,
      checks: {
        visual_status: "completed",
        visual_diff_applicable: true,
        visual_exact_match: true,
        page_sizes_match: true,
        ocr_required: false,
        ocr_complete: true,
        extraction_incomplete: false,
        diff_incomplete: false,
        hidden_text_incomplete: false,
        png_budget_exhausted: false,
        link_inspection_complete: true,
        link_changes: [],
        unverified_interactive_content: [],
      },
    },
    similarity: {
      strict_similarity: 99.0,
      normalized_similarity: 99.5,
      strict_exact_match: false,
      normalized_exact_match: false,
      original_char_count: 100,
      modified_char_count: 100,
      total_deleted_chars: 2,
      total_inserted_chars: 2,
    },
    risk_summary: { critical: 0, high: 0, medium: 0, low: 1, anomaly_count: 0, total_changes: 1 },
    page_diffs: [],
    changes: [],
    anomalies: [],
    visual_pages: [],
  }, overrides);
}

(async () => {
  // === UX-1a: docx_via_pdf Font Drift with page_original=null on page_diffs ===
  const fontDriftNullReport = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      comparison_mode: "docx_via_pdf",
      original_format: "docx",
      original_page_count: 1,
      modified_page_count: 2,
      page_count_diff: 1,
    }),
    page_diffs: [
      {
        slot_index: 0, page_original: null, page_modified: 1, status: "matched",
        strict_similarity: 100, normalized_similarity: 100, exact_match: true,
        change_count: 0, deleted_chars: 0, inserted_chars: 0,
        extraction_method_original: "digital", extraction_method_modified: "digital",
        inline_tokens: [{ op: "equal", text: "Trang 1 khop" }],
      },
      {
        slot_index: 1, page_original: null, page_modified: 2, status: "modified",
        strict_similarity: 95, normalized_similarity: 95, exact_match: false,
        change_count: 1, deleted_chars: 3, inserted_chars: 3,
        extraction_method_original: "digital", extraction_method_modified: "digital",
        inline_tokens: [
          { op: "equal", text: "Tong gia tri: " },
          { op: "delete", text: "100" },
          { op: "insert", text: "200" },
        ],
      },
    ],
    changes: [
      {
        id: "chg-0001", page_original: 1, page_modified: 2, change_type: "replace",
        original_text: "100", modified_text: "200",
        context_before: "Tong gia tri: ", context_after: "",
        char_offset_original: 14, char_offset_modified: 14,
        deleted_chars: 3, inserted_chars: 3,
        tokens: [{ op: "delete", text: "100" }, { op: "insert", text: "200" }],
        risk_level: "critical", risk_codes: ["FINANCIAL_OR_PERCENT_CHANGED"], risk_reasons: ["Gia thay doi"],
      },
    ],
  });
  await runWithReport(fontDriftNullReport, "orig.docx");
  const pageFilter = elementsById.get("filter-change-page");
  pageFilter.value = "1";
  pageFilter.dispatchEvent({ type: "change" });
  assert.strictEqual(
    elementsById.get("changes-filter-summary").textContent,
    "Đang hiển thị 1 / 1 điểm thay đổi.",
    "UX-1a: Font-drift page filter should match slot 1"
  );
  const jumpBtn1 = elementsById.get("changes-list").querySelector("button");
  jumpBtn1.click();
  assert.strictEqual(
    elementsById.get("select-diff-page").value,
    "1",
    "UX-1a: Font-drift jump button should navigate to slot 1, not slot 0"
  );

  // === UX-1b: docx_via_pdf Font Drift with shifted page_original (pd={1,2}, chg={2,2}, next pd={2,3}) ===
  const fontDriftShiftReport = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      comparison_mode: "docx_via_pdf",
      original_format: "docx",
      original_page_count: 2,
      modified_page_count: 3,
      page_count_diff: 1,
    }),
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [{ op: "equal", text: "P1" }] },
      { slot_index: 1, page_original: 1, page_modified: 2, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 2, inserted_chars: 2, inline_tokens: [{ op: "equal", text: "P2 " }, { op: "delete", text: "8%" }, { op: "insert", text: "9%" }] },
      { slot_index: 2, page_original: 2, page_modified: 3, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [{ op: "equal", text: "P3" }] },
    ],
    changes: [
      {
        id: "chg-0001", page_original: 2, page_modified: 2, change_type: "replace",
        original_text: "8%", modified_text: "9%",
        context_before: "P2 ", context_after: "",
        char_offset_original: 3, char_offset_modified: 3,
        deleted_chars: 2, inserted_chars: 2,
        tokens: [{ op: "delete", text: "8%" }, { op: "insert", text: "9%" }],
        risk_level: "critical", risk_codes: [], risk_reasons: [],
      },
    ],
  });
  await runWithReport(fontDriftShiftReport, "orig.docx");
  pageFilter.value = "1";
  pageFilter.dispatchEvent({ type: "change" });
  assert.strictEqual(elementsById.get("changes-filter-summary").textContent, "Đang hiển thị 1 / 1 điểm thay đổi.");
  pageFilter.value = "2";
  pageFilter.dispatchEvent({ type: "change" });
  assert.strictEqual(elementsById.get("changes-filter-summary").textContent, "Đang hiển thị 0 / 1 điểm thay đổi.");

  // === UX-2: Jump to exact hunk index (including duplicate text disambiguation & grouped hunk) ===
  const page2Tokens = [
    { op: "equal", text: "Mo dau" },
    { op: "delete", text: " " }, { op: "insert", text: "  " },                  // hunk 0 (modStart=6)
    { op: "equal", text: "Dieu 1. " },                                          // modPos=16
    { op: "delete", text: "Ben A" }, { op: "insert", text: "Ben B" },           // hunk 1 (modStart=16)
    { op: "equal", text: " thanh toan " },                                      // modPos=33
    { op: "delete", text: "172.113.984" }, { op: "insert", text: "192.113.984" }, // hunk 2 (modStart=33)
    { op: "equal", text: " VND. Dieu 5. " },                                    // modPos=58
    { op: "delete", text: "Ben A" }, { op: "insert", text: "Ben B" },           // hunk 3 (modStart=58)
    { op: "equal", text: " ky ten." },
  ];
  const ux2Report = makeBaseReport({
    page_diffs: [
      {
        slot_index: 0, page_original: 1, page_modified: 1, status: "modified",
        strict_similarity: 85, normalized_similarity: 85, exact_match: false,
        change_count: 4, deleted_chars: 22, inserted_chars: 23,
        inline_tokens: page2Tokens,
      },
    ],
    changes: [
      {
        id: "chg-0001", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: " ", modified_text: "  ",
        context_before: "Mo dau", context_after: "Dieu 1. ",
        char_offset_original: 6, char_offset_modified: 6,
        deleted_chars: 1, inserted_chars: 2,
        tokens: [{ op: "delete", text: " " }, { op: "insert", text: "  " }],
        risk_level: "low", risk_codes: [], risk_reasons: [],
      },
      {
        id: "chg-0002", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: "Ben A", modified_text: "Ben B",
        context_before: "Dieu 1. ", context_after: " thanh toan ",
        char_offset_original: 15, char_offset_modified: 16,
        deleted_chars: 5, inserted_chars: 5,
        tokens: [{ op: "delete", text: "Ben A" }, { op: "insert", text: "Ben B" }],
        risk_level: "high", risk_codes: [], risk_reasons: [],
      },
      {
        id: "chg-0003", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: "172.113.984", modified_text: "192.113.984",
        context_before: " thanh toan ", context_after: " VND. Dieu 5. ",
        char_offset_original: 32, char_offset_modified: 33,
        deleted_chars: 11, inserted_chars: 11,
        tokens: [{ op: "delete", text: "172.113.984" }, { op: "insert", text: "192.113.984" }],
        risk_level: "critical", risk_codes: [], risk_reasons: [],
      },
      {
        id: "chg-0004", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: "Ben A", modified_text: "Ben B",
        context_before: " VND. Dieu 5. ", context_after: " ky ten.",
        char_offset_original: 57, char_offset_modified: 58,
        deleted_chars: 5, inserted_chars: 5,
        tokens: [{ op: "delete", text: "Ben A" }, { op: "insert", text: "Ben B" }],
        risk_level: "critical", risk_codes: [], risk_reasons: [],
      },
    ],
  });
  await runWithReport(ux2Report);
  const cardsUx2 = elementsById.get("changes-list").querySelectorAll(".change-card");
  // Sorted by risk then numeric id: chg-0003 (critical), chg-0004 (critical), chg-0002 (high), chg-0001 (low)
  cardsUx2[0].querySelector("button").click();
  assert.strictEqual(elementsById.get("hunk-counter").textContent, "3 / 4", "UX-2: chg-0003 must jump to hunk 2 (3 / 4)");
  const activeNodes2 = elementsById.get("char-diff-viewer").querySelectorAll(".diff-hunk-active");
  assert.ok(activeNodes2.length > 0 && activeNodes2[0].getAttribute("data-hunk-index") === "2");
  assert.ok(activeNodes2[0].scrollIntoViewCalls >= 1, "UX-2: target hunk should scroll into view");

  cardsUx2[1].querySelector("button").click();
  assert.strictEqual(elementsById.get("hunk-counter").textContent, "4 / 4", "UX-2: duplicate-text chg-0004 must jump to hunk 3 (4 / 4), not hunk 1");

  // === UX-2b: docx_vs_pdf global char_offset_original + grouped multi-hunk change ===
  const ux2GroupedReport = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      comparison_mode: "docx_vs_pdf",
      original_format: "docx",
      checks: Object.assign(makeBaseReport({}).metadata.checks, {
        visual_status: "skipped_docx_source",
        visual_diff_applicable: false,
        visual_exact_match: null,
      }),
    }),
    page_diffs: [
      {
        slot_index: 0, page_original: null, page_modified: 2, status: "modified",
        strict_similarity: 88, normalized_similarity: 88, exact_match: false,
        change_count: 2, deleted_chars: 3, inserted_chars: 3,
        inline_tokens: [
          { op: "equal", text: "Header " },
          { op: "delete", text: "x" }, { op: "insert", text: "y" },         // hunk 0 (modStart=7)
          { op: "equal", text: " Gia tri: " },                               // modStart=18
          { op: "delete", text: "1" }, { op: "insert", text: "2" },         // hunk 1 (modStart=18)
          { op: "equal", text: "00." },                                      // short equal gap
          { op: "delete", text: "5" }, { op: "insert", text: "9" },         // hunk 2 (modStart=22)
        ],
      },
    ],
    changes: [
      {
        id: "chg-0010", page_original: null, page_modified: 2, change_type: "replace",
        original_text: "x", modified_text: "y",
        context_before: "Header ", context_after: " Gia tri: ",
        char_offset_original: 4980, char_offset_modified: 7,
        deleted_chars: 1, inserted_chars: 1,
        tokens: [{ op: "delete", text: "x" }, { op: "insert", text: "y" }],
        risk_level: "low", risk_codes: [], risk_reasons: [],
      },
      {
        id: "chg-0011", page_original: null, page_modified: 2, change_type: "replace",
        original_text: "100.5", modified_text: "200.9",
        context_before: " Gia tri: ", context_after: "",
        char_offset_original: 5000, char_offset_modified: 18,
        deleted_chars: 2, inserted_chars: 2,
        tokens: [
          { op: "delete", text: "1" }, { op: "insert", text: "2" },
          { op: "equal", text: "00." },
          { op: "delete", text: "5" }, { op: "insert", text: "9" },
        ],
        risk_level: "critical", risk_codes: [], risk_reasons: [],
      },
    ],
  });
  await runWithReport(ux2GroupedReport, "orig.docx");
  elementsById.get("changes-list").querySelectorAll(".change-card")[0].querySelector("button").click();
  assert.strictEqual(
    elementsById.get("hunk-counter").textContent,
    "2 / 3",
    "UX-2b: grouped multi-hunk change in docx_vs_pdf must jump to its first hunk (index 1 -> 2 / 3)"
  );

  // === UX-3: Visual tab badge when visual_pages is empty (visual_scope=none) ===
  const ux3DisabledModified = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      checks: Object.assign(makeBaseReport({}).metadata.checks, {
        visual_status: "disabled",
        visual_exact_match: null,
      }),
    }),
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
      { slot_index: 1, page_original: 2, page_modified: 2, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
      { slot_index: 2, page_original: 3, page_modified: 3, status: "added", strict_similarity: 0, normalized_similarity: 0, exact_match: false, change_count: 1, deleted_chars: 0, inserted_chars: 10, inline_tokens: [] },
    ],
    visual_pages: [],
  });
  await runWithReport(ux3DisabledModified);
  assert.strictEqual(elementsById.get("tab-badge-visual").textContent, "2", "UX-3: visual_scope=none should show changed page count (2), not 0");

  const ux3DisabledAllMatched = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      checks: Object.assign(makeBaseReport({}).metadata.checks, {
        visual_status: "disabled",
        visual_exact_match: null,
      }),
    }),
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
      { slot_index: 1, page_original: 2, page_modified: 2, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
      { slot_index: 2, page_original: 3, page_modified: 3, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
    ],
    visual_pages: [],
  });
  await runWithReport(ux3DisabledAllMatched);
  assert.strictEqual(elementsById.get("tab-badge-visual").textContent, "3", "UX-3: visual_scope=none with all matched pages should show total on-demand pages (3)");

  const ux3VerifiedClean = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      checks: Object.assign(makeBaseReport({}).metadata.checks, {
        visual_status: "completed",
        visual_exact_match: true,
      }),
    }),
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
    ],
    visual_pages: [],
  });
  await runWithReport(ux3VerifiedClean);
  assert.strictEqual(elementsById.get("tab-badge-visual").textContent, "0", "UX-3: completed clean visual check should remain 0");

  const ux3DocxNone = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      comparison_mode: "docx_vs_pdf",
      original_format: "docx",
      checks: Object.assign(makeBaseReport({}).metadata.checks, {
        visual_status: "skipped_docx_source",
        visual_diff_applicable: false,
        visual_exact_match: null,
      }),
    }),
    page_diffs: [
      { slot_index: 0, page_original: null, page_modified: 1, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
      { slot_index: 1, page_original: null, page_modified: 2, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
      { slot_index: 2, page_original: null, page_modified: 3, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
    ],
    visual_pages: [],
  });
  await runWithReport(ux3DocxNone, "orig.docx");
  assert.strictEqual(elementsById.get("tab-badge-visual").textContent, "3", "UX-3: docx_vs_pdf with visual_scope=none should show available preview pages (3)");

  const ux3HybridNone = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, {
      comparison_mode: "docx_via_pdf",
      original_format: "docx",
      checks: Object.assign(makeBaseReport({}).metadata.checks, {
        visual_status: "disabled",
        visual_exact_match: null,
      }),
    }),
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
      { slot_index: 1, page_original: 2, page_modified: 2, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
    ],
    visual_pages: [],
  });
  await runWithReport(ux3HybridNone, "orig.docx");
  assert.strictEqual(elementsById.get("tab-badge-visual").textContent, "2", "UX-3: docx_via_pdf with visual_scope=none should show changed pages (2)");

  const ux3PopulatedVisual = makeBaseReport({
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
      { slot_index: 1, page_original: 2, page_modified: 2, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
      { slot_index: 2, page_original: 3, page_modified: 3, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 1, deleted_chars: 1, inserted_chars: 1, inline_tokens: [] },
    ],
    visual_pages: [
      { page_original: 1, page_modified: 1, diff_pixel_ratio: 1.5, has_visual_diff: true, size_mismatch: false, width: 100, height: 100, diff_boxes: [], pixel_exact_match: false },
      { page_original: 2, page_modified: 2, diff_pixel_ratio: 0.0, has_visual_diff: false, size_mismatch: false, width: 100, height: 100, diff_boxes: [], pixel_exact_match: true },
      { page_original: 3, page_modified: 3, diff_pixel_ratio: 0.5, has_visual_diff: true, size_mismatch: false, width: 100, height: 100, diff_boxes: [], pixel_exact_match: false },
    ],
  });
  await runWithReport(ux3PopulatedVisual);
  assert.strictEqual(elementsById.get("tab-badge-visual").textContent, "2", "UX-3: populated visual_pages should count pages with visual diff (2)");

  // === UX-5a: Natural numeric sorting of chg.id ===
  const sortIds = ["chg-10000", "chg-1000", "chg-9999", "chg-10", "chg-2"];
  const ux5SortReport = makeBaseReport({
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 90, normalized_similarity: 90, exact_match: false, change_count: 5, deleted_chars: 5, inserted_chars: 5, inline_tokens: [] },
    ],
    changes: sortIds.map((id) => ({
      id, page_original: 1, page_modified: 1, change_type: "replace",
      original_text: "a", modified_text: "b", context_before: "", context_after: "",
      char_offset_original: 0, char_offset_modified: 0, deleted_chars: 1, inserted_chars: 1,
      tokens: [], risk_level: "low", risk_codes: [], risk_reasons: [],
    })),
  });
  await runWithReport(ux5SortReport);
  const renderedIds = elementsById.get("changes-list").querySelectorAll(".change-id").map((n) => n.textContent);
  assert.deepStrictEqual(
    renderedIds,
    ["chg-2", "chg-10", "chg-1000", "chg-9999", "chg-10000"],
    "UX-5a: chg.id must sort numerically (chg-10000 after chg-9999)"
  );

  // === UX-5b: Batch pagination for large filtered change lists (> 50 cards) ===
  const manyChanges = [];
  for (let i = 1; i <= 125; i += 1) {
    manyChanges.push({
      id: "chg-" + String(i).padStart(4, "0"),
      page_original: 1, page_modified: 1, change_type: "replace",
      original_text: "old" + i, modified_text: "new" + i, context_before: "", context_after: "",
      char_offset_original: i, char_offset_modified: i, deleted_chars: 4, inserted_chars: 4,
      tokens: [], risk_level: "low", risk_codes: [], risk_reasons: [],
    });
  }
  const ux5BatchReport = makeBaseReport({
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 50, normalized_similarity: 50, exact_match: false, change_count: 125, deleted_chars: 500, inserted_chars: 500, inline_tokens: [] },
    ],
    changes: manyChanges,
  });
  await runWithReport(ux5BatchReport);
  const listEl = elementsById.get("changes-list");
  assert.strictEqual(listEl.querySelectorAll(".change-card").length, 50, "UX-5b: initial batch should render 50 cards");
  const showMoreBtn = listEl.querySelector('[data-action="changes-show-more"]');
  const showAllBtn = listEl.querySelector('[data-action="changes-show-all"]');
  assert.ok(showMoreBtn, "UX-5b: Show more button must exist");
  assert.ok(showAllBtn, "UX-5b: Show all button must exist");
  assert.strictEqual(showMoreBtn.textContent, "Hiển thị thêm (còn 75 mục)");
  assert.strictEqual(showAllBtn.textContent, "Hiện tất cả");

  showMoreBtn.click();
  assert.strictEqual(listEl.querySelectorAll(".change-card").length, 100, "UX-5b: second batch should render 100 cards");
  assert.strictEqual(listEl.querySelector('[data-action="changes-show-more"]').textContent, "Hiển thị thêm (còn 25 mục)");

  listEl.querySelector('[data-action="changes-show-all"]').click();
  assert.strictEqual(listEl.querySelectorAll(".change-card").length, 125, "UX-5b: Show all should render all 125 cards");
  assert.strictEqual(listEl.querySelector('[data-action="changes-show-more"]'), null, "UX-5b: pagination controls should hide once all cards are rendered");

  // Changing filter must reset batch limit back to 50
  const searchEl = elementsById.get("filter-change-search");
  searchEl.value = "old";
  searchEl.dispatchEvent({ type: "input" });
  assert.strictEqual(listEl.querySelectorAll(".change-card").length, 50, "UX-5b: filter change should reset pagination back to 50");

  console.log("ALL_UX_VM_TESTS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    runner_script = tmp_path / "ux_vm_runner.cjs"
    runner_script.write_text(node_script, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(runner_script), str(INDEX_HTML), str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Node VM UX runtime tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_UX_VM_TESTS_PASSED" in proc.stdout
