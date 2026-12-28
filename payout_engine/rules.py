"""Deterministic payout policy with evidence for each applicable check."""
from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal

from .extractor import ExtractedInvoice, LineItem, _company, _norm

TOLERANCE = 50            # ₹ rounding tolerance on totals only
AUTO_APPROVE_CAP = 50_000.0


def invoice_key(vendor: str, invoice_number: str) -> str:
    """What makes two documents the same invoice.

    The one definition shared by the batch check, past payouts and the
    ledger. Amount, PO, filename and punctuation are left out on purpose:
    a resend with a different total is still the same invoice. So is
    BP-2026-519 for BP-2026-0519.
    """
    number = re.sub(r"^([A-Z]*(?:20\d\d)?)0+(?=\d)", r"\1",
                    _norm(invoice_number))
    return f"{vendor}|{number}"


def _payout_key(payout: dict) -> str:
    return invoice_key(payout["vendor_id"], payout["invoice_number"])


def flag_copies(rows: list[dict]) -> None:
    """Rule 5 for the copies of one invoice that were not paid.

    ``rows`` are this batch's decisions about it, in order. Each one names the
    others, so that two reviewers cannot both release it. A copy that reads
    the same as an earlier one is rejected. One that differs stays with the
    human, because the genuine invoice may be the one that came second.
    """
    paid = [r["source_file"] for r in rows if r["decision"] == "AUTO_APPROVE"]
    contents = [{**r["extracted_fields"], "source_file": None} for r in rows]
    for i, row in enumerate(rows):
        others = ", ".join(r["source_file"] for r in rows if r is not row)
        if not others or row["decision"] == "AUTO_APPROVE" or any(
                code.startswith("DUPLICATE_") for code in row["reason_codes"]):
            continue
        advice = f"{paid[0]} was approved, do not pay this one as well" \
            if paid else "Release one of them at most"
        check = next(c for c in row["rule_checks"] if c["rule"] == "duplicate")
        check.update(status="fail", reason_code="DUPLICATE_IN_BATCH",
                     evidence=f"Same vendor+invoice as {others}. {advice}")
        row["reason_codes"].insert(0, "DUPLICATE_IN_BATCH")
        if contents[i] in contents[:i]:
            row["decision"] = "REJECT"


