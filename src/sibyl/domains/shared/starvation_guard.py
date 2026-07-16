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

import logging
import os
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

_DEFAULT_STARVED_NAN_RATIO = 0.30
_ENV_VAR = "SIBYL_MODEL_STARVED_NAN_RATIO"


def _current_threshold() -> float:
    """Resolve the starvation threshold from the env at CALL time.

    Read live (not bound at import) so a no-deploy rollback — ``export
    SIBYL_MODEL_STARVED_NAN_RATIO=1.0`` — takes effect on the next prediction
    without a full module-reload chain (panel 2026-07-13). A malformed env
    value (typo) logs a warning and falls back to the default instead of
    crashing process startup.
    """
    raw = os.environ.get(_ENV_VAR)
    if raw is None:
        return _DEFAULT_STARVED_NAN_RATIO
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "invalid %s=%r — using default %s", _ENV_VAR, raw, _DEFAULT_STARVED_NAN_RATIO
        )
        return _DEFAULT_STARVED_NAN_RATIO


# Snapshot at import for the LOG MESSAGES only (models render "> N% floor").
# The actual gate decision uses ``_current_threshold()`` at call time, so a
# rollback env change is respected without re-import.
STARVED_NAN_RATIO: float = _current_threshold()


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


def is_starved(x: Any, *, threshold: float | None = None) -> tuple[bool, float]:
    """``(starved, nan_ratio)`` for a single-row feature matrix.

    ``starved`` is True when the NaN ratio strictly EXCEEDS ``threshold`` — a
    vector exactly at the threshold is given the benefit of the doubt. When
    ``threshold`` is None (the model call path) it is resolved from the env at
    CALL time so a rollback takes effect without a re-import.
    """
    if threshold is None:
        threshold = _current_threshold()
    ratio = feature_vector_nan_ratio(x)
    return ratio > threshold, ratio
