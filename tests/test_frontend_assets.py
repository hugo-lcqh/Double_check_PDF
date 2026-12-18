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
SUMMARY_SCRIPTS = (
    "summary-clauses.js", "summary-excerpts.js", "summary-content.js", "summary-view.js",
)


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
    """Read the static frontend assets as UTF-8 strings."""
    return {
        "html": INDEX_HTML.read_text(encoding="utf-8"),
        "css": STYLES_CSS.read_text(encoding="utf-8"),
        "js": APP_JS.read_text(encoding="utf-8"),
        **{name: (STATIC_DIR / name).read_text(encoding="utf-8") for name in SUMMARY_SCRIPTS},
    }


@pytest.fixture(scope="module")
def parsed_html(assets: dict[str, str]) -> _HtmlInspector:
    """Parse index.html once for structural and accessibility assertions."""
    inspector = _HtmlInspector()
    inspector.feed(assets["html"])
    inspector.close()
    return inspector


VM_LOADER = """
function loadPageScripts(context) {
  for (const filename of process.argv.slice(3)) {
    vm.runInContext(fs.readFileSync(filename, "utf8"), context, { filename });
  }
}
"""


@pytest.fixture(scope="module")
def page_script_paths(parsed_html: _HtmlInspector) -> list[str]:
    paths = []
    for attrs, _ in parsed_html.script_tags:
        src = attrs.get("src")
        assert src and src.startswith("/static/")
        paths.append(str(STATIC_DIR / src.removeprefix("/static/")))
    return paths


def test_required_static_assets_exist_and_non_empty() -> None:
    """All static assets must exist in src/pdf_checker/static/ and contain content."""
    for asset_path in (INDEX_HTML, STYLES_CSS, APP_JS, *(STATIC_DIR / name for name in SUMMARY_SCRIPTS)):
        assert asset_path.is_file(), f"Missing static asset: {asset_path}"
        content = asset_path.read_text(encoding="utf-8")
        assert len(content.strip()) > 200, f"Static asset appears empty/incomplete: {asset_path}"


@pytest.mark.parametrize("asset_key", ["html", "css", "js", *SUMMARY_SCRIPTS])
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
    assert [attrs.get("src") for attrs, _ in parsed_html.script_tags] == [
        f"/static/{name}" for name in (*SUMMARY_SCRIPTS, "app.js")
    ]
    for attrs, body in parsed_html.script_tags:
        assert "defer" in attrs and "async" not in attrs and "type" not in attrs
        assert not body.strip(), "Inline <script> body is forbidden by CSP script-src 'self'"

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


@pytest.mark.parametrize("asset_key", ["js", *SUMMARY_SCRIPTS])
def test_xss_safe_dom_patterns(assets: dict[str, str], asset_key: str) -> None:
    """All scripts avoid unsafe DOM sinks, inline styling and browser storage."""
    js = assets[asset_key]
    forbidden_patterns = [
        (r"\.innerHTML\b", "innerHTML"),
        (r"\.outerHTML\b", "outerHTML"),
        (r"\.insertAdjacentHTML\b", "insertAdjacentHTML"),
        (r"\bdocument\.write(?:ln)?\s*\(", "document.write"),
        (r"\beval\s*\(", "eval"),
        (r"\bnew\s+Function\s*\(", "new Function"),
        (r"\bDOMParser\b", "DOMParser"),
        (r"""setAttribute\(\s*["']style["']""", "inline style attribute"),
        (r"\.style\s*\[|\bcssText\b", "inline styling"),
    ]
    for pattern, label in forbidden_patterns:
        assert not re.search(pattern, js), f"Forbidden sink '{label}' found in {asset_key}"

    zero_storage_patterns = [
        (r"\blocalStorage\b", "localStorage"),
        (r"\bsessionStorage\b", "sessionStorage"),
        (r"\bindexedDB\b", "indexedDB"),
        (r"\bdocument\.cookie\b", "document.cookie"),
        (r"\.style\.", "dynamic inline element.style.*"),
    ]
    for pattern, label in zero_storage_patterns:
        assert not re.search(pattern, js), f"Forbidden pattern '{label}' found in {asset_key}"

    if asset_key != "js":
        assert not re.search(r"\b(fetch|XMLHttpRequest|WebSocket|EventSource|sendBeacon)\b", js)
        return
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
    """Verify Vietnamese legal UI copy, 4 UI states, verdict banners, KPIs, and 3 streamlined tabs."""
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
        "So sánh hai bản hợp đồng",
        "So sánh ngay",
        "Tùy chọn nâng cao",
        "Xử lý 100% trên máy này · không lưu tài liệu",
        "Giống nhau tuyệt đối (Strict)",
        "Giống nhau nội dung (Normalized)",
        "Tải báo cáo HTML",
        "JSON",
        "Chi tiết kỹ thuật",
        "Điểm khác biệt",
        "Hình ảnh trang",
        "Chữ ẩn &amp; ký tự lạ",
    ]
    for snippet in required_copy:
        assert snippet in combined, f"Expected Vietnamese UI copy missing: {snippet}"

    # Verify all 4 UI states exist in HTML
    for state_id in ("state-empty", "state-loading", "state-error", "report-workspace"):
        assert state_id in parsed_html.ids, f"Missing UI state container #{state_id}"

    # Verify all result tabs and tabpanels exist.
    for tab_id, panel_id in (
        ("tab-summary", "panel-summary"),
        ("tab-changes", "panel-changes"),
        ("tab-visual", "panel-visual"),
        ("tab-anomalies", "panel-anomalies"),
    ):
        assert tab_id in parsed_html.ids
        assert panel_id in parsed_html.ids
    assert "tab-char-diff" not in parsed_html.ids
    assert "panel-char-diff" not in parsed_html.ids
    assert "btn-detail-jump-char" not in parsed_html.ids
    assert "btn-visual-zoom-fit" not in parsed_html.ids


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
    assert [attrs["id"] for attrs in tab_elements] == [
        "tab-summary", "tab-changes", "tab-visual", "tab-anomalies",
    ]
    for tab_attrs in tab_elements:
        assert "aria-selected" in tab_attrs
        assert "aria-controls" in tab_attrs

    css = assets["css"]
    assert ":focus-visible" in css, "CSS must define accessible :focus-visible outlines"
    assert "#curtain-slider:focus-visible" in css, "CSS must show visible focus indicator for Curtain Slider"
    assert 'data-visual-zoom="125"] .curtain-stage { width: 125%; max-width: none; flex-shrink: 0; }' in css
    assert 'data-visual-zoom="200"] .curtain-stage { width: 200%; max-width: none; flex-shrink: 0; }' in css
    assert 'data-visual-zoom="125"] .curtain-viewport' in css and "justify-content: flex-start;" in css
    assert "@media (max-width: 1024px)" in css, "CSS must define tablet responsive breakpoint"
    assert "@media (max-width: 680px)" in css, "CSS must define mobile responsive breakpoint"
    assert "-apple-system" in css and "sans-serif" in css, "CSS must use offline system font stack"


def test_summary_row_cards_use_only_mobile_styles(assets: dict[str, str]) -> None:
    css = assets["css"]
    wide, mobile = css.split("@media (max-width: 480px)", 1)
    assert re.search(r"\.summary-file-label\s*\{\s*display: none;", wide)
    assert re.search(r"\.summary-table\s*\{[^}]*table-layout: fixed;", wide)
    assert re.search(r"\.summary-table tbody tr\s*\{\s*display: grid;", mobile)
    assert re.search(r"\.summary-table tbody\s*\{[^}]*min-width: 0;", mobile)
    assert re.search(r"\.summary-file-label\s*\{\s*display: block;", mobile)


