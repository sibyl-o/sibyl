"""Build a per-model rolling recalibrator from recent settled outcomes.

The crypto cohort's static train-time ``BetaCalibrator`` does not track the live
base rate (diagnosed 2026-06-18: a ~0.24→0.46 base-rate shift drove negative
Brier-skill despite a real ranking signal). This module rebuilds a fresh
:class:`~sibyl.learning.calibration.BayesianCalibrationTracker` per model from a
recent window of `validator_outcomes.jsonl` (the (prediction, settled-outcome)
ledger), so the recalibration tracks drift instead of averaging stale regimes.

Window-**rebuild** (not accumulate): each refit reads only the last ``window_days``
of settled rows, so the polluted pre-2026-06-02 bracket-mis-spec era ages out.

Fail-soft: any read error, or fewer than ``MIN_ROWS`` qualifying rows, returns
``None`` — the predictor then simply skips the rolling layer (no-op, never a wrong
adjustment).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.learning.calibration import BayesianCalibrationTracker

logger = logging.getLogger(__name__)

# Minimum qualifying rows before a rolling tracker is built at all (below this the
# per-bucket posteriors are too thin to trust → skip, fail-closed).
MIN_ROWS = 200
ROLLING_SIDECAR = "rolling_calibrator.json"


def _parse_ts(s: object) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        ts = datetime.fromisoformat(s)
    except ValueError:
        return None
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts


def build_rolling_calibrator(
    model_id: str,
    *,
    outcomes_path: str | Path = "data/validator_outcomes.jsonl",
    window_days: int = 30,
    model_dir: str | Path | None = None,
    min_rows: int = MIN_ROWS,
    n_buckets: int = 10,
) -> BayesianCalibrationTracker | None:
    """Build (and optionally persist) a rolling recalibrator for ``model_id``.

    Reads ``(signal_predicted_prob, actual_outcome_yes)`` rows for ``model_id`` from
    ``outcomes_path``, keeps those within ``window_days`` of the latest settled row,
    and builds a fresh ``BayesianCalibrationTracker``. Returns ``None`` (fail-soft) on
    any read error or when fewer than ``min_rows`` qualifying rows exist. When
    ``model_dir`` is given, also writes ``<model_dir>/rolling_calibrator.json``.
    """
    rows: list[tuple[float, int, datetime | None]] = []
    try:
        with open(outcomes_path) as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if r.get("model_id") != model_id:
                    continue
                # Prefer the pre-rolling ``calibrated_prob`` (recorded by the
                # predictor when the rolling layer is APPLIED) over the emitted
                # ``signal_predicted_prob``. This makes the refit loop-safe BY
                # CONSTRUCTION: it always buckets on the static-calibrated prob,
                # so a promoted (flag-on) cohort can't recalibrate-the-recalibrated.
                # Shadow rows have no ``calibrated_prob`` → fall back to the
                # emitted prob (which is the static prob in shadow mode).
                p = r.get("calibrated_prob")
                if not isinstance(p, (int, float)) or isinstance(p, bool):
                    p = r.get("signal_predicted_prob")
                y = r.get("actual_outcome_yes")
                if not isinstance(p, (int, float)) or isinstance(p, bool):
                    continue
                if not isinstance(y, bool):
                    continue
                rows.append((float(p), 1 if y else 0, _parse_ts(r.get("settled_at"))))
    except OSError as exc:
        logger.warning("rolling calib: cannot read %s for %s: %s", outcomes_path, model_id, exc)
        return None

    # Window-rebuild relative to the latest settled row (avoids wall-clock coupling
    # and is deterministic for a fixed ledger). Rows without a parseable timestamp
    # are kept only when no windowing is possible.
    stamped_ts = [t[2] for t in rows if t[2] is not None]
    if window_days is not None and stamped_ts:
        cutoff = max(stamped_ts) - timedelta(days=window_days)
        n_unstamped = sum(1 for t in rows if t[2] is None)
        rows = [t for t in rows if t[2] is not None and t[2] >= cutoff]
        if n_unstamped:
            logger.debug(
                "rolling calib: %s dropped %d un-timestamped rows during windowing",
                model_id,
                n_unstamped,
            )

    if len(rows) < min_rows:
        logger.info(
            "rolling calib: %s has %d qualifying rows (< %d) — skipped",
            model_id,
            len(rows),
            min_rows,
        )
        return None

    tracker = BayesianCalibrationTracker.from_observations(
        [p for p, _, _ in rows], [y for _, y, _ in rows], n_buckets=n_buckets
    )
    if model_dir is not None:
        path = Path(model_dir) / ROLLING_SIDECAR
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tracker.save(path)
            logger.info(
                "rolling calib: wrote %s (%d rows, ece=%.4f)", path, len(rows), tracker.ece()
            )
        except OSError as exc:
            logger.warning("rolling calib: failed to write %s: %s", path, exc)
    return tracker


__all__ = ["MIN_ROWS", "ROLLING_SIDECAR", "build_rolling_calibrator"]
