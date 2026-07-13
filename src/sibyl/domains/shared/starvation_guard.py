"""Feature-vector starvation guard shared by the sports prediction models.

The bug this closes (2026-07-13, ~$75 MLB paper bleed): the sports models build
their feature matrix with ``features.get(col, nan)`` and run XGBoost on it.
XGBoost's NaN default-branches still emit a ~0.5 probability from an all-NaN
row, and each model's confidence is a STATIC function of a trained spread/std
constant (``max(0.1, 1 - std/k)``) — fully DECOUPLED from feature quality. So a
starved vector mints a "fake-confident neutral" (prob ~0.51, conf ~0.55) that:
(i) passes DirectionalStrategy's ``confidence <= 0`` guard, (ii) evades the
observe-only feature-starvation tripwire (which keys on conf ~= 0), and (iii)
sails through PredictionQualityGate — so a real ≥5c edge vs any off-50 market
fires a genuine, negative-EV trade.

The fix is HONEST CONFIDENCE at the source: when the feature vector is mostly
NaN, the model must collapse to its no-edge stub (prob 0.5, conf 0.0) so the
existing conf-based guards do their job. This is a permanent guard — the current
daemon is fed real features (trades real ~0.59 probs) and is NOT starved, so it
changes nothing today; it defuses the recurring serve-starvation landmine
(ADR-021 / ADR-025 keep re-hitting this class).

``STARVED_NAN_RATIO`` is env-overridable for a no-code-deploy rollback: set
``SIBYL_MODEL_STARVED_NAN_RATIO=1.0`` to disable the guard entirely.
"""

from __future__ import annotations

import os
from typing import Any

import numpy as np

# Fraction of NaN feature entries above which a single-row feature vector is
# treated as STARVED (the model reports honest conf=0 instead of fake-confident
# neutral). 0.30 mirrors the model's own NaN-tolerance convention. Env-override
# for rollback without a deploy.
STARVED_NAN_RATIO: float = float(os.environ.get("SIBYL_MODEL_STARVED_NAN_RATIO", "0.30"))


def feature_vector_nan_ratio(x: Any) -> float:
    """Fraction of NaN entries in a (single-row) feature matrix.

    Returns 1.0 for an empty matrix — an empty vector is maximally starved, not
    maximally healthy. Total (never raises): a non-numeric matrix coerces to NaN
    and reads as fully starved, which fails safe toward the honest-stub path.
    """
    try:
        a = np.asarray(x, dtype=float)
    except (TypeError, ValueError):
        return 1.0
    return float(np.isnan(a).mean()) if a.size else 1.0


def is_starved(x: Any, *, threshold: float = STARVED_NAN_RATIO) -> tuple[bool, float]:
    """``(starved, nan_ratio)`` for a single-row feature matrix.

    ``starved`` is True when the NaN ratio strictly EXCEEDS ``threshold`` — a
    vector exactly at the threshold is given the benefit of the doubt.
    """
    ratio = feature_vector_nan_ratio(x)
    return ratio > threshold, ratio