def test_t1_design_tokens_a11y_and_contextual_shell(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify T1 design tokens, a11y baseline (no nested interactive dropzone, 44px), and contextual header/verdict."""
    css = assets["css"]
    html = assets["html"]

    # Design tokens (WCAG AA palette from spec.md 2.1)
    for token_decl in (
        "--bg: #F5F6F8;",
        "--surface: #FFFFFF;",
        "--accent: #2F4BD8;",
        "--ink: #0F172A;",
        "--muted: #5B6474;",
        "--critical-fg: #9B1C12;",
        "--critical-bg: #FDE8E7;",
        "--safe-fg: #0A5229;",
        "--safe-bg: #E7F6EC;",
        "outline: 3px solid #2F4BD8;",
        "min-height: 44px;",
    ):
        assert token_decl in css, f"Missing expected T1 token/a11y rule in styles.css: {token_decl}"

    # CSP-safe risk distribution bar selectors [data-pct="0"]..[data-pct="100"]
    assert '.risk-seg[data-pct="0"] { --pct: 0%; }' in css
    assert '.risk-seg[data-pct="50"] { --pct: 50%; }' in css
    assert '.risk-seg[data-pct="100"] { --pct: 100%; }' in css

    # No nested interactive dropzones: <section id="dropzone-*"> must NOT carry role="button" or tabindex
    tags_by_id = {
        attrs.get("id"): (tag, attrs) for tag, attrs in parsed_html.tags if attrs.get("id")
    }
    for dz_id in ("dropzone-original", "dropzone-modified"):
        tag, attrs = tags_by_id[dz_id]
        assert tag == "section", f"#{dz_id} should be a semantic <section>, got <{tag}>"
        assert attrs.get("role") != "button", f"#{dz_id} must not use role='button' (nested interactive control)"
        assert "tabindex" not in attrs, f"#{dz_id} must not carry tabindex (nested interactive control)"

    # Brand title is not <h1>; upload screen and verdict each own their screen <h1>
    header_h1 = re.search(r"<header[^>]*>.*?<h1\b.*?</header>", html, re.DOTALL)
    assert header_h1 is None, "Header brand must use <span>, not <h1>"
    assert tags_by_id["upload-heading"][0] == "h1"
    assert tags_by_id["verdict-label"][0] == "h1"

    # Required T1 interactive IDs & datalist
    for req_id in (
        "header-status-pills",
        "header-report-pair",
        "header-orig-name",
        "header-mod-name",
        "header-report-actions",
        "btn-pick-original",
        "btn-pick-modified",
        "upload-mode-pill",
        "upload-mode-desc",
        "btn-toggle-advanced",
        "advanced-options-panel",
        "ocr-lang-presets",
        "stat-changes-count",
        "stat-similarity-value",
        "stat-anomalies-count",
        "risk-dist-bar",
        "risk-seg-critical",
        "risk-seg-high",
        "risk-seg-medium",
        "risk-seg-low",
    ):
        assert req_id in parsed_html.ids, f"Missing T1 element #{req_id}"


def test_t2_two_tier_diff_and_master_detail_contracts(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify T2 two-tier diff CSS/JS contracts and Tab 1 & Tab 4 Master/Detail markup."""
    css = assets["css"]
    js = assets["js"]

    # Two-tier diff classes & WCAG AA tokens (ADR-02, Results.dc.html)
    for css_snippet in (
        "--diff-del-bg: #FDE3E1;",
        "--diff-del-fg: #8F1409;",
        "--diff-del-strong-bg: #F7B4AC;",
        "--diff-del-strong-fg: #6E0D05;",
        "--diff-ins-bg: #D5F1DF;",
        "--diff-ins-fg: #0A5229;",
        "--diff-ins-strong-bg: #9EDFB7;",
        "--diff-ins-strong-fg: #053A1B;",
        ".diff-del-strong {",
        ".diff-ins-strong {",
        "text-decoration: line-through;",
        "text-decoration: underline;",
        "text-underline-offset: 3px;",
        "grid-template-columns: minmax(340px, 410px) minmax(0, 1fr);",
        "background: #0F172A;",
        ".detail-hero-box {",
        ".detail-hero-diff {",
        "font-size: 28px;",
        ".change-side-text {",
        "font-size: 18px;",
        "line-height: 1.75;",
        ".anomalies-workspace",
        ".anomaly-detail-pane",
    ):
        assert css_snippet in css, f"Missing expected T2 CSS rule: {css_snippet}"

    # Two-tier diff reusable helpers in app.js
    for helper_name in (
        "computeTwoTierPair",
        "buildTwoTierTokenRuns",
        "buildTwoTierChangeData",
        "visualizeInvisibleWhitespace",
        "extractLeftWordBoundary",
        "extractRightWordBoundary",
        "appendDiffSegs",
    ):
        assert helper_name in js, f"Missing T2 two-tier diff helper '{helper_name}' in app.js"

    # Required Tab 1 & Tab 4 Master/Detail HTML IDs
    for req_id in (
        "changes-workspace",
        "changes-master-pane",
        "change-detail-pane",
        "detail-risk-badge",
        "detail-nav-counter",
        "detail-title",
        "btn-detail-back",
        "btn-detail-prev",
        "btn-detail-next",
        "btn-detail-review",
        "btn-detail-jump-visual",
        "anomalies-empty-state",
        "anomalies-workspace",
        "anomalies-master-pane",
        "anomalies-list",
        "anomaly-detail-pane",
        "anomaly-detail-risk",
        "anomaly-detail-title",
        "anomaly-detail-body",
        "btn-anomaly-back",
        "btn-anomaly-prev",
        "btn-anomaly-next",
        "btn-anomaly-jump-visual",
    ):
        assert req_id in parsed_html.ids, f"Missing T2 Master/Detail element #{req_id}"


def test_t3_parallel_doc_visual_svg_and_responsive_contracts(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify Visual tab default Overlay layout, 3-button zoom, CSP-safe SVG diff_boxes, sidebar, and responsive rules."""
    css = assets["css"]
    js = assets["js"]
    html = assets["html"]

    # Visual segmented control, #0F172A active page chip, 2-col workspace, CSP-safe SVG bboxes, sidebar & risk dot classes
    for css_snippet in (
        ".r-critical {",
        ".r-high {",
        ".r-medium {",
        ".r-low {",
        ".seg {",
        ".seg-b.is-active {",
        ".page-chip.is-active {",
        "background: #0F172A;",
        ".visual-workspace {",
        "grid-template-columns: minmax(0, 1fr) minmax(300px, 360px);",
        ".visual-canvas-panel {",
        "background: var(--surface-visual);",
        ".visual-bbox-svg {",
        ".visual-bbox-rect.bx-del {",
        ".visual-bbox-rect.bx-ins {",
        ".visual-bbox-rect.bx-mod {",
        ".visual-bbox-rect.bx-sel {",
        ".visual-regions-aside {",
        ".reg-on {",
        # Responsive breakpoints (<= 1024px, <= 960px, <= 680px)
        "@media (max-width: 1024px)",
        "@media (max-width: 960px)",
        "@media (max-width: 680px)",
    ):
        assert css_snippet in css, f"Missing expected Visual/Responsive CSS rule: {css_snippet}"

    # Required Visual HTML IDs & Vietnamese copy
    for req_id in (
        "visual-page-chips",
        "select-visual-page",
        "visual-layout-group",
        "btn-visual-layout-overlay",
        "btn-visual-layout-tri",
        "btn-visual-layout-curtain",
        "visual-zoom-group",
        "btn-visual-zoom-out",
        "btn-visual-zoom-reset",
        "btn-visual-zoom-in",
        "select-ondemand-dpi",
        "btn-load-visual-page",
        "visual-stage",
        "visual-legend",
        "visual-docx-note",
        "visual-regions-aside",
        "visual-regions-title",
        "visual-regions-hint",
        "visual-regions-list",
    ):
        assert req_id in parsed_html.ids, f"Missing Visual HTML element #{req_id}"

    # Segmented control order: Chồng lớp (first & active) | Song song | Kéo màn
    overlay_idx = html.index('id="btn-visual-layout-overlay"')
    tri_idx = html.index('id="btn-visual-layout-tri"')
    curtain_idx = html.index('id="btn-visual-layout-curtain"')
    assert overlay_idx < tri_idx < curtain_idx, (
        "Visual segmented control must order Chồng lớp -> Song song -> Kéo màn"
    )
    assert "Chồng lớp" in html
    assert "Song song" in html
    assert "Kéo màn" in html

    # No duplicate "Vừa khung" button inside #visual-zoom-group (exactly 3 zoom buttons)
    zoom_match = re.search(r'<div id="visual-zoom-group"[^>]*>(.*?)</div>', html, re.DOTALL)
    assert zoom_match is not None
    zoom_buttons = re.findall(r'<button\b', zoom_match.group(1))
    assert len(zoom_buttons) == 3, f"Expected 3 zoom buttons (−, Vừa khung/%, +), got {len(zoom_buttons)}"
    assert "btn-visual-zoom-fit" not in html

    # Required Visual JS helpers, default layout = "overlay", & CSP-safe SVG creation
    for js_snippet in (
        'layout: "overlay"',
        'state.visual.layout = "overlay"',
        "findPageDiffForVisualSlot",
        "normalizeDiffBox",
        "buildVisualBboxSvg",
        "renderVisualRegionsSidebar",
        "document.createElementNS(",
        'viewBox", "0 0 1000 1000"',
        'preserveAspectRatio", "none"',
    ):
        assert js_snippet in js, f"Missing Visual JS implementation detail: {js_snippet}"


def test_ui_compare_refine_aligned_split_and_list_shrink_guard(
    assets: dict[str, str],
) -> None:
    """Verify 2-column aligned comparison for all change types and flex-shrink: 0 card overlap guard."""
    css = assets["css"]
    js = assets["js"]

    # 1. Left-column master list card overlap guard (flex-shrink: 0 on .change-card and .anomaly-item)
    change_card_rule = re.search(r"\.change-card\s*\{([^}]*)\}", css)
    assert change_card_rule is not None and "flex-shrink: 0;" in change_card_rule.group(1), (
        ".change-card must set flex-shrink: 0 to prevent card overlap inside scrollable flex list"
    )
    anomaly_item_rule = re.search(r"\.anomaly-item,\s*\.anomaly-item-btn\s*\{([^}]*)\}", css)
    assert anomaly_item_rule is not None and "flex-shrink: 0;" in anomaly_item_rule.group(1), (
        ".anomaly-item / .anomaly-item-btn must set flex-shrink: 0 to prevent card overlap"
    )

    # 2. Direct 2-column aligned comparison & clean multi-line block diff CSS rules
    for css_snippet in (
        ".change-pair-grid.compare-align-grid {",
        ".compare-row {",
        ".compare-empty-slot {",
        ".diff-block-lines {",
        ".diff-block-ins {",
        "background: #F2FBF5;",
        "border-left: 4px solid #16A34A;",
        ".diff-block-del {",
        "background: #FEF4F3;",
        "border-left: 4px solid #D92D20;",
        ".compare-ctx-b",
    ):
        assert css_snippet in css, f"Missing UI-compare-refine CSS rule: {css_snippet}"

    # 3. JS helpers for clean block lines, empty slot, aligned context rows & scroll sync
    for js_snippet in (
        "buildCleanBlockLines",
        "buildCompareEmptySlot",
        "buildCompareContextRow",
        "bindSyncedDetailScroll",
        "So sánh trực tiếp Bản gốc (A) và Bản kiểm tra (B)",
        "Giống nhau · Ngay trước chỗ đổi",
        "Giống nhau · Ngay sau chỗ đổi",
    ):
        assert js_snippet in js, f"Missing UI-compare-refine JS helper/copy: {js_snippet}"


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
        if field_name in {"slot_index", "ocr_lang", "inline_tokens"}:
            # ocr_lang is sent in request; slot_index is derived from page_diffs index;
            # inline_tokens was specific to the removed "Văn bản song song" tab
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


@pytest.mark.parametrize("name", [*SUMMARY_SCRIPTS, "app.js"])
def test_scripts_pass_node_syntax_check(name: str) -> None:
    """Validate the browser scripts with ``node --check``."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")
    proc = subprocess.run(
        [node_bin, "--check", str(STATIC_DIR / name)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"{name} failed node --check:\n{proc.stderr}"


def test_ux_fixes_static_contracts(assets: dict[str, str]) -> None:
    """Verify static contracts for UX-1, UX-3, and UX-5 in app.js."""
    js = assets["js"]

    # UX-1: page slot resolution handles null sides and Font Drift
    assert "resolveSlotIndexForChange" in js
    assert "findSlotIndexesForChange" in js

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
    page_script_paths: list[str],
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
const htmlText = fs.readFileSync(htmlPath, "utf8");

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
    this.max = 100;
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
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
  if (tag === "svg") {
    node.namespaceURI = "http" + "://www.w3.org/2000/svg";
  }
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

const docListeners = new Map();
const mockDocument = {
  readyState: "complete",
  activeElement: null,
  body: rootBody,
  getElementById(id) { return elementsById.get(id) || null; },
  createElement(tag) { return new MockNode(tag); },
  createElementNS(ns, tag) {
    const n = new MockNode(tag);
    n.namespaceURI = ns;
    return n;
  },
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
  addEventListener(type, fn) {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
  },
  dispatchEvent(event) {
    const evt = Object.assign({
      preventDefault() {},
      stopPropagation() {},
    }, event);
    (docListeners.get(evt.type) || []).forEach((fn) => fn.call(mockDocument, evt));
  },
};

let queuedReport = null;
const visualPageCalls = [];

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
  fetch: async (url, opts) => {
    if (url === "/api/health") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          version: "0.4.0b1",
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
    if (url === "/api/visual-page") {
      const entries = opts && opts.body && Array.isArray(opts.body.entries) ? opts.body.entries : [];
      const map = Object.fromEntries(entries);
      visualPageCalls.push(map);
      const previewOnly = map.preview_only === "true";
      const samplePng = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
      return {
        ok: true,
        status: 200,
        json: async () => ({
          page_original: previewOnly ? null : Number(map.page_original || 1),
          page_modified: Number(map.page_modified || 1),
          diff_pixel_ratio: previewOnly ? 0 : 0.75,
          has_visual_diff: !previewOnly,
          size_mismatch: false,
          width: 400,
          height: 560,
          diff_boxes: previewOnly ? [] : [{ x0: 0.1, y0: 0.15, x1: 0.45, y1: 0.25 }],
          original_png_b64: previewOnly ? null : samplePng,
          modified_png_b64: samplePng,
          diff_png_b64: previewOnly ? null : samplePng,
          pixel_exact_match: previewOnly ? null : false,
        }),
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
loadPageScripts(sandbox);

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
  assert.strictEqual(elementsById.get("footer-version").textContent, "Phiên bản v0.4.0-beta.1");
  const pageFilter = elementsById.get("filter-change-page");
  pageFilter.value = "1";
  pageFilter.dispatchEvent({ type: "change" });
  assert.strictEqual(
    elementsById.get("changes-filter-summary").textContent,
    "Đang hiển thị 1 / 1 điểm thay đổi.",
    "UX-1a: Font-drift page filter should match slot 1"
  );
  const selectBtn1 = elementsById.get("changes-list").querySelector(".change-item-select");
  assert.ok(selectBtn1, "UX-1a: Master item select button must exist");
  selectBtn1.click();
  elementsById.get("btn-detail-jump-visual").click();
  assert.strictEqual(
    elementsById.get("select-visual-page").value,
    "1",
    "UX-1a: Font-drift jump-to-visual button should navigate to slot 1, not slot 0"
  );
  elementsById.get("tab-changes").click();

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
  const renderedChanges = elementsById.get("changes-list").querySelectorAll(".change-card");
  const renderedIds = renderedChanges.map((n) => n.getAttribute("data-change-id"));
  assert.deepStrictEqual(
    renderedIds,
    ["chg-2", "chg-10", "chg-1000", "chg-9999", "chg-10000"],
    "UX-5a: chg.id must sort numerically (chg-10000 after chg-9999)"
  );
  assert.ok(renderedChanges.every((card) => !card.textContent.includes(card.getAttribute("data-change-id"))));
  assert.doesNotMatch(elementsById.get("detail-meta-location").textContent, /chg-/);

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

  // === UX-SHELL & T1: Contextual Header, Advanced Options, Verdict Card, Compact Mode & Risk Bar ===
  assert.strictEqual(mockDocument.body.classList.contains("has-report"), true, "T1: body.has-report enabled when viewing report");
  assert.strictEqual(elementsById.get("upload-section").classList.contains("is-collapsed"), true, "UX-SHELL: upload auto-collapses on report");
  assert.strictEqual(elementsById.get("header-status-pills").classList.contains("hidden"), true, "T1: header hides system pills when viewing report");
  assert.strictEqual(elementsById.get("header-report-pair").classList.contains("hidden"), false, "T1: header shows file pair when viewing report");
  assert.strictEqual(elementsById.get("header-report-actions").classList.contains("hidden"), false, "T1: header shows report actions when viewing report");
  assert.strictEqual(elementsById.get("header-orig-name").textContent, "orig.pdf");
  assert.strictEqual(elementsById.get("header-mod-name").textContent, "mod.pdf");
  assert.strictEqual(elementsById.get("verdict-tech-details").classList.contains("hidden"), true, "UX-SHELL: tech drawer closed when complete");
  elementsById.get("btn-toggle-checks-drawer").click();
  assert.strictEqual(elementsById.get("verdict-tech-details").classList.contains("hidden"), false, "UX-SHELL: tech drawer opens on toggle");
  assert.strictEqual(elementsById.get("btn-toggle-checks-drawer").getAttribute("aria-expanded"), "true");
  elementsById.get("btn-expand-upload").click();
  assert.strictEqual(elementsById.get("upload-section").classList.contains("is-collapsed"), false, "UX-SHELL: expand opens upload form");
  assert.strictEqual(mockDocument.body.classList.contains("has-report"), false, "T1: body.has-report off while upload form expanded");
  assert.strictEqual(elementsById.get("header-status-pills").classList.contains("hidden"), false, "T1: header restores system pills when upload expanded");
  assert.strictEqual(elementsById.get("report-workspace").classList.contains("hidden"), false, "UX-SHELL: expand preserves report");
  assert.strictEqual(elementsById.get("file-name-original").textContent, "orig.pdf", "UX-SHELL: expand preserves selected files");

  // Advanced options panel toggle
  assert.strictEqual(elementsById.get("advanced-options-panel").classList.contains("hidden"), true, "T1: advanced options hidden by default");
  assert.strictEqual(elementsById.get("btn-toggle-advanced").getAttribute("aria-expanded"), "false");
  elementsById.get("btn-toggle-advanced").click();
  assert.strictEqual(elementsById.get("advanced-options-panel").classList.contains("hidden"), false, "T1: advanced options opens on toggle");
  assert.strictEqual(elementsById.get("btn-toggle-advanced").getAttribute("aria-expanded"), "true");
  elementsById.get("btn-toggle-advanced").click();
  assert.strictEqual(elementsById.get("advanced-options-panel").classList.contains("hidden"), true);

  elementsById.get("btn-collapse-upload").click();
  assert.strictEqual(elementsById.get("upload-section").classList.contains("is-collapsed"), true, "UX-SHELL: collapse re-collapses upload");
  assert.strictEqual(mockDocument.body.classList.contains("has-report"), true, "T1: body.has-report restored on collapse");

  // T1 Verdict Card: 3 hero stats, Vietnamese similarity comma, CSP-safe risk bar, compact mode on Tab 2/3/4, anomaly warn badge
  const t1VerdictReport = makeBaseReport({
    verdict: "HIGH_RISK_ALERT",
    verdict_label: "CẢNH BÁO RỦI RO CAO",
    verdict_summary: "Phát hiện thay đổi nghiêm trọng về giá trị hợp đồng.",
    similarity: {
      strict_similarity: 95.2,
      normalized_similarity: 95.8,
      strict_exact_match: false,
      normalized_exact_match: false,
      original_char_count: 1000,
      modified_char_count: 1005,
      total_deleted_chars: 18,
      total_inserted_chars: 23,
    },
    risk_summary: { critical: 6, high: 0, medium: 1, low: 1, anomaly_count: 2, total_changes: 8 },
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 95.2, normalized_similarity: 95.8, exact_match: false, change_count: 8, deleted_chars: 18, inserted_chars: 23, inline_tokens: [{ op: "delete", text: "500" }, { op: "insert", text: "550" }] },
    ],
    changes: [
      { id: "chg-0001", page_original: 1, page_modified: 1, change_type: "replace", original_text: "500", modified_text: "550", context_before: "", context_after: "", deleted_chars: 3, inserted_chars: 3, tokens: [{ op: "delete", text: "500" }, { op: "insert", text: "550" }], risk_level: "critical", risk_codes: [], risk_reasons: [] },
    ],
    anomalies: [
      { id: "anom-0001", document_side: "modified", page_num: 1, anomaly_type: "invisible_unicode", risk_level: "high", description: "ZWSP", snippet: "a", codepoints: ["U+200B"], bbox: null },
      { id: "anom-0002", document_side: "modified", page_num: 1, anomaly_type: "white_or_camouflaged_text", risk_level: "high", description: "White text", snippet: "b", codepoints: [], bbox: null },
    ],
  });
  await runWithReport(t1VerdictReport, "hop_dong_goc.docx");
  assert.strictEqual(elementsById.get("upload-mode-pill").textContent, "Word ↔ PDF", "T1: Word original updates mode pill");
  assert.strictEqual(elementsById.get("file-chip-badge-original").textContent, "DOCX", "T1: Word original chip displays DOCX");
  assert.strictEqual(elementsById.get("btn-swap").disabled, true, "T1: Swap disabled when A is .docx");
  assert.strictEqual(elementsById.get("verdict-label").textContent, "Không khớp — có 6 thay đổi nghiêm trọng");
  assert.strictEqual(elementsById.get("stat-changes-count").textContent, "8");
  assert.strictEqual(elementsById.get("stat-similarity-value").textContent, "95,8%", "T1: similarity uses Vietnamese decimal comma");
  assert.strictEqual(elementsById.get("stat-anomalies-count").textContent, "2");
  assert.strictEqual(elementsById.get("stat-anomalies-count").classList.contains("is-warn"), true);
  assert.strictEqual(elementsById.get("tab-badge-anomalies").classList.contains("is-warn"), true, "T1: anomaly tab badge turns warn when > 0");
  // Risk bar data-pct sum = 100 and zero-count high segment is hidden
  assert.strictEqual(elementsById.get("risk-seg-high").classList.contains("hidden"), true);
  const pctSum =
    Number(elementsById.get("risk-seg-critical").getAttribute("data-pct")) +
    Number(elementsById.get("risk-seg-high").getAttribute("data-pct")) +
    Number(elementsById.get("risk-seg-medium").getAttribute("data-pct")) +
    Number(elementsById.get("risk-seg-low").getAttribute("data-pct"));
  assert.strictEqual(pctSum, 100, "T1: CSP-safe risk bar percentages sum to 100");
  // Compact mode toggles on Tab Visual / Anomalies and restores full mode on Tab Changes
  assert.strictEqual(elementsById.get("verdict-banner").classList.contains("is-compact"), false, "T1: Tab 1 shows full verdict card");
  elementsById.get("tab-visual").click();
  assert.strictEqual(elementsById.get("verdict-banner").classList.contains("is-compact"), true, "T1: Tab Visual switches verdict to compact mode");
  assert.ok(elementsById.get("verdict-compact-stats").textContent.includes("95,8%"));
  elementsById.get("tab-changes").click();
  assert.strictEqual(elementsById.get("verdict-banner").classList.contains("is-compact"), false, "T1: returning to Tab 1 restores full verdict card");
  // Clicking #btn-jump-anomalies jumps to Tab Anomalies
  elementsById.get("btn-jump-anomalies").click();
  assert.strictEqual(elementsById.get("tab-anomalies").classList.contains("is-active"), true, "T1: stat anomaly button jumps to Tab Anomalies");
  assert.strictEqual(elementsById.get("verdict-banner").classList.contains("is-compact"), true, "T1: Tab Anomalies uses compact verdict mode");

  // === UX-TAB1: Master-Detail + Smart Layout + Focus Mode + Review Checklist ===
  const longAppendix = ("Phu luc hop dong dieu khoan bo sung chi tiet.\n").repeat(25);
  const tab1Report = makeBaseReport({
    metadata: Object.assign(makeBaseReport({}).metadata, { incomplete: true }),
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 92, normalized_similarity: 94, exact_match: false, change_count: 2, deleted_chars: 11, inserted_chars: 11, inline_tokens: [{ op: "delete", text: "500.000.000" }, { op: "insert", text: "550.000.000" }] },
      { slot_index: 1, page_original: 2, page_modified: 2, status: "modified", strict_similarity: 60, normalized_similarity: 60, exact_match: false, change_count: 2, deleted_chars: 0, inserted_chars: longAppendix.length, inline_tokens: [{ op: "insert", text: longAppendix }] },
    ],
    changes: [
      {
        id: "chg-0001", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: "500.000.000", modified_text: "550.000.000",
        context_before: "Gia tri ", context_after: " VND",
        deleted_chars: 11, inserted_chars: 11,
        tokens: [{ op: "delete", text: "500.000.000" }, { op: "insert", text: "550.000.000" }],
        risk_level: "critical", risk_codes: ["FINANCIAL_OR_PERCENT_CHANGED"], risk_reasons: ["Gia tri hop dong thay doi"],
      },
      {
        id: "chg-0002", page_original: 2, page_modified: 2, change_type: "insert",
        original_text: "", modified_text: longAppendix,
        context_before: "Dieu 10.", context_after: "",
        deleted_chars: 0, inserted_chars: longAppendix.length,
        tokens: [{ op: "insert", text: longAppendix }],
        risk_level: "high", risk_codes: ["CLAUSE_ADDED"], risk_reasons: ["Them phu luc moi"],
      },
      {
        id: "chg-0003", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: " ", modified_text: "  ",
        context_before: "", context_after: "",
        deleted_chars: 1, inserted_chars: 2,
        tokens: [{ op: "delete", text: " " }, { op: "insert", text: "  " }],
        risk_level: "low", risk_codes: [], risk_reasons: [],
      },
      {
        id: "chg-0004", page_original: 2, page_modified: 2, change_type: "delete",
        original_text: "Ghi chu phu", modified_text: "",
        context_before: "", context_after: "",
        deleted_chars: 11, inserted_chars: 0,
        tokens: [{ op: "delete", text: "Ghi chu phu" }],
        risk_level: "low", risk_codes: [], risk_reasons: [],
      },
    ],
  });
  await runWithReport(tab1Report);
  // Incomplete report keeps tech details drawer CLOSED by default (WIN-UI-FIX #1), opens on user toggle
  assert.strictEqual(elementsById.get("verdict-tech-details").classList.contains("hidden"), true, "UX-SHELL: incomplete report keeps tech drawer closed by default");
  assert.strictEqual(elementsById.get("btn-toggle-checks-drawer").getAttribute("aria-expanded"), "false");
  assert.strictEqual(elementsById.get("warnings-banner").open, false, "WIN-UI-FIX #1: warnings <details> is collapsed by default");
  elementsById.get("btn-toggle-checks-drawer").click();
  assert.strictEqual(elementsById.get("verdict-tech-details").classList.contains("hidden"), false, "UX-SHELL: tech drawer opens on user click");
  assert.strictEqual(elementsById.get("btn-toggle-checks-drawer").getAttribute("aria-expanded"), "true");
  elementsById.get("btn-toggle-checks-drawer").click();
  assert.strictEqual(elementsById.get("verdict-tech-details").classList.contains("hidden"), true, "UX-SHELL: tech drawer closes on second click");

  // Focus Mode defaults to important (2 critical+high, hiding 2 low)
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 2, "Focus Mode: 2 important items visible");
  assert.strictEqual(elementsById.get("btn-show-all-from-focus").textContent, "Hiện thêm 2 khác biệt định dạng (Thấp)");
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "1 / 2");

  // Default replace view is split (.change-pair-grid), switchable to inline (.inline-diff-box)
  const detailBody = elementsById.get("change-detail-body");
  assert.ok(detailBody.querySelector(".change-pair-grid"), "Master-Detail: replace defaults to 2-column split view");
  detailBody.querySelector('[data-detail-view="inline"]').click();
  assert.ok(detailBody.querySelector(".inline-diff-box"), "Master-Detail: replace switches to inline view");
  assert.strictEqual(detailBody.querySelector(".change-pair-grid"), null);

  // Step Next via button -> chg-0002 (long insert) supports BOTH inline & 2-column aligned split view with clean block lines
  elementsById.get("btn-detail-next").click();
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "2 / 2");
  // Currently in inline mode from line above: shows .inline-diff-box + clean .diff-block-lines.diff-block-ins
  assert.ok(detailBody.querySelector(".inline-diff-box"), "Direct Compare: long insert supports inline view");
  const inlineBlock = detailBody.querySelector(".diff-block-ins");
  assert.ok(inlineBlock && inlineBlock.classList.contains("diff-block-lines"), "Direct Compare: long insert renders clean block lines in inline view");
  // Switch back to default 2-column split mode -> aligned A (empty slot) <-> B (clean block lines) + aligned context_before
  detailBody.querySelector('[data-detail-view="split"]').click();
  assert.ok(detailBody.querySelector(".change-pair-grid"), "Direct Compare: insert renders 2-column aligned split grid");
  assert.ok(detailBody.querySelector(".compare-align-grid"), "Direct Compare: insert uses .compare-align-grid");
  assert.ok(detailBody.querySelector(".change-side-orig").querySelector(".compare-empty-slot"), "Direct Compare: side A renders dashed empty slot for insert");
  const modBlock = detailBody.querySelector(".change-side-mod").querySelector(".diff-block-lines");
  assert.ok(modBlock && modBlock.classList.contains("diff-block-ins"), "Direct Compare: side B renders clean .diff-block-ins for long insert");
  assert.strictEqual(modBlock.querySelectorAll(".diff-ins").length, 0, "Direct Compare: long insert block lines must not apply dense underline <ins> to every line");
  const ctxBeforeRow = detailBody.querySelector(".compare-row-before");
  assert.ok(ctxBeforeRow, "Direct Compare: renders aligned context-before row on both sides");
  assert.strictEqual(ctxBeforeRow.querySelectorAll(".compare-ctx-cell").length, 2, "Direct Compare: context-before anchors both A and B");
  const scrollBox = detailBody.querySelector(".detail-scroll-box");
  assert.ok(scrollBox && !scrollBox.classList.contains("is-expanded"), "Direct Compare: long insert starts bounded");
  const expandBtn = detailBody.querySelector('[data-action="toggle-detail-expand"]');
  assert.ok(expandBtn && expandBtn.textContent === "Mở rộng toàn bộ");
  expandBtn.click();
  assert.ok(detailBody.querySelector(".detail-scroll-box").classList.contains("is-expanded"), "Direct Compare: expand removes max-height");
  assert.strictEqual(detailBody.querySelector('[data-action="toggle-detail-expand"]').textContent, "Thu gọn");

  // Keyboard shortcut K steps back to 1 / 2 (when not in input)
  mockDocument.activeElement = null;
  mockDocument.dispatchEvent({ type: "keydown", key: "k" });
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "1 / 2", "Keyboard K should step to previous item");
  // Keyboard shortcut ignored while typing in search input
  mockDocument.activeElement = elementsById.get("filter-change-search");
  mockDocument.dispatchEvent({ type: "keydown", key: "j" });
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "1 / 2", "Keyboard J must be ignored inside INPUT");
  mockDocument.activeElement = null;

  // Jump to Visual Tab from detail toolbar (slot 1 for chg-0002 on page 2)
  elementsById.get("btn-detail-next").click();
  elementsById.get("btn-detail-jump-visual").click();
  assert.strictEqual(elementsById.get("tab-visual").classList.contains("is-active"), true, "Jump visual activates Tab 3");
  assert.strictEqual(elementsById.get("select-visual-page").value, "1", "Jump visual selects matching page slot 1");
  elementsById.get("tab-changes").click();

  // Review Checklist: toggle via detail button and master checkbox
  assert.strictEqual(elementsById.get("review-progress-text").textContent, "Đã xem 0 / 2 điểm");
  assert.strictEqual(elementsById.get("review-progress-bar").value, 0);
  assert.strictEqual(elementsById.get("btn-detail-review").textContent, "Đánh dấu đã xem");
  elementsById.get("btn-detail-review").click();
  assert.strictEqual(elementsById.get("review-progress-text").textContent, "Đã xem 1 / 2 điểm");
  assert.strictEqual(elementsById.get("review-progress-bar").value, 50);
  assert.strictEqual(elementsById.get("btn-detail-review").textContent, "✓ Đã xem điểm này");
  assert.strictEqual(elementsById.get("btn-detail-review").classList.contains("btn-done"), true);

  // Filter Unreviewed hides reviewed item
  elementsById.get("btn-filter-unreviewed").click();
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 1, "Unreviewed filter hides reviewed item");
  // Mark remaining item reviewed via master checkbox -> 2 / 2 done badge visible
  elementsById.get("changes-list").querySelector('[data-action="toggle-review"]').click();
  assert.strictEqual(elementsById.get("review-progress-text").textContent, "Đã xem 2 / 2 điểm");
  assert.strictEqual(elementsById.get("review-progress-bar").value, 100);
  assert.strictEqual(elementsById.get("review-progress-done-badge").classList.contains("hidden"), false, "Done badge visible at 100%");

  // Clear filters resets filters WITHOUT losing reviewedIds
  elementsById.get("btn-clear-filters").click();
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 4, "Clear filters shows all 4 items");
  assert.strictEqual(elementsById.get("review-progress-text").textContent, "Đã xem 2 / 4 điểm", "Clear filters preserves reviewedIds");

  // Re-activate Focus Mode chip and test 1-click #btn-show-all-from-focus button
  mockDocument.querySelector('[data-risk-filter="important"]').click();
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 2);
  assert.strictEqual(elementsById.get("changes-focus-banner").classList.contains("hidden"), false);
  elementsById.get("btn-show-all-from-focus").click();
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 4, "Focus show-all button restores all 4 items");
  assert.strictEqual(elementsById.get("changes-focus-banner").classList.contains("hidden"), true);

  // Focus Mode show-all button test + medium/low-only report defaults to "all" (never empty)
  const medLowOnlyReport = makeBaseReport({
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 99, normalized_similarity: 99, exact_match: false, change_count: 2, deleted_chars: 2, inserted_chars: 2, inline_tokens: [] },
    ],
    changes: [
      { id: "chg-0001", page_original: 1, page_modified: 1, change_type: "replace", original_text: "a", modified_text: "b", context_before: "", context_after: "", deleted_chars: 1, inserted_chars: 1, tokens: [], risk_level: "medium", risk_codes: [], risk_reasons: [] },
      { id: "chg-0002", page_original: 1, page_modified: 1, change_type: "replace", original_text: "c", modified_text: "d", context_before: "", context_after: "", deleted_chars: 1, inserted_chars: 1, tokens: [], risk_level: "low", risk_codes: [], risk_reasons: [] },
    ],
  });
  await runWithReport(medLowOnlyReport);
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 2, "Focus Mode: 0 critical/high defaults to all, never empty");
  assert.strictEqual(elementsById.get("changes-focus-banner").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("review-progress-text").textContent, "Đã xem 0 / 2 điểm", "New comparison resets reviewedIds");

  // === T2: Two-Tier Diff (LCP/LCS, Word/Number Boundary Expansion, Invisible Chars) + Tab 1 Hero + Tab 4 Master/Detail ===
  const longTextA = "Dieu khoan thanh toan cu: " + "A".repeat(220);
  const longTextB = "Dieu khoan thanh toan moi: " + "B".repeat(220);
  const t2Report = makeBaseReport({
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
      { slot_index: 0, page_original: null, page_modified: 1, status: "modified", strict_similarity: 90, normalized_similarity: 92, exact_match: false, change_count: 5, deleted_chars: 10, inserted_chars: 10, inline_tokens: [] },
      { slot_index: 1, page_original: null, page_modified: 2, status: "modified", strict_similarity: 95, normalized_similarity: 95, exact_match: false, change_count: 1, deleted_chars: 2, inserted_chars: 2, inline_tokens: [] },
    ],
    changes: [
      {
        id: "chg-0001", page_original: null, page_modified: 1, change_type: "replace",
        original_text: "0", modified_text: "5",
        context_before: "Tong gia tri hop dong la 5", context_after: "0.000.000 VND.",
        deleted_chars: 1, inserted_chars: 1,
        tokens: [{ op: "delete", text: "0" }, { op: "insert", text: "5" }],
        risk_level: "critical", risk_codes: ["FINANCIAL_OR_PERCENT_CHANGED"], risk_reasons: ["Gia tri hop dong thay doi"],
      },
      {
        id: "chg-0002", page_original: null, page_modified: 1, change_type: "replace",
        original_text: "(mien phi)", modified_text: "550.000.000 VND",
        context_before: "Chi phi bao hanh: ", context_after: "",
        deleted_chars: 10, inserted_chars: 15,
        tokens: [{ op: "delete", text: "(mien phi)" }, { op: "insert", text: "550.000.000 VND" }],
        risk_level: "critical", risk_codes: ["FINANCIAL_OR_PERCENT_CHANGED"], risk_reasons: ["Chi phi bao hanh thay doi"],
      },
      {
        id: "chg-0003", page_original: null, page_modified: 1, change_type: "replace",
        original_text: "", modified_text: "\u200B\u202E",
        context_before: "Tai lieu bao mat.", context_after: " Het.",
        deleted_chars: 0, inserted_chars: 2,
        tokens: [{ op: "insert", text: "\u200B\u202E" }],
        risk_level: "high", risk_codes: ["INVISIBLE_CHAR"], risk_reasons: ["Chen ky tu vo hinh"],
      },
      {
        id: "chg-0004", page_original: null, page_modified: 1, change_type: "replace",
        original_text: " \t", modified_text: "\n",
        context_before: "DIEU 1.", context_after: " GIA TRI",
        deleted_chars: 2, inserted_chars: 1,
        tokens: [{ op: "delete", text: " \t" }, { op: "insert", text: "\n" }],
        risk_level: "high", risk_codes: [], risk_reasons: ["Khac khoang trang"],
      },
      {
        id: "chg-0005", page_original: null, page_modified: 2, change_type: "replace",
        original_text: longTextA, modified_text: longTextB,
        context_before: "", context_after: "",
        deleted_chars: longTextA.length, inserted_chars: longTextB.length,
        tokens: [{ op: "delete", text: longTextA }, { op: "insert", text: longTextB }],
        risk_level: "high", risk_codes: [], risk_reasons: ["Sua doan dai"],
      },
    ],
    anomalies: [
      {
        id: "anom-0001", document_side: "modified", page_num: 2, anomaly_type: "invisible_unicode",
        risk_level: "high", description: "Phat hien ky tu Zero-Width Space an",
        snippet: "Bao mat.\u200B", codepoints: ["U+200B"], bbox: [12.5, 44.0, 120.2, 58.0],
      },
      {
        id: "anom-0002", document_side: "original", page_num: 1, anomaly_type: "docx_vanished_text",
        risk_level: "critical", description: "Chu an w:vanish trong file Word goc",
        snippet: "Dieu khoan an trong Word", codepoints: [], bbox: null,
      },
    ],
  });
  await runWithReport(t2Report, "orig.docx");

  // T2a: Master card renders title + <del class="diff-del"> -> <ins class="diff-ins"> preview without nested buttons
  const t2Cards = elementsById.get("changes-list").querySelectorAll(".change-card");
  assert.strictEqual(t2Cards.length, 5);
  const firstCardSelect = t2Cards[0].querySelector(".change-item-select");
  assert.strictEqual(firstCardSelect.querySelectorAll("button").length, 0, "T2: no nested buttons inside master select button");
  assert.ok(firstCardSelect.querySelector(".change-item-title").textContent.includes("500.000.000"), "WIN-UI-FIX #7: master title shows actual changed content");
  assert.ok(firstCardSelect.querySelector(".change-item-title").textContent.includes("550.000.000"), "WIN-UI-FIX #7: master title shows actual changed content");
  assert.strictEqual(firstCardSelect.querySelector(".change-item-reason").textContent, "Gia tri hop dong thay doi", "WIN-UI-FIX #7: risk reason moved to secondary line");
  assert.strictEqual(elementsById.get("detail-title").textContent, "500.000.000 → 550.000.000", "WIN-UI-FIX #7: detail H2 shows actual changed content");
  assert.strictEqual(firstCardSelect.querySelector(".diff-del").textContent, "500.000.000", "T2: master preview expands mid-number boundary");
  assert.strictEqual(firstCardSelect.querySelector(".diff-ins").textContent, "550.000.000", "T2: master preview expands mid-number boundary");

  // T2b: Detail hero box + 2-tier split panels expand 500.000.000 / 550.000.000 with core 0 / 5 in tier 2
  const t2DetailBody = elementsById.get("change-detail-body");
  assert.ok(t2DetailBody.querySelector(".detail-hero-box"), "T2: detail renders hero THAY DOI box");
  assert.ok(t2DetailBody.querySelector(".detail-diff-legend"), "T2: detail renders 1-line color legend");
  const origPanel = t2DetailBody.querySelector(".change-side-orig");
  const modPanel = t2DetailBody.querySelector(".change-side-mod");
  assert.deepStrictEqual(
    origPanel.querySelectorAll(".diff-del").map((n) => n.textContent),
    ["5", "0.000.000"],
    "T2: tier-1 context expands to 5 and 0.000.000 on side A"
  );
  assert.deepStrictEqual(
    origPanel.querySelectorAll(".diff-del-strong").map((n) => n.textContent),
    ["0"],
    "T2: tier-2 core digit 0 highlighted strongly on side A"
  );
  assert.deepStrictEqual(
    modPanel.querySelectorAll(".diff-ins").map((n) => n.textContent),
    ["5", "0.000.000"],
    "T2: tier-1 context expands to 5 and 0.000.000 on side B"
  );
  assert.deepStrictEqual(
    modPanel.querySelectorAll(".diff-ins-strong").map((n) => n.textContent),
    ["5"],
    "T2: tier-2 core digit 5 highlighted strongly on side B"
  );

  // T2c: No common prefix/suffix -> entire replaced phrase highlighted at tier 2
  elementsById.get("btn-detail-next").click();
  assert.deepStrictEqual(
    t2DetailBody.querySelector(".change-side-orig").querySelectorAll(".diff-del-strong").map((n) => n.textContent),
    ["(mien phi)"],
    "T2: disjoint replacement promotes full phrase to tier 2 on side A"
  );
  assert.deepStrictEqual(
    t2DetailBody.querySelector(".change-side-mod").querySelectorAll(".diff-ins-strong").map((n) => n.textContent),
    ["550.000.000 VND"],
    "T2: disjoint replacement promotes full phrase to tier 2 on side B"
  );

  // T2d: Invisible Unicode chars U+200B & U+202E rendered visually inside .diff-ins-strong without expanding into sentence punctuation
  elementsById.get("btn-detail-next").click();
  assert.deepStrictEqual(
    t2DetailBody.querySelector(".change-side-mod").querySelectorAll(".diff-ins-strong").map((n) => n.textContent),
    ["⟨U+200B⟩⟨U+202E⟩"],
    "T2: invisible Unicode tokens render as ⟨U+XXXX⟩ inside .diff-ins-strong"
  );

  // T2e: Whitespace-only tokens (space, tab, newline) render as ␣, ⇥, ↵ inside tier 2
  elementsById.get("btn-detail-next").click();
  assert.deepStrictEqual(
    t2DetailBody.querySelector(".change-side-orig").querySelectorAll(".diff-del-strong").map((n) => n.textContent),
    ["␣⇥"],
    "T2: space and tab render as ␣⇥ inside .diff-del-strong"
  );
  assert.deepStrictEqual(
    t2DetailBody.querySelector(".change-side-mod").querySelectorAll(".diff-ins-strong").map((n) => n.textContent),
    ["↵"],
    "T2: newline renders as ↵ inside .diff-ins-strong"
  );

  // T2f: Long replace (>200 chars) renders safely and applies .is-long to hero diff
  elementsById.get("btn-detail-next").click();
  assert.strictEqual(
    t2DetailBody.querySelector(".detail-hero-diff").classList.contains("is-long"),
    true,
    "T2: long replace scales down hero font via .is-long"
  );

  // T2g: Tab 4 Master/Detail (list, detail pane, invisible snippet marker, codepoints, bbox, jump visual, Word XML, filters, mobile back)
  elementsById.get("tab-anomalies").click();
  assert.strictEqual(elementsById.get("anomalies-empty-state").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("anomalies-workspace").classList.contains("hidden"), false);
  const anomItems = elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn");
  assert.strictEqual(anomItems.length, 2, "T2 Tab 4: renders 2 anomaly items in master list");
  assert.ok(anomItems.every((item) => !item.textContent.includes(item.getAttribute("data-anomaly-id"))));
  assert.doesNotMatch(elementsById.get("anomaly-detail-location").textContent, /anom-/);
  assert.strictEqual(anomItems[0].getAttribute("aria-current"), "true");
  assert.strictEqual(elementsById.get("anomaly-detail-title").textContent, "Chữ ẩn trong Word (w:vanish / webHidden)");
  assert.match(elementsById.get("anomaly-detail-location").textContent, /· XML Word$/);
  assert.strictEqual(elementsById.get("anomaly-detail-footer").classList.contains("hidden"), true, "T2 Tab 4: hides visual jump button for Word XML anomaly");

  // Next anomaly -> PDF page with a jump target and detailed evidence.
  elementsById.get("btn-anomaly-next").click();
  assert.strictEqual(elementsById.get("anomaly-detail-title").textContent, "Ký tự Unicode vô hình");
  const anomDetailBody = elementsById.get("anomaly-detail-body");
  assert.strictEqual(anomDetailBody.querySelector(".anomaly-invis-mark").textContent, "⟨U+200B⟩", "T2 Tab 4: highlights U+200B in detail snippet");
  assert.ok(anomDetailBody.textContent.includes("U+200B"), "T2 Tab 4: renders codepoints pill");
  assert.ok(anomDetailBody.textContent.includes("12.5, 44.0, 120.2, 58.0"), "T2 Tab 4: renders bbox coordinates");
  assert.strictEqual(elementsById.get("anomaly-detail-footer").classList.contains("hidden"), false, "T2 Tab 4: shows visual jump button for PDF page");

  // Clicking the PDF anomaly sets mobile detail state; back clears it.
  anomItems[1].click();
  assert.strictEqual(elementsById.get("anomalies-workspace").classList.contains("is-mobile-detail"), true);
  elementsById.get("btn-anomaly-back").click();
  assert.strictEqual(elementsById.get("anomalies-workspace").classList.contains("is-mobile-detail"), false);
  elementsById.get("btn-anomaly-jump-visual").click();
  assert.strictEqual(elementsById.get("tab-visual").classList.contains("is-active"), true, "T2 Tab 4: jump visual activates Tab 3");
  assert.strictEqual(elementsById.get("select-visual-page").value, "1", "T2 Tab 4: jump visual selects matching page slot 1");

  // Tab 4 filter by type
  elementsById.get("tab-anomalies").click();
  const anomTypeFilter = elementsById.get("filter-anomaly-type");
  anomTypeFilter.value = "docx_vanished_text";
  anomTypeFilter.dispatchEvent({ type: "change" });
  assert.strictEqual(elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn").length, 1);
  assert.strictEqual(elementsById.get("anomalies-filter-summary").textContent, "Đang hiển thị 1 / 2 cảnh báo.");

  // Tab 4 empty state (0 anomalies) renders safe card
  await runWithReport(medLowOnlyReport);
  assert.strictEqual(elementsById.get("anomalies-workspace").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("anomalies-empty-state").classList.contains("hidden"), false);
  assert.ok(elementsById.get("anomalies-empty-state").querySelector(".empty-box-safe"), "T2 Tab 4: 0 anomalies renders safe empty card");

  // === UX-VISUAL (3-Tab): Default Chồng lớp ("overlay") + Song song + Kéo màn (curtainPos=0) + CSP-Safe SVG diff_boxes + Sidebar + 3-Button Zoom + On-Demand ===
  const samplePngB64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
  const visualTabReport = makeBaseReport({
    page_diffs: [
      {
        slot_index: 0, page_original: 1, page_modified: 1, status: "modified",
        strict_similarity: 95, normalized_similarity: 96, exact_match: false,
        change_count: 2, deleted_chars: 6, inserted_chars: 6,
        extraction_method_original: "digital", extraction_method_modified: "ocr",
        inline_tokens: [],
      },
      {
        slot_index: 1, page_original: null, page_modified: 2, status: "added",
        strict_similarity: 0, normalized_similarity: 0, exact_match: false,
        change_count: 1, deleted_chars: 0, inserted_chars: 10,
        extraction_method_original: "digital", extraction_method_modified: "digital",
        inline_tokens: [],
      },
    ],
    changes: [
      {
        id: "chg-0001", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: "0", modified_text: "5",
        context_before: "Gia tri 5", context_after: "0.000 VND",
        deleted_chars: 1, inserted_chars: 1,
        tokens: [{ op: "delete", text: "0" }, { op: "insert", text: "5" }],
        risk_level: "high", risk_codes: ["FINANCIAL_OR_PERCENT_CHANGED"], risk_reasons: ["Gia tri hop dong thay doi"],
      },
      {
        id: "chg-0002", page_original: 1, page_modified: 1, change_type: "replace",
        original_text: "300", modified_text: "400",
        context_before: "Dong giua 14\n", context_after: "\nDong cuoi 1",
        deleted_chars: 3, inserted_chars: 3,
        tokens: [{ op: "delete", text: "300" }, { op: "insert", text: "400" }],
        risk_level: "critical", risk_codes: ["FINANCIAL_OR_PERCENT_CHANGED"], risk_reasons: ["Sua con so quan trong"],
      },
    ],
    anomalies: [
      {
        id: "anom-0001", document_side: "modified", page_num: 1, anomaly_type: "invisible_unicode",
        risk_level: "medium", description: "Ky tu ZWSP tren trang 1",
        snippet: "Dieu 3.\u200B", codepoints: ["U+200B"], bbox: null,
      },
    ],
    visual_pages: [
      {
        page_original: 1, page_modified: 1, diff_pixel_ratio: 1.2, has_visual_diff: true,
        size_mismatch: false, width: 100, height: 100,
        diff_boxes: [
          { x0: 0.1, y0: 0.2, x1: 0.5, y1: 0.28 },
          [0.7, 0.82, 0.95, 0.92],
          { x0: "bad", y0: 0, x1: 1, y1: 1 },
        ],
        pixel_exact_match: false,
        original_png_b64: samplePngB64, modified_png_b64: samplePngB64, diff_png_b64: samplePngB64,
      },
      {
        page_original: null, page_modified: 2, diff_pixel_ratio: 100, has_visual_diff: true,
        size_mismatch: false, width: 100, height: 100, diff_boxes: [], pixel_exact_match: false,
        original_png_b64: null, modified_png_b64: samplePngB64, diff_png_b64: samplePngB64,
      },
    ],
  });
  await runWithReport(visualTabReport);

  elementsById.get("tab-visual").click();
  const visualStage = elementsById.get("visual-stage");
  assert.strictEqual(visualStage.getAttribute("data-visual-zoom"), "fit", "Visual Tab: defaults to fit-to-viewport");
  assert.strictEqual(elementsById.get("btn-visual-zoom-reset").textContent, "Vừa khung");
  assert.strictEqual(elementsById.get("btn-visual-zoom-reset").getAttribute("aria-pressed"), "true");

  // Page status strip carries text diff stats & extraction method metadata
  const statusText = elementsById.get("visual-page-status").textContent;
  assert.ok(statusText.includes("Văn bản: 2 đổi"), "Visual status strip shows page text diff stats");
  assert.ok(statusText.includes("Trích xuất: Gốc Digital · Trả về OCR"), "Visual status strip shows extraction methods");

  // Default layout is Chồng lớp ("overlay") -> 1 centered overlay card with .bx-mod SVG rects
  assert.strictEqual(elementsById.get("btn-visual-layout-overlay").getAttribute("aria-pressed"), "true", "Visual Tab: defaults to Chồng lớp (overlay)");
  assert.strictEqual(elementsById.get("btn-visual-layout-overlay").classList.contains("is-active"), true);
  assert.strictEqual(elementsById.get("btn-visual-layout-tri").getAttribute("aria-pressed"), "false");
  assert.strictEqual(visualStage.querySelectorAll(".visual-card").length, 1, "Visual Overlay: renders 1 centered overlay card");
  const overlaySvg = visualStage.querySelector(".visual-bbox-svg");
  assert.ok(overlaySvg, "Visual Overlay: renders CSP-safe SVG diff_boxes");
  assert.strictEqual(overlaySvg.getAttribute("viewBox"), "0 0 1000 1000");
  assert.strictEqual(overlaySvg.getAttribute("preserveAspectRatio"), "none");
  const overlayRects = overlaySvg.querySelectorAll(".visual-bbox-rect");
  assert.strictEqual(overlayRects.length, 2, "Visual SVG: filters invalid NaN diff_box and renders 2 valid rects");
  assert.strictEqual(overlayRects[0].classList.contains("bx-mod"), true, "Visual Overlay: SVG rects use .bx-mod");
  assert.strictEqual(overlayRects[0].getAttribute("x"), "100");
  assert.strictEqual(overlayRects[0].getAttribute("y"), "200");
  assert.strictEqual(overlayRects[0].getAttribute("width"), "400");
  assert.strictEqual(overlayRects[0].getAttribute("height"), "80");

  // Sidebar #visual-regions-aside lists 2 visual boxes + 2 text changes + 1 anomaly = 5 regions (no removed "Xem trong văn bản" sub-buttons)
  assert.ok(elementsById.get("visual-regions-title").textContent.includes("5 vùng khác biệt"), "Visual Sidebar: counts visual + text + anomaly regions");
  const activeChip = elementsById.get("visual-page-chips").querySelector(".is-active");
  assert.strictEqual(activeChip.querySelector(".page-chip-sub").textContent, "· 5 vùng khác biệt");
  assert.strictEqual(activeChip.getAttribute("aria-label"), elementsById.get("visual-regions-title").textContent);
  const sidebarList = elementsById.get("visual-regions-list");
  assert.strictEqual(sidebarList.querySelectorAll(".reg-sub-btn").length, 0, "Visual Sidebar: removed 'Xem trong văn bản' sub-buttons");
  const boxRegionBtns = sidebarList.querySelectorAll("[data-visual-box-idx]");
  assert.strictEqual(boxRegionBtns.length, 2, "Visual Sidebar: lists V1 and V2 visual regions");
  assert.ok(boxRegionBtns[0].textContent.includes("Đầu trang"));
  assert.ok(boxRegionBtns[1].textContent.includes("Cuối trang"));

  // Clicking sidebar visual region highlights .bx-sel on overlay SVG rect and .reg-on on button; clicking SVG rect toggles it off
  boxRegionBtns[0].click();
  assert.strictEqual(boxRegionBtns[0].classList.contains("reg-on"), true, "Visual Sidebar: selected visual box gains .reg-on");
  assert.strictEqual(overlayRects[0].classList.contains("bx-sel"), true, "Visual SVG: selecting V1 adds .bx-sel on overlay");
  overlayRects[0].click();
  assert.strictEqual(overlayRects[0].classList.contains("bx-sel"), false, "Visual SVG: clicking SVG rect toggles .bx-sel off");
  assert.strictEqual(boxRegionBtns[0].classList.contains("reg-on"), false);

  // Switch to Song song ("tri") -> 2 side-by-side cards (A & B) with .bx-del / .bx-ins SVG rects
  elementsById.get("btn-visual-layout-tri").click();
  assert.strictEqual(elementsById.get("btn-visual-layout-tri").getAttribute("aria-pressed"), "true");
  const songSongCards = visualStage.querySelectorAll(".visual-card");
  assert.strictEqual(songSongCards.length, 2, "Visual Song song: renders 2 large cards A & B");
  const svgOverlays = visualStage.querySelectorAll(".visual-bbox-svg");
  assert.strictEqual(svgOverlays.length, 2, "Visual SVG: renders SVG diff_boxes overlay on both A and B");
  const rectsA = svgOverlays[0].querySelectorAll(".visual-bbox-rect");
  const rectsB = svgOverlays[1].querySelectorAll(".visual-bbox-rect");
  assert.strictEqual(rectsA.length, 2);
  assert.strictEqual(rectsA[0].classList.contains("bx-del"), true, "Visual SVG: side A rects use .bx-del");
  assert.strictEqual(rectsB[0].classList.contains("bx-ins"), true, "Visual SVG: side B rects use .bx-ins");
  const boxRegionBtnsTri = elementsById.get("visual-regions-list").querySelectorAll("[data-visual-box-idx]");
  boxRegionBtnsTri[0].click();
  assert.strictEqual(rectsA[0].classList.contains("bx-sel"), true, "Visual SVG: selecting V1 adds .bx-sel on side A");
  assert.strictEqual(rectsB[0].classList.contains("bx-sel"), true, "Visual SVG: selecting V1 adds .bx-sel on side B");
  rectsA[0].click();
  assert.strictEqual(rectsA[0].classList.contains("bx-sel"), false);

  // Lightbox Modal focus management (focuses #btn-close-modal on open, restores previous focus on close)
  const firstImgBtn = songSongCards[0].querySelector(".visual-img-btn");
  firstImgBtn.focus();
  firstImgBtn.click();
  assert.strictEqual(elementsById.get("image-modal").classList.contains("hidden"), false, "Visual Modal: opens on image click");
  assert.strictEqual(mockDocument.activeElement, elementsById.get("btn-close-modal"), "Visual Modal: moves focus to #btn-close-modal");
  elementsById.get("btn-close-modal").click();
  assert.strictEqual(elementsById.get("image-modal").classList.contains("hidden"), true, "Visual Modal: closes on button click");
  assert.strictEqual(mockDocument.activeElement, firstImgBtn, "Visual Modal: restores focus to triggering button");

  // Sidebar anomaly item jumps to Tab Anomalies; sidebar text change item jumps to Tab Changes
  elementsById.get("visual-regions-list").querySelector('[data-action="visual-open-anomaly"]').click();
  assert.strictEqual(elementsById.get("tab-anomalies").classList.contains("is-active"), true, "Visual Sidebar: anomaly region jumps to Tab Anomalies");
  elementsById.get("tab-visual").click();
  elementsById.get("visual-regions-list").querySelector('[data-action="visual-open-change"]').click();
  assert.strictEqual(elementsById.get("tab-changes").classList.contains("is-active"), true, "Visual Sidebar: text change region jumps to Tab Changes");
  elementsById.get("tab-visual").click();

  // Streamlined 3-button zoom controls (− | Vừa khung / % | +)
  elementsById.get("btn-visual-zoom-in").click();
  assert.strictEqual(visualStage.getAttribute("data-visual-zoom"), "125");
  assert.strictEqual(elementsById.get("btn-visual-zoom-reset").textContent, "125%");
  assert.strictEqual(elementsById.get("btn-visual-zoom-reset").getAttribute("aria-pressed"), "false");
  elementsById.get("btn-visual-zoom-in").click();
  assert.strictEqual(visualStage.getAttribute("data-visual-zoom"), "150");
  elementsById.get("btn-visual-zoom-in").click();
  assert.strictEqual(visualStage.getAttribute("data-visual-zoom"), "200");
  assert.strictEqual(elementsById.get("btn-visual-zoom-in").disabled, true);
  elementsById.get("btn-visual-zoom-reset").click();
  assert.strictEqual(visualStage.getAttribute("data-visual-zoom"), "fit", "Zoom reset button returns directly to fit");
  assert.strictEqual(elementsById.get("btn-visual-zoom-reset").textContent, "Vừa khung");
  assert.strictEqual(elementsById.get("btn-visual-zoom-reset").getAttribute("aria-pressed"), "true");
  elementsById.get("btn-visual-zoom-out").click();
  assert.strictEqual(visualStage.getAttribute("data-visual-zoom"), "75");
  assert.strictEqual(elementsById.get("btn-visual-zoom-out").disabled, true);
  elementsById.get("btn-visual-zoom-reset").click();
  assert.strictEqual(visualStage.getAttribute("data-visual-zoom"), "fit");

  // Switch back to Chồng lớp ("overlay")
  elementsById.get("btn-visual-layout-overlay").click();
  assert.strictEqual(elementsById.get("btn-visual-layout-overlay").getAttribute("aria-pressed"), "true");
  assert.strictEqual(visualStage.querySelectorAll(".visual-card").length, 1);

  // Switch to Curtain Slider layout ("curtain")
  elementsById.get("btn-visual-layout-curtain").click();
  assert.strictEqual(elementsById.get("btn-visual-layout-curtain").getAttribute("aria-pressed"), "true");
  const curtainStage = visualStage.querySelector(".curtain-stage");
  const curtainSlider = visualStage.querySelector("#curtain-slider");
  const curtainBadge = visualStage.querySelector("#curtain-pct-badge");
  assert.ok(curtainStage && curtainSlider && curtainBadge, "Tab 3 Curtain: renders stage, slider, and pct badge");
  assert.strictEqual(curtainStage.getAttribute("data-curtain"), "50");
  assert.strictEqual(curtainBadge.textContent, "50% Gốc · 50% Trả về");

  curtainSlider.value = "75";
  curtainSlider.dispatchEvent({ type: "input" });
  assert.strictEqual(curtainStage.getAttribute("data-curtain"), "75", "Tab 3 Curtain: slider input updates data-curtain attribute");
  assert.strictEqual(curtainBadge.textContent, "75% Gốc · 25% Trả về");

  visualStage.querySelector('[data-curtain-snap="100"]').click();
  assert.strictEqual(curtainStage.getAttribute("data-curtain"), "100");
  assert.strictEqual(curtainBadge.textContent, "100% Gốc · 0% Trả về");

  // Regression: curtainPos = 0 must persist as 0% across page switch & re-render (must not reset to 50%)
  visualStage.querySelector('[data-curtain-snap="0"]').click();
  assert.strictEqual(curtainStage.getAttribute("data-curtain"), "0");
  assert.strictEqual(curtainBadge.textContent, "0% Gốc · 100% Trả về");

  // Page 2 (missing original_png_b64) in Curtain mode shows clean fallback notice instead of broken overlay
  let anomalyPageReads = 0;
  Object.defineProperty(visualTabReport.anomalies[0], "page_num", {
    get() { anomalyPageReads += 1; return 1; },
  });
  const visSelect = elementsById.get("select-visual-page");
  visSelect.value = "1";
  visSelect.dispatchEvent({ type: "change" });
  assert.strictEqual(anomalyPageReads, 0, "Page switches reuse indexed findings for the chips");
  assert.match(elementsById.get("visual-regions-title").textContent, /0 vùng khác biệt/);
  assert.strictEqual(elementsById.get("visual-page-chips").querySelector(".page-chip-sub").textContent,
    "· 5 vùng khác biệt");
  assert.strictEqual(visualStage.querySelector(".curtain-stage"), null);
  assert.ok(visualStage.querySelector(".empty-box"), "Tab 3 Curtain: shows friendly notice when one side image is missing");

  // Switch back to Page 1 -> curtainPos must remain 0%, not 50%
  visSelect.value = "0";
  visSelect.dispatchEvent({ type: "change" });
  const rerenderedCurtainStage = visualStage.querySelector(".curtain-stage");
  const rerenderedCurtainSlider = visualStage.querySelector("#curtain-slider");
  const rerenderedCurtainBadge = visualStage.querySelector("#curtain-pct-badge");
  assert.ok(rerenderedCurtainStage && rerenderedCurtainSlider && rerenderedCurtainBadge);
  assert.strictEqual(rerenderedCurtainStage.getAttribute("data-curtain"), "0", "Regression: curtainPos=0 must not reset to 50 on re-render");
  assert.strictEqual(rerenderedCurtainSlider.value, "0");
  assert.strictEqual(rerenderedCurtainBadge.textContent, "0% Gốc · 100% Trả về");

  // On-demand visual page load in PDF<->PDF sends preview_only="false"
  visualPageCalls.length = 0;
  elementsById.get("btn-load-visual-page").click();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(visualPageCalls.length, 1, "Tab 3 On-Demand: PDF<->PDF calls /api/visual-page");
  assert.strictEqual(visualPageCalls[0].preview_only, "false");

  // In docx_vs_pdf preview-only mode, layout group is hidden and on-demand load sends preview_only="true"
  await runWithReport(ux3DocxNone, "orig.docx");
  assert.strictEqual(elementsById.get("visual-layout-group").classList.contains("hidden"), true, "Tab 3: hides layout/curtain controls in docx_vs_pdf preview-only mode");
  elementsById.get("tab-visual").click();
  visualPageCalls.length = 0;
  elementsById.get("btn-load-visual-page").click();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(visualPageCalls.length, 1, "Tab 3 On-Demand: docx_vs_pdf calls /api/visual-page");
  assert.strictEqual(visualPageCalls[0].preview_only, "true");
  assert.strictEqual(visualStage.querySelectorAll(".visual-card").length, 1, "Tab 3 On-Demand: docx_vs_pdf renders preview card");

  console.log("ALL_UX_VM_TESTS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    runner_script = tmp_path / "ux_vm_runner.cjs"
    runner_script.write_text(VM_LOADER + node_script, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(runner_script), str(INDEX_HTML), *page_script_paths],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Node VM UX runtime tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_UX_VM_TESTS_PASSED" in proc.stdout


def test_offline_csp_and_trust_boundary_deep_static_checks(assets: dict[str, str]) -> None:
    """Deep static checks for 100% offline, CSP strict, zero storage, and trust boundary invariants."""
    html = assets["html"]
    css = assets["css"]
    js = assets["js"]

    # 1. No network protocols (http/https/ws/wss/ftp) or external @import/url(...) anywhere
    for name, text in (("html", html), ("css", css), ("js", js)):
        assert not re.search(r"(?:https?|wss?|ftp)://", text, re.IGNORECASE), (
            f"External protocol URL found in {name}"
        )
        assert not re.search(r"@import\b", text, re.IGNORECASE), f"@import found in {name}"
        assert not re.search(r"\burl\s*\(", text, re.IGNORECASE), f"url(...) found in {name}"

    # 2. All fetch(...) calls in app.js strictly target local /api/... endpoints
    fetch_urls = re.findall(r"""\bfetch\(\s*["']([^"']+)["']""", js)
    assert set(fetch_urls) == {"/api/health", "/api/compare", "/api/visual-page", "/api/report/html"}

    # 3. Extra CSP & XSS static checks (no style attribute mutations, cssText, execCommand)
    for pattern, label in (
        (r"""setAttribute\(\s*["']style["']""", 'setAttribute("style", ...)'),
        (r"\.style\s*\[", "element.style[...]"),
        (r"\bcssText\b", "cssText"),
        (r"\bexecCommand\b", "document.execCommand"),
        (r"\binsertAdjacentText\b", "insertAdjacentText"),
    ):
        assert not re.search(pattern, js), f"Forbidden pattern '{label}' in app.js"

    # 4. SVG diff_boxes validation and safe attributes
    assert "Number.isFinite(x0)" in js and "Number.isFinite(y0)" in js
    assert "Number.isFinite(x1)" in js and "Number.isFinite(y1)" in js
    assert 'document.createElementNS(svgNs, "svg")' in js
    assert 'document.createElementNS(svgNs, "rect")' in js

    # 5. All 101 CSP-safe percentage selectors for risk bar & curtain slider exist
    pct_vals = {int(v) for v in re.findall(r'\.risk-seg\[data-pct="(\d+)"\]', css)}
    curtain_vals = {int(v) for v in re.findall(r'\.curtain-stage\[data-curtain="(\d+)"\]', css)}
    assert pct_vals == set(range(101)), f"Missing risk-seg[data-pct] values: {sorted(set(range(101)) - pct_vals)}"
    assert curtain_vals == set(range(101)), (
        f"Missing curtain-stage[data-curtain] values: {sorted(set(range(101)) - curtain_vals)}"
    )

    # 6. Every backend error code is a key inside ERROR_CODE_MESSAGES (not just substring anywhere)
    block = re.search(r"const ERROR_CODE_MESSAGES = \{(.*?)\};", js, re.DOTALL)
    assert block is not None, "ERROR_CODE_MESSAGES dictionary missing in app.js"
    mapped_codes = set(re.findall(r"^\s*([A-Z0-9_]+)\s*:", block.group(1), re.MULTILINE))
    expected_codes = set(ERROR_STATUS_CODES.keys()) | set(DOCX_ERROR_STATUS_CODES.keys())
    missing_codes = sorted(expected_codes - mapped_codes)
    assert missing_codes == [], f"Backend error codes missing from ERROR_CODE_MESSAGES: {missing_codes}"


def test_accessibility_wcag_touch_targets_contrast_and_form_labels(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify no nested interactive controls, >=44px touch targets, WCAG AA contrast, and form labels."""
    html = assets["html"]
    css = assets["css"]
    js = assets["js"]

    # 1. Stack-based nested interactive control audit across all of index.html
    void_tags = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }
    interactive_tags = {"a", "button", "input", "select", "textarea", "label"}

    class _NestingAuditor(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.stack: list[tuple[str, dict[str, str | None], bool]] = []
            self.violations: list[str] = []

        def _is_interactive(self, tag: str, attrs: dict[str, str | None]) -> bool:
            if tag in interactive_tags:
                return True
            return attrs.get("role") in {"button", "link", "tab", "checkbox", "radio"}

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            attr_map = {k.lower(): v for k, v in attrs}
            is_inter = self._is_interactive(t, attr_map)
            if is_inter:
                for p_tag, p_attrs, p_inter in self.stack:
                    if p_inter:
                        self.violations.append(
                            f"Nested interactive <{t} id={attr_map.get('id')}> inside <{p_tag} id={p_attrs.get('id')}>"
                        )
            if t not in void_tags:
                self.stack.append((t, attr_map, is_inter))

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            attr_map = {k.lower(): v for k, v in attrs}
            if self._is_interactive(t, attr_map):
                for p_tag, p_attrs, p_inter in self.stack:
                    if p_inter:
                        self.violations.append(
                            f"Nested interactive <{t}/> inside <{p_tag} id={p_attrs.get('id')}>"
                        )

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if t in void_tags:
                return
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == t:
                    del self.stack[i:]
                    break

    auditor = _NestingAuditor()
    auditor.feed(html)
    auditor.close()
    assert auditor.violations == [], f"Nested interactive controls found: {auditor.violations}"

    # 2. No <a href="#">; every <button> has explicit type; JS buttons set .type
    anchors = [(attrs.get("href"), attrs.get("class")) for tag, attrs in parsed_html.tags if tag == "a"]
    assert anchors == [("#main-content", "skip-link")], f"Unexpected <a> elements: {anchors}"
    for tag, attrs in parsed_html.tags:
        if tag == "button":
            assert attrs.get("type") in {"button", "submit"}, f"<button id={attrs.get('id')}> missing explicit type"
    for m in re.finditer(r'el\(\s*"button"\s*,', js):
        snippet = js[m.start():m.start() + 300]
        assert ".type =" in snippet, f"Dynamically created button missing .type: {snippet[:120]}"

    # 3. Exactly 2 screen <h1> elements, never inside <header>
    h1_tags = [attrs.get("id") for tag, attrs in parsed_html.tags if tag == "h1"]
    assert h1_tags == ["upload-heading", "verdict-label"], f"Unexpected <h1> list: {h1_tags}"

    # 4. Touch target >= 44px across all interactive controls in styles.css
    css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    # Remove @media blocks to inspect base rules cleanly, and inspect @media blocks separately
    media_idx = css_no_comments.find("@media")
    base_css = css_no_comments[:media_idx] if media_idx >= 0 else css_no_comments
    media_css = css_no_comments[media_idx:] if media_idx >= 0 else ""

    def _rule_dims(css_text: str, target_sel: str) -> tuple[list[int], list[int]]:
        heights: list[int] = []
        widths: list[int] = []
        for rm in re.finditer(r"([^{}]+)\{([^{}]*)\}", css_text):
            sels = [s.strip() for s in rm.group(1).split(",")]
            if any(s == target_sel or s.endswith(" " + target_sel) for s in sels):
                body = rm.group(2)
                for hm in re.finditer(r"(?:^|;|\s)min-height\s*:\s*(\d+)px", body):
                    heights.append(int(hm.group(1)))
                for wm in re.finditer(r"(?:^|;|\s)min-width\s*:\s*(\d+)px", body):
                    widths.append(int(wm.group(1)))
        return heights, widths

    for sel in (
        ".btn", ".btn-sm", ".btn-link", ".btn-swap", ".btn-icon-clear", ".btn-icon-sq",
        ".btn-tech-link", ".tab-btn", ".filter-chip", ".page-chip", ".seg-b",
        ".change-check-btn", ".change-item-select", ".reg",
        ".anomaly-item-btn", ".risk-legend-btn", ".verdict-stat-btn",
        ".form-field select", ".form-field input", ".toolbar-select",
    ):
        heights, _ = _rule_dims(base_css, sel)
        assert heights and max(heights) >= 44, f"Selector '{sel}' missing base min-height >= 44px (found {heights})"

    for icon_sel in (".btn-swap", ".btn-icon-clear", ".btn-icon-sq", ".change-check-btn", ".verdict-stat-btn"):
        _, widths = _rule_dims(base_css, icon_sel)
        assert widths and max(widths) >= 44, f"Icon button '{icon_sel}' missing min-width >= 44px (found {widths})"

    # Responsive breakpoints never lower min-height below 44px
    for m_h in re.finditer(r"min-height\s*:\s*(\d+)px", media_css):
        assert int(m_h.group(1)) >= 44, f"Media query sets min-height < 44px: {m_h.group(0)}"

    # 5. WCAG AA >= 4.5:1 contrast check on design color tokens
    def _srgb(hex_color: str) -> float:
        h = hex_color.lstrip("#")
        r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
        def _lin(c: float) -> float:
            return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)

    def _contrast(fg: str, bg: str) -> float:
        l1, l2 = _srgb(fg), _srgb(bg)
        if l1 < l2:
            l1, l2 = l2, l1
        return (l1 + 0.05) / (l2 + 0.05)

    aa_pairs = [
        ("--ink / --surface", "#0F172A", "#FFFFFF"),
        ("--ink / --bg", "#0F172A", "#F5F6F8"),
        ("--ink-2 / --surface", "#334155", "#FFFFFF"),
        ("--muted / --surface", "#5B6474", "#FFFFFF"),
        ("--muted / --bg", "#5B6474", "#F5F6F8"),
        ("#FFFFFF / --accent", "#FFFFFF", "#2F4BD8"),
        ("--accent-ink / --accent-soft", "#1E3399", "#EEF1FD"),
        ("--critical-fg / --critical-bg", "#9B1C12", "#FDE8E7"),
        ("--high-fg / --high-bg", "#9A3412", "#FEEBDC"),
        ("--medium-fg / --medium-bg", "#7C4A03", "#FEF3C7"),
        ("--low-fg / --low-bg", "#475569", "#EEF0F3"),
        ("--safe-fg / --safe-bg", "#0A5229", "#E7F6EC"),
        ("--diff-del-fg / --diff-del-bg", "#8F1409", "#FDE3E1"),
        ("--diff-del-strong-fg / --diff-del-strong-bg", "#6E0D05", "#F7B4AC"),
        ("--diff-ins-fg / --diff-ins-bg", "#0A5229", "#D5F1DF"),
        ("--diff-ins-strong-fg / --diff-ins-strong-bg", "#053A1B", "#9EDFB7"),
        (".r-critical", "#FFFFFF", "#D92D20"),
        (".r-high", "#1E1308", "#F28C38"),
        (".r-medium", "#3A2300", "#E8A317"),
        (".r-low", "#0F172A", "#A3ACBA"),
    ]
    for label, fg, bg in aa_pairs:
        ratio = _contrast(fg, bg)
        assert ratio >= 4.5, f"Contrast below WCAG AA 4.5:1 for {label}: {ratio:.2f}:1"

    # 6. Spec 2.2: Every <input> and <select> in index.html must have a real <label for="...">
    label_fors = {
        attrs.get("for")
        for tag, attrs in parsed_html.tags
        if tag == "label" and attrs.get("for")
    }
    unlabeled_controls: list[str] = []
    for tag, attrs in parsed_html.tags:
        if tag in {"input", "select", "textarea"}:
            el_id = attrs.get("id")
            if not el_id or el_id not in label_fors:
                unlabeled_controls.append(f"<{tag} id={el_id!r}>")
    assert unlabeled_controls == [], (
        f"Spec 2.2 violation — form controls missing <label for='...'>: {unlabeled_controls}"
    )


def test_pre_report_toolbar_handlers_guard_against_null_report_in_node_vm(
    tmp_path: Path,
    page_script_paths: list[str],
) -> None:
    """Clicking report toolbar controls before any report exists must not throw TypeError."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlText = fs.readFileSync(process.argv[2], "utf8");

class ClassList {
  constructor() { this.set = new Set(); }
  _sync(s) { this.set = new Set(String(s || "").split(/\s+/).filter(Boolean)); }
  add(...xs) { xs.forEach((x) => x && this.set.add(x)); }
  remove(...xs) { xs.forEach((x) => this.set.delete(x)); }
  contains(x) { return this.set.has(x); }
  toggle(x, force) {
    if (force === undefined) {
      if (this.set.has(x)) { this.set.delete(x); return false; }
      this.set.add(x); return true;
    }
    if (force) { this.set.add(x); return true; }
    this.set.delete(x); return false;
  }
  toString() { return Array.from(this.set).join(" "); }
}

const elementsById = new Map();
class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.classList = new ClassList();
    this._textContent = "";
    this.value = "";
    this.disabled = false;
  }
  get id() { return this.attributes.get("id") || ""; }
  set id(v) { this.attributes.set("id", String(v)); if (v) elementsById.set(String(v), this); }
  get className() { return this.classList.toString(); }
  set className(v) { this.classList._sync(v); }
  get textContent() { return this.children.length ? this.children.map((c) => c.textContent).join("") : this._textContent; }
  set textContent(v) { this.children = []; this._textContent = v == null ? "" : String(v); }
  setAttribute(k, v) {
    this.attributes.set(String(k), String(v));
    if (k === "id") elementsById.set(String(v), this);
    if (k === "class") this.classList._sync(String(v));
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  removeAttribute(k) { this.attributes.delete(k); }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.children = []; this._textContent = ""; ns.forEach((n) => this.appendChild(n)); }
  remove() { if (this.parentNode) { this.parentNode.children = this.parentNode.children.filter((x) => x !== this); this.parentNode = null; } }
  contains(t) { return this === t || this.children.some((c) => c.contains && c.contains(t)); }
  addEventListener(t, fn) { if (!this.listeners.has(t)) this.listeners.set(t, []); this.listeners.get(t).push(fn); }
  dispatchEvent(e) {
    const evt = Object.assign({ target: this, preventDefault() {}, stopPropagation() {} }, e);
    (this.listeners.get(evt.type) || []).forEach((fn) => fn.call(this, evt));
  }
  click() { this.dispatchEvent({ type: "click" }); }
  focus() {}
  scrollIntoView() {}
  _matches(sel) {
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    const eq = /^\[([^=\]]+)="([^"]*)"\]$/.exec(sel);
    if (eq) return this.getAttribute(eq[1]) === eq[2];
    const has = /^\[([^\]]+)\]$/.exec(sel);
    if (has) return this.attributes.has(has[1]);
    return this.tagName === sel.toUpperCase();
  }
  querySelectorAll(sel) {
    const out = [];
    const visit = (n) => { for (const c of n.children) { if (c.tagName && c._matches(sel)) out.push(c); if (c.children) visit(c); } };
    visit(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const body = new MockNode("body");
const tagRe = /<([a-zA-Z0-9-]+)([^>]*)>/g;
let m;
while ((m = tagRe.exec(htmlText)) !== null) {
  const t = m[1].toLowerCase();
  if (["html", "head", "meta", "link", "script", "title"].includes(t)) continue;
  const n = new MockNode(t);
  const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*"([^"]*)")?/g;
  let am;
  while ((am = attrRe.exec(m[2])) !== null) n.setAttribute(am[1], am[2] !== undefined ? am[2] : "");
  body.appendChild(n);
}

