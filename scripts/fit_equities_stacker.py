"""Fit a DirichletStacker for the equities production blend.

Equities v7 model.py already loads ``models/<dir>/stacker.json`` if
present and calls ``DirichletStacker.combine()`` instead of the
50/50 fallback. This script produces that artifact.

Inputs:
    A JSONL file of settled (xgb_prob, bayesian_prob, [v9_prob,]
    outcome) tuples, one per settled equities prediction.

    Format:
        {"xgb_prob": 0.62, "bayesian_prob": 0.55, "outcome": true,
         "settled_at": "2026-04-21T16:00:00+00:00", "ticker": "AAPL"}

    Source for now: PerModelTracker doesn't record per-expert
    probabilities, so this requires a deliberate logging path that
    captures both expert outputs at predict time + writes the outcome
    after settlement. Until that logger is built (separate task), the
    stacker stays unbuilt — the 50/50 fallback is the right behavior
    given the lack of data.

Held-out gate:
    Same OOS discipline as scripts/refit_beta_cal.py — fit on first
    80%, evaluate Brier on last 20%. Write artifact only if the
    stacker beats the 50/50 fallback by >= ``--min-improvement``
    (default 0.005 Brier). Failed gate logs a CRITICAL alert and
    exits non-zero.

Why the gate matters:
    Crypto's stacker was disabled because a 2-input Dirichlet over
    poorly-correlated experts produced miscalibrated outputs worse
    than either component (CLAUDE.md L325). The OOS gate ensures we
    don't repeat that mistake for equities.

Usage::

    uv run python scripts/fit_equities_stacker.py \\
        --input data/equities/settled_predictions.jsonl \\
        --output models/equities_v7/stacker.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


def _brier(probs: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((probs - y) ** 2))


def fit_and_gate(
    inputs: list[dict],
    *,
    train_frac: float = 0.8,
    min_improvement: float = 0.005,
) -> tuple[object | None, dict]:
    """Fit stacker on train fraction, gate on held-out tail.

    Returns ``(stacker_or_None, metrics)``. ``stacker is None`` when
    the OOS gate rejects.
    """
    from sibyl.learning.dirichlet_stacker import DirichletStacker

    if not inputs:
        return None, {"error": "no inputs"}

    n = len(inputs)
    n_train = int(round(n * train_frac))
    if n_train < 50 or (n - n_train) < 25:
        return None, {"error": f"too few rows: train={n_train} test={n - n_train} (need >=50/>=25)"}

    train = inputs[:n_train]
    test = inputs[n_train:]

    # Train: fit Dirichlet over (xgb, bayesian[, v9])
    expert_keys = ["xgb_prob", "bayesian_prob"]
    if all("v9_prob" in row for row in train + test):
        expert_keys.append("v9_prob")

    train_outcomes = [int(bool(row["outcome"])) for row in train]
    stacker = DirichletStacker()
    # Renamed expert keys to match crypto's predict-path convention
    stacker_inputs = [{k.replace("_prob", ""): row[k] for k in expert_keys} for row in train]
    for inputs_row, outcome in zip(stacker_inputs, train_outcomes, strict=True):
        stacker.update(inputs_row, outcome=bool(outcome), ticker="EQUITIES")

    # OOS evaluation
    test_outcomes = np.array([int(bool(row["outcome"])) for row in test])
    test_stacker_probs = np.array(
        [
            stacker.combine(
                {k.replace("_prob", ""): row[k] for k in expert_keys},
                ticker="EQUITIES",
            )
            for row in test
        ]
    )
    # 50/50 fallback baseline (just XGB + Bayesian, ignoring v9 if present)
    test_baseline_probs = np.array(
        [0.5 * row["xgb_prob"] + 0.5 * row["bayesian_prob"] for row in test]
    )

    stacker_brier = _brier(test_stacker_probs, test_outcomes)
    baseline_brier = _brier(test_baseline_probs, test_outcomes)
    improvement = baseline_brier - stacker_brier

    metrics = {
        "n_train": n_train,
        "n_test": len(test),
        "expert_keys": expert_keys,
        "stacker_oos_brier": stacker_brier,
        "baseline_oos_brier": baseline_brier,
        "improvement": improvement,
        "min_improvement_gate": min_improvement,
    }

    if improvement < min_improvement:
        return None, {
            **metrics,
            "verdict": (
                f"REJECT: OOS Brier improvement {improvement:.4f} < gate {min_improvement}; "
                f"keeping 50/50 fallback"
            ),
        }
    return stacker, {**metrics, "verdict": "PASS"}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--input", type=Path, required=True, help="JSONL of settled predictions")
    p.add_argument("--output", type=Path, required=True, help="stacker.json output path")
    p.add_argument("--min-improvement", type=float, default=0.005)
    p.add_argument("--train-frac", type=float, default=0.8)
    p.add_argument("--apply", action="store_true", help="Write the artifact if gate passes")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    if not args.input.exists():
        logger.error("Input file not found: %s", args.input)
        return 2

    inputs: list[dict] = []
    for line in args.input.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            inputs.append(json.loads(line))
        except json.JSONDecodeError:
            logger.warning("Skipping malformed JSONL line")

    stacker, metrics = fit_and_gate(
        inputs,
        train_frac=args.train_frac,
        min_improvement=args.min_improvement,
    )

    print(json.dumps(metrics, indent=2))

    if stacker is None:
        logger.warning("OOS gate REJECT — artifact not written")
        return 1

    if not args.apply:
        logger.info("Gate PASS but --apply not set; artifact not written")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    stacker.save(args.output)
    logger.info("Wrote stacker artifact to %s", args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
