"""Exercise the summary with the browser's existing report projection in Node."""

import json
import subprocess
from pathlib import Path

from pdf_checker.diff_engine import compute_diff
from pdf_checker.models import ExtractedDocument, ExtractedPage

STATIC = Path(__file__).resolve().parents[1] / "src/pdf_checker/static"
HARNESS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const run = (name) => fs.readFileSync(path.join(process.argv[1], name), "utf8");
for (const name of ["summary-clauses.js", "summary-excerpts.js", "summary-content.js"]) {
  vm.runInThisContext(run(name), { filename: name });
}
// Export the existing projection without initializing the browser UI.
const app = run("app.js");
assert.match(app, /\}\)\(\);\s*$/);
globalThis.document = { readyState: "loading", addEventListener() {} };
vm.runInThisContext(app.replace(/\}\)\(\);\s*$/,
  "globalThis.testProjectReportItems = projectReportItems; })();"), { filename: "app.js" });
const checks = {
  visual_status: "completed", visual_diff_applicable: true, visual_exact_match: true, page_sizes_match: true,
  ocr_complete: true, extraction_incomplete: false, hidden_text_incomplete: false, diff_incomplete: false,
  png_budget_exhausted: false, link_inspection_complete: true, link_changes: [], unverified_interactive_content: [],
};
const report = (fields = {}) => ({
  verdict: "SAFE_EXACT_MATCH", similarity: { strict_exact_match: true, normalized_exact_match: true },
  metadata: { checks }, changes: [], anomalies: [], visual_pages: [], page_diffs: [], ...fields,
});
const prefix = "Điều 3: Chi phí\nĐơn giá ";
const change = (id, fields = {}) => ({
  id, risk_level: "high", change_type: "replace", page_original: 4, page_modified: 4,
  clause_heading: "3.1.2. Chi phí", context_before: prefix, char_offset_original: [...prefix].length,
  original_text: "20", modified_text: "30", context_after: "%", ...fields,
});
const build = (input) => SummaryContent.build(input, testProjectReportItems(input));
const read = (row) => ({ ...row, ...row.read() });
const ids = (items) => items.map((item) => item.rows.map((row) => row.evidence.id));
"""


def run_js(case: str, payload: object = None) -> None:
    result = subprocess.run(
        ["node", "-e", HARNESS + case, str(STATIC)],
        input=json.dumps(payload), capture_output=True, encoding="utf-8", timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_groups_by_clause_and_priority_then_report_position_and_source_order() -> None:
    run_js(r"""
const changes = [
  change("late", { page_original: 9, page_modified: 9 }),
  change("low", { risk_level: "low", context_after: " lượt." }),
  change("critical", { risk_level: "critical", context_after: " điểm." }),
  change("D10", { context_after: " đồng." }),
  change("another", { clause_heading: "Điều 4: Chi phí" }),
  change("D2", { context_after: " tháng." }),
  change("unknown", { risk_level: "unexpected", clause_heading: null, page_original: 18, page_modified: 18 }),
  change("medium", { risk_level: "medium", clause_heading: null, page_original: 18, page_modified: 18, context_after: " phần." }),
  change("space", { risk_level: "low", clause_heading: null, whitespace_only: true, original_text: " ", modified_text: "  " }),
  change("space2", { risk_level: "low", clause_heading: null, whitespace_only: true, original_text: " ", modified_text: "\n" }),
];
const result = build(report({ changes }));
// One section per clause: same-heading rows of different risk share a section ranked by its worst row.
assert.deepEqual(ids(result.items), [["critical", "D10", "D2"], ["another"], ["late"], ["medium", "unknown"]]);
assert.equal(result.items[0].risk, "critical");
assert.deepEqual(ids(result.lowRisk), [["low"], ["space", "space2"]]);
assert.equal(result.lowRiskCount, 3);
assert.equal(result.lowRisk[1].rows[1].evidence.parentId, null);
assert.equal(result.items[0].evidence.entry.change, changes[2]);
assert.match(result.overview, /Hai file khác nhau ở 3 điều khoản và 1 vị trí khác.*Điều 3.1.2/u);
assert.equal(result.notice, "");
assert.equal(result.exactMatch, false);
""")


def test_explanations_follow_operation_ordered_risk_and_literal_evidence() -> None:
    run_js(r"""