const mockDocument = {
  readyState: "complete",
  activeElement: null,
  body,
  getElementById: (id) => elementsById.get(id) || null,
  createElement: (t) => new MockNode(t),
  createElementNS: (ns, t) => { const n = new MockNode(t); n.namespaceURI = ns; return n; },
  createTextNode: (txt) => { const n = new MockNode("#text"); n.textContent = txt; return n; },
  createDocumentFragment: () => { const f = new MockNode("#fragment"); f.isFragment = true; return f; },
  querySelectorAll: (s) => body.querySelectorAll(s),
  querySelector: (s) => body.querySelector(s),
  addEventListener() {},
};

const sandbox = {
  document: mockDocument,
  window: { setInterval: () => 1, clearInterval() {}, setTimeout: () => 1, document: mockDocument },
  FormData: class {},
  AbortController: class { constructor() { this.signal = {}; } abort() {} },
  Blob: class {},
  URL: { createObjectURL: () => "blob:x", revokeObjectURL() {} },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  console, Number, String, Array, Map, Set, Date, Math, RegExp, JSON, Boolean,
};
vm.createContext(sandbox);
loadPageScripts(sandbox);

// Regression check: firing toolbar events while state.report === null must not throw TypeError
const preReportFailures = [];
for (const [id, evtType] of [
  ["filter-change-page", "change"],
  ["btn-filter-unreviewed", "click"],
  ["select-visual-page", "change"],
  ["btn-visual-layout-overlay", "click"],
  ["btn-visual-layout-tri", "click"],
  ["btn-visual-layout-curtain", "click"],
  ["filter-anomaly-side", "change"],
  ["filter-anomaly-type", "change"],
]) {
  try {
    elementsById.get(id).dispatchEvent({ type: evtType });
  } catch (err) {
    preReportFailures.push(id + " (" + evtType + "): " + err.name + ": " + err.message);
  }
}
assert.deepStrictEqual(
  preReportFailures,
  [],
  "Handlers threw when state.report === null: " + preReportFailures.join(" | ")
);
console.log("NULL_REPORT_GUARD_OK");
"""
    runner = tmp_path / "null_report_guard.cjs"
    runner.write_text(VM_LOADER + node_script, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(runner), str(INDEX_HTML), *page_script_paths],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Pre-report toolbar handler crashed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "NULL_REPORT_GUARD_OK" in proc.stdout


def test_comprehensive_runtime_flows_and_edge_cases_in_node_vm(
    tmp_path: Path, page_script_paths: list[str],
) -> None:
    """Exercise full UI lifecycle, security/trust boundaries, Tab 1-4 edge cases, cancel/errors & exports in Node VM."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlText = fs.readFileSync(process.argv[2], "utf8");

