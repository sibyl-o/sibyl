#!/usr/bin/env python3
"""Validate crypto model accuracy by stratifying predictions by probability bin.

Gemini (senior quant) flagged that 84.49% accuracy on v16b is likely inflated
by near-settled contracts dominating the test set. This script decomposes
accuracy by prediction probability bin to reveal where the model actually
has edge vs. where it's just predicting obvious outcomes.

Usage:
    uv run python scripts/validate_model_accuracy.py \
        --model models/crypto_v16b \
        --data data/crypto

Output:
    Per-bin accuracy table showing:
    - Overall accuracy (the headline number)
    - Accuracy per 10% probability bin (0-10%, 10-20%, ..., 90-100%)
    - Accuracy in the "tradeable" 40-60% range (where edge matters)
    - Naive benchmark (market prior accuracy)
    - Brier score per bin
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


def _load_model_predictions(model_dir: str) -> list[dict] | None:
    """Load predictions from model validation output if available."""
    val_path = Path(model_dir) / "validation_predictions.json"
    if val_path.exists():
        return json.loads(val_path.read_text())
    return None


def stratify_by_bin(
    predictions: list[float],
    outcomes: list[int],
    n_bins: int = 10,
) -> dict[str, dict]:
    """Stratify accuracy by prediction probability bin.

    Returns dict of bin_label -> {accuracy, count, brier, avg_pred, avg_outcome}.
    """
    predictions_arr = np.array(predictions)
    outcomes_arr = np.array(outcomes)

    bins: dict[str, dict] = {}
    for i in range(n_bins):
        lo = i / n_bins
        hi = (i + 1) / n_bins
        label = f"{int(lo * 100)}-{int(hi * 100)}%"

        mask = (predictions_arr >= lo) & (predictions_arr < hi)
        if i == n_bins - 1:  # Include 1.0 in last bin
            mask = (predictions_arr >= lo) & (predictions_arr <= hi)

        if mask.sum() == 0:
            bins[label] = {
                "accuracy": None,
                "count": 0,
                "brier": None,
                "avg_pred": None,
                "avg_outcome": None,
            }
            continue

        bin_preds = predictions_arr[mask]
        bin_outcomes = outcomes_arr[mask]

        # Directional accuracy: pred >= 0.5 → YES, else NO
        predicted_yes = bin_preds >= 0.5
        actual_yes = bin_outcomes == 1
        accuracy = float(np.mean(predicted_yes == actual_yes))

        # Brier score (lower is better, 0.25 = random)
        brier = float(np.mean((bin_preds - bin_outcomes) ** 2))

        bins[label] = {
            "accuracy": round(accuracy, 4),
            "count": int(mask.sum()),
            "brier": round(brier, 4),
            "avg_pred": round(float(np.mean(bin_preds)), 4),
            "avg_outcome": round(float(np.mean(bin_outcomes)), 4),
        }

    return bins


def naive_benchmark(outcomes: list[int]) -> float:
    """Accuracy of always predicting the majority class."""
    arr = np.array(outcomes)
    majority_frac = max(arr.mean(), 1 - arr.mean())
    return float(majority_frac)


def print_report(
    bins: dict[str, dict],
    overall_accuracy: float,
    naive_acc: float,
    overall_brier: float,
    total_count: int,
) -> None:
    """Print formatted validation report."""
    print("\n" + "=" * 70)
    print("CRYPTO MODEL ACCURACY VALIDATION REPORT")
    print("=" * 70)

    print(f"\nOverall Accuracy: {overall_accuracy:.2%}")
    print(f"Naive Benchmark:  {naive_acc:.2%}")
    print(f"Overall Brier:    {overall_brier:.4f} (0.25 = random)")
    print(f"Total Samples:    {total_count}")
    print(f"Edge over naive:  {overall_accuracy - naive_acc:+.2%}")

    print(
        f"\n{'Bin':<12} {'Count':>6} {'Accuracy':>10} {'Brier':>8} {'Avg Pred':>10} {'Avg Out':>10}"
    )
    print("-" * 62)

    tradeable_correct = 0
    tradeable_total = 0

    for label, data in bins.items():
        count = data["count"]
        if count == 0:
            print(f"{label:<12} {0:>6} {'---':>10} {'---':>8} {'---':>10} {'---':>10}")
            continue

        acc_str = f"{data['accuracy']:.1%}" if data["accuracy"] is not None else "---"
        brier_str = f"{data['brier']:.4f}" if data["brier"] is not None else "---"
        pred_str = f"{data['avg_pred']:.4f}" if data["avg_pred"] is not None else "---"
        out_str = f"{data['avg_outcome']:.4f}" if data["avg_outcome"] is not None else "---"

        # Highlight tradeable range
        marker = ""
        lo = int(label.split("-")[0])
        if 30 <= lo <= 60:
            marker = " ← TRADEABLE"
            if data["accuracy"] is not None:
                predicted_yes = data["avg_pred"] >= 0.5
                actual_yes = data["avg_outcome"] >= 0.5
                tradeable_correct += int(predicted_yes == actual_yes) * count
                tradeable_total += count

        print(
            f"{label:<12} {count:>6} {acc_str:>10} {brier_str:>8} "
            f"{pred_str:>10} {out_str:>10}{marker}"
        )

    print("-" * 62)

    if tradeable_total > 0:
        print(
            f"\nTradeable range (30-70%) accuracy: "
            f"{tradeable_correct / tradeable_total:.2%} "
            f"({tradeable_total} samples)"
        )
    else:
        print("\nNo samples in tradeable range.")

    # Verdict
    print("\n" + "=" * 70)
    if overall_accuracy - naive_acc < 0.02:
        print(
            "⚠️  WARNING: Model barely beats naive benchmark. "
            "The headline accuracy is likely inflated by easy-to-predict contracts."
        )
    elif overall_accuracy > 0.75:
        print(
            "⚠️  WARNING: Accuracy > 75% is suspicious. "
            "Check for near-settled contracts dominating the test set."
        )
    else:
        print("✓  Model shows meaningful edge over naive benchmark.")
    print("=" * 70)


def main():
    parser = argparse.ArgumentParser(description="Validate crypto model accuracy")
    parser.add_argument("--model", default="models/crypto_v16b", help="Model directory")
    parser.add_argument("--predictions", help="Path to predictions JSON (optional)")
    args = parser.parse_args()

    # Try to load saved predictions
    preds_data = None
    if args.predictions:
        preds_data = json.loads(Path(args.predictions).read_text())
    else:
        preds_data = _load_model_predictions(args.model)

    if preds_data is None:
        print("No validation predictions found.")
        print(f"Run training with --save-predictions or provide --predictions path.")
        print(f"\nTo generate predictions from an existing model:")
        print(f"  uv run sibyl train crypto --model-dir {args.model} --validate-only")
        sys.exit(1)

    predictions = [d["predicted_prob"] for d in preds_data]
    outcomes = [d["outcome"] for d in preds_data]

    bins = stratify_by_bin(predictions, outcomes)
    overall_acc = float(np.mean((np.array(predictions) >= 0.5) == (np.array(outcomes) == 1)))
    naive_acc = naive_benchmark(outcomes)
    overall_brier = float(np.mean((np.array(predictions) - np.array(outcomes)) ** 2))

    print_report(bins, overall_acc, naive_acc, overall_brier, len(predictions))


if __name__ == "__main__":
    main()
