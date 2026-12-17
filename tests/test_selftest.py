"""Verify selftest with synthetic PDFs and real comparison evidence."""

import json
import subprocess
import sys
from dataclasses import replace

import pymupdf
import pytest

from conftest import _register_page_font
import pdf_checker.cli as cli_module
from pdf_checker.cli import main
from pdf_checker.models import RiskLevel
from pdf_checker.selftest import MutationScore, SelftestResult, format_status_label, score_mutations
from pdf_checker.selftest_mutations import generate_mutations
from pdf_checker.service import ComparisonService


@pytest.fixture
def samples(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setenv("TEMP", str(scratch))
    monkeypatch.setenv("TMP", str(scratch))
    return tmp_path, scratch


def _pdf(path, *lines):
    with pymupdf.open() as doc:
        for line in lines:
            page = doc.new_page(width=360, height=240)
            page.insert_text((36, 85), line)
        doc.save(path)
    return path


def _module_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "pdf_checker", "selftest", *map(str, args)],
        capture_output=True, encoding="utf-8", timeout=45,
    )


def test_module_cli_reports_real_detections_in_vietnamese_and_json(samples):
    root, scratch = samples
    path = _pdf(root / "source.pdf", "Supplier không giao hang")
    original = path.read_bytes()

    terminal = _module_cli(path)
    assert terminal.returncode == 0, terminal.stderr
    assert "Đột biến" in terminal.stdout
    assert "Tỷ lệ phát hiện" in terminal.stdout
    assert "Bắt được" in terminal.stdout
    assert terminal.stderr == ""

    first = _module_cli(path, "--output-json")
    second = _module_cli(path, "--seed", 0, "--output-json")
    assert first.returncode == second.returncode == 0, (first.stderr, second.stderr)
    assert first.stderr == second.stderr == ""
    payload = json.loads(first.stdout)
    assert payload == json.loads(second.stdout)
    assert set(payload) == {"seed", "mutations", "applied", "detected", "missed", "skipped", "detection_rate"}
    assert payload["seed"] == 0
    assert payload["applied"] == payload["detected"] == 3
    assert payload["missed"] == 0
    assert payload["skipped"] == 4
    assert payload["detection_rate"] == 1
    assert {item["kind"] for item in payload["mutations"] if item["status"] == "detected"} == {
        "negation", "white_text", "tiny_text",
    }
    assert not list(scratch.iterdir())
    assert set(root.iterdir()) == {path, scratch}
    assert path.read_bytes() == original


def test_scores_real_report_and_rejects_missing_or_wrong_evidence(tmp_path):
    path = _pdf(tmp_path / "contract.pdf", "Supplier không giao hang")
    original = path.read_bytes()
    variant = generate_mutations(original, seed=13)
    service = ComparisonService()
    report = service.compare_bytes(original, variant.pdf_bytes, ocr_mode="off", visual_scope="none")
    matching = score_mutations(variant.mutations, report)
    assert matching.detected == 3

    change = next(item for item in report.changes if "NEGATION_FLIP" in item.risk_codes)
    wrong_page = change.model_copy(update={"page_modified": 2})
    wrong_offset = change.model_copy(update={"char_offset_original": change.char_offset_original + 1})
    wrong_risk = change.model_copy(update={"risk_level": RiskLevel.HIGH})
    unrelated = service.compare_bytes(original, original, ocr_mode="off", visual_scope="none")
    for invalid in (wrong_page, wrong_offset, wrong_risk):
        altered = report.model_copy(update={"changes": [invalid]})
        result = score_mutations(variant.mutations, altered)
        assert result.missed == 1
        assert result.detection_rate == pytest.approx(2 / 3)
    assert score_mutations(variant.mutations, unrelated).missed == 3


def test_glyph_replacement_requires_matching_context_and_consumes_finding_once(tmp_path):
    original = _pdf(tmp_path / "original.pdf", "Amount: 172.113.984 VND for services")
    generated = generate_mutations(original.read_bytes(), seed=13)
    money = next(mutation for mutation in generated.mutations if mutation.kind == "money")
    # Write the actual edited sentence as one text run so the extractor preserves its order.
    modified = _pdf(tmp_path / "modified.pdf", money.context_after)
    report = ComparisonService().compare_files(original, modified, ocr_mode="off", visual_scope="none")
    repeated = replace(money, id="repeat")
    wrong_context = replace(
        money, context_before=money.context_before.replace("services", "supplies"),
        context_after=money.context_after.replace("services", "supplies"),
    )

    result = score_mutations((money, repeated), report)
    assert [item.status for item in result.mutations] == ["detected", "missed"]
    assert score_mutations((wrong_context,), report).missed == 1


