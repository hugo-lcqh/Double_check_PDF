"""Exercise the summary projections with real JavaScript and backend report shapes."""

import json
import subprocess
from pathlib import Path

import pytest

from pdf_checker.diff_engine import compute_diff
from pdf_checker.models import ExtractedDocument, ExtractedPage

SCRIPT = Path(__file__).resolve().parents[1] / "src/pdf_checker/static/summary-excerpts.js"
HARNESS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
vm.runInThisContext(fs.readFileSync(process.argv[1], "utf8"), { filename: process.argv[1] });
const { build, createResolver } = SummaryExcerpts;
const createKpiResolver = (report) => {
  const resolve = createResolver(report);
  return (change) => resolve(change, true).kpi;
};
const token = (op, text) => ({ op, text });
const equal = (text) => token("equal", text);
const edits = [token("delete", "2"), token("insert", "3")];
const changed = (text) => ({ text, changed: true });
const plain = (text) => ({ text, changed: false });
const content = (cell) => cell.segments.map(({ text }) => text).join("");
const prefix = "Bảng KPI/phạt vi phạm 📄\nNhóm A\t";
const kpi = {
  change_type: "replace", original_text: "2", modified_text: "3", tokens: edits,
  page_original: 4, page_modified: 5,
  char_offset_original: [...prefix].length, char_offset_modified: [...prefix].length,
};
const slot = (tokens, a = 4, b = 5) => ({
  page_original: a, page_modified: b, inline_tokens: tokens,
});
const report = (tokens) => ({ page_diffs: [slot(tokens)] });
const rate = {
  label: "Nhóm A", original: [changed("2"), plain("0%")], modified: [changed("3"), plain("0%")],
};
"""


def run_js(case: str, payload: object = None) -> None:
    result = subprocess.run(
        ["node", "-e", HARNESS + case, str(SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_projects_independent_segments_and_preserves_literal_text() -> None:
    run_js(r"""
const pair = build({ tokens: [equal("<b>Chi phí "), ...edits, equal("0%\u202e")] });
assert.deepEqual(pair.original.segments, [plain("<b>Chi phí "), changed("2"), plain("0%\u202e")]);
assert.deepEqual(pair.modified.segments, [plain("<b>Chi phí "), changed("3"), plain("0%\u202e")]);
assert.equal(pair.original.truncated, false);
""")


@pytest.mark.parametrize("token_op", ["equal", "unsupported"])
def test_legacy_and_inconsistent_tokens_use_conservative_fallback(token_op: str) -> None:
    run_js(r"""
const op = JSON.parse(fs.readFileSync(0, "utf8"));
const pair = build({ ...kpi, tokens: [token(op, "fabricated")], context_after: "0%" });
assert.deepEqual(pair.original.segments, [changed("2"), plain("0%")]);
assert.deepEqual(pair.modified.segments, [changed("3")]);
assert.equal(pair.modified.excerptOnly, true);
for (const [type, side, other] of [
  ["insert", "modified", "original"], ["page_added", "modified", "original"],
  ["delete", "original", "modified"], ["page_removed", "original", "modified"],
]) {
  const pair = build({ change_type: type, [side + "_text"]: "Nội dung" });
  assert.deepEqual(pair[side].segments, [changed("Nội dung")]);
  assert.equal(content(pair[other]), "—");
  assert.ok(pair[other].label && pair[other].empty);
}
assert.deepEqual(build({ change_type: "moved", original_text: "abc" }).original.segments, [plain("abc")]);
""", token_op)


def test_excerpt_window_preserves_code_points_and_combining_sequences() -> None:
    run_js(r"""
const lead = "📄a\u0306\u0301".repeat(500);
const pair = build({ tokens: [equal(lead), ...edits, equal(lead)] });
for (const [cell, digit] of [[pair.original, "2"], [pair.modified, "3"]]) {
  const text = content(cell);
  assert.ok(cell.truncated && text.startsWith("…") && text.endsWith("…"));
  assert.ok([...text].length <= 160);
  assert.equal(cell.segments.filter(({ changed }) => changed)[0].text, digit);
  assert.doesNotMatch(text, /…\p{M}|a(?:\u0306)?…|[\ud800-\udfff]/u);
}
assert.equal(content(build({ original_text: "📄".repeat(160) }).original), "📄".repeat(160));
assert.equal(content(build({ original_text: "x".repeat(158) + "a\u0306\u0301" }).original),
  "x".repeat(158) + "…");
