"""The recalibration proof harness — a temporal-split, held-out re-measure.

Pins the Phase-1 claim: isotonic recalibration fit on the earlier (train) split
raises Brier-skill on the held-out (later) split of a miscalibrated-but-ranked
member, flipping it positive.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np

_SPEC = importlib.util.spec_from_file_location(
    "recal", Path("scripts/recalibrate_crypto_cohort.py")
)
recal = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(recal)


def _rows(n=400, base_rate=0.3, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        score = rng.random()
        y = int(score > (1.0 - base_rate))
        p = 0.15 * score  # ranked but crushed toward 0 (the v17 pathology)
        rows.append(
            {
                "domain": "crypto",
                "model_id": "crypto_tft_v17",
                "contract_id": f"KXBTC-{i}",
                "signal_predicted_prob": p,
                "actual_outcome_yes": y,
                "settled_at": f"2026-07-{1 + i % 28:02d}T00:00:00+00:00",
            }
        )
    return rows


def test_recalibrate_member_flips_brier_positive_on_holdout():
    rep = recal.recalibrate_member(_rows(seed=1), split_frac=0.7, block=20, n_boot=200, seed=3)
    assert rep["insufficient"] is False
    assert rep["brier_skill_before"] < 0.0  # crushed scale is worse than constant
    assert rep["brier_skill_after"] > rep["brier_skill_before"]  # recal improves it
    assert rep["brier_skill_after"] > 0.0  # and flips it positive
    # rank signal survives (isotonic never reverses ordering)
    assert rep["rank_ic_after"] > 0.0


def test_temporal_split_is_time_ordered():
    rows = _rows(n=100, seed=2)
    train, held = recal._temporal_split(rows, split_frac=0.7)
    assert len(train) == 70 and len(held) == 30
    # every train row settles no later than every held row
    assert max(r["settled_at"] for r in train) <= min(r["settled_at"] for r in held)


def test_insufficient_when_too_few_rows():
    rep = recal.recalibrate_member(_rows(n=10), split_frac=0.7, block=50, n_boot=50, seed=1)
    assert rep["insufficient"] is True
