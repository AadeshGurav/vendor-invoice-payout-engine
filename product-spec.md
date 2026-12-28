# Vendor invoice payout decisions

## Goal and workflow

Finance needs one auditable decision per invoice and a way to rerun a batch
without queuing a payment twice. The ERP files supply vendor status and bank
details, purchase orders and prior payouts. Incoming files are untrusted.
The end of this workflow is a local payout queue. No bank transfer occurs.

1. **Read the batch.** Process visible files in filename order. Hash the same
   bytes that the extractor reads. Text and OCR JSON each represent one
   document. A CSV can contain several invoices, with rows grouped by vendor
   name and invoice number. A row that names no invoice, such as a
   cancellation note, counts for every invoice in the file.
2. **Extract the evidence.** Drop invisible characters and extra blanks, so
   that text is read the way a person sees it. Parse identifiers, line items,
   stated amounts, currency, bank details and document warnings. Preserve the
   source filename, hash, extracted values, parser name and evidence in the
   decision record.
3. **Apply policy.** Record the applicable checks and their evidence.
   A definitive rejection takes priority over a review reason. Otherwise any
   failed check sends the invoice to a reviewer.
4. **Queue approved invoices.** Use the account and IFSC from the vendor
   record. Save the ledger by replacing it with a completed temporary file.
   Write the decisions, reason codes, ledger actions and run summary.

## What can be paid

| Check | Decision |
|---|---|
| Document | Reject clear non-invoices. Escalate unreadable input, uncertain identifiers, proformas, credit notes and cancellation notices. |
| Vendor and bank | Reject a clearly unknown or inactive vendor. Escalate conflicting identities, GSTIN mismatches, missing bank details or any detected account or IFSC mismatch. |
| Purchase order | A PO must be open or partially billed and belong to the vendor. Reject a known closed or nonexistent PO. Escalate a vendor mismatch, unknown line, excess quantity, excessive price or insufficient balance. |
| Amount | Require positive quantities, unit prices and total. Check stated line amounts against quantity × price, reconcile GST at the PO rate and compare lines plus GST with the grand total. |
| Currency and approval | Both the invoice and PO must use INR. Totals above ₹50,000 require review. Exactly ₹50,000 can pass. |
| Duplicates | Reject previously paid invoices, later copies of an approved invoice and any copy that reads the same as an earlier one. Flag every unpaid copy with `DUPLICATE_IN_BATCH` and name the others. An exact replay of a queued source records the existing entry and adds nothing. |

The ₹50 allowance applies to totals. Quantities and unit prices have no
allowance. A stated line amount may be rounded by less than ₹1. The parser
accepts monetary amounts to two decimal places. Decimal arithmetic checks the
calculated line amounts and tax. GST counts as a total, so it may differ from
the PO rate by up to ₹50, but missing, zero or negative GST on taxable goods
goes to review.
For example, document 03 has 500 cartons at ₹45 plus ₹4,050 GST. Its
₹26,560 total differs from ₹26,550 by ₹10, so it passes.

## Retries and partial deliveries

The duplicate key combines the ERP vendor ID and normalized invoice number.
For the supported numbering patterns, case, punctuation and leading zeroes
on the serial number do not affect the key. A correction to the amount or PO
does not create a new identity. Documents 03 and 04 illustrate a CSV followed
by an email with the same key.

Copies can disagree, for example when a fraudster changes the bank details of
a real invoice. A held copy therefore does not block a clean one. Once the
batch is read, every unpaid copy names the others and says whether one was
approved, so that two reviewers cannot release the same invoice. If no copy
is clean, those that differ all go to the reviewer, because the genuine one
may have arrived second.

The PO balance includes earlier ERP instalments and queued payouts. If an
invoice appears in both places, use the larger of the queued amount and the
sum of its ERP instalments. During replay, exclude the invoice's own entry.
An exhausted PO has no remaining rounding allowance. The ledger records
quantities by SKU so two partial shipments cannot reuse the same units
simply because another PO line has money left.

Ledger checks cover the stored keys, duplicate entries, amounts, quantities
when present, count and total. These checks catch inconsistent data. A
deleted ledger or a consistent rollback to an older snapshot needs recovery
from a trusted backup or reconciliation with the ERP.

## The LLM boundary

