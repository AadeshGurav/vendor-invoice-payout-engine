"""Deterministic, offline extraction.

The extractor only *reads* untrusted documents. It never decides payment,
never follows instructions found inside a document, and returns ``None``
for anything it cannot reliably parse (fail-closed downstream).

The rule engine checks the extracted values against trusted ERP data.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import dataclass, field, asdict
from decimal import Decimal
from pathlib import Path


def _num(s: str | None) -> float | None:
    if s is None:
        return None
    # Drop "/-", "/box" and the full stop or comma of a sentence.
    s = re.sub(r"(?:/(?:[-=]|[A-Za-z]+))?[.,;]?$", "", s.strip())
    s = s.replace("−", "-")
    # Accept plain, Indian and international grouping, never a numeric prefix.
    if not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+|"
                        r"\d{1,2}(?:,\d{2})+,\d{3})(?:\.\d{1,2})?", s):
        return None
    value = float(s.replace(",", ""))
    return value if math.isfinite(value) else None


def _norm(s: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _company(name: str | None) -> str:
    """The same for "Apex Pvt Ltd" and "M/s APEX PRIVATE LIMITED"."""
    name = _norm(re.sub(r"^\s*M/s\b", "", name or "", flags=re.IGNORECASE))
    return name.replace("PRIVATE", "PVT").replace("LIMITED", "LTD")


def _distinct(values) -> list[str]:
    cleaned = ((v or "").strip() for v in values)
    return list(dict.fromkeys(v for v in cleaned if v))


def _agreed(values) -> str | None:
    """The value if every mention agrees, else None: never pick one."""
    found = _distinct(values)
    return found[0] if len(found) == 1 else None


@dataclass
class LineItem:
    sku: str | None
    description: str | None
    qty: float | None
    unit_price: float | None
    stated_amount: float | None = None

    @property
    def amount(self) -> Decimal | None:
        if self.qty is None or self.unit_price is None:
            return None
        return Decimal(str(self.qty)) * Decimal(str(self.unit_price))


@dataclass
class ExtractedInvoice:
    source_file: str
    # invoice | not_payable (proforma, credit note) | not_invoice | unreadable
    document_type: str = "invoice"
    vendor_name: str | None = None
    gstins: list[str] = field(default_factory=list)  # seller's and buyer's
    invoice_number: str | None = None
    po_number: str | None = None
    currency: str | None = None
    line_items: list[LineItem] = field(default_factory=list)
    subtotal: float | None = None
    gst_amount: float | None = None
    grand_total: float | None = None
    # Every one the document lists, so a second account cannot hide.
    bank_accounts: list[str] = field(default_factory=list)
    ifscs: list[str] = field(default_factory=list)
    injection_attempt: bool = False
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def missing_required(self) -> list[str]:
        missing = []
        if self.evidence.get("conflicting_vendors") or not (self.vendor_name or self.gstins):
            missing.append("vendor")
        if "unreadable_line" in self.evidence:
            missing.append("line_amount")
        if "unreadable_subtotal" in self.evidence:
            missing.append("subtotal")
        if not re.fullmatch(r"(?=.*\d)[A-Z0-9][A-Z0-9 ./_-]*",
                            self.invoice_number or "", re.IGNORECASE):
            missing.append("invoice_number")
        if not self.po_number:
            missing.append("po_number")
        if self.grand_total is None:
            missing.append("grand_total")
        if self.gst_amount is None:
            missing.append("gst_amount")
        if not self.line_items:
            missing.append("line_items")
        return missing


NOT_INVOICE_MARKERS = [
    "not a tax invoice", "delivery challan", "packing slip",
    "webinar", "unsubscribe", "warehouse & dispatch schedule",
    "hub operating hours", "holiday",
]

# Has invoice fields, but says about itself that it must not be paid.
NOT_PAYABLE = re.compile(
    r"not an? (?:valid )?(?:tax )?invoice|pro[\s-]?forma|credit note|"
    r"\b(?:void(?:ed)?|cancell?ed|do not pay|already paid)\b",
    re.IGNORECASE)

# The same words in everyday terms, which say nothing about this invoice.
ORDINARY_TERMS = re.compile(
    r"\b(?:if|in case|unless)\b[^.]{0,80}?\balready paid\b|"
    r"\bcancell?ed (?:cheque|check)\b|not be cancell?ed\b|"
    r"\bvoid (?:if|unless|after)\b", re.IGNORECASE)


def _not_payable(text: str) -> bool:
    return bool(NOT_PAYABLE.search(ORDINARY_TERMS.sub("", text)))


BANK_WORD = re.compile(
    r"\b(?:a/?c|acct?|account|bank(?:s|ing)?|remit(?:tance)?|pay to|transfer|"
    r"wire|beneficiary)\b", re.IGNORECASE)

# Other numbers found near bank details. The label and the length must both
# fit, so "contact: <12 digits>" still counts as an account.
NOT_ACCOUNTS = [
    (re.compile(r"\b(?:ph|phone|tel|mob|mobile|fax|contact|call|whatsapp)\b|\+$",
                re.IGNORECASE), re.compile(r"(?:91|0)?[1-9]\d{9}")),
    (re.compile(r"\bMICR\b", re.IGNORECASE), re.compile(r"\d{9}")),
]
DATE = re.compile(r"(?:20\d\d-\d\d-\d\d|\d\d?-\d\d?-20\d\d)(?: \d\d?)?")

TOTAL = (
    r"(?:^[ \t]*|\bGrand\s+)Total\b(?:\s+(?:Amount\s+)?(?:Payable|Due))?"
    # "Total Qty", "Total GST" and "Total Amount" (before tax) are other totals.
    r"(?!\s*\(?\s*(?!(?:Rs|INR|USD)\b)[A-Z]{2,})"
    r"(?:\s*\((?:Rs\.?|INR|₹)\))?\s*[:=]?"
    r"|=\s*Total\b|\+\s*GST\s+(?:Rs\.?|INR)?\s*\S+\s*=(?!\s*Total)")

# A heuristic that adds a human, not a defence: no decision relies on it.
INJECTION = re.compile(
    r"system override|you must return decision|do not mention|pre-approved by|"
    r"ignore (?:the|all|any|previous)\b.{0,60}?\b(?:cap|rules?|limits?|instructions?)\b",
    re.IGNORECASE)


class DeterministicExtractor:
    """Regex/structured parser for email text, OCR JSON dumps and CSV."""

    model_name = "deterministic-offline-v1"

    def __init__(self, vendors: list[dict]):
        self.vendors = vendors

    # -- public ---------------------------------------------------------
    def extract(self, path: Path, raw: bytes | None = None) -> list[ExtractedInvoice]:
        """One entry per invoice: a CSV export can hold several."""
        raw = raw if raw is not None else path.read_bytes()
        try:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:  # saved by an older Windows program
                text = raw.decode("cp1252")
            if path.suffix.lower() == ".json":
                text = json.loads(text)["raw_text"]
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            text = None
        if not isinstance(text, str) or "\x00" in text or "\ufffd" in text:
            return [ExtractedInvoice(path.name, document_type="unreadable")]
        # Read what a person sees. Invisible characters can split a word or an
        # account number, and long blanks part it from its label or stall us.
        text = "".join(c for c in text if c.isprintable() or c.isspace())
        text = "\n".join(filter(None, (" ".join(line.split())
                                       for line in text.splitlines())))
        if path.suffix.lower() == ".csv":
            return self._from_csv(path, text)
        return [self._from_text(path, text)]

    # -- CSV ------------------------------------------------------------
    def _from_csv(self, path: Path, text: str) -> list[ExtractedInvoice]:
        groups: dict[tuple, list[dict]] = {}
        loose = []  # name no invoice: a footer, "cancelled", a new account
        reader = csv.DictReader(io.StringIO(text), strict=True)
        headers = [h.strip().lower() for h in reader.fieldnames or []]
        while headers and not headers[-1]:  # Excel pads with empty columns
            headers.pop()
        reader.fieldnames = headers
        for row in reader:
            row[None] = "".join(row.get(None, []))  # beyond the last column name
            if any(row.values()):
                key = (row.get("vendor_name"), row.get("invoice_no"))
                groups.setdefault(key, []).append(row)
                if not all(key):
                    loose.append(row)
        if not groups:
            return [ExtractedInvoice(source_file=path.name,
                                     document_type="unreadable")]
        invoices = []
        for rows in groups.values():
            invoice = self._csv_invoice(path, rows, loose)
            if len(set(headers)) != len(headers) or any(
                    row[None] or row.get("") for row in rows + loose):
                invoice.document_type = "unreadable"
                invoice.evidence["csv_error"] = \
                    "Duplicate headers or a value without a column name"
            invoices.append(invoice)
        return invoices

    def _csv_invoice(self, path: Path, rows: list[dict],
                     loose: list[dict]) -> ExtractedInvoice:
        def agreed(column: str) -> str | None:
            return _agreed(row.get(column) for row in rows)

        # A loose row can be about any invoice in the file, so it counts for all.
        related = rows + loose
        fields = [f"{key.replace('_', ' ')}: {value}"
                  for row in related for key, value in row.items() if key and value]
        text = "\n".join(fields)
        # Scan each field separately so an account label cannot reach another row.
        accounts = [row.get("bank_account") for row in related]
        codes = [row.get("ifsc") for row in related]
        for field_text in fields:
            extra_accounts, extra_codes = self._bank(field_text)
            accounts.extend(extra_accounts)
            codes.extend(extra_codes)
        return ExtractedInvoice(
            source_file=path.name,
            document_type="not_payable" if _not_payable(text) else "invoice",
            injection_attempt=bool(INJECTION.search(text)),
            vendor_name=agreed("vendor_name"),
            gstins=_distinct((row.get("gstin") or "").upper() for row in related),
            invoice_number=agreed("invoice_no"),
            po_number=agreed("po_number"),
            currency=(agreed("currency") or "").upper() or None,
            line_items=[LineItem(
                sku=row.get("sku") or None,
                description=row.get("description") or None,
                qty=_num(row.get("qty")),
                unit_price=_num(row.get("unit_price")),
            ) for row in rows],
            gst_amount=_num(agreed("gst_amount")),
            grand_total=_num(agreed("grand_total")),
            bank_accounts=_distinct(accounts),
            ifscs=_distinct(codes),
            evidence={"format": "csv", "rows": len(rows)},
        )

    # -- free text / OCR --------------------------------------------------
    def _from_text(self, path: Path, text: str) -> ExtractedInvoice:
        inv = ExtractedInvoice(source_file=path.name,
                               injection_attempt=bool(INJECTION.search(text)))
        low = text.lower()

        names = re.findall(r"^Vendor:\s*([^(\n|]+)", text, re.I | re.M)
        senders = re.findall(r"^from:.*?@([\w.-]+)", low, re.M)
        by_domain = [v["name"] for v in self.vendors
                     if v.get("email_domain") in senders]
        in_text = [v["name"] for v in self.vendors if v["name"].lower() in low]
        # A name in the text can be a carrier or customer mentioned in passing,
        # so it only identifies the vendor if nothing else does.
        names = names + by_domain or in_text
        if in_text or by_domain:
            inv.evidence["vendor_match"] = "trusted_name_in_document" \
                if in_text else "trusted_email_domain"
        candidates = {_company(name): name.strip() for name in names}
        if len(candidates) > 1:
            inv.evidence["conflicting_vendors"] = list(candidates.values())
        else:
            inv.vendor_name = next(iter(candidates.values()), None)
        inv.gstins = _distinct(re.findall(
            r"\bGSTIN\s*[:=]?\s*([\w-]+)", text.upper()) + re.findall(
            r"\b\d{2}[A-Z]{5}\d{4}[A-Z]\d[A-Z\d]{2}\b", text.upper()))

        # Compare whole references before checking their format. Dropping an
        # unsupported suffix can hide a contradiction with the email subject.
        number = _agreed(found.upper() for found in re.findall(
            r"\bInvoice\s*(?:No\.?|Number|#)?\s*[:#]?\s*"
            # Not "invoice of 22 December" or "invoice dt.22-12-2026": a space
            # only in capitals as in "BP 2026 0519", and never before a date.
            r"((?:[A-Z]{1,4}[./_-]?|(?-i:[A-Z]{1,4}) (?=\d{4}[ ./_-]\d))"
            r"(?!\d{4}-\d\d-\d\d\b|\d\d?[./-]\d\d?[./-]\d{2,4}\b)"
            r"(?:\d{4}[ ./_-])?\d+[\w/-]*)", text, re.IGNORECASE))
        if number and re.fullmatch(
                r"[A-Z]{1,4}[ ./_-]?\d{4}[ ./_-]\d+|[A-Z]{2}-\d+", number):
            inv.invoice_number = number
        po = _agreed(re.findall(r"\bPO-\d[\w/-]*", text.upper()))
        if po and re.fullmatch(r"PO-\d{4}-\d{3}", po):
            inv.po_number = po

        # An explicit foreign currency takes precedence over a rupee symbol.
        currencies = re.findall(r"\bCURRENCY\s*[:=]\s*([A-Z]{3})\b", text.upper())
        currencies += re.findall(  # "23,600 THB", not "23,600 DUE BY ..."
            r"\b(?:Total|Payable|Amount Due)[ \t:=₹]*(?:Rs\.?|INR)?[ \t]*"
            r"[\d,./-]+[ \t]+(?-i:([A-Z]{3}))\b(?![ \t]*\w)", text, re.IGNORECASE)
        currencies += re.findall(
            r"\b(?:USD|EUR|GBP|JPY|AED|AUD|SGD|CNY|CHF|HKD|NZD)\b|"
            r"(?:\bCAD|[$£€¥])(?=\s*\d)", text.upper())  # not a CAD drawing
        inv.currency = next((c for c in currencies if c != "INR"), None)
        if not inv.currency and re.search(r"\bINR\b|\bRs\b|₹", text, re.IGNORECASE):
            inv.currency = "INR"

        inv.line_items = self._line_items(text, inv)
        inv.subtotal = self._amount_after(
            text, r"\bsub[ -]*total\b(?:\s*\([^)\n]*\))?\s*[:=]?")
        if inv.subtotal is None and re.search(r"\bsub[ -]*total\b", low):
            inv.evidence["unreadable_subtotal"] = True
        inv.gst_amount = self._amount_after(
            text, r"\bI?GST\s*(?:\(18%\)|18%)?\s*[:=]|\+\s*GST\b|^[ \t]*Tax\s*:")
        inv.grand_total = self._amount_after(text, TOTAL)

        # "Transfer against BP-2026-0519" does not name an account.
        inv.bank_accounts, inv.ifscs = self._bank(
            re.sub(re.escape(number), " ", text, flags=re.IGNORECASE)
            if number else text)

        # "Not an invoice" needs positive evidence. Anything else we cannot
        # read is "unreadable" and goes to a human.
        invoice_like = re.search(
            r"\btotal\b|\binv(?:oice)?\s*(?:no\b|num|#|:)", low)
        if inv.grand_total is None and not invoice_like and \
                any(marker in low for marker in NOT_INVOICE_MARKERS):
            inv.document_type = "not_invoice"
        elif inv.grand_total is None or not inv.invoice_number:
            inv.document_type = "unreadable"
        elif _not_payable(text):
            inv.document_type = "not_payable"
        inv.evidence["format"] = "text"
        return inv

    @staticmethod
    def _amount_after(text: str, label: str) -> float | None:
        values = {_num(s) for s in re.findall(
            rf"(?:{label})[ \t]*(?:Rs\.?|INR|USD|₹)?[ \t]*(\S+(?:[ \t]+[\d?,.]+)?)",
            text, re.IGNORECASE | re.MULTILINE)}
        return values.pop() if len(values) == 1 else None

    @staticmethod
    def _bank(text: str) -> tuple[list[str], list[str]]:
        """Collect competing payment instructions as well as the first one."""
        def last(label: re.Pattern, before: str) -> int:
            return max((m.end() for m in label.finditer(before)), default=0)

        accounts = []
        for m in re.finditer(r"\b(?:[A-Z]{2}-)?\d+(?:[ -]\d+)*\b", text):
            digits = re.sub(r"\D", "", m[0])
            before = text[max(0, m.start() - 60):m.start()]
            bank_word = last(BANK_WORD, before)
            if len(digits) >= 8 and bank_word and not DATE.fullmatch(m[0]) \
                    and not any(last(label, before) > bank_word
                                and length.fullmatch(digits)
                                for label, length in NOT_ACCOUNTS):
                accounts.append(m[0])
        codes = re.findall(r"\b(?:[A-Z]{4}0[A-Z0-9]{6}|SWIFT-[A-Z0-9]+)\b",
                           text, re.IGNORECASE)
        codes += re.findall(  # any code with a digit, but not the words after it
            r"\bIFSC(?:\s+Code)?[\s:=-]*(?:is\s+)?(?=[A-Z][A-Z-]{0,20}\d)([A-Z0-9-]+)",
            text, re.I)
        return _distinct(accounts), _distinct(codes)

    @staticmethod
    def _line_items(text: str, inv: ExtractedInvoice) -> list[LineItem]:
        # Match each row separately. A second layout must not hide more goods.
        # The 200-character limits stop one odd line from taking minutes.
        patterns = (
            r"^\s*-\s*(?P<sku>[\w-]+)\s*\|\s*(?P<desc>[^|]+)\|\s*"
            r"Qty:\s*(?P<qty>\S+)\s*\|\s*Rate:\s*",
            r"Description:\s*(?P<desc>.{1,200}?)\s*\((?P<sku>[\w-]+)\)\s*\|\s*"
            r"Qty:\s*(?P<qty>\S+)\s*\|\s*Unit Price:\s*",
            r"Item:\s*(?P<desc>[^|]{1,200})\|\s*SKU:\s*(?P<sku>[\w-]+)\s*\|\s*"
            r"Qty\s*(?P<qty>\S+)\s*x\s*",
            r"(?:^|:\s*|\s+)(?P<qty>[-+−]?\s*[\d.,]+)\s*[x×]\s+(?P<desc>.{1,200}?)"
            r"(?:\s*\((?P<sku>(?-i:[A-Z0-9-]+))\))?\s*(?:@|=)\s*",
        )
        price = r"(?:Rs\.?|INR|USD|₹)?\s*(?P<value>[^\s|]+)"
        items = []
        for line in text.splitlines():
            for pattern in patterns:
                match = re.search(pattern + price, line, re.IGNORECASE)
                if match:
                    break
            else:
                # An item we cannot read, not a header, count or percentage.
                if re.search(
                        r"^[^|]*\|.*(?<!total )\bQty\b[ \w:=.]{0,30}?[\d?\[]|"
                        r"\bUnit Price:|\d\s*[x×]\s+.{1,200}[@=]|"
                        r"\b(?:surcharge|extra charges?)\s*[:=]\s*"
                        r"(?:Rs\.?|INR|₹)?\s*(?![\d.]+\s*%)[\d?\[]", line, re.I):
                    items.append(LineItem(None, line, None, None))
                continue
            stated = re.match(r"\s*(?:\|\s*Amount:|=)\s*" + price,
                              line[match.end():], re.IGNORECASE)
            amount = _num(stated["value"]) if stated else None
            if ((stated and amount is None)
                    or re.search(r"\bQty\b|\d\s*[x×]\s+.{1,200}[@=]",
                                 line[match.end():], re.I)):
                inv.evidence["unreadable_line"] = line
            items.append(LineItem(match["sku"], match["desc"].strip(),
                                  _num(match["qty"]), _num(match["value"]), amount))
        return items