""")


def test_pdf_slot_validates_both_offsets_and_keeps_units() -> None:
    run_js(r"""
const tokens = [equal(prefix), ...edits, equal("0%")];
const verify = createKpiResolver(report(tokens));
assert.deepEqual(verify(kpi), rate);
const labeled = "A. Hiện diện nhân sự ";
const lettered = createKpiResolver(report([equal(labeled), ...edits, equal("0%")]));
assert.deepEqual(lettered({
  ...kpi, char_offset_original: [...labeled].length, char_offset_modified: [...labeled].length,
}), { ...rate, label: "A. Hiện diện nhân sự" });
assert.deepEqual(verify({ ...kpi, tokens: undefined }), {
  label: "Nhóm A", original: [changed("2"), plain("0%")], modified: [changed("3"), plain("0%")],
});
assert.equal(verify({ ...kpi, char_offset_modified: kpi.char_offset_modified + 1 }), null);
assert.equal(verify({ ...kpi, page_modified: 4 }), null);
assert.equal(verify({ ...kpi, char_offset_original: -1 }), null);
assert.equal(createKpiResolver({ page_diffs: [slot(tokens), slot(tokens)] })(kpi), null);
const amounts = [equal(prefix), ...edits, equal(".000,50\u00a0đồng")];
assert.deepEqual(createKpiResolver(report(amounts))(kpi), {
  label: "Nhóm A",
  original: [changed("2"), plain(".000,50\u00a0đồng")],
  modified: [changed("3"), plain(".000,50\u00a0đồng")],
});
const insertion = token("insert", "0");
const expanded = createKpiResolver(report([equal(prefix + "2"), insertion, equal("%")]));
assert.deepEqual(expanded({
  ...kpi, change_type: "insert", original_text: "", modified_text: "0", tokens: [insertion],
  char_offset_original: kpi.char_offset_original + 1, char_offset_modified: kpi.char_offset_modified + 1,
}), { label: "Nhóm A", original: [plain("2"), plain("%")], modified: [plain("2"), changed("0"), plain("%")] });
""")


def test_page_counter_filter_needs_a_whole_marker_and_only_numeric_edits() -> None:
    run_js(r"""
for (const [before, after] of [
  ["PHỤ LỤC B1\nTrang/ Page 2", ""], ["Page ", " of 30\nNội dung"], ["Nội dung\r\nTrang ", ""],
]) {
  const result = build({ ...kpi, context_before: before, context_after: after }, true);
  assert.equal(result.pageNumberOnly, false);
  assert.deepEqual(result.facts, []);
  assert.equal(result.kpi, null);
}
for (const [before, after] of [
  ["Xem Trang ", ""], ["\nTrang ", " quy định thời hạn"], ["\nPage ", " of 30 pages apply"],
  [" ".repeat(60) + "Trang ", ""], ["\nTrang ", " ".repeat(60)],
]) {
  assert.equal(build({ ...kpi, context_before: before, context_after: after }).pageNumberOnly, false);
}
const marker = "Page 2 of 30";
assert.equal(build({ change_type: "replace", original_text: marker, modified_text: "Page 3 of 35" }).pageNumberOnly, false);
const whole = { change_type: "replace", original_text: "\nPage 2 of 30\n", modified_text: "\nPage 3 of 35\n" };
assert.equal(build(whole).pageNumberOnly, true);
assert.equal(build({ ...whole, risk_level: "HIGH" }).pageNumberOnly, false);
assert.equal(build({ ...whole, risk_level: "critical" }).pageNumberOnly, false);
assert.equal(build({ ...whole, modified_text: "\nTrang 3\n" }).pageNumberOnly, false);
assert.equal(build({ change_type: "page_added", modified_text: marker }).pageNumberOnly, false);
const body = "Nội dung văn bản. ".repeat(100);
const resolve = createResolver(report([equal("Trang "), ...edits, equal("\n" + body)]));
assert.equal(resolve({ ...kpi, char_offset_original: 6, char_offset_modified: 6 }).pageNumberOnly, true);
const middle = body + "\nTrang ";
const resolveBody = createResolver(report([equal(middle), ...edits, equal("\n" + body)]));
assert.equal(resolveBody({ ...kpi, char_offset_original: middle.length, char_offset_modified: middle.length })
  .pageNumberOnly, false);