const removed = change("remove", {
  risk_level: "critical", change_type: "delete", original_text: "đã bao gồm chi phí", modified_text: "",
  risk_codes: ["NUMBER_OR_DATE_CHANGED", "NEGATION_FLIP", "PARTY_ROLE_SWAP"],
});
const english = change("english", {
  change_type: "delete", original_text: "including costs", modified_text: "", context_before: "Article 3: Fees\n",
  char_offset_original: 160, risk_codes: ["UNKNOWN"], risk_reasons: [null, " ", "<b>Lý do từ báo cáo</b>"],
});
const cases = [
  removed, english,
  change("missing", { change_type: "insert", original_text: "", modified_text: undefined }),
  change("move", { change_type: "moved", clause_heading: null, page_modified: 7, char_offset_modified: 8, risk_codes: ["NUMBER_OR_DATE_CHANGED"] }),
  change("added", { change_type: "page_added", page_original: null, page_modified: 10 }),
  change("removed", { change_type: "page_removed", page_original: 3, page_modified: null }),
];
const result = build(report({ changes: cases }));
const rows = new Map(result.items.flatMap((item) => item.rows.map((row) => [row.evidence.id, read(row)])));
assert.equal(rows.get("remove").explanation, 'File 2 đã bỏ cụm "đã bao gồm chi phí".');
assert.doesNotMatch(rows.get("remove").explanation, /vai trò|tiếng Anh/u);
assert.equal(rows.get("english").explanation, 'File 2 đã bỏ cụm "including costs".');
assert.equal(rows.get("english").reason, "<b>Lý do từ báo cáo</b>");
assert.match(rows.get("missing").explanation, /thiếu trích đoạn/u);
assert.match(rows.get("move").explanation, /chuyển vị trí/u);
assert.equal(result.items.find((item) => item.evidence.id === "move").label,
  "File 1: trang 4 (vị trí " + ([...prefix].length + 1) + ") → File 2: trang 7 (vị trí 9)");
assert.equal(rows.get("added").explanation, "File 2 có thêm trang này.");
assert.equal(rows.get("removed").explanation, "Trang này chỉ có trong File 1.");
""")


def test_page_group_prefers_a_named_child_and_anomaly_stays_on_its_source() -> None:
    run_js(r"""
const changes = [
  change("a", { change_type: "insert", risk_level: "medium", original_text: "", modified_text: "Phần một",
    clause_heading: "PHỤ LỤC B1. BẢNG TIÊU CHÍ" }),
  change("b", { change_type: "page_added", risk_level: "critical", page_original: null, page_modified: 5, clause_heading: null }),
];
const page_groups = [{ id: "pg", document_side: "modified", risk_level: "critical", members: [
  { page_num: 4, page_kind: "appendix", change_ids: ["a"] },
  { page_num: 5, page_kind: "appendix", change_ids: ["b"] },
] }];
const anomaly = { id: "aw", document_side: "original", page_num: null, anomaly_type: "amount_words_mismatch",
  risk_level: "critical", snippet: "200.000 đồng (Ba trăm nghìn đồng)",
  amount_words: { digits_text: "200.000 đồng", words_text: "Ba trăm nghìn đồng", location_kind: "word_text" },
};
const result = build(report({ changes, page_groups, anomalies: [anomaly] }));
const finding = result.items.find((item) => item.kind === "anomaly");
const group = result.items.find((item) => item.label === "PHỤ LỤC B1. BẢNG TIÊU CHÍ");
const [criticalRow, mediumRow] = group.rows.map(read);
assert.equal(group.label, "PHỤ LỤC B1. BẢNG TIÊU CHÍ");
assert.match(mediumRow.groupSection.label, /chỉ có trong File 2/u);
assert.ok(mediumRow.modified.segments.some(({ text }) => text === "Phần một"));
assert.equal(criticalRow.groupSection.evidence.id, "pg");
assert.equal(mediumRow.groupSection.evidence.id, "pg");
// The added page joins its named sibling's section, ranked worst-risk first with the worst row's risk.
assert.deepEqual(group.rows.map((row) => row.evidence.id), ["b", "a"]);
assert.equal(group.risk, "critical");
assert.equal(group.evidence.group.entries.length, 2);
assert.equal(group.rows[0].evidence.parentId, "pg");
assert.equal(group.rows[0].evidence.entry.change, changes[1]);
assert.equal(group.rows[1].evidence.parentId, "pg");
assert.equal(group.rows[1].evidence.entry.change, changes[0]);
assert.equal(finding.location, "File 1 · Văn bản Word");
assert.equal(finding.evidence.anomaly, anomaly);
assert.equal(read(finding.rows[0]).explanation, 'Bằng số "200.000 đồng", bằng chữ "Ba trăm nghìn đồng".');
assert.equal(read(finding.rows[0]).modified.empty, true);
""")


def test_visual_size_and_links_require_confirmed_signals() -> None:
    run_js(r"""
