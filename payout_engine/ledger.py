"""Idempotent payout ledger.

Single-writer JSON file keyed by vendor and invoice number. Validate a
previous run before appending, then replace the file atomically.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from decimal import Decimal
from pathlib import Path

from .rules import AUTO_APPROVE_CAP, invoice_key


class PayoutLedger:
    def __init__(self, path: Path):
        self.path = path
        self.entries: list[dict] = []
        self._keys: set[str] = set()
        if not path.exists() and not path.is_symlink():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.entries = payload["payouts"]
            if not isinstance(self.entries, list):
                raise ValueError("Invalid payout list")
            for entry in self.entries:
                key = invoice_key(entry["vendor_id"], entry["invoice_number"])
                if "po_quantities" in entry:
                    quantities = entry["po_quantities"]
                    if not quantities or not isinstance(quantities, dict) or any(
                            not sku or type(qty) not in (int, float)
                            or not math.isfinite(qty) or qty <= 0
                            for sku, qty in quantities.items()):
                        raise ValueError("Invalid PO quantities")
                if (key != entry["idempotency_key"] or key in self._keys
                        or not entry["po_number"] or entry["currency"] != "INR"
                        or type(entry["amount"]) not in (float, int)
                        or not 0 < entry["amount"] <= AUTO_APPROVE_CAP):
                    raise ValueError("Invalid or duplicate payout")
                self._keys.add(key)
            if (payload["count"] != len(self.entries)
                    or payload["total_amount"] != self.total_amount):
                raise ValueError("Inconsistent ledger summary")
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
            raise RuntimeError(
                f"{path} is empty or damaged; refusing to run, because "
                f"starting a new ledger could pay invoices twice. "
                f"Restore it from a backup.") from exc

    @property
    def total_amount(self) -> float:
        return float(sum(Decimal(str(e["amount"])) for e in self.entries))

    def add(self, entry: dict) -> bool:
        """Add entry if its idempotency key is new. Returns True if added."""
        key = entry["idempotency_key"]
        if key in self._keys:
            return False
        self.entries.append(entry)
        self._keys.add(key)
        return True

    def save(self) -> None:
        payload = {"payouts": self.entries,
                   "count": len(self.entries),
                   "total_amount": self.total_amount}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
