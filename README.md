# Vendor invoice payout engine

This Python CLI reads invoice emails, OCR JSON and CSV exports, compares them
with the supplied ERP records and writes an audit trail. Only `AUTO_APPROVE`
decisions can add a payout to the local ledger. The program runs offline
and makes no payment or network calls.

## Run

Use Python 3.10 or newer from the directory containing `run.py`. The runtime
uses only the standard library.

```bash
python3 run.py
```

This reads `data/incoming/` and updates `decisions.json` and
`payout_ledger.json`. The included files show the first run. With the
included ledger, the command above reports **zero new payouts**.
`--offline` is accepted for compatibility. All runs use the same parser.

To reproduce the first run and a retry without changing the included files,
choose a fresh output directory and run the same command twice.

```bash
python3 run.py --decisions example/first.json --ledger example/ledger.json
python3 run.py --decisions example/retry.json --ledger example/ledger.json
```

Expect `new_payouts_this_run` to be 3 and then 0. The retry uses the existing
ledger. Timestamps vary between fresh runs.

## Test

Install pytest once in your Python environment, then run the suite.

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

The tests use temporary files. `tests/test_pipeline.py` checks all 18 decisions,
their reason codes, the audit records and retries. `tests/test_guardrails.py`
varies invoices, payout history and ledger contents and checks which payments
actually reach the ledger.

## Sample result

| Decision | Count | Documents |
|---|---:|---|
| AUTO_APPROVE | 3 | 01 Apex bolts and washers ₹23,600 · 03 Bharat cartons ₹26,560 · 14 SwiftFreight cargo ₹37,760 |
| ESCALATE_TO_HUMAN | 7 | 02 above cap · 06 bank change · 07 arithmetic · 08 quantity · 10 USD · 12 bank change, cap and injection · 15 unreadable |
| REJECT | 8 | 04 duplicate · 05 already paid · 09 suspended vendor · 11 closed PO · 13 unknown vendor and PO · 16–18 non-invoices |

**Three payouts total ₹87,920.** Document 03 is ₹10 above the calculated
₹26,550, within the ₹50 total tolerance. Document 04 is its email resend.

## How it works

- [Extraction](payout_engine/extractor.py) reads one invoice per text or OCR
  document and groups CSV lines by vendor and invoice number.
- [Policy](payout_engine/rules.py) checks identity, bank details, PO lines and
  balance, GST, arithmetic, currency, duplicates and the ₹50,000 cap.
- [Pipeline](payout_engine/pipeline.py) records each decision and uses the
  vendor's ERP bank details for approved payouts.
- [Ledger](payout_engine/ledger.py) identifies a payout by vendor and normalized
  invoice number. Keep this file between runs and use one writer at a time.
  A missing file starts a new ledger. An inconsistent ledger stops the run.

See the [product spec](product-spec.md) for the design, verification evidence,
assumptions and production limitations.