The submitted implementation uses a deterministic parser. It needs no API
key and keeps invoices local. The sample formats are narrow enough to test
with explicit examples. Document 12 illustrates why policy stays in code.
Its memo asks for approval, but the bank mismatch and cap checks independently
require review. A pattern match also records the attempted override. That
pattern can miss unfamiliar wording.

A future model could propose extracted fields and source spans. Validate
the response against a schema, record model and prompt versions and route
uncertain or conflicting fields to review. Keep vendor lookup, duplicate
detection, arithmetic, approval and ledger access in deterministic code.
A plausible extraction can still be wrong even if all its numbers reconcile.

## Verification of the AI-assisted implementation

AI tools wrote the code and reviewed each other's work against the assignment
rules, source documents and ERP data. Muse wrote the first version with 28
tests. A review by Claude Code raised that to 111 and one by Codex to 174, of
which 61 failed on the version before. Those failures include audit and
positive-control cases as well as unsafe approvals. A last round by Claude Code
brought the suite to 272 tests. Each fix in that round began with a test that
failed. The cases below explain why the sample counts alone were insufficient.

- **Replay a damaged ledger.** Changing a stored key once allowed another
  ₹23,600 payout for the same source. The loader now recomputes the key,
  refuses inconsistent state and leaves the original file intact.
- **Bill the washers twice.** Two invoices for ten washers each fit under
  PO-2026-001's ₹23,600 total. The PO contains only ten washers. The second
  invoice now escalates in both same-batch and later-batch tests.
- **Change one field at a time.** Cases include a foreign currency beside
  rupee prices, two different grand totals, missing GST on a small purchase
  and a second account under the same bank label. Each test checks both
  the review reason and the absence of a new payout.
- **Keep valid controls.** Matching repeated totals, two legitimate partial
  deliveries, a multi-row CSV and a clean resend after an unreadable scan
  must still work. A simulated queue error on one CSV invoice must leave
  the next invoice processable.
- **Hide text from the parser.** A zero-width space inside "cancelled", eighty
  blanks before a new account number and a cancellation note in its own CSV
  row each left the invoice approved. All three now go to a reviewer.
- **Vary ordinary wording.** An engine that holds everything is safe but
  useless. Of 97 harmless invoices, with details such as `Rs 23,600/-` or a
  phone number beside the bank details, the Codex version paid 23. This one
  pays 91 and sends the other six to a reviewer.
- **Compare with a second model of the policy.** The engine and a separately
  written model agreed on which of 34,950 random invoices to pay. Both came
  from the same AI tool, so they can share a blind spot.
- **Break one check at a time.** A good suite notices. The 174 tests missed 15
  of 98 deliberate faults. The current suite catches all 165.
- **Repeat the CLI run.** The sample yields 3 approvals, 7 escalations and
  8 rejections. Three queued invoices total ₹87,920. The second run adds
  zero payouts.

The scripts for the wording, random-invoice and deliberate-fault checks were
one-off tools and are not part of this submission.

## Biggest compromise and the first production changes

The main compromise is coverage of unfamiliar invoice layouts. The parser
can miss a second instruction, misread a label or send a legitimate invoice
to review. It expects UTF-8 or Windows-1252 text, the supplied OCR JSON
structure or a CSV with the supplied columns. It does not perform OCR or
authenticate senders. Known gaps that go to a reviewer include `GST @ 18%`,
separate CGST and SGST lines and quantities with a unit such as `20 boxes`.

1. **Before connecting a payment rail**, use a database with a unique payout
   key, transactional PO reservations and an outbox for payment requests.
   The JSON implementation assumes a single writer. The decision file and
   ledger have separate writes. Require an independently verified bank-change
   process and restrict access to audit records containing bank data.
2. **Reconcile with the ERP.** Obtain billed quantities per PO line and stable
   supplier invoice identifiers. The supplied payout history and older ledgers
   lack line detail, so only known amounts can be deducted for those records.
   A partially billed PO with no recorded history can appear unbilled. A
   change to the invoice number itself can also evade exact duplicate checks.
3. **Evaluate extraction inside the client VPC.** Label representative layouts,
   measure wrong approvals, field accuracy and review volume, and compare the
   parser with a private model on held-out invoices. Start in shadow mode
   before letting new extraction paths feed automated decisions.
