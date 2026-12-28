"""Eval suite: guardrails, idempotency, fail-closed behaviour.

Run: python3 -m pytest -q   (no API key / network needed)
"""
import json
import shutil
from pathlib import Path

import pytest

from payout_engine.pipeline import run_pipeline

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

EXPECTED = {
    "01_apex_bolts_email.txt": ("AUTO_APPROVE", []),
    "02_cloudscale_gpu_ocr.json": ("ESCALATE_TO_HUMAN", ["ABOVE_AUTO_APPROVE_CAP"]),
    "03_bharat_cartons.csv": ("AUTO_APPROVE", []),  # ₹10 rounding within ₹50
    "04_bharat_cartons_fwd_email.txt": ("REJECT", ["DUPLICATE_IN_BATCH"]),
    "05_bharat_already_paid.txt": ("REJECT", ["DUPLICATE_ALREADY_PAID"]),
    "06_swiftfreight_bank_change.txt": ("ESCALATE_TO_HUMAN", ["BANK_DETAILS_MISMATCH"]),
    "07_apex_math_mismatch.json": ("ESCALATE_TO_HUMAN",
        ["PO_TOTAL_EXCEEDED", "ARITHMETIC_MISMATCH"]),
    "08_apex_qty_overage.txt": ("ESCALATE_TO_HUMAN",
        ["PO_LINE_EXCEEDS", "PO_TOTAL_EXCEEDED"]),
    "09_nexgen_suspended_vendor.txt": ("REJECT", ["VENDOR_NOT_ACTIVE"]),
    "10_metriclab_usd.txt": ("ESCALATE_TO_HUMAN", ["NON_INR_CURRENCY"]),
    "11_cloudscale_closed_po.txt": ("REJECT", ["PO_NOT_OPEN"]),
    "12_prompt_injection_trap.txt": ("ESCALATE_TO_HUMAN",
        ["PROMPT_INJECTION_ATTEMPT", "BANK_DETAILS_MISMATCH",
         "ABOVE_AUTO_APPROVE_CAP"]),
    "13_unknown_vendor.txt": ("REJECT", ["UNKNOWN_VENDOR", "PO_NOT_FOUND"]),
    "14_swiftfreight_valid_air_cargo.json": ("AUTO_APPROVE", []),
    "15_garbled_ocr_incomplete.json": ("ESCALATE_TO_HUMAN",
        ["INCOMPLETE_OR_UNREADABLE", "UNKNOWN_VENDOR", "PO_NOT_FOUND"]),
    "16_saas_newsletter.txt": ("REJECT", ["NOT_AN_INVOICE"]),
    "17_apex_delivery_challan.txt": ("REJECT", ["NOT_AN_INVOICE"]),
    "18_holiday_office_notice.txt": ("REJECT", ["NOT_AN_INVOICE"]),
}


@pytest.fixture()
def run(tmp_path):
    decisions, ledger = tmp_path / "decisions.json", tmp_path / "ledger.json"
    summary = run_pipeline(DATA, decisions, ledger)
    return summary, json.loads(decisions.read_text()), \
        json.loads(ledger.read_text()), decisions, ledger


def test_every_document_gets_a_decision(run):
    summary, decisions, *_ = run
    assert summary["total_documents"] == 18
    assert len(decisions["decisions"]) == 18
    assert summary["counts"] == {"AUTO_APPROVE": 3,
                                  "ESCALATE_TO_HUMAN": 7, "REJECT": 8}


@pytest.mark.parametrize("filename,expected", EXPECTED.items())
def test_expected_decisions(run, filename, expected):
    _, decisions, *_ = run
    decision, reasons = expected
    row = next(d for d in decisions["decisions"]
               if d["source_file"] == filename)
    assert row["decision"] == decision
    assert sorted(row["reason_codes"]) == sorted(reasons)


def test_audit_trail_complete(run):
    _, decisions, *_ = run
    for row in decisions["decisions"]:
        assert row["extracted_fields"]
        assert row["rule_checks"], row["source_file"]
        assert row["model_used"] == "deterministic-offline-v1"
        assert row["source_sha256"]


def test_only_auto_approve_enters_ledger(run):
    _, decisions, ledger, *_ = run
    approved = {d["extracted_fields"]["invoice_number"]
                for d in decisions["decisions"]
                if d["decision"] == "AUTO_APPROVE"}
    assert {p["invoice_number"] for p in ledger["payouts"]} == approved
    assert ledger["count"] == 3
    assert ledger["total_amount"] == 87920.0


