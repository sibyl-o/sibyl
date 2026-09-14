#!/usr/bin/env python3
"""Run one strict, offline, research-only R reference backtest."""

from __future__ import annotations

import argparse
import json
import sys

from sibyl.research.r_backtest.data import BacktestValidationError
from sibyl.research.r_backtest.runner import run_strict_backtest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-manifest", required=True)
    parser.add_argument("--protocol", required=True)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--rscript", default="Rscript")
    args = parser.parse_args()
    try:
        report = run_strict_backtest(
            dataset_manifest=args.dataset_manifest,
            protocol_path=args.protocol,
            as_of=args.as_of,
            out_dir=args.out_dir,
            rscript=args.rscript,
        )
    except (BacktestValidationError, OSError, ValueError) as exc:
        print(f"run_r_backtest: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
