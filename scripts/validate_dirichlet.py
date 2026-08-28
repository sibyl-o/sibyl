#!/usr/bin/env python3
"""Validate Dirichlet stacking against ML-only and BS-only baselines.

Runs the extended CryptoBacktester with Dirichlet combined predictions
and prints a side-by-side comparison.  Exits 0 if both Brier and Kelly ROI
improve over ML-only, 1 otherwise.

Usage:
    uv run python scripts/validate_dirichlet.py
"""

from __future__ import annotations

import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")


def main() -> int:
    from sibyl.domains.crypto.backtest import CryptoBacktester

    backtester = CryptoBacktester(data_dir="data/crypto", interval="1d")

    print("Running walk-forward backtest with Dirichlet stacking...")
    print("(12-month train, 1-month test, sliding forward)\n")

    result = backtester.run(
        assets=["BTC", "ETH"],
        start_year=2022,
        end_year=2025,
    )

    if result.n_total == 0:
        print("ERROR: No samples generated. Check data in data/crypto/.")
        return 1

    # Calibration analysis
    cal = result.calibration_analysis()

    # Header
    print(f"\n{'=' * 68}")
    print(f"  Dirichlet Stacking Validation — {result.n_total} samples, "
          f"{len(result.periods)} periods")
    print(f"{'=' * 68}\n")

    # Main comparison table
    kelly_frac = 0.10  # Representative Kelly fraction
    ml_kelly = result.kelly_roi.get(kelly_frac, 0.0)
    combined_kelly = result.combined_kelly_roi.get(kelly_frac, 0.0)

    rows = [
        ("Brier", result.ml_brier, result.baseline_brier, result.combined_brier),
        ("Accuracy", result.ml_accuracy, result.baseline_accuracy, result.combined_accuracy),
        ("AUC", result.ml_auc, 0.0, result.combined_auc),
        ("ECE", cal["ece"], 0.0, 0.0),
    ]

    print(f"  {'Metric':<14} {'ML-only':>10} {'BS-only':>10} {'Combined':>10} "
          f"{'Δ(Comb-ML)':>12}")
    print(f"  {'-' * 60}")
    for name, ml_val, bs_val, cb_val in rows:
        delta = cb_val - ml_val if cb_val != 0.0 else 0.0
        sign = "+" if delta > 0 else ""
        print(f"  {name:<14} {ml_val:>10.4f} {bs_val:>10.4f} {cb_val:>10.4f} "
              f"{sign}{delta:>11.4f}")

    # Kelly ROI comparison
    print(f"\n  {'Kelly ROI':<14} {'ML-only':>10} {'BS-only':>10} {'Combined':>10} "
          f"{'Δ(Comb-ML)':>12}")
    print(f"  {'-' * 60}")
    for frac in sorted(result.kelly_roi.keys()):
        ml_k = result.kelly_roi.get(frac, 0.0)
        cb_k = result.combined_kelly_roi.get(frac, 0.0)
        delta = cb_k - ml_k
        sign = "+" if delta > 0 else ""
        print(f"  f={frac:<12.2f} {ml_k:>+10.2%}   {'--':>8} {cb_k:>+10.2%} "
              f"{sign}{delta:>11.2%}")

    # Stacker weights (from final period)
    print("\n  Stacker weights (final period):")
    print("    (averaged across all periods — weights vary per period)")

    # Decision
    brier_improved = result.combined_brier < result.ml_brier
    kelly_improved = combined_kelly > ml_kelly

    print(f"\n{'=' * 68}")
    print("  DECISION:")
    print(f"    Brier improved: {brier_improved} "
          f"({result.combined_brier:.4f} vs {result.ml_brier:.4f})")
    print(f"    Kelly improved: {kelly_improved} "
          f"({combined_kelly:+.2%} vs {ml_kelly:+.2%})")
    passed = brier_improved and kelly_improved
    verdict = "PASS — proceed to Phase 2" if passed else "FAIL — do not integrate"
    print(f"    Verdict: {verdict}")
    print(f"{'=' * 68}\n")

    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
