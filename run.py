#!/usr/bin/env python3
"""Single-command entry point.

    python3 run.py            # offline deterministic mode (default)
    python3 run.py --offline  # same, explicit

Outputs decisions.json and payout_ledger.json in the repo root.
Re-running is safe: the ledger is idempotent.
"""
import argparse
import json
from pathlib import Path

from payout_engine.pipeline import run_pipeline

ROOT = Path(__file__).resolve().parent


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--offline", action="store_true",
                    help="deterministic extractor, no LLM/API key (default)")
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--decisions", type=Path, default=ROOT / "decisions.json")
    ap.add_argument("--ledger", type=Path, default=ROOT / "payout_ledger.json")
    args = ap.parse_args()
    summary = run_pipeline(args.data_dir, args.decisions, args.ledger)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