""")


def test_kpi_does_not_infer_other_side_or_combine_uncertain_rows() -> None:
    run_js(r"""
for (const tokens of [
  [equal(prefix), ...edits, token("delete", "0%"), token("insert", "5%")],
  [equal(prefix), ...edits, equal("0% | 50%")],
  [equal(prefix), ...edits, equal("0% extra text")],
  [equal(prefix.replace("Nhóm A\t", "\n")), ...edits, equal("0%")],
  [token("delete", prefix), token("insert", prefix.replace("Nhóm A", "Nhóm B")), ...edits, equal("0%")],
]) assert.equal(createKpiResolver(report(tokens))(kpi), null);
assert.equal(createKpiResolver({})({ ...kpi, context_before: prefix, context_after: "0%" }), null);
""")


def test_word_uses_only_complete_rows_from_the_change_itself() -> None:
    run_js(r"""
for (const comparison_mode of ["docx_vs_pdf", "docx_via_pdf"]) {
  const resolver = createKpiResolver({
    ...report([equal(prefix), ...edits, equal("0%")]), metadata: { comparison_mode },
  });
  assert.equal(resolver(kpi), null);
  const row = {
    ...kpi, original_text: "\nNhóm A: 20%\n", modified_text: "\nNhóm A: 30%\n",
    tokens: [equal("\nNhóm A: "), ...edits, equal("0%\n")],
  };
  assert.deepEqual(resolver(row), rate);
  assert.deepEqual(resolver({ ...row, tokens: undefined }), {
    label: "Nhóm A", original: [changed("2"), plain("0%")], modified: [changed("3"), plain("0%")],
  });
  assert.equal(resolver({
    ...row, original_text: "\nNhóm A: 20%", modified_text: "\nNhóm A: 30%",
    tokens: [equal("\nNhóm A: "), ...edits, equal("0%")],
  }), null);
}
""")


def test_projection_budgets_count_utf16_and_cache_each_slot() -> None:
    run_js(r"""
const nearLimit = (size) => {
  const line = "\nNhóm A\t";
  const padding = size - line.length - 4;
  return [equal("📄".repeat(Math.floor(padding / 2)) + "x".repeat(padding % 2) + line), ...edits, equal("0%")];
};
const limit = 128 * 1024;
const valid = nearLimit(limit);
const tokens = nearLimit(limit + 1);
const changes = (stream, a = 4, b = 5) => ({
  ...kpi, page_original: a, page_modified: b,
  char_offset_original: [...stream[0].text].length, char_offset_modified: [...stream[0].text].length,
});
assert.equal(createKpiResolver(report(tokens))(changes(tokens)), null);
const verify = createKpiResolver({ page_diffs: Array.from({ length: 9 }, (_, i) => slot(valid, i + 1, i + 2)) });
for (let i = 1; i <= 8; i++) {
  assert.deepEqual(verify(changes(valid, i, i + 1)), rate);
  assert.deepEqual(verify(changes(valid, i, i + 1)), rate);
}
assert.equal(verify(changes(valid, 9, 10)), null);
""")


def test_recovers_rate_from_real_backend_diff() -> None:
    def document(rate: str) -> ExtractedDocument:
        text = f"Bảng KPI/phạt vi phạm 📄\nNhóm A\t{rate}\nNhóm B\t40%"
        page = ExtractedPage(
            page_num=1, width=595, height=842, raw_text=text,
            normalized_text=text, extraction_method="digital",
        )
        return ExtractedDocument(filename="contract.pdf", page_count=1, pages=[page])

    diff = compute_diff(document("20%"), document("30%"))
    run_js("""
const diff = JSON.parse(fs.readFileSync(0, "utf8"));
assert.equal(diff.changes.length, 1);
assert.deepEqual(createKpiResolver(diff)(diff.changes[0]), rate);
""", diff.model_dump(mode="json"))


def test_context_uses_the_matching_source_on_each_side_and_keeps_words() -> None:
    run_js(r"""