class ClassList {
  constructor() { this.set = new Set(); }
  _syncFromString(str) { this.set = new Set(String(str || "").split(/\s+/).filter(Boolean)); }
  add(...names) { names.forEach((n) => { if (n) this.set.add(n); }); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) { this.set.add(name); return true; }
    this.set.delete(name); return false;
  }
  toString() { return Array.from(this.set).join(" "); }
}

const forbiddenStyleError = () => { throw new Error("CSP strict violation: element.style accessed"); };

function buildMockDom(htmlInput) {
  const idMap = new Map();
  const docListeners = new Map();
  let mockDocument = null;

  class MockNode {
    constructor(tagName) {
      this.tagName = String(tagName || "DIV").toUpperCase();
      this.children = [];
      this.parentNode = null;
      this.attributes = new Map();
      this.listeners = new Map();
      this.classList = new ClassList();
      this._textContent = "";
      this.value = "";
      this.max = 100;
      this.disabled = false;
      this.type = "";
      this.title = "";
      this.href = "";
      this.download = "";
      this.src = "";
      this.alt = "";
      this.files = [];
      this.scrollIntoViewCalls = 0;
    }
    get style() { return forbiddenStyleError(); }
    set style(_v) { return forbiddenStyleError(); }
    get innerHTML() { throw new Error("XSS guard: innerHTML accessed"); }
    set innerHTML(_v) { throw new Error("XSS guard: innerHTML assigned"); }
    get id() { return this.attributes.get("id") || ""; }
    set id(val) {
      this.attributes.set("id", String(val));
      if (val) idMap.set(String(val), this);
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
      if (key === "style") throw new Error("CSP strict violation: setAttribute('style') called");
      const s = String(val);
      this.attributes.set(key, s);
      if (key === "id") idMap.set(s, this);
      if (key === "class") this.classList._syncFromString(s);
      if (key === "value") this.value = s;
      if (key === "src") this.src = s;
    }
    getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
    removeAttribute(name) {
      this.attributes.delete(name);
      if (name === "src") this.src = "";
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
    append(...nodes) { nodes.forEach((n) => this.appendChild(n)); }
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
    click() {
      if (this.tagName === "A" && this.download) {
        downloadedLinks.push({ href: this.href, download: this.download });
      }
      this.dispatchEvent({ type: "click" });
    }
    focus() { mockDocument.activeElement = this; }
    scrollIntoView() { this.scrollIntoViewCalls += 1; }
    _matchesPart(part) {
      if (part.startsWith("#")) return this.id === part.slice(1);
      if (part.startsWith(".")) return this.classList.contains(part.slice(1));
      const attrPrefix = /^\[([^=\]]+)\^="([^"]*)"\]$/.exec(part);
      if (attrPrefix) {
        const val = this.getAttribute(attrPrefix[1]);
        return val !== null && val.startsWith(attrPrefix[2]);
      }
      const attrEq = /^\[([^=\]]+)="([^"]*)"\]$/.exec(part);
      if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
      const attrOnly = /^\[([^\]]+)\]$/.exec(part);
      if (attrOnly) return this.attributes.has(attrOnly[1]);
      return this.tagName === part.toUpperCase();
    }
    _matches(selector) {
      const tokens = selector.trim().match(/(?:#[^\s.#\[]+|\.[^\s.#\[]+|\[[^\]]+\]|[a-zA-Z0-9_-]+)/g);
      if (!tokens || tokens.length === 0) return false;
      return tokens.every((tok) => this._matchesPart(tok));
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
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  }

  const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);
  const rootBody = new MockNode("body");
  const stack = [{ tag: "body", node: rootBody }];
  const tokenRe = /<\/?([a-zA-Z0-9-]+)([^>]*)>/g;
  let tm;
  while ((tm = tokenRe.exec(htmlInput)) !== null) {
    const full = tm[0];
    const tag = tm[1].toLowerCase();
    if (["html", "head", "meta", "link", "script", "title"].includes(tag)) continue;
    if (full.startsWith("</")) {
      if (VOID_TAGS.has(tag)) continue;
      for (let i = stack.length - 1; i >= 1; i -= 1) {
        if (stack[i].tag === tag) { stack.length = i; break; }
      }
      continue;
    }
    const attrStr = tm[2];
    const selfClosing = attrStr.trim().endsWith("/") || VOID_TAGS.has(tag);
    const node = new MockNode(tag);
    if (tag === "svg") node.namespaceURI = "http" + "://www.w3.org/2000/svg";
    const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*"([^"]*)")?/g;
    let am;
    while ((am = attrRe.exec(attrStr)) !== null) {
      node.setAttribute(am[1], am[2] !== undefined ? am[2] : "");
    }
    if (tag === "input" && node.id === "input-ocr-lang" && !node.value) node.value = "vie+eng";
    if (tag === "select" && !node.value) {
      if (node.id === "select-ocr-mode") node.value = "auto";
      if (node.id === "select-visual-scope") node.value = "changed_only";
      if (node.id === "select-visual-dpi") node.value = "120";
      if (node.id === "select-docx-mode") node.value = "auto";
      if (node.id === "select-ondemand-dpi") node.value = "150";
    }
    stack[stack.length - 1].node.appendChild(node);
    if (!selfClosing) {
      stack.push({ tag, node });
    }
  }

  mockDocument = {
    readyState: "complete",
    activeElement: null,
    body: rootBody,
    get cookie() { throw new Error("Zero storage violation: document.cookie accessed"); },
    set cookie(_v) { throw new Error("Zero storage violation: document.cookie written"); },
    getElementById(id) { return idMap.get(id) || null; },
    createElement(tag) { return new MockNode(tag); },
    createElementNS(ns, tag) { const n = new MockNode(tag); n.namespaceURI = ns; return n; },
    createTextNode(text) { const n = new MockNode("#text"); n.textContent = text; return n; },
    createDocumentFragment() { const f = new MockNode("#fragment"); f.isFragment = true; return f; },
    querySelectorAll(sel) { return rootBody.querySelectorAll(sel); },
    querySelector(sel) { return rootBody.querySelector(sel); },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatchEvent(event) {
      const evt = Object.assign({ preventDefault() {}, stopPropagation() {} }, event);
      (docListeners.get(evt.type) || []).forEach((fn) => fn.call(mockDocument, evt));
    },
  };

  return { idMap, mockDocument };
}

const mainDom = buildMockDom(htmlText);
const elementsById = mainDom.idMap;
const mockDocument = mainDom.mockDocument;

class MockAbortController {
  constructor() {
    this._abortListeners = [];
    this.signal = {
      aborted: false,
      addEventListener: (type, fn) => {
        if (type === "abort") this._abortListeners.push(fn);
      },
    };
  }
  abort() {
    if (this.signal.aborted) return;
    this.signal.aborted = true;
    this._abortListeners.slice().forEach((fn) => fn());
  }
}

class MockFormData {
  constructor() { this.entries = []; }
  append(k, v) { this.entries.push([k, v]); }
}

class MockBlob {
  constructor(parts, opts) {
    this.parts = parts;
    this.type = opts && opts.type ? opts.type : "";
    this.text = parts.join("");
  }
}

let healthHandler = async () => ({
  ok: true,
  status: 200,
  json: async () => ({
    version: "0.4.0b1",
    tesseract_available: true,
    tesseract_languages: ["fra", "deu", "vie", "jpn", "eng", "chi_sim"],
    docx_converter_available: true,
    docx_converter_engine: "libreoffice",
  }),
});
let compareHandler = async () => ({ ok: true, status: 200, json: async () => makeBaseReport({}) });
let visualHandler = async () => ({ ok: true, status: 200, json: async () => ({}) });
let htmlReportHandler = async () => ({
  ok: true,
  status: 200,
  headers: { get: (k) => (k.toLowerCase() === "content-disposition" ? 'attachment; filename="../bao-cao\\xss.html"' : null) },
  text: async () => "<!doctype html><html><body>OK</body></html>",
});

let compareCallCount = 0;
let htmlReportBodies = [];
const fetchCalls = [];
const createdBlobUrls = [];
const revokedBlobUrls = [];
const downloadedLinks = [];
let nextBlobSeq = 0;

const forbidStorage = (name) => () => { throw new Error("Zero storage violation: " + name + " accessed"); };

const sandbox = {
  document: mockDocument,
  window: {
    document: mockDocument,
    setInterval() { return 1; },
    clearInterval() {},
    setTimeout(fn) { fn(); return 1; },
    get localStorage() { return forbidStorage("localStorage")(); },
    get sessionStorage() { return forbidStorage("sessionStorage")(); },
    get indexedDB() { return forbidStorage("indexedDB")(); },
  },
  get localStorage() { return forbidStorage("localStorage")(); },
  get sessionStorage() { return forbidStorage("sessionStorage")(); },
  get indexedDB() { return forbidStorage("indexedDB")(); },
  FormData: MockFormData,
  AbortController: MockAbortController,
  Blob: MockBlob,
  URL: {
    createObjectURL(blob) {
      const u = "blob:test-" + (++nextBlobSeq);
      createdBlobUrls.push({ url: u, blob });
      return u;
    },
    revokeObjectURL(u) { revokedBlobUrls.push(u); },
  },
  fetch: async (url, opts) => {
    fetchCalls.push(url);
    if (url === "/api/health") return healthHandler(opts);
    if (url === "/api/compare") {
      compareCallCount += 1;
      return compareHandler(opts);
    }
    if (url === "/api/visual-page") return visualHandler(opts);
    if (url === "/api/report/html") {
      htmlReportBodies.push(opts && opts.body ? JSON.parse(opts.body) : null);
      return htmlReportHandler(opts);
    }
    throw new Error("Unexpected fetch URL: " + url);
  },
  console, Number, String, Array, Map, Set, Date, Math, RegExp, JSON, Boolean, Error,
};
vm.createContext(sandbox);

function makeBaseReport(overrides) {
  return Object.assign({
    verdict: "REVIEW_REQUIRED",
    verdict_label: "CẦN RÀ SOÁT",
    verdict_summary: "Tóm tắt đối chiếu",
    metadata: {
      compared_at: "2026-12-16T00:00:00Z",
      original_filename: "orig.pdf",
      modified_filename: "mod.pdf",
      original_page_count: 1,
      modified_page_count: 1,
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
      strict_similarity: 100.0,
      normalized_similarity: 100.0,
      strict_exact_match: true,
      normalized_exact_match: true,
      original_char_count: 100,
      modified_char_count: 100,
      total_deleted_chars: 0,
      total_inserted_chars: 0,
    },
    risk_summary: { critical: 0, high: 0, medium: 0, low: 0, anomaly_count: 0, total_changes: 0 },
    page_diffs: [],
    changes: [],
    anomalies: [],
    visual_pages: [],
  }, overrides);
}

const flush = async () => {
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
};

function selectFiles(origFile, modFile) {
  const origInput = elementsById.get("input-original");
  const modInput = elementsById.get("input-modified");
  if (origFile) {
    origInput.files = [origFile];
    origInput.dispatchEvent({ type: "change" });
  }
  if (modFile) {
    modInput.files = [modFile];
    modInput.dispatchEvent({ type: "change" });
  }
}

