"""Batch pipeline: extract -> decide -> ledger, with full audit trail."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .extractor import DeterministicExtractor
from .ledger import PayoutLedger
from .rules import RuleEngine, flag_copies


def _load(data_dir: Path, name: str):
    return json.loads((data_dir / name).read_text(encoding="utf-8"))


def run_pipeline(data_dir: Path, decisions_path: Path,
                 ledger_path: Path) -> dict:
    if decisions_path.resolve() == ledger_path.resolve():
        raise ValueError("Decisions and ledger need separate output paths")
    vendors = _load(data_dir, "vendors.json")
    pos = _load(data_dir, "purchase_orders.json")
    past = _load(data_dir, "past_payouts.json")

    extractor = DeterministicExtractor(vendors)
    engine = RuleEngine(vendors, pos, past)
    ledger = PayoutLedger(ledger_path)

    vendors_by_id = {v["vendor_id"]: v for v in vendors}
    # Hidden files are never invoices (macOS drops .DS_Store in folders).
    incoming = sorted(p for p in (data_dir / "incoming").iterdir()
                      if not p.is_dir() and not p.name.startswith("."))
    decisions: list[dict] = []
    seen_in_batch: set[str] = set()
    copies: dict[str, list[dict]] = {}  # invoice key -> its decisions
    new_payouts = 0

    for path in incoming:
        sha256 = None
        try:
            raw = path.read_bytes()
            sha256 = hashlib.sha256(raw).hexdigest()
            invoices = extractor.extract(path, raw)
        except Exception as exc:
            decisions.append(_audit(path, sha256, {"source_file": path.name},
                                    _failure("extraction", exc), extractor.model_name))
            continue

        for inv in invoices:
            try:
                result = engine.decide(inv, seen_in_batch, ledger.entries,
                                       sha256)
                entry = _audit(path, sha256, inv.to_dict(), result,
                               extractor.model_name)
                key = result.get("invoice_key")
                if result["decision"] == "AUTO_APPROVE":
                    vendor = vendors_by_id[result["vendor_id"]]
                    added = ledger.add({
                        "idempotency_key": key,
                        "vendor_id": vendor["vendor_id"],
                        "vendor_name": vendor["name"],
                        "invoice_number": inv.invoice_number,
                        "po_number": inv.po_number,
                        "po_quantities": result["po_quantities"],
                        "amount": inv.grand_total,
                        "currency": inv.currency,
                        # The account on file, never the one on the invoice.
                        "bank_account": vendor["bank_account"],
                        "ifsc": vendor["ifsc"],
                        "source_file": path.name,
                        "source_sha256": sha256,
                        "queued_at": datetime.now(timezone.utc).isoformat(),
                    })
                    entry["idempotency_key"] = key
                    entry["ledger_action"] = "queued" if added else \
                        "already_in_ledger_no_duplicate"
                    new_payouts += int(added)
                decisions.append(entry)
                if key:
                    copies.setdefault(key, []).append(entry)
            except Exception as exc:
                decisions.append(_audit(path, sha256, inv.to_dict(),
                                        _failure("processing", exc), extractor.model_name))

    for rows in copies.values():
        flag_copies(rows)
    ledger.save()
    counts = Counter(d["decision"] for d in decisions)
    summary = {
        "total_documents": len(incoming),
        "total_decisions": len(decisions),
        "counts": dict(counts),
        "ledger_entries": len(ledger.entries),
        "ledger_total_amount": ledger.total_amount,
        "new_payouts_this_run": new_payouts,
    }
    decisions_path.parent.mkdir(parents=True, exist_ok=True)
    decisions_path.write_text(json.dumps(
        {"summary": summary, "decisions": decisions}, indent=2) + "\n",
        encoding="utf-8")
    return summary


def _failure(stage: str, exc: Exception) -> dict:
    reason = f"{stage.upper()}_ERROR"
    return {
        "decision": "ESCALATE_TO_HUMAN",
        "reason_codes": [reason],
        "vendor_id": None,
        "rule_checks": [{"rule": stage, "status": "fail",
                         "evidence": f"{type(exc).__name__}: {exc}",
                         "reason_code": reason}],
    }


def _audit(path: Path, sha256: str | None, extracted: dict, result: dict,
           model: str) -> dict:
    return {
        "source_file": path.name,
        "source_sha256": sha256,
        "decision": result["decision"],
        "reason_codes": result["reason_codes"],
        "vendor_id": result["vendor_id"],
        "extracted_fields": extracted,
        "rule_checks": result["rule_checks"],
        "model_used": model,
        "decided_at": datetime.now(timezone.utc).isoformat(),
    }