const preview = { page_modified: 5, modified_png_b64: "PNG", diff_png_b64: "PNG",
  pixel_exact_match: null, has_visual_diff: false, diff_pixel_ratio: 0 };
const page_diffs = [{ page_original: 4, page_modified: 5, status: "modified", exact_match: true }];
const input = report({ page_diffs, visual_pages: [preview] });
assert.deepEqual(build(input).information, []);
const pixels = { page_original: 4, page_modified: 5, pixel_exact_match: false };
const size = { page_original: 5, page_modified: 6, size_mismatch: true };
const links = ["Liên kết ở trang 4/5: A → B."];
const result = build(report({ ...input, visual_pages: [preview, pixels, size],
  metadata: { checks: { ...checks, link_changes: links } },
}));
assert.deepEqual(result.items, []);
assert.deepEqual(result.information.map(({ kind }) => kind), ["visual", "size", "links"]);
assert.equal(result.information[0].evidence.page, pixels);
assert.equal(result.information[1].evidence.page, size);
assert.deepEqual(result.information[2].evidence.links, links);
assert.equal(result.exactMatch, false);
assert.deepEqual(build(report({ metadata: { checks: { ...checks, visual_exact_match: false, page_sizes_match: false } } }))
  .information.map(({ kind }) => kind), ["visual", "size"]);
""")


def test_exact_match_requires_complete_checks_and_legacy_reports_have_a_notice() -> None:
    run_js(r"""
assert.equal(build(report()).exactMatch, true);
assert.equal(build(report({ verdict: "REVIEW_REQUIRED" })).exactMatch, false);
for (const fields of [
  { diff_incomplete: true }, { ocr_complete: false }, { ocr_required: true },
  { visual_status: "disabled" }, { link_inspection_complete: false }, { page_sizes_match: null },
]) {
  const result = build(report({ metadata: { checks: { ...checks, ...fields } } }));
  assert.equal(result.exactMatch, false);
  assert.match(result.notice, /chi tiết/u);
}
const skipped = build(report({ metadata: { incomplete: true,
  checks: { ...checks, visual_status: "disabled", visual_exact_match: null } } }));
assert.match(skipped.notice, /Kiểm tra hình ảnh đang tắt/u);
assert.equal(skipped.incomplete, false);
const ocrAndDisabled = build(report({ metadata: { ocr_used_pages: [4], checks: {
  ...checks, visual_status: "disabled",
} } }));
assert.match(ocrAndDisabled.notice, /OCR/u);
assert.match(ocrAndDisabled.statusNotices.join(" "), /hình ảnh đang tắt/u);
const partial = build(report({ metadata: { checks: {
  ...checks, visual_status: "disabled", ocr_complete: false,
} } }));
assert.match(partial.notice, /Một vài bước kiểm tra chưa chạy hết/u);
const legacy = build({ changes: [change("legacy", { page_original: null, page_modified: null, context_before: "", clause_heading: null })] });
assert.equal(legacy.items[0].label, "Văn bản Word");
assert.match(legacy.notice, /Một vài bước kiểm tra chưa chạy hết/u);
const advisory = build(report({ verdict: "REVIEW_REQUIRED", changes: [change("normal")],
  metadata: { incomplete: false, checks, warnings: ["Lưu ý 1", "Lưu ý 2", " "] } }));
assert.equal(advisory.notice, "");
assert.equal(advisory.warningNotice, "Có 2 lưu ý kỹ thuật, xem ở thanh cảnh báo phía trên.");
const missing = build(report({ metadata: { checks: { ...checks, link_changes: undefined }, warnings: ["Lưu ý"] } }));
assert.match(missing.notice, /Một vài bước kiểm tra chưa chạy hết/u);
assert.equal(missing.warningNotice, "");
assert.equal(SummaryContent.build(null).exactMatch, false);
""")


def test_anchored_page_group_is_a_subsection_and_keeps_child_evidence() -> None:
    run_js(r"""
