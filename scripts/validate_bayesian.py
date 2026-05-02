"""Out-of-sample validation for a Bayesian artifact, gated by Brier + ECE.

Lessons learned: an unvalidated Bayesian artifact in the predict path is
the same trap as an unvalidated Beta refit. A miscalibrated artifact —
even one that loads cleanly — can shift the blended probability away from
truth, hurting Kelly sizing and edge selection. This script answers
"should we trust this artifact in production?" with a concrete OOS gate
*before* it's wired into LiveTrader.

Method:
    1. Load the artifact from disk.
    2. Pull held-out feature rows + outcomes from the domain's training
       parquet (or a regenerated newer slice — see Phase 2 below).
    3. For each row: predict_single(features, expert.feature_names).
    4. Compute Brier, log-loss, ECE on the held-out set.
    5. Compare against the market-implied baseline (raw 0.5 = max-entropy
       binary; for prediction markets, mid-price would be used in Phase 2).
    6. Print activation gate decision.

Phase 1 (this script):
    Uses chronological 80/20 holdout of the Bayesian's *training* parquet.
    This is **in-sample holdout** with respect to the training distribution
    — it tests "does the artifact generalize within the distribution it
    saw during training?" but not "does it generalize to genuinely new
    market regimes?". Use for sanity-check only.

Phase 2 (future work):
    Regenerate features for dates strictly *after* the artifact's
    training cutoff, using ``scripts/export_crypto_bayesian_data.py``
    with ``--start-date <cutoff+1>``. This gives true post-training OOS.
    Required before any production activation.

Usage::

    cd /home/sibyl/sibyl
    set -a && . .env && set +a

    uv run python scripts/validate_bayesian.py --domain crypto

Domains supported:
    crypto — uses data/crypto/bayesian_training.parquet,
             models/crypto_bayesian_v1/bayesian/

Activation gate:
    PASS  if  OOS Brier < 0.245 AND OOS ECE < 0.05
    The 0.245 threshold is "noticeably better than coin-flip Brier of
    0.25" — tightens as we accumulate more validation history.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Calibration metrics
# ---------------------------------------------------------------------------


def brier(probs: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((probs - y) ** 2))


def log_loss(probs: np.ndarray, y: np.ndarray, eps: float = 1e-12) -> float:
    p = np.clip(probs, eps, 1.0 - eps)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1.0 - p)))


def expected_calibration_error(probs: np.ndarray, y: np.ndarray, n_bins: int = 10) -> float:
    """ECE: weighted average gap between predicted prob and empirical rate per bin."""
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    bin_ids = np.digitize(probs, bins) - 1
    bin_ids = np.clip(bin_ids, 0, n_bins - 1)
    n = len(probs)
    ece = 0.0
    for b in range(n_bins):
        mask = bin_ids == b
        count = int(mask.sum())
        if count == 0:
            continue
        avg_p = float(probs[mask].mean())
        avg_y = float(y[mask].mean())
        ece += (count / n) * abs(avg_p - avg_y)
    return float(ece)


# ---------------------------------------------------------------------------
# Domain dispatch
# ---------------------------------------------------------------------------


@dataclass
class ValidationData:
    features: pd.DataFrame  # one row per observation
    outcomes: np.ndarray  # 0/1
    feature_names: list[str]


def load_crypto_validation_data(parquet_path: str | None = None) -> tuple[Any, ValidationData]:
    """Load crypto Bayesian artifact + chronological holdout data.

    Default uses the original training parquet at
    ``data/crypto/bayesian_training.parquet`` for in-sample-distribution
    holdout (Phase 1). Pass ``parquet_path`` to a regenerated post-cutoff
    parquet (e.g. ``data/crypto/bayesian_validation_phase2.parquet``) to
    run Phase 2 on data the artifact never saw.
    """
    from sibyl.domains.crypto.bayesian_expert import CryptoBayesianExpert

    artifact_dir = Path("models/crypto_bayesian_v1/bayesian")
    if not (artifact_dir / "posterior.json").exists():
        raise FileNotFoundError(
            f"No artifact at {artifact_dir}/posterior.json. Train the "
            f"Bayesian first via the R script bayesian/train_crypto.R."
        )
    expert = CryptoBayesianExpert.load(artifact_dir)

    parquet = Path(parquet_path) if parquet_path else Path("data/crypto/bayesian_training.parquet")
    if not parquet.exists():
        raise FileNotFoundError(
            f"No training data at {parquet}. Generate via scripts/export_crypto_bayesian_data.py."
        )
    df = pd.read_parquet(parquet)
    if "outcome" not in df.columns:
        raise ValueError(f"{parquet} missing 'outcome' column")

    feature_cols = [c for c in df.columns if c != "outcome"]
    return expert, ValidationData(
        features=df[feature_cols],
        outcomes=df["outcome"].astype(int).to_numpy(),
        feature_names=feature_cols,
    )


_DOMAIN_LOADERS = {
    "crypto": load_crypto_validation_data,
}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def run_validation(
    expert: Any,
    data: ValidationData,
    *,
    holdout_frac: float,
) -> dict[str, float]:
    """Predict on the chronological holdout slice; compute metrics.

    expert is expected to be already loaded and `is_fitted == True`.
    """
    n_total = len(data.outcomes)
    n_test = max(int(round(n_total * holdout_frac)), 50)
    if n_test >= n_total:
        raise ValueError(f"holdout_frac too large: n_test={n_test} >= n_total={n_total}")
    n_train = n_total - n_test

    # The artifact's trained feature_names define the input expected by
    # predict_single. We pass the full feature dict; predict_single picks
    # what it needs and substitutes 0.0 for any missing key.
    bay_names = expert.feature_names

    test_slice = data.features.iloc[n_train:].reset_index(drop=True)
    test_y = data.outcomes[n_train:]

    probs = np.empty(n_test, dtype=np.float64)
    for i, row in test_slice.iterrows():
        feat = {k: float(v) for k, v in row.items() if pd.notna(v)}
        probs[i] = expert.predict_single(feat, bay_names)

    metrics = {
        "n_total": float(n_total),
        "n_train_reference": float(n_train),
        "n_test": float(n_test),
        "test_base_rate": float(np.mean(test_y)),
        "test_mean_prob": float(np.mean(probs)),
        "brier": brier(probs, test_y),
        "log_loss": log_loss(probs, test_y),
        "ece": expected_calibration_error(probs, test_y),
    }

    # Baselines: max-entropy (always 0.5) and base-rate (always = train_y mean).
    baseline_train_rate = float(data.outcomes[:n_train].mean())
    metrics["baseline_05_brier"] = brier(np.full(n_test, 0.5), test_y)
    metrics["baseline_base_rate_brier"] = brier(np.full(n_test, baseline_train_rate), test_y)
    return metrics


def gate(metrics: dict[str, float], *, max_brier: float, max_ece: float) -> tuple[str, bool]:
    brier_v = metrics["brier"]
    ece_v = metrics["ece"]
    if brier_v < max_brier and ece_v < max_ece:
        return (
            f"PASS — Brier {brier_v:.4f} < {max_brier} AND ECE {ece_v:.4f} < {max_ece}",
            True,
        )
    fails = []
    if not (brier_v < max_brier):
        fails.append(f"Brier {brier_v:.4f} >= {max_brier}")
    if not (ece_v < max_ece):
        fails.append(f"ECE {ece_v:.4f} >= {max_ece}")
    return (f"FAIL — {'; '.join(fails)}", False)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--domain", required=True, choices=sorted(_DOMAIN_LOADERS))
    p.add_argument(
        "--parquet",
        type=str,
        default=None,
        help="Override parquet path. Phase 2 example: "
        "data/crypto/bayesian_validation_phase2.parquet "
        "(regenerated with current data, post-training-cutoff slice).",
    )
    p.add_argument(
        "--holdout-frac",
        type=float,
        default=0.20,
        help="Fraction of chronologically-last rows to use as OOS test set.",
    )
    p.add_argument(
        "--max-brier",
        type=float,
        default=0.245,
        help="Activation gate: OOS Brier must be strictly below this.",
    )
    p.add_argument(
        "--max-ece",
        type=float,
        default=0.05,
        help="Activation gate: OOS ECE must be strictly below this.",
    )
    args = p.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    loader = _DOMAIN_LOADERS[args.domain]
    if args.parquet is not None:
        # Loaders that accept a parquet override use that; others ignore it.
        try:
            expert, data = loader(args.parquet)
        except TypeError:
            logger.warning("Loader for %s does not accept --parquet; using default", args.domain)
            expert, data = loader()
    else:
        expert, data = loader()
    if not expert.is_fitted:
        logger.error("Bayesian expert not fitted — refusing to validate")
        return 2

    metrics = run_validation(expert, data, holdout_frac=args.holdout_frac)
    verdict, passes = gate(metrics, max_brier=args.max_brier, max_ece=args.max_ece)

    print()
    print("=" * 64)
    print(f"BAYESIAN VALIDATION — domain={args.domain}")
    print("=" * 64)
    print(f"  Artifact: models/{args.domain}_bayesian_v1/bayesian/posterior.json")
    print(f"  Train (reference):     {int(metrics['n_train_reference'])} rows")
    print(f"  OOS test:              {int(metrics['n_test'])} rows (most recent)")
    print()
    print(f"  Test base rate:        {metrics['test_base_rate']:.3f}")
    print(f"  Test mean prediction:  {metrics['test_mean_prob']:.3f}")
    print()
    print("  OOS metrics (lower = better; ECE is unsigned):")
    print(f"    Brier:               {metrics['brier']:.4f}")
    print(f"    Log-loss:            {metrics['log_loss']:.4f}")
    print(f"    ECE (10 bins):       {metrics['ece']:.4f}")
    print()
    print("  Baselines:")
    print(f"    P=0.5 always:        Brier {metrics['baseline_05_brier']:.4f}")
    print(f"    Train base rate:     Brier {metrics['baseline_base_rate_brier']:.4f}")
    print()
    print(f"  Activation gate:       {verdict}")
    print()
    print(
        "  Caveat: this is in-sample distribution holdout. True post-training\n"
        "  OOS requires Phase 2 — regenerate features from data > training\n"
        "  cutoff and re-run."
    )

    return 0 if passes else 1


if __name__ == "__main__":
    sys.exit(main())
