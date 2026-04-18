"""Festina source adapter for Sibyl's Equities v7 LambdaRank model.

Reads pre-computed predictions from a JSON artifact written by a separate
scoring job. The adapter is read-only — it does not run inference — so the
Festina weekly pipeline stays fast and decoupled from the price /
fundamental / feature data-fetcher stack. Running inference inline would
make a single `sibyl festina run` a 10-minute job; deferring scoring to a
dedicated step (e.g. a nightly systemd timer that writes the artifact)
keeps the weekly briefing in the sub-second regime and lets the scoring
job be rerun independently when the model changes.

Artifact format (JSON):

    {
      "as_of": "2026-04-18T12:00:00+00:00",
      "trained_at": "2026-03-22T10:20:12+00:00",
      "model_version": "equities_v7",
      "scores": {"AAPL": 1.234, "MSFT": 0.891, ...}
    }

Magnitude: raw LambdaRank scores are unbounded real numbers; we min-max
normalize across the ARTIFACT universe (not the requested-tickers slice,
so the top of the universe always hits +1 and the bottom -1 regardless of
what subset Festina asked for), then shift to signed [-1, +1].

Acceleration: cross-sectional z-score of per-ticker magnitude delta vs the
previous run. Tickers absent from the previous run contribute
acceleration=0.0 (we cannot distinguish "new to universe" from "no
observable change"; 0 is the conservative default).

Decay: exponential from `as_of` in the artifact to the caller's `as_of`,
with a 30-day half-life. Equities v7 is a cross-sectional factor model
whose feature inputs (fundamentals, 252d momentum) turn over slowly;
sharper decay would over-penalize a weekly-scoring cadence.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from pathlib import Path

from sibyl.trading.festina import SignalValue

logger = logging.getLogger(__name__)


class EquitiesV7Source:
    """SignalSource adapter for Equities v7 predictions on disk."""

    name: str = "equities_v7"
    halflife_days: float = 30.0

    def __init__(
        self,
        predictions_path: Path | str,
        previous_predictions_path: Path | str | None = None,
    ) -> None:
        """
        Args:
            predictions_path: Latest scoring artifact.
            previous_predictions_path: Prior run's artifact, used for
                acceleration. If omitted or missing on disk, acceleration
                is 0.0 for every ticker (i.e. the composite treats this
                source as a pure magnitude signal on first run).
        """
        self._predictions_path = Path(predictions_path)
        self._previous_predictions_path = (
            Path(previous_predictions_path) if previous_predictions_path else None
        )

    def fetch(
        self,
        tickers: list[str],
        as_of: datetime,
    ) -> dict[str, SignalValue]:
        """Produce SignalValues for `tickers` from the stored artifact.

        Returns `{}` (and logs a warning) when the predictions file is
        missing — the composite's `min_sources` guard handles the gap
        without erroring. A missing file is a "no data this week" signal,
        not a crash condition.
        """
        if not self._predictions_path.exists():
            logger.warning("Equities v7 predictions file not found: %s", self._predictions_path)
            return {}

        payload = json.loads(self._predictions_path.read_text())
        scores_by_ticker: dict[str, float] = payload["scores"]
        observed_at = datetime.fromisoformat(payload["as_of"])

        if not scores_by_ticker:
            return {}

        prev_scores = self._load_previous_scores()

        magnitudes_now = self._normalize_to_signed(scores_by_ticker)
        magnitudes_prev = self._normalize_to_signed(prev_scores) if prev_scores else {}

        # Cross-sectional acceleration: z-score per-ticker magnitude delta
        # across the union of tickers that appear in both runs.
        deltas = {
            t: magnitudes_now[t] - magnitudes_prev[t]
            for t in magnitudes_now
            if t in magnitudes_prev
        }
        mean_delta, sigma_delta = _mean_and_sigma(deltas.values()) if deltas else (0.0, 1.0)

        decay = SignalValue.decay_from_age(observed_at, self.halflife_days, as_of)

        requested = set(tickers)
        result: dict[str, SignalValue] = {}
        for ticker in magnitudes_now:
            if ticker not in requested:
                continue
            raw_delta = deltas.get(ticker)
            if raw_delta is None:
                acceleration = 0.0
            else:
                acceleration = (raw_delta - mean_delta) / sigma_delta
            result[ticker] = SignalValue(
                magnitude=magnitudes_now[ticker],
                decay=decay,
                acceleration=acceleration,
                source=self.name,
                observed_at=observed_at,
            )
        return result

    def _load_previous_scores(self) -> dict[str, float]:
        if not self._previous_predictions_path or not self._previous_predictions_path.exists():
            return {}
        payload = json.loads(self._previous_predictions_path.read_text())
        return payload.get("scores", {})

    @staticmethod
    def _normalize_to_signed(raw_scores: dict[str, float]) -> dict[str, float]:
        """Min-max normalize across the artifact universe to signed [-1, +1].

        Degenerate case (all scores equal) returns 0.0 for every ticker —
        no signal, as intended.
        """
        if not raw_scores:
            return {}
        values = list(raw_scores.values())
        s_min, s_max = min(values), max(values)
        span = s_max - s_min
        if span == 0.0:
            return dict.fromkeys(raw_scores, 0.0)
        return {ticker: 2.0 * (score - s_min) / span - 1.0 for ticker, score in raw_scores.items()}


def _mean_and_sigma(values) -> tuple[float, float]:
    """Sample mean and corrected-sample-sigma. Sigma floored at 1.0 to avoid
    division-by-zero propagating a cross-sectional collapse into inf
    accelerations."""
    vals = list(values)
    n = len(vals)
    if n == 0:
        return 0.0, 1.0
    mean = sum(vals) / n
    if n < 2:
        return mean, 1.0
    var = sum((v - mean) ** 2 for v in vals) / (n - 1)
    sigma = math.sqrt(var) if var > 0 else 1.0
    return mean, max(sigma, 1e-9)  # 1e-9 floor so tiny variance doesn't explode