const heading = "PHỤ LỤC B1. BẢNG TIÊU CHÍ";
const fields = { clause_heading: heading, clause_anchor: "modified:4:0" };
const changes = [
  change("edit", { ...fields, risk_level: "high" }),
  change("added", { ...fields, change_type: "page_added", page_original: null, page_modified: 8 }),
  change("other", { ...fields, clause_anchor: "modified:9:0", change_type: "page_added",
    page_original: null, page_modified: 9, risk_level: "critical" }),
  change("low", { ...fields, change_type: "delete", original_text: ", chi phí", modified_text: "", risk_level: "low" }),
];
const page_groups = [{ id: "pg", document_side: "modified", risk_level: "critical", members: [
  { page_num: 8, page_kind: "appendix", change_ids: ["added"] },
  { page_num: 9, page_kind: "appendix", change_ids: ["other"] },
] }];
const result = build(report({ changes, page_groups }));
assert.deepEqual(ids(result.items), [["other"], ["edit", "added"]]);
assert.deepEqual(ids(result.lowRisk), [["low"]]);
assert.equal(result.lowRiskCount, 1);
assert.match(result.overview, /2 điều khoản/u);
const [edit, added] = result.items[1].rows.map(read);
assert.equal(edit.groupSection, null);
assert.match(added.label, /^Trang chỉ có trong File 2/u);
assert.equal(added.groupSection.evidence.id, "pg");
assert.equal(added.evidence.entry.change, changes[1]);
assert.equal(added.evidence.parentId, "pg");
""")


def test_identical_excerpts_keep_row_reasons_and_targets() -> None:
    run_js(r"""
const changes = [
  change("first", { original_text: "Phí A", modified_text: "Phí B", risk_reasons: ["Lý do một"] }),
  change("second", { original_text: "Phí A", modified_text: "Phí B", risk_reasons: ["Lý do hai"] }),
];
const [item] = build(report({ changes })).items;
const [first, second] = item.rows.map(read);
assert.deepEqual(first.original, second.original);
assert.deepEqual(first.modified, second.modified);
assert.equal(first.reason, "Lý do một");
assert.equal(second.reason, "Lý do hai");
assert.equal(first.evidence.entry.change, changes[0]);
assert.equal(second.evidence.entry.change, changes[1]);
""")


def test_section_note_pairs_normalized_phrases_and_keeps_one_risk_reason() -> None:
    run_js(r"""
const changes = [
  change("new-location", { change_type: "insert", original_text: "", modified_text: "HÓA   ĐƠN VAT: " }),
  change("old-location", { change_type: "delete", original_text: "Hóa đơn VAT,", modified_text: "",
    risk_reasons: ["Lý do đầu tiên.", "Lý do dự phòng."] }),
  change("other-edit", { original_text: "VAT invoice.", modified_text: "Tax receipt;",
    risk_reasons: ["Lý do thứ hai."] }),
  change("other-clause", { change_type: "delete", original_text: "Tax receipt:", modified_text: "",
    clause_heading: "Điều 5. Phí" }),
];
const [section, other] = build(report({ changes })).items;
const sectionRows = section.rows.map(read);
assert.equal(SummaryContent.sectionNote(sectionRows.slice(0, 1)), 'File 2 đã thêm cụm "HÓA   ĐƠN VAT".');
assert.equal(SummaryContent.sectionNote(sectionRows), 'Cụm "Hóa đơn VAT" được chuyển sang vị trí khác. ' +
  'File 2 bỏ cụm "VAT invoice" và thêm cụm "Tax receipt". Vì sao cần chú ý: Lý do đầu tiên.');
assert.equal(SummaryContent.sectionNote(other.rows.map(read)), 'File 2 đã bỏ cụm "Tax receipt".');
""")


def test_section_note_pairs_phrases_within_one_replacement() -> None:
    run_js(r"""
