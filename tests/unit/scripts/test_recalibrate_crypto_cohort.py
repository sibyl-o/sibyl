"""The recalibration proof harness — a DECISION-TIME, outcome-latency held-out
re-measure.

Pins: (1) isotonic recalibration fit on the earlier decisions raises Brier-skill
on the later-decided held-out of a miscalibrated-but-ranked member, and (2) the
split is point-in-time on ``decided_at`` (NOT ``settled_at``) and drops rows
whose outcomes are not yet known at the cutoff.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

_SPEC = importlib.util.spec_from_file_location(
    "recal", Path("scripts/recalibrate_crypto_cohort.py")
)
recal = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(recal)

_BASE = datetime(2026, 7, 1, tzinfo=UTC)


def _rows(n=400, base_rate=0.3, seed=0, horizon_h=24):
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        score = rng.random()
        y = int(score > (1.0 - base_rate))
        p = 0.15 * score  # ranked but crushed toward 0 (the v17 pathology)
        decided = _BASE + timedelta(hours=i)
        settled = decided + timedelta(hours=horizon_h)
        rows.append(
            {
                "domain": "crypto",
                "model_id": "crypto_tft_v17",
                "contract_id": f"KXBTC-{i}",
                "signal_predicted_prob": p,
                "actual_outcome_yes": y,
                "decided_at": decided.isoformat(),
                "settled_at": settled.isoformat(),
            }
        )
    return rows


def test_recalibrate_member_flips_brier_positive_on_holdout():
    rep = recal.recalibrate_member(_rows(seed=1), split_frac=0.7, block=20, n_boot=200, seed=3)
    assert rep["insufficient"] is False
    assert rep["brier_skill_before"] < 0.0  # crushed scale is worse than constant
    assert rep["brier_skill_after"] > rep["brier_skill_before"]  # recal improves it
    assert rep["brier_skill_after"] > 0.0  # and, on this clean stream, flips it positive
    assert rep["recal_helps"] is True  # paired lift CI clears 0
    assert rep["rank_ic"] > 0.0  # real rank signal on the held-out


def test_decision_time_split_respects_outcome_latency():
    rows = _rows(n=200, seed=2, horizon_h=48)
    train, held = recal._decision_time_split(rows, split_frac=0.7)
    cutoff = sorted(r["decided_at"] for r in rows)[int(200 * 0.7)]
    # train decisions are all before the cutoff AND their outcomes are known by it
    assert all(r["decided_at"] < cutoff for r in train)
    assert all(r["settled_at"] <= cutoff for r in train)
    # held-out decisions are all at/after the cutoff (a clean forward window)
    assert all(r["decided_at"] >= cutoff for r in held)
    # the 48h-latency gap (decided before, settled after cutoff) is dropped from train
    assert len(train) + len(held) < len(rows)


def test_insufficient_when_too_few_rows():
    rep = recal.recalibrate_member(_rows(n=10), split_frac=0.7, block=50, n_boot=50, seed=1)
    assert rep["insufficient"] is True