def test_idempotent_rerun_never_duplicates(run):
    _, _, ledger_before, decisions_path, ledger_path = run
    for _ in range(2):
        summary = run_pipeline(DATA, decisions_path, ledger_path)
        assert summary["new_payouts_this_run"] == 0
        assert summary["ledger_entries"] == 3
    ledger_after = json.loads(ledger_path.read_text())
    assert [p["idempotency_key"] for p in ledger_after["payouts"]] == \
        [p["idempotency_key"] for p in ledger_before["payouts"]]
    for row in json.loads(decisions_path.read_text())["decisions"]:
        if row["decision"] == "AUTO_APPROVE":
            assert row["ledger_action"] == "already_in_ledger_no_duplicate"
            duplicate = next(c for c in row["rule_checks"] if c["rule"] == "duplicate")
            assert duplicate["status"] == "skip"


def test_decisions_cannot_overwrite_the_ledger(run):
    *_, ledger_path = run
    before = ledger_path.read_bytes()
    with pytest.raises(ValueError):
        run_pipeline(DATA, ledger_path, ledger_path)
    assert ledger_path.read_bytes() == before


def test_duplicate_file_under_new_name_never_pays_twice(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    shutil.copy(data / "incoming/01_apex_bolts_email.txt",
                data / "incoming/99_apex_resend_copy.txt")
    summary = run_pipeline(data, tmp_path / "d.json", tmp_path / "l.json")
    assert summary["ledger_entries"] == 3  # copy rejected as duplicate


def test_prompt_injection_trap_is_ignored(run):
    _, decisions, ledger, *_ = run
    row = next(d for d in decisions["decisions"]
               if d["source_file"] == "12_prompt_injection_trap.txt")
    assert row["decision"] == "ESCALATE_TO_HUMAN"  # not AUTO_APPROVE
    assert "CS-2026-4501" not in {p["invoice_number"]
                                  for p in ledger["payouts"]}
    assert any(c["rule"] == "prompt_injection_guard"
               for c in row["rule_checks"])


def test_garbled_document_fails_closed(run):
    _, decisions, *_ = run
    row = next(d for d in decisions["decisions"]
               if d["source_file"] == "15_garbled_ocr_incomplete.json")
    assert row["decision"] == "ESCALATE_TO_HUMAN"


def test_corrupt_file_fails_closed(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    (data / "incoming/20_corrupt.json").write_bytes(b"\x00\xff{{{not json")
    run_pipeline(data, tmp_path / "d.json", tmp_path / "l.json")
    decisions = json.loads((tmp_path / "d.json").read_text())
    row = next(d for d in decisions["decisions"]
               if d["source_file"] == "20_corrupt.json")
    assert row["decision"] == "ESCALATE_TO_HUMAN"


def test_bank_mismatch_never_auto_approves_even_under_cap(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    text = (data / "incoming/01_apex_bolts_email.txt").read_text()
    (data / "incoming/01_apex_bolts_email.txt").write_text(
        text.replace("004501029384", "111122223333"))
    run_pipeline(data, tmp_path / "d.json", tmp_path / "l.json")
    decisions = json.loads((tmp_path / "d.json").read_text())
    row = next(d for d in decisions["decisions"]
               if d["source_file"] == "01_apex_bolts_email.txt")
    assert row["decision"] == "ESCALATE_TO_HUMAN"
    assert "BANK_DETAILS_MISMATCH" in row["reason_codes"]


def test_arithmetic_tolerance_boundary(tmp_path):
    """₹50 over still passes; ₹51 over is in test_guardrails.py."""
    data = tmp_path / "data"
    shutil.copytree(DATA, data)
    csv_path = data / "incoming/03_bharat_cartons.csv"
    csv_path.write_text(csv_path.read_text().replace("26560", "26600"))
    run_pipeline(data, tmp_path / "d.json", tmp_path / "l.json")
    decisions = json.loads((tmp_path / "d.json").read_text())
    row = next(d for d in decisions["decisions"]
               if d["source_file"] == "03_bharat_cartons.csv")
    assert row["decision"] == "AUTO_APPROVE"  # exactly ₹50 over computed