const changes = [change("partial-move", {
  original_text: "VAT invoice, phí thử nghiệm", modified_text: "Phiếu thử, vat invoice.",
  tokens: [{ op: "delete", text: "VAT invoice," }, { op: "insert", text: "Phiếu thử," },
    { op: "equal", text: " " }, { op: "delete", text: "phí thử nghiệm" }, { op: "insert", text: "vat invoice." }],
})];
const [section] = build(report({ changes })).items;
assert.equal(SummaryContent.sectionNote(section.rows.map(read)), 'Cụm "VAT invoice" được chuyển sang vị trí khác. ' +
  'File 2 bỏ cụm "phí thử nghiệm" và thêm cụm "Phiếu thử".');
""")


def test_pdf_diff_only_omits_page_counters_from_summary() -> None:
    def document(value: int, counter: int) -> ExtractedDocument:
        text = f"PHỤ LỤC B1. BẢNG TIÊU CHÍ\nKhấu trừ {value} điểm.\nTrang/ Page {counter}"
        page = ExtractedPage(
            page_num=1, width=595, height=842, raw_text=text,
            normalized_text=text, extraction_method="digital",
        )
        return ExtractedDocument(filename="contract.pdf", page_count=1, pages=[page])

    diff = compute_diff(document(4, 22), document(10, 25))
    run_js(r"""
const input = report(JSON.parse(fs.readFileSync(0, "utf8")));
const projected = testProjectReportItems(input);
assert.equal(projected.main.length, 2);
const result = SummaryContent.build(input, projected);
const rows = (view) => [...view.items, ...view.lowRisk].flatMap((item) => item.rows);
assert.equal(rows(result).length, 1);
assert.match(read(rows(result)[0]).explanation, /4 điểm thành 10 điểm/u);
const footer = input.changes.find((change) => change.original_text.includes("2"));
assert.ok(footer);
const legacy = { ...input, page_diffs: [] };
assert.equal(rows(build(legacy)).length, 2);
for (const level of ["high", "critical"]) {
  footer.risk_level = level;
  assert.ok(build(input).items.some((item) => item.rows.some((row) => row.evidence.id === footer.id)));
}
assert.equal(input.changes.length, 2);
""", diff.model_dump(mode="json"))


def test_kpi_explanation_uses_full_values_only_when_both_sides_are_verified() -> None:
    def document(rate: str) -> ExtractedDocument:
        text = f"PHỤ LỤC B1. BẢNG TIÊU CHÍ\nNhóm A\t{rate}\nNhóm B\t40%"
        page = ExtractedPage(
            page_num=1, width=595, height=842, raw_text=text,
            normalized_text=text, extraction_method="digital",
        )
        return ExtractedDocument(filename="contract.pdf", page_count=1, pages=[page])

    diff = compute_diff(document("20%"), document("30%"))
    run_js(r"""
const input = report(JSON.parse(fs.readFileSync(0, "utf8")));
const [group] = build(input).lowRisk;
const [row] = group.rows.map(read);
assert.equal(row.label, "Nhóm A");
assert.equal(row.explanation, 'File 2 đã đổi giá trị của Nhóm A từ "20%" thành "30%".');
assert.deepEqual(row.modified.segments, [{ text: "3", changed: true }, { text: "0%", changed: false }]);
input.page_diffs = [];
const [fallback] = build(input).lowRisk[0].rows.map(read);
assert.equal(fallback.kind, "text");
assert.equal(fallback.label, "");
assert.doesNotMatch(fallback.explanation, /20%|30%/u);
""", diff.model_dump(mode="json"))


def test_large_projection_defers_excerpts_and_separates_formatting() -> None:
    run_js(r"""
let tokenReads = 0;
const changes = Array.from({ length: 1101 }, (_, index) => change("clause-" + index, {
  clause_heading: "Điều " + (index + 1), original_text: "Cũ", modified_text: "Mới",
}));
changes.push(change("formatting", {
  clause_heading: changes[0].clause_heading, risk_level: "medium",
  original_text: " ", modified_text: "\n", risk_codes: ["FORMATTING_OR_WHITESPACE"],
}));
const input = report({ changes });
const projected = testProjectReportItems(input);
for (const entry of changes) Object.defineProperty(entry, "tokens", {
  get() { tokenReads += 1; return undefined; },
});
const { items, lowRisk } = SummaryContent.build(input, projected);
assert.equal(items.length, 1101);
assert.deepEqual(ids(lowRisk), [["formatting"]]);
assert.equal(tokenReads, 0);
const row = items[0].rows[0];
assert.equal(row.read(), row.read());
assert.equal(tokenReads, 1);
""")


def test_phrase_trimming_handles_long_punctuation_runs_in_linear_time() -> None:
    run_js(r"""
