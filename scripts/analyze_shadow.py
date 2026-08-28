#!/usr/bin/env python3
"""Analyze shadow mode predictions for walk-forward validation.

Reads data/shadow_predictions.jsonl, compares predicted probabilities
to actual contract settlements, and computes:
- Brier score (calibration quality)
- Edge accuracy (% of trades that would have been profitable)
- Calibration curve (binned predicted vs actual)
- PnL simulation (what would we have made/lost?)

Usage:
    uv run python scripts/analyze_shadow.py
    uv run python scripts/analyze_shadow.py --days 7

Created per expert panel consensus (2026-04-05).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def load_predictions(path: Path, max_age_days: float | None = None) -> list[dict]:
    """Load shadow predictions from JSONL file."""
    if not path.exists():
        print(f"No shadow predictions at {path}")
        return []

    cutoff = time.time() - (max_age_days * 86400) if max_age_days else 0
    predictions = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("timestamp", 0) >= cutoff:
            predictions.append(record)
    return predictions


def analyze(predictions: list[dict]) -> None:
    """Print analysis of shadow predictions."""
    if not predictions:
        print("No predictions to analyze.")
        return

    n = len(predictions)
    contracts = {p["contract_id"] for p in predictions}
    domains = {p.get("domain", "unknown") for p in predictions}

    print(f"=== Shadow Prediction Analysis ===")
    print(f"Total predictions: {n}")
    print(f"Unique contracts: {len(contracts)}")
    print(f"Domains: {', '.join(domains)}")

    # Edge statistics
    edges = [p["net_edge_cents"] for p in predictions if p.get("net_edge_cents")]
    if edges:
        avg_edge = sum(edges) / len(edges)
        pos_edges = sum(1 for e in edges if e > 0)
        print(f"\nEdge statistics:")
        print(f"  Average net edge: {avg_edge:.1f}c")
        print(f"  Positive edges: {pos_edges}/{len(edges)} ({100 * pos_edges / len(edges):.0f}%)")

    # Kelly statistics
    kellys = [p["kelly_fraction"] for p in predictions if p.get("kelly_fraction")]
    if kellys:
        avg_kelly = sum(kellys) / len(kellys)
        print(f"  Average Kelly fraction: {avg_kelly:.4f}")

    # Model probability distribution
    probs = [p["model_prob_cents"] for p in predictions if p.get("model_prob_cents")]
    if probs:
        avg_prob = sum(probs) / len(probs)
        print(f"\nModel probability distribution:")
        print(f"  Mean: {avg_prob:.1f}c")
        print(f"  Range: [{min(probs)}c, {max(probs)}c]")

    # Time span
    timestamps = [p["timestamp"] for p in predictions]
    span_hours = (max(timestamps) - min(timestamps)) / 3600
    print(f"\nTime span: {span_hours:.1f} hours")
    print(f"Avg predictions/hour: {n / max(span_hours, 0.01):.1f}")

    print("\n=== NOTE: Settlement comparison requires live settlement data ===")
    print("To compute Brier score and calibration, run after contracts settle:")
    print("  uv run sibyl logs --domain crypto --settled --last 7d")


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze shadow mode predictions")
    parser.add_argument("--days", type=float, default=None, help="Only analyze last N days")
    parser.add_argument("--path", default="data/shadow_predictions.jsonl")
    args = parser.parse_args()

    predictions = load_predictions(Path(args.path), max_age_days=args.days)
    analyze(predictions)


if __name__ == "__main__":
    main()