const before = "giới hạn " + "và điều khoản ".repeat(12) + "Số lần là ";
const after = " lượt mỗi tháng và " + "theo quy định ".repeat(12);
const edit = [token("delete", "4"), token("insert", "10")];
const resolve = createResolver(report([equal(before), ...edit, equal(after)]));
const pair = resolve({
  ...kpi, original_text: "4", modified_text: "10", tokens: edit,
  char_offset_original: [...before].length, char_offset_modified: [...before].length,
});
for (const [cell, value] of [[pair.original, "4"], [pair.modified, "10"]]) {
  assert.match(content(cell), new RegExp("Số lần là " + value + " lượt mỗi tháng"));
  assert.match(content(cell), /^…(?:và|điều|khoản) .* (?:theo|quy|định)…$/u);
  assert.deepEqual(cell.segments.filter(({ changed }) => changed), [changed(value)]);
}
const revisions = createResolver(report([
  token("delete", "Cũ "), token("insert", "Mới "), ...edit, equal(" lần"),
]));
const independent = revisions({
  ...kpi, original_text: "4", modified_text: "10", tokens: edit,
  char_offset_original: 3, char_offset_modified: 4,
  context_before: "Cũ ", context_after: " lần",
});
assert.equal(content(independent.original), "Cũ 4 lần");
assert.equal(content(independent.modified), "Mới 10 lần");

const added = build({ change_type: "insert", original_text: "", modified_text: "mỗi tháng ",
  context_before: "Kiểm tra ", context_after: "theo lịch." });
assert.equal(content(added.original), "Kiểm tra theo lịch.");
assert.equal(content(added.modified), "mỗi tháng ");
assert.equal(added.modified.excerptOnly, true);
const removed = build({ change_type: "delete", original_text: "mỗi tháng ", modified_text: "",
  context_before: "Kiểm tra ", context_after: "theo lịch." });
assert.equal(content(removed.modified), "—");
const wrongSlot = revisions({
  ...kpi, original_text: "4", modified_text: "10", tokens: edit,
  char_offset_original: 3, char_offset_modified: 3,
  context_before: "Cũ ", context_after: " lần",
});
assert.equal(content(wrongSlot.original), "Cũ 4 lần");
assert.equal(content(wrongSlot.modified), "10");
const modifiedOnly = revisions({
  ...kpi, original_text: "4", modified_text: "10", tokens: edit,
  char_offset_original: 2, char_offset_modified: 4,
  context_before: "Chỉ có trong File 1 ",
});
assert.equal(content(modifiedOnly.modified), "Mới 10 lần");
assert.equal(modifiedOnly.kpi, null);
assert.deepEqual(added.modified.segments.filter(({ changed }) => changed), [changed("mỗi tháng ")]);
""")


def test_numeric_clusters_and_criterion_codes_from_both_source_streams() -> None:
    run_js(r"""
const label = "1.2\tYêu cầu nhân sự: ";
const cluster = [...edits, equal("0%, tối đa "), token("delete", "4"), token("insert", "10")];
const pair = createResolver(report([equal(label), ...cluster, equal(" lượt/tháng")]))({
  ...kpi, char_offset_original: label.length, char_offset_modified: label.length,
  original_text: "20%, tối đa 4", modified_text: "30%, tối đa 10", tokens: cluster,
}, true);
assert.equal(pair.label, "1.2");
assert.deepEqual(pair.facts.map(({ a, b }) => [a, b]), [["20%", "30%"], ["4", "10"]]);
assert.deepEqual(build({ ...kpi, context_after: "0%" }).facts, []);
""")


def test_kpi_row_scans_long_ambiguous_whitespace_and_keeps_delimited_amounts() -> None:
    run_js(r"""
const verify = (label, tail) => createKpiResolver(report([equal(label), ...edits, equal(tail)]))({
  ...kpi, char_offset_original: label.length, char_offset_modified: label.length,
});
for (const label of ["Nhóm A\t", "Nhóm A  ", "| Nhóm A | ", "A. Hiện diện "]) {
  const result = verify(label, " 000,50\u202fđồng |");
  assert.ok(result);
  assert.deepEqual(result.modified, [changed("3"), plain(" 000,50\u202fđồng")]);
}
for (let i = 0; i < 250; i++) {
  assert.equal(verify(" ".repeat(100) + "Nhóm A" + " ".repeat(180) + ": " + " ".repeat(160),
    "0%" + " ".repeat(40) + "X"), null);
  assert.equal(verify("A. " + "a ".repeat(190), "0% | 50%"), null);
}
""")