const { performance } = require("node:perf_hooks");
const changes = [
  change("backtrack", {
    change_type: "insert", original_text: "", modified_text: "a" + ".".repeat(50000) + "x",
  }),
  change("surrounded", {
    change_type: "insert", original_text: "", modified_text: ",".repeat(50000) + "Phí A" + ".".repeat(50000),
  }),
  change("only-punct", {
    change_type: "insert", original_text: "", modified_text: ".".repeat(50000),
  }),
  change("leading-dot", {
    change_type: "insert", original_text: "", modified_text: ", .Phí B.;: ",
  }),
  change("exact-80", {
    change_type: "insert", original_text: "", modified_text: " , " + "a".repeat(80) + ".; ",
  }),
  change("over-80", {
    change_type: "insert", original_text: "", modified_text: " , " + "a".repeat(81) + ".; ",
  }),
  change("multiline", {
    change_type: "insert", original_text: "", modified_text: "Phí\nB",
  }),
];
const started = performance.now();
const [section] = build(report({ changes })).items;
const rows = new Map(section.rows.map((row) => [row.evidence.id, read(row)]));
const elapsedMs = performance.now() - started;
assert.ok(elapsedMs < 500, "Expected linear-time trimming (<500ms), got " + elapsedMs + "ms");
assert.equal(rows.get("backtrack").explanation, "File 2 đã thêm một phần văn bản.");
assert.equal(rows.get("surrounded").explanation, 'File 2 đã thêm cụm "Phí A".');
assert.equal(rows.get("only-punct").explanation, "File 2 đã thêm một phần văn bản.");
assert.equal(rows.get("leading-dot").explanation, 'File 2 đã thêm cụm ".Phí B".');
assert.equal(rows.get("exact-80").explanation, 'File 2 đã thêm cụm "' + "a".repeat(80) + '".');
assert.equal(rows.get("over-80").explanation, "File 2 đã thêm một phần văn bản.");
assert.equal(rows.get("multiline").explanation, "File 2 đã thêm một phần văn bản.");
""")


def test_section_rows_sort_combined_normal_and_page_group_rows_worst_risk_first() -> None:
    run_js(r"""
const heading = "PHỤ LỤC B1. BẢNG TIÊU CHÍ";
const anchor = { clause_heading: heading, clause_anchor: "modified:4:0" };
const changes = [
  change("m1", { ...anchor, risk_level: "medium", original_text: "M1", modified_text: "M1b" }),
  change("h1", { ...anchor, risk_level: "high", original_text: "H1", modified_text: "H1b" }),
  change("m2", { ...anchor, risk_level: "medium", original_text: "M2", modified_text: "M2b" }),
  change("pg-m", { ...anchor, change_type: "page_added", risk_level: "medium", page_original: null, page_modified: 8 }),
  change("pg-c", { ...anchor, change_type: "page_added", risk_level: "critical", page_original: null, page_modified: 9 }),
  change("pg-h", { ...anchor, change_type: "page_added", risk_level: "high", page_original: null, page_modified: 10 }),
];
const page_groups = [{ id: "pg", document_side: "modified", risk_level: "critical", members: [
  { page_num: 8, page_kind: "appendix", change_ids: ["pg-m"] },
  { page_num: 9, page_kind: "appendix", change_ids: ["pg-c"] },
  { page_num: 10, page_kind: "appendix", change_ids: ["pg-h"] },
] }];
const [section] = build(report({ changes, page_groups })).items;
assert.equal(section.risk, "critical");
assert.deepEqual(
  section.rows.map((row) => row.evidence.id),
  ["pg-c", "h1", "pg-h", "m1", "m2", "pg-m"],
);
assert.equal(section.rows[0].groupSection.evidence.id, "pg");
assert.equal(section.rows[1].groupSection, null);
assert.equal(section.rows[2].groupSection.evidence.id, "pg");
assert.equal(section.rows[3].groupSection, null);
assert.equal(section.rows[4].groupSection, null);
assert.equal(section.rows[5].groupSection.evidence.id, "pg");
""")