def test_cli_returns_zero_for_spliced_glyph_and_one_for_missed_mutation(samples, monkeypatch, capsys):
    root, scratch = samples
    path = _pdf(root / "source.pdf", "Amount: 172.113.984 VND for services")
    # Baseline glyph splice now detects all applied mutations via real compare.
    detected_run = _module_cli(path, "--seed", 13, "--output-json")
    assert detected_run.returncode == 0, detected_run.stderr
    detected_payload = json.loads(detected_run.stdout)
    assert detected_payload["applied"] == detected_payload["detected"] == 3
    assert detected_payload["missed"] == 0
    assert not list(scratch.iterdir())

    # CLI exit-code mapping returns 1 when any applied mutation is missed.
    generated = generate_mutations(path.read_bytes(), seed=13)
    money = next(item for item in generated.mutations if item.kind == "money")
    negation = next(item for item in generated.mutations if item.kind == "negation")
    missed_result = SelftestResult(
        seed=13,
        mutations=(
            MutationScore(money, finding_id=None),
            MutationScore(negation, finding_id=None),
        ),
    )
    monkeypatch.setattr(cli_module, "run_selftest", lambda *_args, **_kwargs: missed_result)

    assert main(["selftest", str(path), "--seed", "13", "--output-json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] == 1
    assert payload["detected"] == 0
    assert payload["missed"] == 1
    assert payload["detection_rate"] == 0.0

    assert main(["selftest", str(path), "--seed", "13"]) == 1
    table_output = capsys.readouterr().out
    assert "Bỏ sót" in table_output
    assert "0/1 (0.00%)" in table_output


def test_scores_mismatched_risk_code_when_severity_meets_expectation_and_rejects_lower_risk(tmp_path):
    path = tmp_path / "uq.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=240)
        font = _register_page_font(page)
        page.insert_text(
            (36, 85),
            "Giấy ủy quyền số 08/2026/UQ/ĐVT ngày 05/12/2026, Tài khoản: 1014275383 Ngân hàng VCB",
            fontname=font,
            fontsize=11,
        )
        doc.save(path)

    original = path.read_bytes()
    generated = generate_mutations(original, seed=0)
    date_mutation = next(item for item in generated.mutations if item.kind == "date")
    assert date_mutation.skip_reason is None

    report = ComparisonService().compare_bytes(original, generated.pdf_bytes, ocr_mode="off", visual_scope="none")
    result = score_mutations((date_mutation,), report, seed=0)
    assert result.detected == 1
    assert result.missed == 0

    score = result.mutations[0]
    assert score.status == "detected"
    assert score.code_mismatch is True
    assert score.matched_codes == ("PARTY_OR_BANK_CHANGED",)
    assert format_status_label(score) == "Bắt được (mã khác: PARTY_OR_BANK_CHANGED)"
    payload = result.to_dict()
    assert payload["mutations"][0]["status"] == "detected"
    assert payload["mutations"][0]["code_mismatch"] is True
    assert payload["mutations"][0]["matched_codes"] == ["PARTY_OR_BANK_CHANGED"]

    matched_change = next(item for item in report.changes if item.id == score.finding_id)
    lower_risk_change = matched_change.model_copy(
        update={"risk_level": RiskLevel.MEDIUM, "risk_codes": ["TEXT_CONTENT_CHANGED"]},
    )
    lower_report = report.model_copy(update={"changes": [lower_risk_change]})
    lower_result = score_mutations((date_mutation,), lower_report, seed=0)
    assert lower_result.missed == 1
    assert lower_result.mutations[0].status == "missed"
    assert lower_result.mutations[0].code_mismatch is False
    assert format_status_label(lower_result.mutations[0]) == "Bỏ sót"


def test_no_applicable_mutations(samples, capsys):
    root, scratch = samples
    path = root / "small.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=25, height=25)
        doc.save(path)

    assert main(["selftest", str(path)]) == 0
    output = capsys.readouterr()
    assert "Không có đột biến áp dụng được" in output.out
    assert "không xác định" in output.out
    assert output.err == ""
    assert main(["selftest", str(path), "--output-json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] == 0 and payload["skipped"] == 7
    assert payload["detection_rate"] is None
    assert not list(scratch.iterdir())


def test_corrupt_pdf_returns_two_and_cleans_temp(samples):
    root, scratch = samples
    path = root / "broken.pdf"
    path.write_bytes(b"%PDF-1.7\ninvalid")
    result = _module_cli(path, "--output-json")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "CORRUPT_PDF" in result.stderr
    assert not list(scratch.iterdir())
    assert set(root.iterdir()) == {path, scratch}