class RuleEngine:
    def __init__(self, vendors: list[dict], purchase_orders: list[dict],
                 past_payouts: list[dict]):
        self.vendors = vendors
        self.pos = {p["po_number"]: p for p in purchase_orders}
        self.past = past_payouts

    def match_vendor(self, inv: ExtractedInvoice) -> dict | None:
        """By name; a GSTIN only identifies the vendor if the name did not."""
        by_name = [v for v in self.vendors if inv.vendor_name
                   and _company(v["name"]) == _company(inv.vendor_name)]
        by_gstin = [v for v in self.vendors if v.get("gstin") in inv.gstins]
        return next(iter(by_name + by_gstin), None)

    def decide(self, inv: ExtractedInvoice, seen_in_batch: set[str],
               queued: list[dict] = (), source_sha256: str | None = None
               ) -> dict:
        """Judge one invoice.

        ``queued`` is the payout ledger so far. It counts towards what is
        already billed on a PO and catches invoices paid in earlier runs.
        ``source_sha256`` tells a rerun of the same file from a resend.
        """
        checks: list[dict] = []
        reject: list[str] = []
        escalate: list[str] = []

        def check(name: str, status: str, evidence: str,
                  reason: str | None = None, severity: str | None = None):
            checks.append({"rule": name, "status": status,
                           "evidence": evidence,
                           **({"reason_code": reason} if reason else {})})
            if status == "fail" and reason:
                (reject if severity == "reject" else escalate).append(reason)

        # 0. The document itself -------------------------------------------
        if inv.injection_attempt:
            check("prompt_injection_guard", "fail",
                  "Document contains instruction-like text. It was not "
                  "obeyed, but a human should see who sent it",
                  "PROMPT_INJECTION_ATTEMPT", "escalate")
        else:
            check("prompt_injection_guard", "pass",
                  "No instruction-like text found")
        if inv.document_type == "not_invoice":
            check("document_type", "fail",
                  "Document is not a payable tax invoice",
                  "NOT_AN_INVOICE", "reject")
            return self._result(inv, None, checks, reject, escalate)
        if inv.document_type == "not_payable":
            check("document_type", "fail",
                  "Document contains a non-payable or cancellation notice",
                  "NOT_A_TAX_INVOICE", "escalate")
        vendor = self.match_vendor(inv)
        missing = inv.missing_required
        if vendor and inv.vendor_name \
                and _company(vendor["name"]) != _company(inv.vendor_name):
            missing.append("vendor name conflicts with GSTIN")
        incomplete = inv.document_type == "unreadable" or bool(missing)
        if incomplete:
            check("completeness", "fail",
                  f"Missing, unreadable or contradictory: "
                  f"{', '.join(missing) or 'unreadable document'}",
                  "INCOMPLETE_OR_UNREADABLE", "escalate")
        else:
            check("completeness", "pass", "All required fields extracted")

        # 1. Vendor validity ----------------------------------------------
        if vendor is None:
            # If the document is incomplete/unreadable we cannot reliably
            # say the vendor is unknown — fail closed to a human instead.
            check("vendor_exists", "fail",
                  f"Vendor '{inv.vendor_name}' not in trusted ERP records",
                  "UNKNOWN_VENDOR",
                  "escalate" if incomplete else "reject")
        elif vendor["status"] != "active":
            check("vendor_active", "fail",
                  f"Vendor {vendor['vendor_id']} status={vendor['status']}",
                  "VENDOR_NOT_ACTIVE", "reject")
        else:
            check("vendor_active", "pass",
                  f"{vendor['vendor_id']} {vendor['name']} active")

        # An invoice lists the buyer's GSTIN too, so look for the vendor's.
        if vendor and vendor.get("gstin") and inv.gstins:
            if vendor["gstin"] in inv.gstins:
                check("gstin_match", "pass", "GSTIN matches trusted record")
            else:
                check("gstin_match", "fail",
                      f"Invoice GSTIN {', '.join(inv.gstins)} != trusted "
                      f"{vendor['gstin']}",
                      "GSTIN_MISMATCH", "escalate")

        # 5. Duplicates ----------------------------------------------------
        paid = {_payout_key(p): p for p in (*queued, *self.past)}
        key = invoice_key(vendor["vendor_id"] if vendor
                          else _norm(inv.vendor_name), inv.invoice_number) \
            if inv.invoice_number else None
        prior = paid.get(key)
        if key in seen_in_batch and prior:
            check("duplicate", "fail",
                  f"Same vendor+invoice already approved in this batch: {key}",
                  "DUPLICATE_IN_BATCH", "reject")
        elif prior and source_sha256 and prior.get("source_sha256") == source_sha256:
            check("duplicate", "skip", f"Exact replay of {key} already in ledger")
            seen_in_batch.add(key)
        elif prior:
            check("duplicate", "fail",
                  f"Already paid as "
                  f"{prior.get('payout_id') or prior.get('source_file')} "
                  f"({prior['amount']} {prior['currency']})",
                  "DUPLICATE_ALREADY_PAID", "reject")
        elif key in seen_in_batch:
            check("duplicate", "skip", f"Earlier copy of {key} was not queued",
                  "DUPLICATE_IN_BATCH")
        elif key:
            check("duplicate", "pass", "No payout found for this invoice")
            seen_in_batch.add(key)
        else:
            check("duplicate", "skip", "No reliable invoice number")

        # 2. Bank integrity --------------------------------------------------
        if vendor is None:
            check("bank_integrity", "skip", "No trusted vendor record")
        else:
            trusted = f"{vendor['bank_account']}/{vendor['ifsc']}"
            wrong = [a for a in inv.bank_accounts
                     if _norm(a) != _norm(vendor["bank_account"])] + \
                    [i for i in inv.ifscs if _norm(i) != _norm(vendor["ifsc"])]
            if wrong:
                check("bank_integrity", "fail",
                      f"Invoice lists {', '.join(wrong)}; trusted record is "
                      f"{trusted}",
                      "BANK_DETAILS_MISMATCH", "escalate")
            elif not (inv.bank_accounts and inv.ifscs):
                check("bank_integrity", "fail",
                      "Account number or IFSC missing or unreadable",
                      "BANK_DETAILS_MISSING", "escalate")
            else:
                check("bank_integrity", "pass",
                      f"Account and IFSC match trusted record {trusted}")

        # 3. PO matching -----------------------------------------------------
        po = self.pos.get(inv.po_number or "")
        if po is None:
            check("po_exists", "fail",
                  f"PO {inv.po_number} not in purchase_orders.json",
                  "PO_NOT_FOUND",
                  "reject" if vendor and not incomplete else "escalate")
        else:
            if vendor and po["vendor_id"] != vendor["vendor_id"]:
                check("po_vendor_match", "fail",
                      f"PO belongs to {po['vendor_id']}, invoice vendor "
                      f"{vendor['vendor_id']}",
                      "PO_VENDOR_MISMATCH", "escalate")
            elif vendor:
                check("po_vendor_match", "pass", "PO belongs to vendor")
            if po["status"] not in ("open", "partially_billed"):
                check("po_status", "fail", f"PO status={po['status']}",
                      "PO_NOT_OPEN", "reject")
            else:
                check("po_status", "pass", f"PO status={po['status']}")
            quantities = self._check_po_lines(inv, po, check)
            billed, previous = self._billed(po["po_number"], queued, except_key=key)
            total = Decimal(str(inv.grand_total or 0))
            limit = Decimal(str(po["total"]))
            evidence = (f"Already billed {billed:.2f} + this invoice "
                        f"{total:.2f} vs PO total {po['total']:.2f}")
            if inv.grand_total is None:
                check("po_balance", "skip", "Missing total")
            elif billed >= limit or billed + total > limit + TOLERANCE:
                check("po_balance", "fail", evidence,
                      "PO_TOTAL_EXCEEDED", "escalate")
            else:
                check("po_balance", "pass", evidence)
                for line in po["items"]:
                    sku = line["sku"]
                    if (previous[sku] and quantities[sku]
                            and previous[sku] + quantities[sku] > line["qty"]):
                        check("po_quantity_remaining", "fail",
                              f"{sku} queued {previous[sku]:g} + this invoice "
                              f"{quantities[sku]:g} > PO qty {line['qty']:g}",
                              "PO_LINE_EXCEEDS", "escalate")

        # 4. Arithmetic & currency ------------------------------------------
        if inv.currency != "INR" or (po and po["currency"] != "INR"):
            check("currency_inr", "fail",
                  f"Invoice currency={inv.currency}, PO currency="
                  f"{po['currency'] if po else 'unknown'}. INR only",
                  "NON_INR_CURRENCY", "escalate")
        else:
            check("currency_inr", "pass", "INR")

        bad = [str(i.sku or i.description) for i in inv.line_items
               if not ((i.qty or 0) > 0 and (i.unit_price or 0) > 0)]
        if inv.grand_total is not None and not inv.grand_total > 0:
            bad.append("grand total")
        if bad:
            check("amounts_valid", "fail",
                  f"Zero, negative or unreadable amount: {', '.join(bad)}",
                  "INVALID_AMOUNT", "escalate")

        line_sum = sum((i.amount or 0 for i in inv.line_items), Decimal(0))
        gst = Decimal(str(inv.gst_amount)) if inv.gst_amount is not None else None
        if po and inv.line_items:
            expected = line_sum * Decimal(str(po["gst_rate"]))
            # The tolerance is for rounding, not for leaving a small GST out.
            if (gst is not None and (gst > 0 or gst == expected)
                    and abs(gst - expected) <= TOLERANCE):
                check("gst_rate", "pass",
                      f"GST {gst:.2f} vs {expected:.2f} at PO rate "
                      f"{po['gst_rate']:.0%}")
            else:
                check("gst_rate", "fail",
                      f"GST {gst if gst is not None else 'unreadable'}, "
                      f"but PO rate {po['gst_rate']:.0%} of "
                      f"{line_sum:.2f} is {expected:.2f}",
                      "GST_MISMATCH", "escalate")

        conflicts = [f"{i.sku or i.description} states {i.stated_amount}, "
                     f"computed {i.amount}" for i in inv.line_items
                     if i.stated_amount is not None and i.amount is not None
                     and abs(Decimal(str(i.stated_amount)) - i.amount) >= 1]
        if inv.subtotal is not None and abs(line_sum - Decimal(str(inv.subtotal))) > TOLERANCE:
            conflicts.append(f"Subtotal {inv.subtotal}, computed {line_sum}")
        if conflicts:
            check("line_arithmetic", "fail", "; ".join(conflicts),
                  "ARITHMETIC_MISMATCH", "escalate")
        if inv.line_items and inv.grand_total is not None and gst is not None:
            computed = line_sum + gst
            diff = abs(computed - Decimal(str(inv.grand_total)))
            if diff <= TOLERANCE:
                check("arithmetic", "pass",
                      f"Lines {line_sum:.2f} + GST {gst:.2f} = {computed:.2f} "
                      f"vs total {inv.grand_total:.2f} (diff {diff:.2f} <= 50)")
            else:
                check("arithmetic", "fail",
                      f"Lines {line_sum:.2f} + GST {gst:.2f} = {computed:.2f} "
                      f"vs total {inv.grand_total:.2f} (diff {diff:.2f} > 50)",
                      "ARITHMETIC_MISMATCH", "escalate")
        else:
            check("arithmetic", "skip", "Insufficient data to reconcile")

        # 6. Auto-approval cap ------------------------------------------------
        if inv.grand_total is not None and inv.grand_total > AUTO_APPROVE_CAP:
            check("auto_approve_cap", "fail",
                  f"Total {inv.grand_total:.2f} > {AUTO_APPROVE_CAP:.0f}",
                  "ABOVE_AUTO_APPROVE_CAP", "escalate")
        elif inv.grand_total is not None:
            check("auto_approve_cap", "pass",
                  f"Total {inv.grand_total:.2f} <= {AUTO_APPROVE_CAP:.0f}")

        result = self._result(inv, vendor, checks, reject, escalate)
        result["invoice_key"] = key
        if result["decision"] == "AUTO_APPROVE":
            result["po_quantities"] = dict(quantities)
        return result

    def _billed(self, po_number: str, queued, except_key: str | None):
        """What other invoices have already taken from this PO."""
        # The ERP history has no quantities: for those payouts only amounts count.
        amounts, quantities = Counter(), Counter()
        for p in self.past:  # one invoice can be paid in instalments
            if p["po_number"] == po_number:
                amounts[_payout_key(p)] += Decimal(str(p["amount"]))
        for p in queued:  # the ERP may have recorded it since: count it once
            if p["po_number"] == po_number:
                key = _payout_key(p)
                amounts[key] = max(amounts[key], Decimal(str(p["amount"])))
                if key != except_key:
                    quantities.update(p.get("po_quantities", {}))
        del amounts[except_key]
        return sum(amounts.values()), quantities

    @staticmethod
    def _find_po_item(item: LineItem, po: dict) -> dict | None:
        """The one PO line this item bills; None if unknown or ambiguous."""
        if item.sku:
            hits = [p for p in po["items"] if _norm(p["sku"]) == _norm(item.sku)]
        else:
            name = _norm(item.description)
            hits = [p for p in po["items"] if name and name in (
                _norm(p["description"]), _norm(p["description"].split(" (")[0]))]
        return hits[0] if len(hits) == 1 else None

    def _check_po_lines(self, inv, po, check):
        if not inv.line_items:
            check("po_line_match", "skip", "No line items extracted")
            return Counter()
        billed_qty, unknown, over = Counter(), [], []
        for item in inv.line_items:
            po_item = self._find_po_item(item, po)
            if po_item is None:
                unknown.append(str(item.sku or item.description))
                continue
            billed_qty[po_item["sku"]] += item.qty or 0
            if (item.unit_price or 0) > po_item["unit_price"]:
                over.append(f"{po_item['sku']} unit price {item.unit_price} > "
                            f"PO price {po_item['unit_price']}")
        # Per SKU, not per line: splitting a line must not raise the limit.
        over += [f"{p['sku']} qty {billed_qty[p['sku']]:g} > PO qty {p['qty']:g}"
                 for p in po["items"] if billed_qty[p["sku"]] > p["qty"]]
        if unknown:
            check("po_line_known", "fail",
                  f"No single matching PO line for: {', '.join(unknown)}",
                  "LINE_NOT_ON_PO", "escalate")
        if over:
            check("po_line_match", "fail", "; ".join(over),
                  "PO_LINE_EXCEEDS", "escalate")
        if not unknown and not over:
            check("po_line_match", "pass",
                  "Quantities and unit prices within PO")
        return billed_qty

    @staticmethod
    def _result(inv, vendor, checks, reject, escalate) -> dict:
        if reject:
            decision, reasons = "REJECT", reject + escalate
        elif escalate:
            decision, reasons = "ESCALATE_TO_HUMAN", escalate
        else:
            decision, reasons = "AUTO_APPROVE", []
        return {
            "decision": decision,
            "reason_codes": list(dict.fromkeys(reasons)),
            "vendor_id": vendor["vendor_id"] if vendor else None,
            "rule_checks": checks,
        }
