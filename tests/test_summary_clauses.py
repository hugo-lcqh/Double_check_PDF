"""Exercise clause headings from the report and legacy location fallbacks."""

import json
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "src/pdf_checker/static/summary-clauses.js"
RUN_CLAUSES = """
const fs = require("node:fs");
const vm = require("node:vm");
const context = vm.createContext({ cases: JSON.parse(fs.readFileSync(0, "utf8")) });
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
process.stdout.write(JSON.stringify(vm.runInContext("cases.map(resolveSummaryClause)", context)));
"""


def resolve(*cases):
    result = subprocess.run(
        ["node", "-e", RUN_CLAUSES, str(SCRIPT)], input=json.dumps(cases), encoding="utf-8",
        capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_backend_heading_groups_across_pages_and_formats_article_number() -> None:
    heading = "3.1.2. Unless otherwise agreed…"
    a, b, c, repeated = resolve(
        {"clause_heading": heading, "clause_anchor": "original:17:0", "page_original": 17, "page_modified": 18},
        {"clause_heading": heading, "clause_anchor": "original:17:0", "page_original": 18, "page_modified": 19},
        {"clause_heading": "ARTICLE 3.1.2: Another heading", "clause_anchor": "original:17:0"},
        {"clause_heading": heading, "clause_anchor": "original:17:300", "page_original": 17, "page_modified": 18},
    )
    assert a["key"] == b["key"] != c["key"]
    assert repeated["key"] != a["key"]
    assert a["label"] == b["label"] == "Điều 3.1.2 — Unless otherwise agreed…"
    assert c["label"] == "Điều 3.1.2 — Another heading"
    assert b["location"] == "Trang File 1: 18 · File 2: 19"


def test_kpi_heading_and_untrusted_display_text() -> None:
    heading = "PHỤ LỤC B1. BẢNG TIÊU CHÍ <img>\u202e…"
    a, b = resolve(
        {"clause_heading": heading, "change_type": "page_added"},
        {"clause_heading": "Điều IV", "change_type": "insert"},
    )
    assert a["kpi"] is True
    assert a["label"] == heading
    assert b["label"] == "Điều IV"
    assert b["kpi"] is False


def test_absent_headings_fall_back_to_document_location() -> None:
    cases = [
        {"page_original": 18, "page_modified": 18, "context_before": "Điều 2: Header\n"},
        {"page_original": 18, "page_modified": 18, "clause_heading": " "},
        {"page_original": None, "page_modified": None, "clause_heading": None},
        {"page_original": None, "page_modified": 10, "change_type": "page_added"},
        {"page_original": 4, "page_modified": 5, "change_type": "moved", "char_offset_original": 0},
    ]
    result = resolve(*cases)
    assert result[0]["key"] == result[1]["key"]
    assert [item["label"] for item in result] == [
        "Trang 18", "Trang 18", "Văn bản Word", "Trang File 2: 10", "File 1: trang 4 (vị trí 1) → File 2: trang 5",
    ]


def test_legacy_heading_fallback_uses_both_pages() -> None:
    a, b, c = resolve(*(
        {"clause_heading": "Điều 3", "page_original": original, "page_modified": modified}
        for original, modified in [(4, 4), (4, 4), (4, 5)]
    ))
    assert a["key"] == b["key"] != c["key"]