(async () => {
  loadPageScripts(sandbox);
  await flush();

  // === A. Health & DOCX Converter Header States ===
  assert.strictEqual(elementsById.get("health-text").textContent, "Máy chủ sẵn sàng · OCR (vie, eng (+4))");
  assert.ok(elementsById.get("health-pill").title.includes("fra") && elementsById.get("health-pill").title.includes("chi_sim"));
  assert.strictEqual(elementsById.get("docx-converter-text").textContent, "Word → PDF: LibreOffice (1:1)");
  // Initially only upload-heading is visible (report-workspace is hidden)
  assert.strictEqual(elementsById.get("upload-section").classList.contains("is-collapsed"), false);
  assert.strictEqual(elementsById.get("report-workspace").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("header-status-pills").classList.contains("hidden"), false);
  assert.strictEqual(elementsById.get("header-report-pair").classList.contains("hidden"), true);

  // Test missing Tesseract + no DOCX converter, ms_word <=4 langs, and /api/health failure in isolated contexts
  const testHealthVariant = async (variantFetch) => {
    const vDom = buildMockDom(htmlText);
    const vCtx = {
      document: vDom.mockDocument,
      window: { document: vDom.mockDocument, setInterval: () => 1, clearInterval() {}, setTimeout: (fn) => { fn(); return 1; } },
      FormData: MockFormData,
      AbortController: MockAbortController,
      Blob: MockBlob,
      URL: { createObjectURL: () => "blob:v", revokeObjectURL() {} },
      fetch: variantFetch,
      console, Number, String, Array, Map, Set, Date, Math, RegExp, JSON, Boolean, Error,
    };
    vm.createContext(vCtx);
    loadPageScripts(vCtx);
    await flush();
    return vDom.idMap;
  };

  const vNoOcrNoWord = await testHealthVariant(async () => ({
    ok: true, status: 200,
    json: async () => ({ version: "0.3.0", tesseract_available: false, tesseract_languages: [], docx_converter_available: false, docx_converter_engine: null }),
  }));
  assert.strictEqual(vNoOcrNoWord.get("health-text").textContent, "Máy chủ sẵn sàng · Không có Tesseract OCR");
  assert.strictEqual(vNoOcrNoWord.get("health-pill").classList.contains("status-pill-warn"), true);
  assert.strictEqual(vNoOcrNoWord.get("docx-converter-text").textContent, "Word (.docx): Thuần văn bản");

  const vMsWord = await testHealthVariant(async () => ({
    ok: true, status: 200,
    json: async () => ({ version: "0.3.1", tesseract_available: true, tesseract_languages: ["eng", "vie"], docx_converter_available: true, docx_converter_engine: "ms_word" }),
  }));
  assert.strictEqual(vMsWord.get("health-text").textContent, "Máy chủ sẵn sàng · OCR (vie, eng)");
  assert.strictEqual(vMsWord.get("docx-converter-text").textContent, "Word → PDF: Microsoft Word (1:1)");

  const vOffline = await testHealthVariant(async () => { throw new Error("Conn refused"); });
  assert.strictEqual(vOffline.get("health-text").textContent, "Không kết nối được API cục bộ (/api/health)");
  assert.strictEqual(vOffline.get("health-pill").classList.contains("status-pill-error"), true);
  assert.strictEqual(vOffline.get("docx-converter-text").textContent, "Word → PDF: chưa kết nối");
  assert.strictEqual(vOffline.get("footer-version").textContent, "Phiên bản v0.4.0-beta.1");

  // === B. Client-Side Upload Validation, Swap, Clear, Reset ===
  const origInput = elementsById.get("input-original");
  const modInput = elementsById.get("input-modified");

  // .doc on A
  selectFiles({ name: "legacy.doc", size: 100, type: "application/msword" }, null);
  assert.strictEqual(elementsById.get("error-code-badge").textContent, "UNSUPPORTED_DOC_FORMAT");
  assert.strictEqual(elementsById.get("state-error").classList.contains("hidden"), false);
  elementsById.get("btn-dismiss-error").click();
  assert.strictEqual(elementsById.get("state-error").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("state-empty").classList.contains("hidden"), false);

  // .docm on A
  selectFiles({ name: "macro.docm", size: 100, type: "" }, null);
  assert.strictEqual(elementsById.get("error-code-badge").textContent, "MACRO_ENABLED_DOCX");
  elementsById.get("btn-dismiss-error").click();

  // .docx, .doc, .docm on B -> MODIFIED_MUST_BE_PDF
  for (const badName of ["partner.docx", "partner.doc", "partner.docm"]) {
    selectFiles(null, { name: badName, size: 100, type: "" });
    assert.strictEqual(elementsById.get("error-code-badge").textContent, "MODIFIED_MUST_BE_PDF");
    elementsById.get("btn-dismiss-error").click();
  }

  // 0-byte file -> EMPTY_FILE
  selectFiles({ name: "empty.pdf", size: 0, type: "application/pdf" }, null);
  assert.strictEqual(elementsById.get("error-code-badge").textContent, "EMPTY_FILE");
  elementsById.get("btn-dismiss-error").click();

  // > 50 MB file -> FILE_TOO_LARGE
  selectFiles({ name: "huge.pdf", size: 50 * 1024 * 1024 + 1, type: "application/pdf" }, null);
  assert.strictEqual(elementsById.get("error-code-badge").textContent, "FILE_TOO_LARGE");
  elementsById.get("btn-dismiss-error").click();

  // Valid PDFs + Swap A <-> B
  selectFiles(
    { name: "ban_A.pdf", size: 2048, type: "application/pdf" },
    { name: "ban_B.pdf", size: 4096, type: "application/pdf" }
  );
  assert.strictEqual(elementsById.get("btn-swap").disabled, false);
  assert.strictEqual(elementsById.get("btn-compare").disabled, false);
  elementsById.get("btn-swap").click();
  assert.strictEqual(elementsById.get("file-name-original").textContent, "ban_B.pdf");
  assert.strictEqual(elementsById.get("file-name-modified").textContent, "ban_A.pdf");

  // .docx on A disables swap; even if click dispatched, B stays PDF
  selectFiles({ name: "goc.docx", size: 1024, type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document" }, null);
  assert.strictEqual(elementsById.get("btn-swap").disabled, true);
  elementsById.get("btn-swap").click();
  assert.strictEqual(elementsById.get("file-name-original").textContent, "goc.docx");
  assert.strictEqual(elementsById.get("file-name-modified").textContent, "ban_A.pdf");

  // Clear original & Reset all
  elementsById.get("btn-clear-original").click();
  assert.strictEqual(elementsById.get("btn-compare").disabled, true);
  assert.strictEqual(elementsById.get("dropzone-empty-original").classList.contains("hidden"), false);

  elementsById.get("select-ocr-mode").value = "force";
  elementsById.get("btn-reset").click();
  assert.strictEqual(elementsById.get("select-ocr-mode").value, "auto");
  assert.strictEqual(elementsById.get("file-name-modified").textContent, "");

  // Invalid ocr_lang -> INVALID_OCR_LANG without calling /api/compare
  selectFiles({ name: "a.pdf", size: 512, type: "application/pdf" }, { name: "b.pdf", size: 512, type: "application/pdf" });
  elementsById.get("input-ocr-lang").value = "vie;rm";
  compareCallCount = 0;
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  assert.strictEqual(elementsById.get("error-code-badge").textContent, "INVALID_OCR_LANG");
  assert.strictEqual(compareCallCount, 0, "Invalid ocr_lang must abort client-side before fetch");
  elementsById.get("input-ocr-lang").value = "vie+eng";
  elementsById.get("btn-dismiss-error").click();

  // === C. AbortError Cancel (pre-report -> state-empty) ===
  compareHandler = (opts) => new Promise((_resolve, reject) => {
    opts.signal.addEventListener("abort", () => {
      const err = new Error("Aborted");
      err.name = "AbortError";
      reject(err);
    });
  });
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  assert.strictEqual(elementsById.get("state-loading").classList.contains("hidden"), false);
  elementsById.get("btn-cancel-compare").click();
  await flush();
  assert.strictEqual(elementsById.get("state-loading").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("state-empty").classList.contains("hidden"), false);
  assert.strictEqual(elementsById.get("state-error").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("btn-compare").disabled, false);

  // === D. Backend HTTP Error, Retry Recovery & Network Error ===
  let attempt = 0;
  compareHandler = async () => {
    attempt += 1;
    if (attempt === 1) {
      return {
        ok: false,
        status: 422,
        json: async () => ({ error_code: "ENCRYPTED_PDF", detail: "PDF locked" }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => makeBaseReport({
        verdict: "SAFE_EXACT_MATCH",
        verdict_summary: "Hai văn bản khớp hoàn toàn.",
      }),
    };
  };
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();
  assert.strictEqual(elementsById.get("state-error").classList.contains("hidden"), false);
  assert.strictEqual(elementsById.get("error-code-badge").textContent, "ENCRYPTED_PDF");
  assert.ok(elementsById.get("error-message").textContent.includes("mật khẩu"));
  assert.strictEqual(elementsById.get("error-detail").textContent, "PDF locked");

  // Retry succeeds -> SAFE_EXACT_MATCH report
  elementsById.get("btn-retry").click();
  await flush();
  assert.strictEqual(elementsById.get("report-workspace").classList.contains("hidden"), false);
  assert.strictEqual(elementsById.get("verdict-label").textContent, "Khớp hoàn toàn — không phát hiện thay đổi");
  assert.strictEqual(elementsById.get("stat-similarity-value").textContent, "100%");
  assert.strictEqual(elementsById.get("risk-dist-bar").classList.contains("hidden"), true);
  assert.ok(elementsById.get("changes-list").querySelector(".empty-box-safe"));

  // Cancel while previous report exists -> restores report-workspace cleanly
  compareHandler = (opts) => new Promise((_resolve, reject) => {
    opts.signal.addEventListener("abort", () => {
      const err = new Error("Aborted");
      err.name = "AbortError";
      reject(err);
    });
  });
  elementsById.get("btn-expand-upload").click();
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  elementsById.get("btn-cancel-compare").click();
  await flush();
  assert.strictEqual(elementsById.get("report-workspace").classList.contains("hidden"), false);
  assert.strictEqual(elementsById.get("state-error").classList.contains("hidden"), true);

  // On-demand verdict downgrade when SAFE_EXACT_MATCH finds visual diff
  visualHandler = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      page_original: 1,
      page_modified: 1,
      diff_pixel_ratio: 2.345,
      has_visual_diff: true,
      size_mismatch: false,
      width: 595,
      height: 842,
      diff_boxes: [{ x0: 0.2, y0: 0.3, x1: 0.4, y1: 0.35 }],
      original_png_b64: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
      modified_png_b64: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
      diff_png_b64: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
      pixel_exact_match: false,
    }),
  });
  const safeWithPage = makeBaseReport({
    verdict: "SAFE_EXACT_MATCH",
    metadata: Object.assign(makeBaseReport({}).metadata, {
      checks: Object.assign(makeBaseReport({}).metadata.checks, { visual_status: "disabled", visual_exact_match: null }),
    }),
    page_diffs: [{ slot_index: 0, page_original: 1, page_modified: 1, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] }],
  });
  compareHandler = async () => ({ ok: true, status: 200, json: async () => safeWithPage });
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();
  elementsById.get("tab-visual").click();
  elementsById.get("btn-load-visual-page").click();
  await flush();
  assert.ok(elementsById.get("verdict-banner").classList.contains("verdict-review"), "SAFE_EXACT_MATCH must downgrade to REVIEW_REQUIRED on visual diff");
  assert.strictEqual(elementsById.get("warnings-banner").classList.contains("hidden"), false);

  // === E. XSS Payload Safety, Invalid Base64 Rejection, Diff Box Clamping & Risk Bar ===
  const xssStr = '<img src=x onerror=alert(1)><script>alert(1)</script>';
  const validPng = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
  const xssAndEdgeReport = makeBaseReport({
    verdict: "HIGH_RISK_ALERT",
    verdict_summary: xssStr,
    metadata: Object.assign(makeBaseReport({}).metadata, {
      original_filename: xssStr + ".docx",
      modified_filename: "b_" + xssStr + ".pdf",
      comparison_mode: "docx_via_pdf",
      original_format: "docx",
      docx_converter_engine: "libreoffice",
      warnings: [xssStr],
      checks: Object.assign(makeBaseReport({}).metadata.checks, {
        ocr_complete: false,
        page_sizes_match: null,
      }),
    }),
    risk_summary: { critical: 1, high: 1, medium: 1, low: 1000, anomaly_count: 10, total_changes: 1003 },
    page_diffs: [
      {
        slot_index: 0,
        page_original: null,
        page_modified: 1,
        status: "modified",
        strict_similarity: 92,
        normalized_similarity: 94,
        exact_match: false,
        change_count: 3,
        deleted_chars: 12,
        inserted_chars: 15,
        inline_tokens: [
          { op: "equal", text: "Gia tri 5" },
          { op: "delete", text: "0" },
          { op: "insert", text: "5" },
          { op: "equal", text: "0.000.000.\n" },
          { op: "delete", text: "Dong A1\nDong A2" },
          { op: "insert", text: "Dong B1" },
          { op: "equal", text: "\nKet thuc." },
        ],
      },
    ],
    changes: [
      {
        id: "chg-0001", page_original: null, page_modified: 1, change_type: "replace",
        original_text: "0", modified_text: "5",
        context_before: "Gia tri 5", context_after: "0.000.000. Dieu 2",
        deleted_chars: 1, inserted_chars: 1,
        tokens: [{ op: "delete", text: "0" }, { op: "insert", text: "5" }],
        risk_level: "critical", risk_codes: ["FINANCIAL"], risk_reasons: [xssStr],
      },
      {
        id: "chg-0002", page_original: null, page_modified: 1, change_type: "delete",
        original_text: "Dieu khoan bi xoa hoan toan", modified_text: "",
        context_before: "Truoc", context_after: "Sau",
        deleted_chars: 26, inserted_chars: 0,
        tokens: [{ op: "delete", text: "Dieu khoan bi xoa hoan toan" }],
        risk_level: "high", risk_codes: [], risk_reasons: ["Xoa dieu khoan"],
      },
      {
        id: "chg-0003", page_original: null, page_modified: 1, change_type: "page_removed",
        original_text: xssStr, modified_text: "",
        context_before: "", context_after: "",
        deleted_chars: xssStr.length, inserted_chars: 0,
        tokens: [],
        risk_level: "medium", risk_codes: [], risk_reasons: ["Xoa trang"],
      },
    ],
    anomalies: [
      "white_or_camouflaged_text",
      "tiny_font_text",
      "off_page_text",
      "invisible_render_mode",
      "invisible_unicode",
      "bidi_override",
      "homoglyph_char",
      "docx_vanished_text",
      "docx_track_changes",
      "docx_hidden_comment",
    ].map((t, idx) => ({
      id: "anom-" + String(idx + 1).padStart(4, "0"),
      document_side: idx >= 7 ? "original" : "modified",
      page_num: 1,
      anomaly_type: t,
      risk_level: "high",
      description: xssStr + " " + t,
      snippet: "Text\u200C\u200D\uFEFF\u2066" + xssStr,
      codepoints: ["U+200C", "U+200D"],
      bbox: [10, 20, 30, 40],
    })),
    visual_pages: [
      {
        page_original: 1, page_modified: 1, diff_pixel_ratio: 1.5, has_visual_diff: true,
        size_mismatch: false, width: 400, height: 600,
        diff_boxes: [
          { x0: 0.8, y0: 0.9, x1: 0.2, y1: 0.3 },        // reversed -> x=200, y=300, w=600, h=600
          [-0.5, -0.2, 1.5, 1.2],                         // clamped -> x=0, y=0, w=1000, h=1000
          [0.5, 0.5, 0.5001, 0.5001],                     // tiny -> w>=4, h>=4
          { x0: Infinity, y0: 0, x1: 1, y1: 1 },          // rejected
          null,
        ],
        original_png_b64: validPng,
        modified_png_b64: "invalid!base64<script>",       // rejected by BASE64_RE
        diff_png_b64: "bad=padding=",                   // rejected by BASE64_RE
        pixel_exact_match: false,
      },
    ],
  });

  compareHandler = async () => ({ ok: true, status: 200, json: async () => xssAndEdgeReport });
  selectFiles(
    { name: xssStr + ".docx", size: 1024, type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document" },
    { name: "b_" + xssStr + ".pdf", size: 1024, type: "application/pdf" }
  );
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();

  // XSS check: zero <script> elements injected into DOM; malicious strings exist as textContent
  assert.strictEqual(mockDocument.querySelectorAll("script").length, 0);
  assert.strictEqual(elementsById.get("header-orig-name").textContent, xssStr + ".docx");
  assert.strictEqual(elementsById.get("verdict-summary").textContent, xssStr);
  assert.ok(elementsById.get("warnings-list").textContent.includes(xssStr));

  // Incomplete check (ocr_complete: false) still keeps tech drawer closed by default (WIN-UI-FIX #1)
  assert.strictEqual(elementsById.get("verdict-tech-details").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("warnings-banner").open, false);

  // Risk bar extreme skew {1,1,1,1000} sums to 100 and all 4 segments >= 1%
  const skewPcts = ["critical", "high", "medium", "low"].map((k) =>
    Number(elementsById.get("risk-seg-" + k).getAttribute("data-pct"))
  );
  assert.strictEqual(skewPcts.reduce((a, b) => a + b, 0), 100);
  assert.ok(skewPcts.every((p) => p >= 1));

  // Sentence period excluded in two-tier boundary expansion ("500.000.000" -> not swallowing ". Dieu 2")
  const detailOrigDel = elementsById.get("change-detail-body").querySelector(".change-side-orig").querySelectorAll(".diff-del").map((n) => n.textContent);
  assert.deepStrictEqual(detailOrigDel, ["5", "0.000.000"]);

  // Pure delete & page_removed in Tab 1 detail -> 2-column aligned comparison (A deleted content <-> B empty slot)
  elementsById.get("btn-detail-next").click();
  const delDetailBody = elementsById.get("change-detail-body");
  assert.ok(delDetailBody.querySelector(".change-pair-grid"), "Direct Compare: delete renders 2-column aligned grid");
  assert.ok(delDetailBody.querySelector(".change-side-orig").querySelector(".diff-del"), "Direct Compare: short delete shows inline <del> on side A");
  assert.ok(delDetailBody.querySelector(".change-side-mod").querySelector(".compare-empty-slot"), "Direct Compare: delete shows dashed empty slot on side B");
  assert.ok(delDetailBody.textContent.includes("− Xoá 26 ký tự"));

  // ArrowDown / ArrowUp / J / K keyboard navigation & Tablist ArrowRight/ArrowLeft/Home/End
  mockDocument.activeElement = null;
  mockDocument.dispatchEvent({ type: "keydown", key: "ArrowDown" });
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "3 / 3");
  mockDocument.dispatchEvent({ type: "keydown", key: "ArrowUp" });
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "2 / 3");
  // Ignored when ctrlKey pressed or inside SELECT/TEXTAREA
  mockDocument.dispatchEvent({ type: "keydown", key: "ArrowDown", ctrlKey: true });
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "2 / 3");
  mockDocument.activeElement = elementsById.get("filter-change-page");
  mockDocument.dispatchEvent({ type: "keydown", key: "j" });
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "2 / 3");
  mockDocument.activeElement = null;

  // Risk legend quick jump button
  mockDocument.querySelector('[data-jump-risk="medium"]').click();
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 1);

  const tabs = ["summary", "changes", "visual", "anomalies"];
  function assertTab(active) {
    for (const name of tabs) {
      const tab = elementsById.get("tab-" + name);
      const panel = elementsById.get("panel-" + name);
      assert.strictEqual(tab.getAttribute("aria-selected"), String(name === active));
      assert.strictEqual(tab.getAttribute("tabindex"), name === active ? "0" : "-1");
      assert.strictEqual(panel.classList.contains("hidden"), name !== active);
    }
  }
  for (const [from, key, to] of [
    ["changes", "ArrowRight", "visual"], ["visual", "End", "anomalies"],
    ["anomalies", "Home", "summary"], ["summary", "ArrowLeft", "anomalies"],
    ["anomalies", "ArrowRight", "summary"], ["summary", "ArrowRight", "changes"],
  ]) {
    elementsById.get("tab-" + from).dispatchEvent({ type: "keydown", key });
    assertTab(to);
    assert.strictEqual(mockDocument.activeElement, elementsById.get("tab-" + to));
  }

  // Tab Anomalies: all 10 AnomalyTypes + side filter + empty filter state + prev/next boundaries
  const anomItems = elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn");
  assert.strictEqual(anomItems.length, 10);
  assert.strictEqual(elementsById.get("btn-anomaly-prev").disabled, true);
  assert.strictEqual(elementsById.get("btn-anomaly-next").disabled, false);
  // None should fall back to raw enum key as title
  for (let i = 0; i < 10; i += 1) {
    const title = elementsById.get("anomaly-detail-title").textContent;
    assert.ok(!/^[a-z_]+$/.test(title), "Anomaly title fell back to raw enum: " + title);
    if (i < 9) elementsById.get("btn-anomaly-next").click();
  }
  assert.strictEqual(elementsById.get("btn-anomaly-next").disabled, true);
  elementsById.get("filter-anomaly-side").value = "original";
  elementsById.get("filter-anomaly-side").dispatchEvent({ type: "change" });
  assert.strictEqual(elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn").length, 3);
  elementsById.get("filter-anomaly-type").value = "invisible_unicode";
  elementsById.get("filter-anomaly-type").dispatchEvent({ type: "change" });
  assert.strictEqual(elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn").length, 0);
  assert.ok(elementsById.get("anomalies-list").querySelector(".empty-box"));

  // Tab Visual: Word hybrid docx_via_pdf + default Overlay fallback when diff_png_b64 invalid + BASE64_RE rejection + SVG clamping + Escape/Backdrop Modal
  elementsById.get("tab-visual").click();
  assert.strictEqual(elementsById.get("visual-layout-group").classList.contains("hidden"), false, "docx_via_pdf keeps layout controls visible");
  assert.strictEqual(elementsById.get("btn-visual-layout-overlay").getAttribute("aria-pressed"), "true", "Visual tab defaults to Chồng lớp (overlay)");
  const visualImgs = elementsById.get("visual-stage").querySelectorAll("img");
  assert.strictEqual(visualImgs.length, 1, "Invalid base64 modified & diff PNGs must be rejected by BASE64_RE and fallback to valid origSrc");
  assert.ok(elementsById.get("visual-stage").textContent.includes("A · Word đã chuyển sang PDF"));
  const svgRects = elementsById.get("visual-stage").querySelectorAll(".visual-bbox-rect");
  assert.strictEqual(svgRects.length, 3, "Only 3 valid diff_boxes rendered");
  assert.strictEqual(svgRects[0].getAttribute("x"), "200");
  assert.strictEqual(svgRects[0].getAttribute("y"), "300");
  assert.strictEqual(svgRects[0].getAttribute("width"), "600");
  assert.strictEqual(svgRects[0].getAttribute("height"), "600");
  assert.strictEqual(svgRects[1].getAttribute("x"), "0");
  assert.strictEqual(svgRects[1].getAttribute("width"), "1000");
  assert.strictEqual(svgRects[2].getAttribute("width"), "4");

  // Keyboard Enter/Space on SVG rect toggles .bx-sel
  svgRects[0].dispatchEvent({ type: "keydown", key: "Enter" });
  assert.strictEqual(svgRects[0].classList.contains("bx-sel"), true);
  svgRects[0].dispatchEvent({ type: "keydown", key: " " });
  assert.strictEqual(svgRects[0].classList.contains("bx-sel"), false);

  // Modal open via "Phóng to" button, J/K ignored while open, close via Escape & Backdrop
  const zoomOpenBtn = elementsById.get("visual-stage").querySelector('[aria-label^="Phóng to "]');
  zoomOpenBtn.focus();
  zoomOpenBtn.click();
  assert.strictEqual(elementsById.get("image-modal").classList.contains("hidden"), false);
  assert.strictEqual(mockDocument.activeElement, elementsById.get("btn-close-modal"));
  mockDocument.dispatchEvent({ type: "keydown", key: "Escape" });
  assert.strictEqual(elementsById.get("image-modal").classList.contains("hidden"), true);
  assert.strictEqual(elementsById.get("image-modal-img").getAttribute("src"), null);
  assert.strictEqual(mockDocument.activeElement, zoomOpenBtn);

  zoomOpenBtn.click();
  elementsById.get("image-modal-backdrop").click();
  assert.strictEqual(elementsById.get("image-modal").classList.contains("hidden"), true);

  // On-demand visual error handling
  visualHandler = async () => ({
    ok: false,
    status: 504,
    json: async () => ({ error_code: "PDF_TIMEOUT", detail: "Timeout" }),
  });
  elementsById.get("btn-load-visual-page").click();
  await flush();
  assert.ok(elementsById.get("visual-stage").querySelector(".warning-banner").textContent.includes("vượt quá thời gian"));

  // HTML & JSON Exports (including Content-Disposition filename sanitization)
  elementsById.get("btn-download-html").click();
  await flush();
  assert.strictEqual(htmlReportBodies.length, 1);
  assert.strictEqual(downloadedLinks[0].download, ".._bao-cao_xss.html");
  assert.strictEqual(revokedBlobUrls.length, 1);

  elementsById.get("btn-download-json").click();
  assert.strictEqual(downloadedLinks[1].download, "bao-cao-doi-chieu-pdf.json");
  assert.strictEqual(revokedBlobUrls.length, 2);

  // === F. Pagination Step-Through Beyond Index 50 ===
  const sixtyChanges = Array.from({ length: 60 }, (_, idx) => ({
    id: "chg-" + String(idx + 1).padStart(4, "0"),
    page_original: 1, page_modified: 1, change_type: "replace",
    original_text: "a" + idx, modified_text: "b" + idx, context_before: "", context_after: "",
    deleted_chars: 2, inserted_chars: 2, tokens: [], risk_level: "low", risk_codes: [], risk_reasons: [],
  }));
  compareHandler = async () => ({
    ok: true,
    status: 200,
    json: async () => makeBaseReport({
      page_diffs: [{ slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 80, normalized_similarity: 80, exact_match: false, change_count: 60, deleted_chars: 120, inserted_chars: 120, inline_tokens: [] }],
      changes: sixtyChanges,
    }),
  });
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 50);
  for (let s = 0; s < 50; s += 1) {
    elementsById.get("btn-detail-next").click();
  }
  assert.strictEqual(elementsById.get("detail-nav-counter").textContent, "51 / 60");
  assert.strictEqual(elementsById.get("changes-list").querySelectorAll(".change-card").length, 60, "Stepping past batch boundary auto-expands list");

  // === G. Grouped report, moved endpoints, whitespace evidence, and amount anomalies ===
  const submitReport = async (report) => {
    compareHandler = async () => ({ ok: true, status: 200, json: async () => report });
    elementsById.get("compare-form").dispatchEvent({ type: "submit" });
    await flush();
  };
  const groupPages = [[1, 1], [2, 2], [3, 7], [null, 8], [null, 9], [null, 10], [null, 11], [null, 12]];
  const groupedSlots = groupPages.map(([original, modified], index) => ({
    slot_index: index + 10, page_original: original, page_modified: modified,
    status: original === null ? "added" : "modified", change_count: 1,
  }));
  const groupChildren = groupPages.slice(2).map(([original, modified], index) => ({
    id: "chg-group-" + modified, page_original: original, page_modified: modified,
    change_type: index === 0 ? "insert" : "page_added",
    modified_text: index === 0 ? "Ký\u00A0bởi " + xssStr : "Nội dung phụ lục " + modified,
    context_before: "Ngữ\u00A0cảnh", risk_level: index === 0 ? "critical" : "high",
    risk_codes: ["PARTY_OR_BANK_CHANGED", "SUBSTANTIAL_CLAUSE_CHANGE", "CHILD_RISK"],
    risk_reasons: ["Lý do của mục con"],
  }));
  const movedText = "Điều\u00A0khoản được chuyển tới vị trí mới trong văn bản.";
  const moved = {
    id: "chg-moved", change_type: "moved", risk_level: "low",
    page_original: 1, page_modified: 2, original_text: movedText, modified_text: movedText,
    tokens: [{ op: "equal", text: movedText }],
  };
  const whitespaceChanges = Array.from({ length: 51 }, (_, index) => ({
    id: "chg-ws-" + index, change_type: "replace", risk_level: "low", whitespace_only: true,
    page_original: 2, page_modified: 2, original_text: "A\u00A0B", modified_text: "A B",
    tokens: [{ op: "equal", text: "A" }, { op: "delete", text: "\u00A0" },
      { op: "insert", text: " " }, { op: "equal", text: "B" }],
  }));
  const invisible = {
    id: "chg-invisible", page_original: 2, page_modified: 2, change_type: "insert",
    modified_text: "giữ\u00A0nguyên\u200B", risk_level: "low",
  };
  const amountAnomaly = {
    id: "anom-amount", document_side: "original", page_num: 1, risk_level: "critical",
    anomaly_type: "amount_words_mismatch", description: "Số tiền lệch",
    amount_words: {
      digits_text: "100.000 đồng", digits_amount: 100000, words_text: "hai trăm nghìn đồng " + xssStr,
      words_amount: 200000, location_kind: "converted_pdf",
    },
  };
  const groupedReport = makeBaseReport({
    page_diffs: groupedSlots,
    changes: [...groupChildren, moved, ...whitespaceChanges, invisible],
    page_groups: [{
      id: "group-b", risk_level: "critical", document_side: "modified",
      members: groupChildren.map((child, index) => ({
        page_num: child.page_modified, slot_index: index + 12, partial: index === 0,
        page_kind: index === 0 ? "digital_signature" : index === 1 ? "appendix" : null,
        change_ids: [child.id],
      })),
    }],
    anomalies: [amountAnomaly, {
      id: "anom-legacy", document_side: "modified", page_num: 2, risk_level: "high",
      anomaly_type: "invisible_unicode", snippet: "A\u00A0B\u200B",
    }],
  });
  await submitReport(groupedReport);
  const changesList = elementsById.get("changes-list");
  const detailBody = elementsById.get("change-detail-body");
  const title = elementsById.get("detail-title");
  assert.strictEqual(elementsById.get("stat-changes-count").textContent, "3");
  assert.strictEqual(elementsById.get("tab-badge-changes").textContent, "3");
  assert.strictEqual(elementsById.get("legend-count-critical").textContent, "1");
  assert.strictEqual(elementsById.get("legend-count-high").textContent, "0");
  assert.match(changesList.textContent, /Trang 7–12 chỉ có trong bản B/);
  assert.doesNotMatch(changesList.textContent, /group-b|chg-group-/);
  assert.doesNotMatch(elementsById.get("detail-meta-location").textContent, /group-b/);
  assert.match(changesList.textContent, /Trang 7 có phần nội dung trùng/);
  assert.match(detailBody.textContent, /Trang 7 · Trang ký số/);
  assert.match(detailBody.textContent, /Trang 8 · Phụ lục/);
  const pageSelect = elementsById.get("filter-change-page");
  const changeSearch = elementsById.get("filter-change-search");
  const groupItems = () => detailBody.querySelectorAll(".change-evidence-select");
  pageSelect.value = "3";
  pageSelect.dispatchEvent({ type: "change" });
  assert.match(groupItems()[0].textContent, /Trang 8 · Phụ lục/);
  changeSearch.value = "Nội dung phụ lục 8";
  changeSearch.dispatchEvent({ type: "input" });
  assert.strictEqual(changesList.querySelectorAll(".change-card").length, 1);
  groupItems()[0].click();
  assert.strictEqual(mockDocument.activeElement, title);
  assert.deepStrictEqual(detailBody.querySelectorAll(".code-pill").map((pill) => pill.textContent),
    ["Đổi bên/ngân hàng/MST", "Sửa điều khoản lớn", "Child risk"]);
  assert.doesNotMatch(elementsById.get("detail-meta-location").textContent, /chg-group-/);
  assert.match(detailBody.textContent, /Lý do của mục con/);
  elementsById.get("btn-detail-review").click();
  assert.strictEqual(elementsById.get("review-progress-text").textContent, "Đã xem 1 / 1 điểm");
  elementsById.get("btn-detail-jump-visual").click();
  assert.strictEqual(elementsById.get("select-visual-page").value, "3");
  elementsById.get("visual-regions-list").querySelector('[data-change-id="group-b"]').click();
  assert.match(elementsById.get("detail-meta-location").textContent, /Trang 8 · Phụ lục/);

  pageSelect.value = "2";
  pageSelect.dispatchEvent({ type: "change" });
  assert.match(groupItems()[0].textContent, /Ký bởi/);
  groupItems()[0].click();
  assert.ok(detailBody.textContent.includes(xssStr));
  assert.ok(detailBody.textContent.includes("Ngữ cảnh"));
  assert.strictEqual(detailBody.querySelector("script"), null);

  elementsById.get("btn-clear-filters").click();
  for (const slot of ["0", "1"]) {
    pageSelect.value = slot;
    pageSelect.dispatchEvent({ type: "change" });
    assert.ok(changesList.querySelector('[data-change-id="chg-moved"]'));
  }
  changesList.querySelector('[data-change-id="chg-moved"]').querySelector(".change-item-select").click();
  assert.strictEqual(title.textContent, "Đoạn di chuyển từ trang 1 sang trang 2");
  assert.ok(detailBody.textContent.includes("Điều khoản được chuyển"));
  assert.ok(!detailBody.textContent.includes("\u00A0"));
  const [source, destination] = detailBody.querySelector(".detail-footer-actions").querySelectorAll("button");
  source.click();
  assert.strictEqual(elementsById.get("select-visual-page").value, "0");
  destination.click();
  assert.strictEqual(elementsById.get("select-visual-page").value, "1");
  assert.ok(elementsById.get("visual-regions-list").querySelector('[data-change-id="chg-moved"]'));
  elementsById.get("tab-changes").click();
  changesList.querySelector('[data-change-id="chg-invisible"]').querySelector(".change-item-select").click();
  assert.ok(detailBody.textContent.includes("giữ nguyên⟨U+200B⟩"));

  const disclosure = changesList.querySelector("details");
  assert.strictEqual(changesList.querySelectorAll("details").length, 1);
  assert.strictEqual(disclosure.open, false);
  assert.strictEqual(disclosure.querySelector("summary").textContent, "51 khác biệt chỉ do khoảng trắng — đã ẩn");
  assert.strictEqual(disclosure.querySelectorAll(".change-evidence-select").length, 0);
  disclosure.open = true;
  disclosure.dispatchEvent({ type: "toggle" });
  assert.strictEqual(disclosure.querySelectorAll(".change-evidence-select").length, 50);
  disclosure.querySelector(".btn-secondary").click();
  assert.strictEqual(disclosure.querySelectorAll(".change-evidence-select").length, 51);
  disclosure.querySelector(".change-evidence-select").click();
  assert.strictEqual(title.textContent, "Khác biệt chỉ do khoảng trắng");
  assert.ok(!detailBody.textContent.includes("U+00A0"));
  assert.ok(!detailBody.textContent.includes("\u00A0"));
  assert.strictEqual(whitespaceChanges[0].original_text, "A\u00A0B");
  assert.strictEqual(elementsById.get("btn-detail-review").disabled, true);
  elementsById.get("btn-detail-jump-visual").click();
  assert.strictEqual(elementsById.get("select-visual-page").value, "1");

  elementsById.get("tab-anomalies").click();
  const anomalyFilter = elementsById.get("filter-anomaly-type");
  const anomalyBody = elementsById.get("anomaly-detail-body");
  anomalyFilter.value = "amount_words_mismatch";
  anomalyFilter.dispatchEvent({ type: "change" });
  assert.strictEqual(elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn").length, 1);
  assert.strictEqual(elementsById.get("anomaly-detail-title").textContent, "Số tiền bằng số và bằng chữ không khớp");
  assert.match(elementsById.get("anomaly-detail-location").textContent, /Bản A · Trang 1 của bản dựng Word/);
  assert.ok(anomalyBody.textContent.includes(amountAnomaly.amount_words.words_text));
  assert.ok(anomalyBody.textContent.includes("100.000 đồng"));
  assert.ok(anomalyBody.textContent.includes("200.000 đồng"));
  assert.strictEqual(anomalyBody.querySelector("script"), null);
  anomalyFilter.value = "invisible_unicode";
  anomalyFilter.dispatchEvent({ type: "change" });
  assert.ok(anomalyBody.textContent.includes("A⟨U+00A0⟩B⟨U+200B⟩"));

  await submitReport(makeBaseReport({
    verdict: "REVIEW_REQUIRED", page_diffs: groupedSlots, page_groups: [], changes: whitespaceChanges.slice(0, 1),
  }));
  assert.strictEqual(elementsById.get("tab-badge-changes").textContent, "0");
  assert.match(elementsById.get("verdict-label").textContent, /khoảng trắng theo chế độ Strict/);
  assert.strictEqual(changesList.querySelector("details").open, false);
  assert.strictEqual(title.textContent, "Khác biệt khoảng trắng theo chế độ Strict");

  const wordBlock = {
    id: "chg-word-block", page_original: null, page_modified: 1, change_type: "delete",
    original_text: "Phụ lục chỉ xuất hiện trong văn bản Word", char_offset_original: 99, risk_level: "high",
  };
  const wordReport = makeBaseReport({
    metadata: {
      ...makeBaseReport({}).metadata, comparison_mode: "docx_vs_pdf", original_format: "docx",
    },
    page_diffs: groupedSlots.slice(0, 2).map((slot) => ({ ...slot, page_original: null })),
    changes: [wordBlock],
    page_groups: [{
      id: "group-a", risk_level: "high", document_side: "original",
      members: [{ page_num: null, slot_index: null, page_kind: "appendix", change_ids: [wordBlock.id] }],
    }],
    anomalies: [{
      ...amountAnomaly, amount_words: { ...amountAnomaly.amount_words, location_kind: "word_text" },
    }],
  });
  await submitReport(wordReport);
  assert.strictEqual(changesList.querySelectorAll(".change-card").length, 1);
  assert.strictEqual(title.textContent, "Khối văn bản chỉ có trong bản A");
  assert.match(detailBody.textContent, /Vị trí 100 trong văn bản Word · Phụ lục/);
  groupItems()[0].click();
  elementsById.get("btn-detail-jump-visual").click();
  assert.strictEqual(elementsById.get("select-visual-page").value, "0");
  elementsById.get("tab-anomalies").click();
  assert.match(elementsById.get("anomaly-detail-location").textContent, /Bản A · Văn bản Word/);
  assert.strictEqual(elementsById.get("btn-anomaly-jump-visual").disabled, true);

  const trackChangesReport = makeBaseReport({
    verdict: "HIGH_RISK_ALERT",
    metadata: { ...makeBaseReport({}).metadata, comparison_mode: "docx_via_pdf", original_format: "docx" },
    page_diffs: groupedSlots.slice(0, 1),
    page_groups: [],
    anomalies: [{
      id: "anom-0001", document_side: "original", page_num: 1, risk_level: "high",
      anomaly_type: "docx_track_changes", description: "File Word còn 230 thay đổi Track Changes chưa chấp nhận",
    }],
  });
  await submitReport(trackChangesReport);
  assert.strictEqual(elementsById.get("tab-badge-anomalies").textContent, "1");
  assert.match(elementsById.get("verdict-label").textContent, /1 bất thường/);
  assert.match(elementsById.get("anomaly-detail-location").textContent, /Văn bản Word/);
  assert.strictEqual(elementsById.get("btn-anomaly-jump-visual").disabled, true);
  assert.match(changesList.textContent, /Hãy kiểm tra thêm tab Hình ảnh trang/);
  assert.strictEqual(elementsById.get("visual-regions-list").querySelector(".reg-anomaly"), null);

  const trackChanges = trackChangesReport.anomalies[0];
  const comments = ["0004", "0002"].map((suffix) => ({
    ...trackChanges, id: "anom-" + suffix, anomaly_type: "docx_hidden_comment", risk_level: "medium",
  }));
  const low = { ...comments[0], id: "anom-0005", risk_level: "low" };
  const critical = { ...comments[0], id: "anom-0003", risk_level: "critical" };
  const mixedAnomalies = [low, ...comments, trackChanges, critical];
  await submitReport({ ...trackChangesReport, anomalies: mixedAnomalies });
  const anomalyItems = elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn");
  assert.deepStrictEqual(anomalyItems.map((item) => item.getAttribute("data-anomaly-id")),
    ["anom-0003", "anom-0001", "anom-0004", "anom-0002", "anom-0005"]);
  assert.deepStrictEqual(mixedAnomalies.map((anomaly) => anomaly.id),
    ["anom-0005", "anom-0004", "anom-0002", "anom-0001", "anom-0003"]);

  // R3-5: Both page consumers use the index, while the anomaly tab keeps document findings.
  const xmlOnly = { ...comments[0], id: "anom-xml", page_num: null, anomaly_type: "invisible_unicode" };
  const tinyPdf = {
    ...xmlOnly, id: "anom-tiny", document_side: "modified", page_num: 2, anomaly_type: "tiny_font_text",
  };
  const unlocatedAmount = {
    ...amountAnomaly, amount_words: { ...amountAnomaly.amount_words, location_kind: "word_text" },
  };
  await submitReport({
    ...trackChangesReport,
    page_diffs: groupedSlots.slice(0, 2).map((slot) => ({ ...slot, status: "matched", change_count: 0 })),
    anomalies: [comments[0], xmlOnly, trackChanges, unlocatedAmount, tinyPdf],
    risk_summary: { anomaly_count: 5 },
  });
  assert.strictEqual(elementsById.get("tab-badge-anomalies").textContent, "5");
  assert.strictEqual(elementsById.get("stat-anomalies-count").textContent, "5");
  const findings = elementsById.get("anomalies-list").querySelectorAll(".anomaly-item-btn");
  assert.strictEqual(findings.length, 5);
  for (const finding of [comments[0], xmlOnly]) {
    const item = findings.find((button) => button.getAttribute("data-anomaly-id") === finding.id);
    assert.strictEqual(item.querySelector(".anomaly-item-loc").textContent, "A · XML Word");
    item.click();
    assert.strictEqual(elementsById.get("btn-anomaly-jump-visual").disabled, true);
  }
  elementsById.get("tab-visual").click();
  const anomalyChips = elementsById.get("visual-page-chips").querySelectorAll(".page-chip");
  assert.strictEqual(anomalyChips[0].querySelector(".page-chip-sub"), null);
  assert.match(anomalyChips[1].textContent, /1 vùng khác biệt/);
  const anomalySidebar = elementsById.get("visual-regions-list");
  assert.strictEqual(anomalySidebar.querySelectorAll(".reg-anomaly").length, 0);
  anomalyChips[1].click();
  assert.deepStrictEqual(anomalySidebar.querySelectorAll(".reg-anomaly").map((btn) => btn.getAttribute("data-anomaly-id")),
    [tinyPdf.id]);

  // Summary uses one tab-wide budget, lazy excerpts and per-row evidence.
  const clauseHeading = "3.1.2. Chi phí " + xssStr + "\u202E";
  const clausePrefix = "Đơn giá ";
  const clauseChanges = Array.from({ length: 55 }, (_, i) => ({
    id: "chg-summary-" + i + xssStr, change_type: "replace", risk_level: "critical",
    page_original: 1, page_modified: 1, clause_heading: clauseHeading,
    context_before: clausePrefix, context_after: " tại vị trí " + (i + 1) + "\n␣↵",
    char_offset_original: Array.from(clausePrefix).length,
    original_text: "đã bao gồm chi phí", modified_text: "chưa bao gồm chi phí " + xssStr,
    tokens: [
      { op: "delete", text: "đã" }, { op: "insert", text: "chưa" },
      { op: "equal", text: " bao gồm chi phí" }, { op: "insert", text: " " + xssStr },
    ],
    risk_reasons: ["Lý do " + xssStr + "\u202E tại vị trí " + (i + 1)],
  }));
  const kpiPrefix = "Bảng KPI/phạt vi phạm\nNhóm A\t";
  const supplementHeading = "PHỤ LỤC C. NỘI DUNG BỔ SUNG";
  const summaryReport = makeBaseReport({
    metadata: { ...makeBaseReport({}).metadata, incomplete: true,
      warnings: ["Lưu ý từ báo cáo"], ocr_used_pages: [2] },
    page_diffs: groupedSlots.map((page) => page.page_modified !== 2 ? page : {
      ...page, inline_tokens: [{ op: "equal", text: kpiPrefix }, { op: "delete", text: "2" },
        { op: "insert", text: "3" }, { op: "equal", text: "0%\n" }],
    }),
    visual_pages: [{ page_original: 2, page_modified: 2, pixel_exact_match: false }],
    changes: [...clauseChanges, ...groupChildren.map((child) => ({ ...child,
      clause_heading: supplementHeading, clause_anchor: "modified:7:0",
    })), ...whitespaceChanges, {
      id: "chg-supplement-edit", change_type: "delete", risk_level: "high", page_original: 1, page_modified: 1,
      clause_heading: supplementHeading, clause_anchor: "modified:7:0",
      original_text: ", bản quyền", modified_text: "",
    }, {
      id: "chg-supplement-move", change_type: "moved", risk_level: "medium", page_original: 1, page_modified: 2,
      clause_heading: supplementHeading, clause_anchor: "modified:7:0",
      original_text: "Nội dung chuyển", modified_text: "Nội dung chuyển",
    }, {
      id: "chg-footer", change_type: "replace", risk_level: "high", page_original: 1, page_modified: 1,
      clause_heading: supplementHeading, clause_anchor: "modified:7:0", context_before: "Nội dung\nTrang/ Page 2",
      original_text: "2", modified_text: "5",
    }, {
      id: "chg-kpi", change_type: "replace", risk_level: "high", page_original: 2, page_modified: 2,
      clause_heading: "PHỤ LỤC B1. BẢNG TIÊU CHÍ",
      char_offset_original: kpiPrefix.length, char_offset_modified: kpiPrefix.length,
      context_before: kpiPrefix, context_after: "0%\n", original_text: "2", modified_text: "3",
      tokens: [{ op: "delete", text: "2" }, { op: "insert", text: "3" }],
    }],
    page_groups: groupedReport.page_groups,
    anomalies: [xmlOnly],
  });
  await submitReport(summaryReport);
  const panel = elementsById.get("panel-summary");
  const openSummary = () => { elementsById.get("tab-summary").click(); assertTab("summary"); };
  assertTab("changes");
  assert.strictEqual(panel.children.length, 0);
  const summarySearch = elementsById.get("filter-change-search");
  summarySearch.value = "chg-footer";
  summarySearch.dispatchEvent({ type: "input" });
  assert.ok(changesList.querySelector('[data-change-id="chg-footer"]'));
  summarySearch.value = "";
  summarySearch.dispatchEvent({ type: "input" });
  const requestsBefore = fetchCalls.slice();
  openSummary();
  const lowSummary = panel.querySelector(".summary-low");
  assert.ok(!lowSummary.open);
  assert.strictEqual(lowSummary.querySelector("summary").textContent, "Thay đổi ít rủi ro (51)");
  const summaryRows = (node = panel) => node.querySelectorAll("tbody").flatMap((body) => body.children);
  assert.strictEqual(panel.querySelector("tbody").children.length, 2);
  assert.match(panel.querySelector("h3").textContent, /^1\. Điều 3\.1\.2/);
  assert.strictEqual(panel.querySelector(".summary-notice").textContent,
    "Một vài bước kiểm tra chưa chạy hết (xem 2 lưu ý ở thanh vàng phía trên), nên hãy xem lại chi tiết trước khi ký.");
  assert.ok(panel.textContent.includes("Báo cáo có sử dụng OCR"));
  assert.ok(panel.querySelector("h3").textContent.includes(xssStr + "⟨U+202E⟩"));
  assert.doesNotMatch(panel.textContent, /[↵␣]/u);
  assert.ok(panel.querySelectorAll("strong").some((node) => node.textContent.includes(xssStr)));
  const firstSection = panel.querySelector(".summary-section");
  assert.ok(panel.querySelector(".summary-overview").textContent.includes("Hai file khác nhau"));
  const [firstRow, secondRow] = summaryRows(firstSection);
  assert.strictEqual(firstRow.querySelector("th").textContent, "Đoạn 1");
  assert.match(firstRow.querySelector("td").textContent, /Đơn giá đã bao gồm chi phí/);
  assert.doesNotMatch(firstRow.querySelectorAll("td")[1].textContent, /Đơn giá|tại vị trí/);
  assert.match(firstRow.querySelectorAll("td")[1].textContent, /Trích đoạn/);
  // Explanations are prose under the table (Claude style), not inside the row header.
  assert.strictEqual(firstRow.querySelector("th").querySelector(".summary-explanation"), null);
  assert.ok(secondRow);
  const note = firstSection.querySelector(".summary-note").textContent;
  assert.match(note, /^File 2 .*Vì sao cần chú ý: Lý do .*tại vị trí 1$/su);
  assert.strictEqual(note.split("Vì sao cần chú ý: ").length, 2);
  assert.doesNotMatch(note, /tại vị trí 2/u);
  const [rowLink] = firstRow.querySelectorAll("a");
  assert.strictEqual(firstRow.querySelectorAll("a").length, 1);
  assert.strictEqual(rowLink.getAttribute("href"), "#tab-changes");
  assert.strictEqual(rowLink.textContent, "Đoạn 1");
  assert.strictEqual(rowLink.getAttribute("aria-label"), "Xem chi tiết · Đoạn 1 · " + firstSection.querySelector("h3").textContent);
  const fileLabels = firstRow.querySelectorAll(".summary-file-label");
  assert.deepStrictEqual(fileLabels.map((label) => label.textContent), ["File 1", "File 2"]);
  assert.ok(fileLabels.every((label) => label.getAttribute("aria-hidden") === "true"));
  assert.strictEqual(firstRow.getAttribute("role"), "row");
  for (const selector of ["script", "img", "[src]", "[onerror]", "[style]"]) {
    assert.strictEqual(panel.querySelector(selector), null, selector);
  }
  lowSummary.open = true;
  lowSummary.dispatchEvent({ type: "toggle" });
  assert.strictEqual(summaryRows(lowSummary).length, 2);
  assert.ok(summaryRows().length <= 60);
  const moreSummary = panel.querySelector(".summary-pagination").querySelector("button");
  assert.strictEqual(moreSummary.textContent, "Xem thêm mục");
  const initialRows = summaryRows().length;
  moreSummary.click();
  assert.ok(summaryRows().length - initialRows <= 60);
  assert.strictEqual(summaryRows(firstSection).length, 55);
  assert.strictEqual(mockDocument.activeElement, summaryRows(firstSection)[2]);
  assert.ok(panel.querySelectorAll("thead").some((head) =>
    head.querySelectorAll("th").map((th) => th.textContent).join("|") === "Tiêu chí|File 1|File 2"));
  assert.match(panel.textContent, /20%.*30%/);
  const kpiTable = panel.querySelectorAll("table").find((table) => table.querySelector("th").textContent === "Tiêu chí");
  assert.deepStrictEqual(kpiTable.querySelectorAll("strong").map((node) => node.textContent), ["2", "3"]);
  assert.strictEqual(kpiTable.querySelector("th").scope, "col");
  const kpiRow = kpiTable.querySelector("tbody").querySelector("tr");
  assert.strictEqual(kpiRow.querySelector("th").scope, "row");
  assert.deepStrictEqual(kpiRow.querySelectorAll(".summary-excerpt").map((node) => node.textContent), ["20%", "30%"]);
  secondRow.querySelector("a").click();
  assertTab("changes");
  assert.ok(detailBody.textContent.includes("tại vị trí 2"));
  openSummary();
  assert.strictEqual(panel.querySelector(".summary-low"), lowSummary);
  assert.ok(lowSummary.open);
  const supplementSections = panel.querySelectorAll(".summary-section").filter((section) =>
    section.querySelector("h3").textContent.includes(supplementHeading));
  const groupSummary = supplementSections.find((section) => section.textContent.includes("bản quyền"));
  assert.ok(groupSummary.querySelector("h4").textContent.includes("Nhóm trang chỉ có trong File 2"));
  assert.match(groupSummary.textContent, /Trang\/ Page 22/);
  assert.match(groupSummary.querySelector(".summary-note").textContent, /đã bỏ cụm "bản quyền"/);
  assert.ok(supplementSections.some((section) => section.textContent.includes("Đoạn chuyển vị trí")));
  groupSummary.querySelector("h4").parentNode.querySelector(".summary-detail").click();
  assertTab("changes");
  assert.ok(groupItems().length > 1);
  openSummary();
  const addedPageRow = summaryRows(groupSummary).find((row) => row.textContent.includes("Nội dung phụ lục 9"));
  addedPageRow.querySelector(".summary-detail").click();
  assertTab("changes");
  assert.match(detailBody.textContent, /Nội dung phụ lục 9/);
  openSummary();
  lowSummary.querySelector("a").click();
  assertTab("changes");
  assert.strictEqual(title.textContent, "Khác biệt chỉ do khoảng trắng");
  assert.ok(changesList.querySelector("details").open);
  openSummary();
  const anomalySummary = panel.querySelectorAll(".summary-section").find((section) =>
    section.querySelector("h3").textContent.includes("Ký tự Unicode vô hình"));
  anomalySummary.querySelector('a[href="#tab-anomalies"]').click();
  assertTab("anomalies");
  assert.strictEqual(mockDocument.activeElement, elementsById.get("anomaly-detail-title"));
  assert.ok(elementsById.get("btn-anomaly-jump-visual").disabled);
  openSummary();
  panel.querySelector(".summary-information").querySelector("button").click();
  assertTab("visual");
  assert.strictEqual(elementsById.get("select-visual-page").value, "1");
  assert.deepStrictEqual(fetchCalls, requestsBefore, "Summary reading and navigation make no requests");

  await submitReport(makeBaseReport({
    changes: [
      ...Array.from({ length: 120 }, (_, index) => ({
        id: "long-" + index, page_original: 1, page_modified: 1, clause_anchor: "original:1:0",
        clause_heading: "PHỤ LỤC B1. BẢNG TIÊU CHÍ", change_type: "replace", risk_level: "critical",
        original_text: "4", modified_text: "10",
      })),
      ...Array.from({ length: 1100 }, (_, index) => ({
        id: "heading-" + index, clause_heading: "Điều " + (index + 1), change_type: "delete", risk_level: "high",
        page_original: 1, page_modified: 1, original_text: "Chi phí",
      })),
      ...whitespaceChanges,
    ],
  }));
  openSummary();
  const sections = () => panel.querySelectorAll(".summary-section");
  assert.strictEqual(sections().length, 30);
  assert.ok(summaryRows().length <= 60);
  const appendix = sections()[0];
  assert.strictEqual(appendix.querySelector("thead").querySelector("th").textContent, "Hạng mục");
  assert.strictEqual(summaryRows(appendix).length, 2);
  assert.deepStrictEqual(summaryRows(appendix)[0].querySelectorAll("strong").map((node) => node.textContent), ["4", "10"]);
  const largeLow = panel.querySelector(".summary-low");
  largeLow.open = true;
  largeLow.dispatchEvent({ type: "toggle" });
  assert.strictEqual(sections().length, 30);
  assert.ok(summaryRows().length <= 60);
  const moreItems = panel.querySelector(".summary-pagination").querySelector("button");
  let seen = summaryRows().length;
  moreItems.click();
  assert.strictEqual(sections().length, 60);
  assert.ok(summaryRows().length - seen <= 60);
  assert.strictEqual(mockDocument.activeElement, summaryRows(sections()[30])[0]);
  assert.strictEqual(panel.getAttribute("aria-busy"), "false");
  while (!panel.querySelector(".summary-pagination").classList.contains("hidden")) {
    seen = summaryRows().length;
    moreItems.click();
    assert.ok(summaryRows().length > seen && summaryRows().length - seen <= 60);
  }
  assert.strictEqual(sections().length, 1102);
  assert.strictEqual(summaryRows(appendix).length, 120);
  assert.strictEqual(summaryRows(largeLow).length, 51);
  assert.strictEqual(summaryRows().length, 1271);

  const phraseChanges = [
    { id: "insert-phrase", change_type: "insert", original_text: "", modified_text: "VAT invoice." },
    { id: "replace-phrase", change_type: "replace", original_text: "draft", modified_text: "final" },
    { id: "delete-phrase", change_type: "delete", original_text: "VAT invoice,", modified_text: "" },
  ].map((change) => ({ page_original: 1, page_modified: 1, risk_level: "high",
    clause_heading: "Điều 1. Phí", ...change }));
  await submitReport(makeBaseReport({ changes: phraseChanges }));
  openSummary();
  const phraseNote = panel.querySelector(".summary-note");
  assert.match(phraseNote.textContent, /^File 2 đã thêm cụm "VAT invoice"\./u);
  panel.querySelector(".summary-pagination").querySelector("button").click();
  assert.strictEqual(phraseNote.textContent,
    'Cụm "VAT invoice" được chuyển sang vị trí khác. File 2 bỏ cụm "draft" và thêm cụm "final".');

  const legacySummaryReport = makeBaseReport({ metadata: { original_filename: xssStr + ".pdf" } });
  delete legacySummaryReport.changes;
  delete legacySummaryReport.anomalies;
  delete legacySummaryReport.visual_pages;
  await submitReport(legacySummaryReport);
  openSummary();
  assert.match(panel.textContent, /Một vài bước kiểm tra chưa chạy hết \(xem 1 lưu ý ở thanh vàng phía trên\), nên/);
  assert.doesNotMatch(panel.textContent, /khớp hoàn toàn/);

  await submitReport(makeBaseReport({ verdict: "SAFE_EXACT_MATCH" }));
  assert.strictEqual(panel.children.length, 0);
  openSummary();
  assert.match(panel.textContent, /Hai tài liệu khớp hoàn toàn/);
  assert.strictEqual(panel.querySelector(".summary-low"), null);
  elementsById.get("btn-reset").click();
  assert.strictEqual(panel.children.length, 0);
  selectFiles({ name: "a.pdf", size: 1024, type: "application/pdf" },
    { name: "b.pdf", size: 1024, type: "application/pdf" });

  // Network error on submit
  compareHandler = async () => { throw new TypeError("Failed to fetch"); };
  elementsById.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();
  assert.strictEqual(elementsById.get("error-code-badge").textContent, "NETWORK_ERROR");

  console.log("ALL_COMPREHENSIVE_VM_TESTS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    runner_script = tmp_path / "comprehensive_vm_runner.cjs"
    runner_script.write_text(VM_LOADER + node_script, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(runner_script), str(INDEX_HTML), *page_script_paths],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Comprehensive Node VM runtime tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_COMPREHENSIVE_VM_TESTS_PASSED" in proc.stdout


def test_win_ui_fix_static_contracts(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify static HTML/CSS/JS contracts for all 9 Windows 11 UI layout & copy fixes."""
    html = assets["html"]
    css = assets["css"]
    js = assets["js"]

    tags_by_id = {
        attrs.get("id"): (tag, attrs) for tag, attrs in parsed_html.tags if attrs.get("id")
    }

    # 1. Collapsible <details> warnings banner + tech drawer always closed by default
    assert tags_by_id["warnings-banner"][0] == "details", "WIN-UI-FIX #1: #warnings-banner must be a <details> element"
    assert tags_by_id["warnings-summary"][0] == "summary", "WIN-UI-FIX #1: #warnings-summary must be a <summary> element"
    assert ".warning-banner:not([open]) .warning-hint-open" in css
    assert ".warning-banner[open] .warning-hint-closed" in css
    assert "setTechDetailsExpanded(false);" in js
    assert "setTechDetailsExpanded(incomplete)" not in js, "WIN-UI-FIX #1: tech drawer must never auto-open on incomplete"
    assert "setTechDetailsExpanded(true)" not in js, "WIN-UI-FIX #1: tech drawer must only open via user toggle"

    # 2. Warning localization helper handles [original]/[modified], hybrid OCR & PDF links
    assert "function localizeWarningMessage(" in js
    assert "trang kết hợp đã được bổ sung OCR" in js

    # 3. Dedicated full-width scrollable visual page chip strip, wrapping controls (R2-2/R2-4), & unpin sticky bar (< 900px)
    toolbar_top_rule = re.search(r"\.visual-toolbar-top\s*\{([^}]*)\}", css)
    assert toolbar_top_rule is not None and "flex-direction: column;" in toolbar_top_rule.group(1)
    toolbar_ctrl_rule = re.search(r"\.visual-toolbar-controls\s*\{([^}]*)\}", css)
    assert toolbar_ctrl_rule is not None and "flex-wrap: wrap;" in toolbar_ctrl_rule.group(1)
    chip_strip_rule = re.search(r"\.page-chip-strip\s*\{([^}]*)\}", css)
    assert chip_strip_rule is not None
    assert "flex-wrap: nowrap;" in chip_strip_rule.group(1)
    assert "overflow-x: auto;" in chip_strip_rule.group(1)
    assert "@media (max-height: 899px)" in css, "WIN-UI-FIX #3: must unpin sticky bar when viewport height < 900px"
    short_vp_block = re.search(r"@media\s*\(max-height:\s*899px\)\s*\{([\s\S]*?)\n\}", css)
    assert short_vp_block is not None
    assert ".visual-sticky-bar" in short_vp_block.group(1)
    assert "position: static;" in short_vp_block.group(1)

    # 4. Clear single-sided page chip labels ("Trang X (chỉ ở B)" / "(chỉ ở A)"), no raw "G—/T"
    assert "function formatVisualChipLabel(" in js
    assert "(chỉ ở B)" in js and "(chỉ ở A)" in js
    assert '"G" + (pd.page_original ?? "—")' not in js

    # 5. Visual "Vừa khung" mode expands full column width & resets <figure> default margins
    fit_wrap_rule = re.search(r'\.visual-stage\[data-visual-zoom="fit"\]\s+\.visual-img-wrap\s*\{([^}]*)\}', css)
    assert fit_wrap_rule is not None and "width: 100%;" in fit_wrap_rule.group(1)
    fit_img_rule = re.search(r'\.visual-stage\[data-visual-zoom="fit"\]\s+\.visual-img\s*\{([^}]*)\}', css)
    assert fit_img_rule is not None
    assert "width: 100%;" in fit_img_rule.group(1)
    assert "max-height: none;" in fit_img_rule.group(1)
    fit_curtain_img_rule = re.search(
        r'\.visual-stage\[data-visual-zoom="fit"\]\s+\.curtain-stage\s+\.curtain-img-mod\s*\{([^}]*)\}', css
    )
    assert fit_curtain_img_rule is not None
    assert "width: 100%;" in fit_curtain_img_rule.group(1)
    assert "max-height: none;" in fit_curtain_img_rule.group(1)
    single_grid_rule = re.search(r"\.visual-grid-single\s*\{([^}]*)\}", css)
    assert single_grid_rule is not None and "max-width: 100%;" in single_grid_rule.group(1)
    curtain_card_rule = re.search(r"\.curtain-card\s*\{([^}]*)\}", css)
    assert curtain_card_rule is not None and "max-width: 100%;" in curtain_card_rule.group(1)
    visual_card_rule = re.search(r"\.visual-card\s*\{([^}]*)\}", css)
    assert visual_card_rule is not None and "margin: 0;" in visual_card_rule.group(1)

    # 6 & 7. Compact full-width filter bar (outside #changes-workspace, 1-2 rows, no nested scroll, ample select/search width)
    filter_idx = html.index('class="master-filter-block"')
    ws_idx = html.index('id="changes-workspace"')
    assert filter_idx < ws_idx, "WIN-UI-FIX #6: .master-filter-block must precede #changes-workspace at full panel width"
    risk_group_rule = re.search(r"\.risk-filter-group\s*\{([^}]*)\}", css)
    assert risk_group_rule is not None and "flex-wrap: nowrap;" in risk_group_rule.group(1)
    filter_inputs_rule = re.search(r"\.master-filter-inputs\s*\{([^}]*)\}", css)
    assert filter_inputs_rule is not None and "flex-wrap: nowrap;" in filter_inputs_rule.group(1)
    changes_list_rule = re.search(r"\.changes-list,\s*\.anomalies-list\s*\{([^}]*)\}", css)
    assert changes_list_rule is not None
    assert "max-height: none;" in changes_list_rule.group(1)
    assert "overflow-y: visible;" in changes_list_rule.group(1)
    tablet_block = re.search(r"@media\s*\(max-width:\s*1024px\)\s*\{([\s\S]*?)\n\}", css)
    assert tablet_block is not None and "max-height: 60vh;" not in tablet_block.group(1)
    assert ".filter-page-select" in css and "min-width: 220px;" in css
    assert ".master-filter-inputs .filter-search" in css and "max-width: none;" in css
    search_placeholder = tags_by_id["filter-change-search"][1].get("placeholder") or ""
    assert 0 < len(search_placeholder) <= 35
    assert "function getChangeReasonSubtitle(" in js

    # 8. Visual sidebar uses actual changed content in .reg-title and untruncated reason in .reg-note
    assert 'contentTitle.className = "reg-title chg"' in js
    reg_note_rule = re.search(r"\.reg-note\s*\{([^}]*)\}", css)
    assert reg_note_rule is not None
    assert "text-overflow" not in reg_note_rule.group(1)
    assert "line-clamp" not in reg_note_rule.group(1)

    # 9. Quick scroll-to-top button + tall-screen sticky tablist only at >= 900px height
    assert "btn-scroll-top" in parsed_html.ids
    assert tags_by_id["btn-scroll-top"][0] == "button"
    assert tags_by_id["btn-scroll-top"][1].get("type") == "button"
    assert "↑ Lên đầu" in html
    assert "@media (min-height: 900px)" in css
    tall_vp_block = re.search(r"@media\s*\(min-height:\s*900px\)[\s\S]*?\{([\s\S]*?)\n\}", css)
    assert tall_vp_block is not None
    assert ".tablist" in tall_vp_block.group(1) and "position: sticky;" in tall_vp_block.group(1)
    assert ".visual-sticky-bar" in tall_vp_block.group(1) and "top: 114px;" in tall_vp_block.group(1)


def test_win_ui_fix_runtime_behavior_in_node_vm(
    tmp_path: Path, page_script_paths: list[str],
) -> None:
    """Verify runtime behavior of WIN-UI-FIX items 1, 2, 4, 7, 8, and 9 in Node VM."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlText = fs.readFileSync(process.argv[2], "utf8");

class ClassList {
  constructor() { this.set = new Set(); }
  _sync(str) { this.set = new Set(String(str || "").split(/\s+/).filter(Boolean)); }
  add(...names) { names.forEach((n) => { if (n) this.set.add(n); }); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) { this.set.add(name); return true; }
    this.set.delete(name); return false;
  }
  toString() { return Array.from(this.set).join(" "); }
}

const idMap = new Map();
class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.classList = new ClassList();
    this._textContent = "";
    this.value = "";
    this.disabled = false;
    this.type = "";
    this.title = "";
    this.files = [];
    this.open = false;
  }
  get id() { return this.attributes.get("id") || ""; }
  set id(v) { this.attributes.set("id", String(v)); if (v) idMap.set(String(v), this); }
  get className() { return this.classList.toString(); }
  set className(v) { this.classList._sync(v); }
  get textContent() { return this.children.length ? this.children.map((c) => c.textContent).join("") : this._textContent; }
  set textContent(v) { this.children = []; this._textContent = v == null ? "" : String(v); }
  setAttribute(k, v) {
    this.attributes.set(String(k), String(v));
    if (k === "id") idMap.set(String(v), this);
    if (k === "class") this.classList._sync(String(v));
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  removeAttribute(k) { this.attributes.delete(k); }
  appendChild(c) {
    if (c && c.isFragment) {
      c.children.slice().forEach((x) => this.appendChild(x));
      c.children = [];
      return c;
    }
    c.parentNode = this;
    this.children.push(c);
    return c;
  }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.children = []; this._textContent = ""; ns.forEach((n) => this.appendChild(n)); }
  remove() { if (this.parentNode) { this.parentNode.children = this.parentNode.children.filter((x) => x !== this); this.parentNode = null; } }
  contains(t) { return this === t || this.children.some((c) => c.contains && c.contains(t)); }
  addEventListener(t, fn) { if (!this.listeners.has(t)) this.listeners.set(t, []); this.listeners.get(t).push(fn); }
  dispatchEvent(e) {
    const evt = Object.assign({ target: this, preventDefault() {}, stopPropagation() {} }, e);
    (this.listeners.get(evt.type) || []).forEach((fn) => fn.call(this, evt));
  }
  click() { this.dispatchEvent({ type: "click" }); }
  focus() { mockDocument.activeElement = this; }
  scrollIntoView() {}
  _matchesPart(part) {
    if (part.startsWith("#")) return this.id === part.slice(1);
    if (part.startsWith(".")) return this.classList.contains(part.slice(1));
    const eq = /^\[([^=\]]+)="([^"]*)"\]$/.exec(part);
    if (eq) return this.getAttribute(eq[1]) === eq[2];
    const has = /^\[([^\]]+)\]$/.exec(part);
    if (has) return this.attributes.has(has[1]);
    return this.tagName === part.toUpperCase();
  }
  _matches(sel) {
    const tokens = sel.trim().match(/(?:#[^\s.#\[]+|\.[^\s.#\[]+|\[[^\]]+\]|[a-zA-Z0-9_-]+)/g);
    return Boolean(tokens && tokens.length && tokens.every((t) => this._matchesPart(t)));
  }
  querySelectorAll(sel) {
    const out = [];
    const visit = (n) => { for (const c of n.children) { if (c.tagName && c._matches(sel)) out.push(c); if (c.children) visit(c); } };
    visit(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);
const rootBody = new MockNode("body");
const stack = [{ tag: "body", node: rootBody }];
const tokenRe = /<\/?([a-zA-Z0-9-]+)([^>]*)>/g;
let tm;
while ((tm = tokenRe.exec(htmlText)) !== null) {
  const full = tm[0];
  const tag = tm[1].toLowerCase();
  if (["html", "head", "meta", "link", "script", "title"].includes(tag)) continue;
  if (full.startsWith("</")) {
    if (VOID_TAGS.has(tag)) continue;
    for (let i = stack.length - 1; i >= 1; i -= 1) {
      if (stack[i].tag === tag) { stack.length = i; break; }
    }
    continue;
  }
  const attrStr = tm[2];
  const selfClosing = attrStr.trim().endsWith("/") || VOID_TAGS.has(tag);
  const node = new MockNode(tag);
  if (tag === "svg") node.namespaceURI = "http" + "://www.w3.org/2000/svg";
  const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*"([^"]*)")?/g;
  let am;
  while ((am = attrRe.exec(attrStr)) !== null) node.setAttribute(am[1], am[2] !== undefined ? am[2] : "");
  if (tag === "input" && node.id === "input-ocr-lang" && !node.value) node.value = "vie+eng";
  if (tag === "select" && !node.value) {
    if (node.id === "select-ocr-mode") node.value = "auto";
    if (node.id === "select-visual-scope") node.value = "changed_only";
    if (node.id === "select-visual-dpi") node.value = "120";
    if (node.id === "select-docx-mode") node.value = "auto";
    if (node.id === "select-ondemand-dpi") node.value = "150";
  }
  stack[stack.length - 1].node.appendChild(node);
  if (!selfClosing) stack.push({ tag, node });
}

const mockDocument = {
  readyState: "complete",
  activeElement: null,
  body: rootBody,
  getElementById: (id) => idMap.get(id) || null,
  createElement: (t) => new MockNode(t),
  createElementNS: (ns, t) => { const n = new MockNode(t); n.namespaceURI = ns; return n; },
  createTextNode: (txt) => { const n = new MockNode("#text"); n.textContent = txt; return n; },
  createDocumentFragment: () => { const f = new MockNode("#fragment"); f.isFragment = true; return f; },
  querySelectorAll: (s) => rootBody.querySelectorAll(s),
  querySelector: (s) => rootBody.querySelector(s),
  addEventListener() {},
};

const winListeners = new Map();
const scrollToCalls = [];
const mockWindow = {
  document: mockDocument,
  scrollY: 0,
  setInterval: () => 1,
  clearInterval() {},
  setTimeout: (fn) => { fn(); return 1; },
  scrollTo(opts) { scrollToCalls.push(opts); },
  addEventListener(type, fn) {
    if (!winListeners.has(type)) winListeners.set(type, []);
    winListeners.get(type).push(fn);
  },
  dispatchScroll() {
    (winListeners.get("scroll") || []).forEach((fn) => fn());
  },
};

const samplePng = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
const longRuleReason = 'Thay đổi thông tin định danh/ngân hàng/mã số thuế trong ngữ cảnh "mst" và câu điều khoản thanh toán dài';

const reportPayload = {
  verdict: "HIGH_RISK_ALERT",
  verdict_label: "CẢNH BÁO RỦI RO CAO",
  verdict_summary: "Phát hiện thay đổi mã số thuế.",
  metadata: {
    compared_at: "2026-12-17T06:00:00Z",
    original_filename: "hd_goc.pdf",
    modified_filename: "hd_doi_tac.pdf",
    original_page_count: 7,
    modified_page_count: 8,
    page_count_diff: 1,
    ocr_mode: "auto",
    ocr_lang: "vie+eng",
    ocr_used_pages: [],
    warnings: [
      "[modified] Page 9: hybrid page supplemented with OCR from 1 embedded image region(s).",
      "[original] Page 2: OCR is needed but was disabled.",
      "[modified] Page 4: hybrid page contains 2 large embedded image(s) outside digital text that were not OCR'd because OCR is disabled.",
      "Liên kết PDF tại trang –/8, vị trí 1 (0 → 2 liên kết): không có → URI mailto:legal@example.com.",
      "[original] Liên kết PDF tại trang 5/–, vị trí 2 (1 → 0 liên kết): URI https://old.example.vn → không có.",
      "Liên kết PDF tại trang 4/4, vị trí 1 (1 → 0 liên kết): URI mailto:a@b.vn → không có (trang đối chiếu là bản scan OCR).",
      "Liên kết PDF tại trang 3/5, vị trí 1 (1 → 1 liên kết): URI https://a.vn → URI https://b.vn.",
    ],
    incomplete: true,
    comparison_mode: "pdf_vs_pdf",
    original_format: "pdf",
    modified_format: "pdf",
    docx_mode: "auto",
    docx_converter_engine: null,
    checks: {
      visual_status: "completed",
      visual_diff_applicable: true,
      visual_exact_match: false,
      page_sizes_match: true,
      ocr_required: true,
      ocr_complete: false,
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
    strict_similarity: 96.5,
    normalized_similarity: 97.2,
    strict_exact_match: false,
    normalized_exact_match: false,
    original_char_count: 5000,
    modified_char_count: 5100,
    total_deleted_chars: 10,
    total_inserted_chars: 10,
  },
  risk_summary: { critical: 1, high: 0, medium: 0, low: 0, anomaly_count: 0, total_changes: 1 },
  page_diffs: [
    { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 96, normalized_similarity: 97, exact_match: false, change_count: 3, deleted_chars: 10, inserted_chars: 10, inline_tokens: [] },
    { slot_index: 1, page_original: 2, page_modified: 3, status: "modified", strict_similarity: 92, normalized_similarity: 93, exact_match: false, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
    { slot_index: 2, page_original: 5, page_modified: null, status: "removed", strict_similarity: 0, normalized_similarity: 0, exact_match: false, change_count: 1, deleted_chars: 50, inserted_chars: 0, inline_tokens: [] },
    { slot_index: 3, page_original: null, page_modified: 8, status: "added", strict_similarity: 0, normalized_similarity: 0, exact_match: false, change_count: 1, deleted_chars: 0, inserted_chars: 50, inline_tokens: [] },
  ],
  changes: [
    {
      id: "chg-0001", page_original: 1, page_modified: 1, change_type: "replace",
      original_text: "0101234567", modified_text: "0109876543",
      context_before: "MST: ", context_after: " - Chi nhanh Ha Noi",
      deleted_chars: 10, inserted_chars: 10,
      tokens: [{ op: "delete", text: "0101234567" }, { op: "insert", text: "0109876543" }],
      risk_level: "critical", risk_codes: ["TAX_ID_CHANGED"], risk_reasons: [longRuleReason],
    },
    {
      id: "chg-0002", page_original: 1, page_modified: 1, change_type: "insert",
      original_text: "", modified_text: "Phạt chậm thanh toán 8%/năm",
      context_before: "Điều 5. ", context_after: " áp dụng ngay.",
      deleted_chars: 0, inserted_chars: 26,
      tokens: [{ op: "insert", text: "Phạt chậm thanh toán 8%/năm" }],
      risk_level: "high", risk_codes: ["PENALTY_ADDED"], risk_reasons: ["Bổ sung điều khoản phạt vi phạm với tỷ lệ phần trăm mới"],
    },
    {
      id: "chg-0003", page_original: 1, page_modified: 1, change_type: "delete",
      original_text: "Miễn trách nhiệm khi bất khả kháng", modified_text: "",
      context_before: "", context_after: "",
      deleted_chars: 34, inserted_chars: 0,
      tokens: [{ op: "delete", text: "Miễn trách nhiệm khi bất khả kháng" }],
      risk_level: "low", risk_codes: [], risk_reasons: [],
    },
  ],
  anomalies: [],
  visual_pages: [
    {
      page_original: 1, page_modified: 1, diff_pixel_ratio: 1.0, has_visual_diff: true,
      size_mismatch: false, width: 400, height: 600, diff_boxes: [],
      original_png_b64: samplePng, modified_png_b64: samplePng, diff_png_b64: samplePng,
      pixel_exact_match: false,
    },
  ],
};

const sandbox = {
  document: mockDocument,
  window: mockWindow,
  FormData: class { constructor() { this.entries = []; } append(k, v) { this.entries.push([k, v]); } },
  AbortController: class { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; } },
  Blob: class {},
  URL: { createObjectURL: () => "blob:test", revokeObjectURL() {} },
  fetch: async (url) => {
    if (url === "/api/health") {
      return { ok: true, status: 200, json: async () => ({ version: "0.4.0b1", tesseract_available: true, tesseract_languages: ["vie", "eng"], docx_converter_available: false, docx_converter_engine: null }) };
    }
    if (url === "/api/compare") {
      return { ok: true, status: 200, json: async () => reportPayload };
    }
    throw new Error("Unexpected fetch: " + url);
  },
  console, Number, String, Array, Map, Set, Date, Math, RegExp, JSON, Boolean, Error,
};

vm.createContext(sandbox);
loadPageScripts(sandbox);

(async () => {
  const flush = async () => { await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r)); };
  await flush();

  const origInput = idMap.get("input-original");
  const modInput = idMap.get("input-modified");
  origInput.files = [{ name: "hd_goc.pdf", size: 2048, type: "application/pdf" }];
  origInput.dispatchEvent({ type: "change" });
  modInput.files = [{ name: "hd_doi_tac.pdf", size: 2048, type: "application/pdf" }];
  modInput.dispatchEvent({ type: "change" });
  idMap.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();

  // Item 1: Tech drawer always closed by default even when incomplete=true; warnings <details> closed by default
  assert.strictEqual(idMap.get("verdict-tech-details").classList.contains("hidden"), true);
  assert.strictEqual(idMap.get("btn-toggle-checks-drawer").getAttribute("aria-expanded"), "false");
  const warningsBanner = idMap.get("warnings-banner");
  assert.strictEqual(warningsBanner.tagName, "DETAILS");
  assert.strictEqual(warningsBanner.open, false);
  assert.strictEqual(warningsBanner.classList.contains("hidden"), false);
  assert.strictEqual(idMap.get("warnings-title").textContent, "7 lưu ý về độ đầy đủ");

  // User opens tech drawer manually; submitting a new incomplete report must auto-close it again
  idMap.get("btn-toggle-checks-drawer").click();
  assert.strictEqual(idMap.get("verdict-tech-details").classList.contains("hidden"), false);
  assert.strictEqual(idMap.get("btn-toggle-checks-drawer").getAttribute("aria-expanded"), "true");

  // Item 2: Warnings localized to natural Vietnamese without [original]/[modified] or raw "trang –/8"
  const warnItems = idMap.get("warnings-list").querySelectorAll("li").map((n) => n.textContent);
  assert.strictEqual(warnItems[0], "Bản B · Trang 9: trang kết hợp đã được bổ sung OCR từ 1 vùng ảnh nhúng.");
  assert.strictEqual(warnItems[1], "Bản A · Trang 2: cần nhận dạng OCR nhưng chế độ OCR đang tắt.");
  assert.strictEqual(warnItems[2], "Bản B · Trang 4: trang kết hợp có 2 vùng ảnh nhúng lớn chưa được OCR vì OCR đang tắt.");
  assert.strictEqual(warnItems[3], "Trang 8 (chỉ ở B), vị trí 1: thêm 2 liên kết (mailto:legal@example.com).");
  assert.strictEqual(warnItems[4], "Bản A · Trang 5 (chỉ ở A), vị trí 2: bị bỏ 1 liên kết (https://old.example.vn).");
  assert.strictEqual(warnItems[5], "Trang 4, vị trí 1: bị bỏ 1 liên kết (mailto:a@b.vn) (trang đối chiếu là bản scan OCR).");
  assert.strictEqual(warnItems[6], "Trang A3 → B5, vị trí 1: đổi liên kết (1 → 1): https://a.vn → https://b.vn.");
  warnItems.forEach((w) => {
    assert.ok(!w.includes("[original]") && !w.includes("[modified]"), "Raw side prefix leaked: " + w);
    assert.ok(!w.includes("–/8") && !w.includes("5/–"), "Raw page dash leaked: " + w);
  });

  // Item 4: Visual page chips AND page dropdowns use clear "Trang 5 (chỉ ở A)" and "Trang 8 (chỉ ở B)"
  idMap.get("tab-visual").click();
  const chips = idMap.get("visual-page-chips").querySelectorAll(".page-chip").map((c) => c.textContent);
  assert.ok(chips[0].includes("Trang 1"));
  assert.ok(chips[1].includes("Trang A2 → B3"), "Expected 'Trang A2 → B3', got: " + chips[1]);
  assert.ok(chips[2].includes("Trang 5 (chỉ ở A)"), "Expected 'Trang 5 (chỉ ở A)', got: " + chips[2]);
  assert.ok(chips[3].includes("Trang 8 (chỉ ở B)"), "Expected 'Trang 8 (chỉ ở B)', got: " + chips[3]);
  chips.forEach((c) => assert.ok(!c.includes("G—/T"), "Raw chip format leaked: " + c));

  const visualSelectLabels = idMap.get("select-visual-page").children.map((o) => o.textContent);
  assert.ok(visualSelectLabels[1].startsWith("Trang A2 → B3"));
  assert.ok(visualSelectLabels[2].startsWith("Trang 5 (chỉ ở A)"));
  assert.ok(visualSelectLabels[3].startsWith("Trang 8 (chỉ ở B)"));
  const changePageLabels = idMap.get("filter-change-page").children.map((o) => o.textContent);
  assert.ok(changePageLabels[3].startsWith("Trang 5 (chỉ ở A)"));
  assert.ok(changePageLabels[4].startsWith("Trang 8 (chỉ ở B)"));

  // Item 8: Visual sidebar shows actual changed content in .reg-title and full untruncated rule in .reg-note
  const visualChangeCards = idMap.get("visual-regions-list").querySelectorAll('[data-action="visual-open-change"]');
  assert.strictEqual(visualChangeCards.length, 3, "Visual sidebar must render all 3 text changes on page 1");
  const regTitle = visualChangeCards[0].querySelector(".reg-title").textContent;
  const regNote = visualChangeCards[0].querySelector(".reg-note").textContent;
  assert.ok(regTitle.includes("0101234567") && regTitle.includes("0109876543"), "Visual sidebar title must show actual changed content: " + regTitle);
  assert.strictEqual(regNote, longRuleReason, "Visual sidebar note must show complete rule without truncation");
  assert.ok(visualChangeCards[1].querySelector(".reg-title").textContent.includes("Phạt chậm thanh toán 8%"));
  assert.ok(!visualChangeCards[1].querySelector(".reg-title").textContent.includes("Bổ sung điều khoản"));
  assert.strictEqual(visualChangeCards[1].querySelector(".reg-note").textContent, "Bổ sung điều khoản phạt vi phạm với tỷ lệ phần trăm mới");
  assert.ok(visualChangeCards[2].querySelector(".reg-title").textContent.includes("Miễn trách nhiệm khi"));
  assert.strictEqual(visualChangeCards[2].querySelector(".reg-note"), null, "No empty .reg-note rendered when risk_reasons is empty");

  // Item 7: Master list & Detail H2 show actual changed content; long rule shown in secondary line, never repeated in H2
  idMap.get("tab-changes").click();
  // Focus mode hides low-risk card initially when both important & low changes exist
  assert.strictEqual(idMap.get("changes-list").querySelectorAll(".change-card").length, 2);
  assert.strictEqual(idMap.get("changes-focus-banner").classList.contains("hidden"), false);
  idMap.get("btn-show-all-from-focus").click();
  const cards = idMap.get("changes-list").querySelectorAll(".change-card");
  assert.strictEqual(cards.length, 3);
  const firstCard = cards[0];
  const cardTitle = firstCard.querySelector(".change-item-title").textContent;
  const cardReason = firstCard.querySelector(".change-item-reason").textContent;
  assert.ok(cardTitle.includes("0101234567") && cardTitle.includes("0109876543"), "Master card title must show actual changed content");
  assert.ok(!cardTitle.includes("ngữ cảnh"), "Master card title must not repeat long rule description");
  assert.strictEqual(cardReason, longRuleReason);
  assert.strictEqual(idMap.get("detail-title").textContent, "0101234567 → 0109876543");
  assert.ok(idMap.get("change-detail-body").textContent.includes(longRuleReason));

  // Verify insert & delete changes also keep changed content in #detail-title rather than repeating rule text
  cards[1].querySelector(".change-item-select").click();
  assert.strictEqual(idMap.get("detail-title").textContent, "Thêm: Phạt chậm thanh toán 8%/năm");
  assert.strictEqual(cards[1].querySelector(".change-item-reason").textContent, "Bổ sung điều khoản phạt vi phạm với tỷ lệ phần trăm mới");
  cards[2].querySelector(".change-item-select").click();
  assert.strictEqual(idMap.get("detail-title").textContent, "Xoá: Miễn trách nhiệm khi bất khả kháng");
  assert.strictEqual(cards[2].querySelector(".change-item-reason"), null);

  // Item 9: Quick scroll-to-top button toggles on scrollY (> 240 vs <= 240) and scrolls smoothly to top on click
  const scrollBtn = idMap.get("btn-scroll-top");
  assert.strictEqual(scrollBtn.classList.contains("hidden"), true, "Scroll-top button hidden at scrollY=0");
  mockWindow.scrollY = 420;
  mockWindow.dispatchScroll();
  assert.strictEqual(scrollBtn.classList.contains("hidden"), false, "Scroll-top button visible when scrolled down");
  scrollBtn.click();
  assert.strictEqual(scrollToCalls.length, 1);
  assert.strictEqual(scrollToCalls[0].top, 0);
  mockWindow.scrollY = 120;
  mockWindow.dispatchScroll();
  assert.strictEqual(scrollBtn.classList.contains("hidden"), true, "Scroll-top button hides again when scrollY <= 240");

  // Re-submit an incomplete report with zero warnings -> tech drawer must reset to closed & fallback <details> stays closed
  reportPayload.metadata.warnings = [];
  reportPayload.metadata.checks.ocr_complete = false;
  idMap.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();
  assert.strictEqual(idMap.get("verdict-tech-details").classList.contains("hidden"), true, "Tech drawer must re-close on next incomplete report");
  assert.strictEqual(idMap.get("btn-toggle-checks-drawer").getAttribute("aria-expanded"), "false");
  assert.strictEqual(warningsBanner.open, false);
  assert.strictEqual(warningsBanner.classList.contains("hidden"), false);
  assert.strictEqual(idMap.get("warnings-title").textContent, "Kết quả kiểm tra chưa đầy đủ");
  assert.strictEqual(idMap.get("warnings-list").querySelectorAll("li").length, 1);

  // Expanding upload bar or resetting hides scroll-top button even while scrollY > 240
  mockWindow.scrollY = 480;
  mockWindow.dispatchScroll();
  assert.strictEqual(scrollBtn.classList.contains("hidden"), false);
  idMap.get("btn-expand-upload").click();
  assert.strictEqual(scrollBtn.classList.contains("hidden"), true);
  idMap.get("btn-collapse-upload").click();
  assert.strictEqual(scrollBtn.classList.contains("hidden"), false);
  idMap.get("btn-reset").click();
  assert.strictEqual(scrollBtn.classList.contains("hidden"), true);

  console.log("ALL_WIN_UI_FIX_VM_TESTS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    runner_script = tmp_path / "win_ui_fix_vm_runner.cjs"
    runner_script.write_text(VM_LOADER + node_script, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(runner_script), str(INDEX_HTML), *page_script_paths],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"WIN-UI-FIX Node VM tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_WIN_UI_FIX_VM_TESTS_PASSED" in proc.stdout


def test_visual_tab_uses_current_name(assets: dict[str, str]) -> None:
    assert "Hãy kiểm tra thêm tab Hình ảnh trang" in assets["js"]
    assert "Đối chiếu trực quan" not in assets["js"]
    assert "Đối chiếu trực quan" not in assets["html"]


def test_ui_r2_static_contracts(
    assets: dict[str, str],
    parsed_html: _HtmlInspector,
) -> None:
    """Verify static HTML/CSS/JS contracts for Windows UI Round 2 fixes (R2-1..R2-5)."""
    html = assets["html"]
    css = assets["css"]
    js = assets["js"]

    # R2-1: Single-row filter layout >= 1200px, slim inline focus note inside .master-filter-block, slim .master-status-bar
    filter_start = html.index('class="master-filter-block"')
    focus_idx = html.index('id="changes-focus-banner"')
    ws_idx = html.index('id="changes-workspace"')
    assert filter_start < focus_idx < ws_idx, "R2-1: #changes-focus-banner must be a slim line inside .master-filter-block"
    assert 'class="master-filter-row"' in html
    assert 'class="master-status-bar"' in html
    assert 'id="btn-clear-filters" class="btn btn-ghost btn-sm hidden"' in html
    assert 'id="changes-filter-summary" class="results-count hidden"' in html

    filter_row_rule = re.search(r"\.master-filter-row\s*\{([^}]*)\}", css)
    assert filter_row_rule is not None and "flex-wrap: nowrap;" in filter_row_rule.group(1)
    status_bar_rule = re.search(r"\.master-status-bar\s*\{([^}]*)\}", css)
    assert status_bar_rule is not None and "display: flex;" in status_bar_rule.group(1)
    review_wrap_rule = re.search(r"\.review-progress-wrap\s*\{([^}]*)\}", css)
    assert review_wrap_rule is not None and "flex-direction: row;" in review_wrap_rule.group(1)
    assert 'modeInfoBanner.classList.remove("hidden")' not in js, "R2-1: Word mode box must never unhide standalone banner"

    # R2-2: Dedicated full-width page chip strip row above tools row + wheel-to-horizontal handler
    pages_row_match = re.search(r'<div class="visual-toolbar-pages">(.*?)</div>\s*<div class="visual-toolbar-controls">', html, re.DOTALL)
    assert pages_row_match is not None
    assert 'id="visual-page-chips"' in pages_row_match.group(1)
    assert 'id="select-visual-page"' not in pages_row_match.group(1), "R2-2: select-visual-page belongs in tools row so chip strip spans full width"
    controls_row_match = re.search(r'<div class="visual-toolbar-controls">(.*?)</div>\s*</div>\s*</div>\s*<div id="visual-page-status"', html, re.DOTALL)
    assert controls_row_match is not None and 'id="select-visual-page"' in controls_row_match.group(1)
    chip_strip_rule = re.search(r"\.page-chip-strip\s*\{([^}]*)\}", css)
    assert chip_strip_rule is not None and "width: 100%;" in chip_strip_rule.group(1)
    assert '"wheel"' in js and "{ passive: false }" in js

    # R2-4: 768px Windows Snap responsiveness (< 900px compact header, wrapping controls & filter chips, no verdict gap)
    snap_media = re.search(r"@media\s*\(max-width:\s*899px\)\s*\{([\s\S]*?)\n\}", css)
    assert snap_media is not None, "R2-4: must define @media (max-width: 899px) for 768px Windows Snap"
    snap_css = snap_media.group(1)
    assert ".header-report-pair" in snap_css and "display: none;" in snap_css
    assert ".btn-label-full" in snap_css and ".btn-label-short" in snap_css
    assert 'class="btn-label-short"' in html

    wrap_media = re.search(r"@media\s*\(max-width:\s*1199px\)\s*\{([\s\S]*?)\n\}", css)
    assert wrap_media is not None and ".risk-filter-group" in wrap_media.group(1) and "flex-wrap: wrap;" in wrap_media.group(1)

    compact_top_rule = re.search(r"\.verdict-banner\.is-compact\s+\.verdict-top\s*\{([^}]*)\}", css)
    assert compact_top_rule is not None and "min-width: 0;" in compact_top_rule.group(1)

    # R2-5: Master card block flow prevents lonely "1." line break
    title_chg_rule = re.search(r"\.change-item-title\.chg\s*\{([^}]*)\}", css)
    assert title_chg_rule is not None and "display: block;" in title_chg_rule.group(1)


def test_ui_r2_runtime_behavior_in_node_vm(
    tmp_path: Path, page_script_paths: list[str],
) -> None:
    """Verify UI-R2 runtime behavior (R2-1, R2-2, R2-3, R2-5) in Node VM."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlText = fs.readFileSync(process.argv[2], "utf8");

class ClassList {
  constructor() { this.set = new Set(); }
  _sync(str) { this.set = new Set(String(str || "").split(/\s+/).filter(Boolean)); }
  add(...names) { names.forEach((n) => { if (n) this.set.add(n); }); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) { this.set.add(name); return true; }
    this.set.delete(name); return false;
  }
  toString() { return Array.from(this.set).join(" "); }
}

const idMap = new Map();
class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.listenerOpts = new Map();
    this.classList = new ClassList();
    this._textContent = "";
    this.value = "";
    this.disabled = false;
    this.type = "";
    this.title = "";
    this.files = [];
    this.open = false;
    this.scrollWidth = 0;
    this.clientWidth = 0;
    this.scrollLeft = 0;
  }
  get id() { return this.attributes.get("id") || ""; }
  set id(v) { this.attributes.set("id", String(v)); if (v) idMap.set(String(v), this); }
  get className() { return this.classList.toString(); }
  set className(v) { this.classList._sync(v); }
  get textContent() { return this.children.length ? this.children.map((c) => c.textContent).join("") : this._textContent; }
  set textContent(v) { this.children = []; this._textContent = v == null ? "" : String(v); }
  setAttribute(k, v) {
    this.attributes.set(String(k), String(v));
    if (k === "id") idMap.set(String(v), this);
    if (k === "class") this.classList._sync(String(v));
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  removeAttribute(k) { this.attributes.delete(k); }
  appendChild(c) {
    if (c && c.isFragment) {
      c.children.slice().forEach((x) => this.appendChild(x));
      c.children = [];
      return c;
    }
    c.parentNode = this;
    this.children.push(c);
    return c;
  }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.children = []; this._textContent = ""; ns.forEach((n) => this.appendChild(n)); }
  remove() { if (this.parentNode) { this.parentNode.children = this.parentNode.children.filter((x) => x !== this); this.parentNode = null; } }
  contains(t) { return this === t || this.children.some((c) => c.contains && c.contains(t)); }
  addEventListener(t, fn, opts) {
    if (!this.listeners.has(t)) this.listeners.set(t, []);
    this.listeners.get(t).push(fn);
    this.listenerOpts.set(t, opts);
  }
  dispatchEvent(e) {
    let prevented = false;
    const evt = Object.assign({ target: this, preventDefault() { prevented = true; }, stopPropagation() {} }, e);
    (this.listeners.get(evt.type) || []).forEach((fn) => fn.call(this, evt));
    return prevented;
  }
  click() { this.dispatchEvent({ type: "click" }); }
  focus() { mockDocument.activeElement = this; }
  scrollIntoView() {}
  _matchesPart(part) {
    if (part.startsWith("#")) return this.id === part.slice(1);
    if (part.startsWith(".")) return this.classList.contains(part.slice(1));
    const eq = /^\[([^=\]]+)="([^"]*)"\]$/.exec(part);
    if (eq) return this.getAttribute(eq[1]) === eq[2];
    const has = /^\[([^\]]+)\]$/.exec(part);
    if (has) return this.attributes.has(has[1]);
    return this.tagName === part.toUpperCase();
  }
  _matches(sel) {
    const tokens = sel.trim().match(/(?:#[^\s.#\[]+|\.[^\s.#\[]+|\[[^\]]+\]|[a-zA-Z0-9_-]+)/g);
    return Boolean(tokens && tokens.length && tokens.every((t) => this._matchesPart(t)));
  }
  querySelectorAll(sel) {
    const out = [];
    const visit = (n) => { for (const c of n.children) { if (c.tagName && c._matches(sel)) out.push(c); if (c.children) visit(c); } };
    visit(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);
const rootBody = new MockNode("body");
const stack = [{ tag: "body", node: rootBody }];
const tokenRe = /<\/?([a-zA-Z0-9-]+)([^>]*)>/g;
let tm;
while ((tm = tokenRe.exec(htmlText)) !== null) {
  const full = tm[0];
  const tag = tm[1].toLowerCase();
  if (["html", "head", "meta", "link", "script", "title"].includes(tag)) continue;
  if (full.startsWith("</")) {
    if (VOID_TAGS.has(tag)) continue;
    for (let i = stack.length - 1; i >= 1; i -= 1) {
      if (stack[i].tag === tag) { stack.length = i; break; }
    }
    continue;
  }
  const attrStr = tm[2];
  const selfClosing = attrStr.trim().endsWith("/") || VOID_TAGS.has(tag);
  const node = new MockNode(tag);
  if (tag === "svg") node.namespaceURI = "http" + "://www.w3.org/2000/svg";
  const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*"([^"]*)")?/g;
  let am;
  while ((am = attrRe.exec(attrStr)) !== null) node.setAttribute(am[1], am[2] !== undefined ? am[2] : "");
  if (tag === "input" && node.id === "input-ocr-lang" && !node.value) node.value = "vie+eng";
  if (tag === "select" && !node.value) {
    if (node.id === "select-ocr-mode") node.value = "auto";
    if (node.id === "select-visual-scope") node.value = "changed_only";
    if (node.id === "select-visual-dpi") node.value = "120";
    if (node.id === "select-docx-mode") node.value = "auto";
    if (node.id === "select-ondemand-dpi") node.value = "150";
  }
  stack[stack.length - 1].node.appendChild(node);
  if (!selfClosing) stack.push({ tag, node });
}

const mockDocument = {
  readyState: "complete",
  activeElement: null,
  body: rootBody,
  getElementById: (id) => idMap.get(id) || null,
  createElement: (t) => new MockNode(t),
  createElementNS: (ns, t) => { const n = new MockNode(t); n.namespaceURI = ns; return n; },
  createTextNode: (txt) => { const n = new MockNode("#text"); n.textContent = txt; return n; },
  createDocumentFragment: () => { const f = new MockNode("#fragment"); f.isFragment = true; return f; },
  querySelectorAll: (s) => rootBody.querySelectorAll(s),
  querySelector: (s) => rootBody.querySelector(s),
  addEventListener() {},
};

const mockWindow = {
  document: mockDocument,
  scrollY: 0,
  setInterval: () => 1,
  clearInterval() {},
  setTimeout: (fn) => { fn(); return 1; },
  scrollTo() {},
  addEventListener() {},
};

const samplePng = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
let activeReport = null;

const sandbox = {
  document: mockDocument,
  window: mockWindow,
  FormData: class { constructor() { this.entries = []; } append(k, v) { this.entries.push([k, v]); } },
  AbortController: class { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; } },
  Blob: class {},
  URL: { createObjectURL: () => "blob:test", revokeObjectURL() {} },
  fetch: async (url) => {
    if (url === "/api/health") {
      return { ok: true, status: 200, json: async () => ({ version: "0.4.0b1", tesseract_available: true, tesseract_languages: ["vie", "eng"], docx_converter_available: false, docx_converter_engine: null }) };
    }
    if (url === "/api/compare") {
      return { ok: true, status: 200, json: async () => activeReport };
    }
    throw new Error("Unexpected fetch: " + url);
  },
  console, Number, String, Array, Map, Set, Date, Math, RegExp, JSON, Boolean, Error,
};

vm.createContext(sandbox);
loadPageScripts(sandbox);

(async () => {
  const flush = async () => { await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r)); };
  await flush();

  const submitPair = async (report, origName) => {
    activeReport = report;
    const origInput = idMap.get("input-original");
    const modInput = idMap.get("input-modified");
    origInput.files = [{ name: origName, size: 2048, type: origName.endsWith(".docx") ? "application/vnd.openxmlformats-officedocument.wordprocessingml.document" : "application/pdf" }];
    origInput.dispatchEvent({ type: "change" });
    modInput.files = [{ name: "4.pdf", size: 2048, type: "application/pdf" }];
    modInput.dispatchEvent({ type: "change" });
    idMap.get("compare-form").dispatchEvent({ type: "submit" });
    await flush();
  };

  // --- Scenario A: PDF<->PDF unfiltered -> clear button & filter summary hidden until filtering ---
  await submitPair({
    verdict: "HIGH_RISK_ALERT",
    verdict_label: "CẢNH BÁO RỦI RO CAO",
    verdict_summary: "Có 2 thay đổi.",
    metadata: {
      compared_at: "2026-12-17T06:00:00Z", original_filename: "4.pdf", modified_filename: "B.pdf",
      original_page_count: 2, modified_page_count: 2, page_count_diff: 0,
      ocr_mode: "auto", ocr_lang: "vie+eng", ocr_used_pages: [], warnings: [], incomplete: false,
      comparison_mode: "pdf_vs_pdf", original_format: "pdf", modified_format: "pdf",
      docx_mode: "auto", docx_converter_engine: null,
      checks: {
        visual_status: "completed", visual_diff_applicable: true, visual_exact_match: false,
        page_sizes_match: true, ocr_required: false, ocr_complete: true,
        extraction_incomplete: false, diff_incomplete: false, hidden_text_incomplete: false,
        png_budget_exhausted: false, link_inspection_complete: true, link_changes: [], unverified_interactive_content: [],
      },
    },
    similarity: { strict_similarity: 99, normalized_similarity: 99.5, strict_exact_match: false, normalized_exact_match: false, original_char_count: 1000, modified_char_count: 1000, total_deleted_chars: 5, total_inserted_chars: 5 },
    risk_summary: { critical: 2, high: 0, medium: 0, low: 0, anomaly_count: 0, total_changes: 2 },
    page_diffs: [
      { slot_index: 0, page_original: 1, page_modified: 1, status: "modified", strict_similarity: 99, normalized_similarity: 99, exact_match: false, change_count: 2, deleted_chars: 5, inserted_chars: 5, inline_tokens: [] },
      { slot_index: 1, page_original: 2, page_modified: 2, status: "matched", strict_similarity: 100, normalized_similarity: 100, exact_match: true, change_count: 0, deleted_chars: 0, inserted_chars: 0, inline_tokens: [] },
    ],
    changes: [
      { id: "chg-0001", page_original: 1, page_modified: 1, change_type: "replace", original_text: "100", modified_text: "200", context_before: "Gia ", context_after: " VND", deleted_chars: 3, inserted_chars: 3, tokens: [{ op: "delete", text: "100" }, { op: "insert", text: "200" }], risk_level: "critical", risk_codes: [], risk_reasons: [] },
      { id: "chg-0002", page_original: 1, page_modified: 1, change_type: "replace", original_text: "10%", modified_text: "15%", context_before: "VAT ", context_after: "", deleted_chars: 3, inserted_chars: 3, tokens: [{ op: "delete", text: "10%" }, { op: "insert", text: "15%" }], risk_level: "critical", risk_codes: [], risk_reasons: [] },
    ],
    anomalies: [],
    visual_pages: [],
  }, "4.pdf");

  // R2-1: Unfiltered -> #btn-clear-filters and #changes-filter-summary are both hidden
  assert.strictEqual(idMap.get("btn-clear-filters").classList.contains("hidden"), true, "R2-1: clear button hidden when unfiltered");
  assert.strictEqual(idMap.get("changes-filter-summary").classList.contains("hidden"), true, "R2-1: filter summary hidden when unfiltered");

  // Filtering reveals both #btn-clear-filters and #changes-filter-summary
  const searchInput = idMap.get("filter-change-search");
  searchInput.value = "VAT";
  searchInput.dispatchEvent({ type: "input" });
  assert.strictEqual(idMap.get("btn-clear-filters").classList.contains("hidden"), false, "R2-1: clear button shown while searching");
  assert.strictEqual(idMap.get("changes-filter-summary").classList.contains("hidden"), false, "R2-1: filter summary shown while searching");
  assert.strictEqual(idMap.get("changes-filter-summary").textContent, "Đang hiển thị 1 / 2 điểm thay đổi.");

  idMap.get("btn-clear-filters").click();
  assert.strictEqual(idMap.get("btn-clear-filters").classList.contains("hidden"), true, "R2-1: clear button hides after clearing");
  assert.strictEqual(idMap.get("changes-filter-summary").classList.contains("hidden"), true, "R2-1: filter summary hides after clearing");

  // --- Scenario B: Word<->PDF (docx_vs_pdf) covering R2-1c, R2-2, R2-3, R2-5 ---
  const wsOnlyChanges = Array.from({ length: 42 }, (_, idx) => ({
    id: "chg-ws-" + (idx + 1),
    page_original: null,
    page_modified: 1,
    change_type: "replace",
    original_text: " ",
    modified_text: "\n",
    context_before: "a",
    context_after: "b",
    deleted_chars: 1,
    inserted_chars: 1,
    tokens: [{ op: "delete", text: " " }, { op: "insert", text: "\n" }],
    risk_level: "low",
    risk_codes: [],
    risk_reasons: [],
    whitespace_only: true,
  }));

  await submitPair({
    verdict: "HIGH_RISK_ALERT",
    verdict_label: "CẢNH BÁO RỦI RO CAO",
    verdict_summary: "Có khác biệt giữa Word và PDF.",
    metadata: {
      compared_at: "2026-12-17T06:00:00Z", original_filename: "2.docx", modified_filename: "4.pdf",
      original_page_count: 0, modified_page_count: 2, page_count_diff: 0,
      ocr_mode: "auto", ocr_lang: "vie+eng", ocr_used_pages: [],
      warnings: [
        "Đang sử dụng chế độ đối chiếu văn bản thuần (text_only) cho bản gốc Word (.docx); chưa có đối chiếu pixel 1:1 với bản Word gốc.",
        "[modified] Page 2: hybrid page supplemented with OCR from 1 embedded image region(s).",
      ],
      incomplete: false,
      comparison_mode: "docx_vs_pdf", original_format: "docx", modified_format: "pdf",
      docx_mode: "text_only", docx_converter_engine: null,
      checks: {
        visual_status: "skipped_docx_source", visual_diff_applicable: false, visual_exact_match: null,
        page_sizes_match: null, ocr_required: false, ocr_complete: true,
        extraction_incomplete: false, diff_incomplete: false, hidden_text_incomplete: false,
        png_budget_exhausted: false, link_inspection_complete: true, link_changes: [], unverified_interactive_content: [],
      },
    },
    similarity: { strict_similarity: 90, normalized_similarity: 95, strict_exact_match: false, normalized_exact_match: false, original_char_count: 2000, modified_char_count: 2500, total_deleted_chars: 2, total_inserted_chars: 435 },
    risk_summary: { critical: 1, high: 0, medium: 0, low: 1, anomaly_count: 0, total_changes: 2 },
    page_diffs: [
      { slot_index: 0, page_original: null, page_modified: 1, status: "modified", strict_similarity: 99, normalized_similarity: 100, exact_match: false, change_count: 42, deleted_chars: 42, inserted_chars: 42, inline_tokens: [] },
      { slot_index: 1, page_original: null, page_modified: 7, status: "modified", strict_similarity: 85, normalized_similarity: 88, exact_match: false, change_count: 16, deleted_chars: 0, inserted_chars: 435, inline_tokens: [] },
    ],
    changes: [
      ...wsOnlyChanges,
      {
        id: "chg-0278", page_original: null, page_modified: 7, change_type: "insert",
        original_text: "", modified_text: " \nDigitally signed by CÔNG TY CỔ PHẦN ĐẦU TƯ THƯƠNG MẠI",
        context_before: "ĐẠI DIỆN BÊN A", context_after: "Ông/ TRẦN TRÍ QUỐC",
        deleted_chars: 0, inserted_chars: 54,
        tokens: [{ op: "insert", text: " \nDigitally signed by CÔNG TY CỔ PHẦN ĐẦU TƯ THƯƠNG MẠI" }],
        risk_level: "critical", risk_codes: ["PARTY_OR_BANK_CHANGED"],
        risk_reasons: ['Thay đổi thông tin định danh/ngân hàng/mã số thuế trong ngữ cảnh "mst".'],
        whitespace_only: false,
      },
      {
        id: "chg-0208", page_original: null, page_modified: 7, change_type: "delete",
        original_text: "− ", modified_text: "",
        context_before: "Hợp đồng;\n", context_after: "Bên A",
        deleted_chars: 2, inserted_chars: 0,
        tokens: [{ op: "delete", text: "− " }],
        risk_level: "low", risk_codes: ["FORMATTING_OR_WHITESPACE"], risk_reasons: [],
        whitespace_only: false,
      },
    ],
    anomalies: [],
    visual_pages: [
      { page_original: null, page_modified: 1, diff_pixel_ratio: 0, has_visual_diff: false, size_mismatch: false, width: 400, height: 600, diff_boxes: [], original_png_b64: null, modified_png_b64: samplePng, diff_png_b64: null, pixel_exact_match: null },
      { page_original: null, page_modified: 7, diff_pixel_ratio: 0, has_visual_diff: false, size_mismatch: false, width: 400, height: 600, diff_boxes: [], original_png_b64: null, modified_png_b64: samplePng, diff_png_b64: null, pixel_exact_match: null },
    ],
  }, "2.docx");

  // R2-1c: Standalone blue Word mode banner stays hidden; moved into closed <details id="warnings-banner">
  assert.strictEqual(idMap.get("mode-info-banner").classList.contains("hidden"), true, "R2-1c: standalone mode-info-banner must stay hidden");
  const warningsBanner = idMap.get("warnings-banner");
  assert.strictEqual(warningsBanner.open, false, "R2-1c: warnings <details> closed by default");
  assert.strictEqual(warningsBanner.classList.contains("hidden"), false);
  const warnTexts = idMap.get("warnings-list").querySelectorAll("li").map((n) => n.textContent);
  assert.ok(warnTexts.some((t) => t.includes("Chế độ đối chiếu Word (.docx) ↔ PDF văn bản thuần (Tầng 2)")), "R2-1c: Word mode info included in warnings list");
  assert.strictEqual(warnTexts.length, 2, "R2-1c: replaces duplicate terse text_only warning without duplicating");

  // R2-5: Master list item title for Word<->PDF insert matches detail title ("1. Thêm: Digitally signed by CÔNG TY...")
  const firstCardTitle = idMap.get("changes-list").querySelector(".change-card").querySelector(".change-item-title").textContent;
  const detailTitle = idMap.get("detail-title").textContent;
  assert.ok(firstCardTitle.startsWith("1. Thêm: Digitally signed by CÔNG TY"), "R2-5: master card must show full insert title, got: " + firstCardTitle);
  assert.strictEqual(firstCardTitle, "1. " + detailTitle, "R2-5: master card title must match detail pane title");

  // R2-3: Visual tab in Word<->PDF counts non-whitespace changes ("N thay đổi chữ"), never "42 vùng" or "0 vùng"
  idMap.get("tab-visual").click();
  // Automatically selects page with non-whitespace changes (slot 1 -> Page 7)
  assert.strictEqual(idMap.get("select-visual-page").value, "1", "R2-3: Word visual tab opens on page with actual text changes");
  const chipButtons = idMap.get("visual-page-chips").querySelectorAll(".page-chip");
  assert.strictEqual(chipButtons.length, 2);
  assert.strictEqual(chipButtons[0].textContent, "Trang 1", "R2-3: whitespace-only page chip must not display '42 vùng'");
  assert.strictEqual(chipButtons[0].classList.contains("has-diff"), false);
  assert.ok(chipButtons[1].textContent.includes("Trang 7") && chipButtons[1].textContent.includes("2 thay đổi chữ"), "R2-3: page chip shows non-whitespace text change count, got: " + chipButtons[1].textContent);
  assert.ok(idMap.get("visual-regions-title").textContent.includes("2 thay đổi chữ"), "R2-3: sidebar header shows text change count, got: " + idMap.get("visual-regions-title").textContent);
  assert.strictEqual(idMap.get("visual-regions-list").querySelectorAll('[data-action="visual-open-change"]').length, 2, "R2-3: sidebar lists actual text changes on page 7");

  // Switching to page 1 (whitespace-only) shows clear empty message without "0 vùng khác biệt"
  chipButtons[0].click();
  assert.ok(!idMap.get("visual-regions-title").textContent.includes("0 vùng"), "R2-3: Word sidebar must not say '0 vùng'");
  assert.ok(idMap.get("visual-regions-title").textContent.includes("Không có thay đổi chữ"));
  assert.ok(idMap.get("visual-regions-list").textContent.includes("khoảng trắng"));

  // R2-2: Wheel listener scrolls #visual-page-chips horizontally only when deltaY != 0 and overflowing
  const chipStrip = idMap.get("visual-page-chips");
  assert.strictEqual(chipStrip.listenerOpts.get("wheel") && chipStrip.listenerOpts.get("wheel").passive, false, "R2-2: wheel listener must register with passive:false");

  // Case 1: Overflowing strip + vertical wheel -> preventDefault & scrollLeft += deltaY
  chipStrip.scrollWidth = 1342;
  chipStrip.clientWidth = 800;
  chipStrip.scrollLeft = 0;
  const prevented1 = chipStrip.dispatchEvent({ type: "wheel", deltaY: 120, deltaX: 0 });
  assert.strictEqual(prevented1, true, "R2-2: wheel prevents default when overflowing and deltaY != 0");
  assert.strictEqual(chipStrip.scrollLeft, 120, "R2-2: wheel converts vertical deltaY into horizontal scrollLeft");

  // Case 2: No overflow -> no preventDefault, no scroll
  chipStrip.scrollWidth = 500;
  chipStrip.clientWidth = 800;
  chipStrip.scrollLeft = 0;
  const prevented2 = chipStrip.dispatchEvent({ type: "wheel", deltaY: 120, deltaX: 0 });
  assert.strictEqual(prevented2, false, "R2-2: wheel does not preventDefault when strip does not overflow");
  assert.strictEqual(chipStrip.scrollLeft, 0);

  // Case 3: Overflowing strip but deltaY == 0 -> no preventDefault
  chipStrip.scrollWidth = 1342;
  chipStrip.clientWidth = 800;
  chipStrip.scrollLeft = 50;
  const prevented3 = chipStrip.dispatchEvent({ type: "wheel", deltaY: 0, deltaX: 40 });
  assert.strictEqual(prevented3, false, "R2-2: wheel does not preventDefault when deltaY == 0");
  assert.strictEqual(chipStrip.scrollLeft, 50);

  console.log("ALL_UI_R2_VM_TESTS_PASSED");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    runner_script = tmp_path / "ui_r2_vm_runner.cjs"
    runner_script.write_text(VM_LOADER + node_script, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(runner_script), str(INDEX_HTML), *page_script_paths],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"UI-R2 Node VM tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_UI_R2_VM_TESTS_PASSED" in proc.stdout


def test_signature_note_displays_alongside_normal_severity_in_node_vm(
    tmp_path: Path, page_script_paths: list[str],
) -> None:
    """A signature note leaves the normal severity badge and insertion title in place."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node executable not installed in environment")

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlText = fs.readFileSync(process.argv[2], "utf8");

class ClassList {
  constructor() { this.set = new Set(); }
  _sync(str) { this.set = new Set(String(str || "").split(/\s+/).filter(Boolean)); }
  add(...names) { names.forEach((n) => { if (n) this.set.add(n); }); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) { this.set.add(name); return true; }
    this.set.delete(name); return false;
  }
  toString() { return Array.from(this.set).join(" "); }
}

const idMap = new Map();
class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.classList = new ClassList();
    this._textContent = "";
    this.value = "";
    this.disabled = false;
    this.type = "";
    this.title = "";
    this.files = [];
    this.open = false;
  }
  get id() { return this.attributes.get("id") || ""; }
  set id(v) { this.attributes.set("id", String(v)); if (v) idMap.set(String(v), this); }
  get className() { return this.classList.toString(); }
  set className(v) { this.classList._sync(v); }
  get textContent() { return this.children.length ? this.children.map((c) => c.textContent).join("") : this._textContent; }
  set textContent(v) { this.children = []; this._textContent = v == null ? "" : String(v); }
  setAttribute(k, v) {
    this.attributes.set(String(k), String(v));
    if (k === "id") idMap.set(String(v), this);
    if (k === "class") this.classList._sync(String(v));
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  removeAttribute(k) { this.attributes.delete(k); }
  appendChild(c) {
    if (c && c.isFragment) {
      c.children.slice().forEach((x) => this.appendChild(x));
      c.children = [];
      return c;
    }
    c.parentNode = this;
    this.children.push(c);
    return c;
  }
  append(...ns) { ns.forEach((n) => this.appendChild(n)); }
  replaceChildren(...ns) { this.children = []; this._textContent = ""; ns.forEach((n) => this.appendChild(n)); }
  remove() { if (this.parentNode) { this.parentNode.children = this.parentNode.children.filter((x) => x !== this); this.parentNode = null; } }
  contains(t) { return this === t || this.children.some((c) => c.contains && c.contains(t)); }
  addEventListener(t, fn) { if (!this.listeners.has(t)) this.listeners.set(t, []); this.listeners.get(t).push(fn); }
  dispatchEvent(e) {
    const evt = Object.assign({ target: this, preventDefault() {}, stopPropagation() {} }, e);
    (this.listeners.get(evt.type) || []).forEach((fn) => fn.call(this, evt));
  }
  click() { this.dispatchEvent({ type: "click" }); }
  focus() { mockDocument.activeElement = this; }
  scrollIntoView() {}
  _matchesPart(part) {
    if (part.startsWith("#")) return this.id === part.slice(1);
    if (part.startsWith(".")) return this.classList.contains(part.slice(1));
    const eq = /^\[([^=\]]+)="([^"]*)"\]$/.exec(part);
    if (eq) return this.getAttribute(eq[1]) === eq[2];
    const has = /^\[([^\]]+)\]$/.exec(part);
    if (has) return this.attributes.has(has[1]);
    return this.tagName === part.toUpperCase();
  }
  _matches(sel) {
    const tokens = sel.trim().match(/(?:#[^\s.#\[]+|\.[^\s.#\[]+|\[[^\]]+\]|[a-zA-Z0-9_-]+)/g);
    return Boolean(tokens && tokens.length && tokens.every((t) => this._matchesPart(t)));
  }
  querySelectorAll(sel) {
    const out = [];
    const visit = (n) => { for (const c of n.children) { if (c.tagName && c._matches(sel)) out.push(c); if (c.children) visit(c); } };
    visit(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);
const rootBody = new MockNode("body");
const stack = [{ tag: "body", node: rootBody }];
const tokenRe = /<\/?([a-zA-Z0-9-]+)([^>]*)>/g;
let tm;
while ((tm = tokenRe.exec(htmlText)) !== null) {
  const full = tm[0];
  const tag = tm[1].toLowerCase();
  if (["html", "head", "meta", "link", "script", "title"].includes(tag)) continue;
  if (full.startsWith("</")) {
    if (VOID_TAGS.has(tag)) continue;
    for (let i = stack.length - 1; i >= 1; i -= 1) {
      if (stack[i].tag === tag) { stack.length = i; break; }
    }
    continue;
  }
  const attrStr = tm[2];
  const selfClosing = attrStr.trim().endsWith("/") || VOID_TAGS.has(tag);
  const node = new MockNode(tag);
  if (tag === "svg") node.namespaceURI = "http" + "://www.w3.org/2000/svg";
  const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*"([^"]*)")?/g;
  let am;
  while ((am = attrRe.exec(attrStr)) !== null) node.setAttribute(am[1], am[2] !== undefined ? am[2] : "");
  stack[stack.length - 1].node.appendChild(node);
  if (!selfClosing) stack.push({ tag, node });
}

const mockDocument = {
  readyState: "complete",
  activeElement: null,
  body: rootBody,
  getElementById: (id) => idMap.get(id) || null,
  createElement: (t) => new MockNode(t),
  createElementNS: (ns, t) => { const n = new MockNode(t); n.namespaceURI = ns; return n; },
  createTextNode: (txt) => { const n = new MockNode("#text"); n.textContent = txt; return n; },
  createDocumentFragment: () => { const f = new MockNode("#fragment"); f.isFragment = true; return f; },
  querySelectorAll: (s) => rootBody.querySelectorAll(s),
  querySelector: (s) => rootBody.querySelector(s),
  addEventListener() {},
};

const sigReport = {
  verdict: "HIGH_RISK_ALERT",
  verdict_label: "RỦI RO CAO",
  verdict_summary: "Thay đổi thông tin MST.",
  metadata: {
    compared_at: "2026-12-17T06:00:00Z", original_filename: "a.docx", modified_filename: "b.pdf",
    original_page_count: 0, modified_page_count: 1, page_count_diff: 0,
    ocr_mode: "auto", ocr_lang: "vie+eng", ocr_used_pages: [], warnings: [], incomplete: false,
    comparison_mode: "docx_vs_pdf", original_format: "docx", modified_format: "pdf",
    docx_mode: "text_only", docx_converter_engine: null,
    checks: {
      visual_status: "skipped_docx_source", visual_diff_applicable: false, visual_exact_match: null,
      page_sizes_match: null, ocr_required: false, ocr_complete: true,
      extraction_incomplete: false, diff_incomplete: false, hidden_text_incomplete: false,
      png_budget_exhausted: false, link_inspection_complete: true, link_changes: [], unverified_interactive_content: [],
    },
  },
  similarity: { strict_similarity: 92, normalized_similarity: 95, strict_exact_match: false, normalized_exact_match: false, original_char_count: 100, modified_char_count: 180, total_deleted_chars: 0, total_inserted_chars: 80 },
  risk_summary: { critical: 1, high: 0, medium: 0, low: 0, anomaly_count: 0, total_changes: 1 },
  page_diffs: [
    { slot_index: 0, page_original: null, page_modified: 7, status: "modified", strict_similarity: 92, normalized_similarity: 95, exact_match: false, change_count: 1, deleted_chars: 0, inserted_chars: 80, inline_tokens: [] },
  ],
  changes: [
    {
      id: "chg-0001", page_original: null, page_modified: 7, change_type: "insert",
      original_text: "", modified_text: "Digitally signed by ACME\nOID.0.9.2342.19200300.100.1.1=MST:0100000001",
      context_before: "", context_after: "", deleted_chars: 0, inserted_chars: 80,
      tokens: [{ op: "insert", text: "Digitally signed by ACME\nOID.0.9.2342.19200300.100.1.1=MST:0100000001" }],
      risk_level: "critical", risk_codes: ["PARTY_OR_BANK_CHANGED"],
      risk_reasons: ["Thay đổi thông tin MST.", "Có thể là chữ ký số được thêm vào — hãy kiểm tra người ký, thời điểm ký và nội dung khung chữ ký."], whitespace_only: false,
    },
  ],
  anomalies: [],
  visual_pages: [],
};

const sandbox = {
  document: mockDocument,
  window: { document: mockDocument, scrollY: 0, setInterval: () => 1, clearInterval() {}, setTimeout: (fn) => { fn(); return 1; }, scrollTo() {}, addEventListener() {} },
  FormData: class { append() {} },
  AbortController: class { constructor() { this.signal = { aborted: false }; } abort() {} },
  Blob: class {},
  URL: { createObjectURL: () => "blob:test", revokeObjectURL() {} },
  fetch: async (url) => {
    if (url === "/api/health") {
      return { ok: true, status: 200, json: async () => ({ version: "0.4.0b1", tesseract_available: true, tesseract_languages: ["vie", "eng"], docx_converter_available: false, docx_converter_engine: null }) };
    }
    if (url === "/api/compare") {
      return { ok: true, status: 200, json: async () => sigReport };
    }
    throw new Error("Unexpected fetch: " + url);
  },
  console, Number, String, Array, Map, Set, Date, Math, RegExp, JSON, Boolean, Error,
};

vm.createContext(sandbox);
loadPageScripts(sandbox);

(async () => {
  const flush = async () => { await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r)); };
  await flush();
  const origInput = idMap.get("input-original");
  const modInput = idMap.get("input-modified");
  origInput.files = [{ name: "a.docx", size: 2048, type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document" }];
  origInput.dispatchEvent({ type: "change" });
  modInput.files = [{ name: "b.pdf", size: 2048, type: "application/pdf" }];
  modInput.dispatchEvent({ type: "change" });
  idMap.get("compare-form").dispatchEvent({ type: "submit" });
  await flush();

  const firstCardTitle = idMap.get("changes-list").querySelector(".change-card").querySelector(".change-item-title").textContent;
  const detailTitle = idMap.get("detail-title").textContent;
  assert.ok(detailTitle.startsWith("Thêm: Digitally signed by ACME"));
  const badgeRow = idMap.get("changes-list").querySelector(".change-item-top");
  assert.strictEqual(badgeRow.querySelector(".risk-critical").textContent, "NGHIÊM TRỌNG");
  assert.strictEqual(badgeRow.querySelector(".signature-note-tag").textContent, "Có thể có chữ ký số");
  const detailRiskBadge = idMap.get("detail-risk-badge");
  assert.ok(detailRiskBadge.classList.contains("risk-critical"));
  assert.strictEqual(detailRiskBadge.parentNode.querySelector(".signature-note-tag").title, sigReport.changes[0].risk_reasons[1]);
  assert.strictEqual(firstCardTitle, "1. " + detailTitle);
  assert.ok(!firstCardTitle.includes("(không có)"), "Unexpected replace placeholder in signature card: " + firstCardTitle);
  console.log("SIGNATURE_UI_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    runner_script = tmp_path / "sig_ui_vm_runner.cjs"
    runner_script.write_text(VM_LOADER + node_script, encoding="utf-8")
    proc = subprocess.run(
        [node_bin, str(runner_script), str(INDEX_HTML), *page_script_paths],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Signature UI Node VM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "SIGNATURE_UI_OK" in proc.stdout


