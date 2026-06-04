"""Shared base for file-backed Festina SignalSource adapters.

Many Festina sources (Equities v7, accumulation, fundamentals) are most
usefully computed out-of-band — scoring jobs write a JSON artifact
nightly, and the Festina weekly runner simply reads whatever was left
there. This base class captures the shared machinery so each concrete
adapter is reduced to declaring its `name`, `halflife_days`, and (if
needed) a custom normalization.

Artifact format (canonical):

    {
      "as_of": "2026-04-18T12:00:00+00:00",
      "source": "equities_v7",          # matches Festina weight key
      "scores": {"AAPL": 1.234, "MSFT": 0.891, ...},
      "uncertainty": {"AAPL": 0.12, "MSFT": 0.31, ...}   # OPTIONAL
    }

The optional `uncertainty` map carries a per-ticker prediction-uncertainty
width (e.g. a Venn-ABERS interval half-width or a Bayesian posterior std).
It is plumbed onto each SignalValue and blended into ConvictionScore.uncertainty
so the allocator can shrink less-certain names. Absent or partial maps default
to 0.0 (no shrink) — so an existing scores-only artifact keeps its current
behaviour exactly.

Any additional metadata (e.g. `trained_at`, `model_version`) is permitted
and ignored by the base class.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from sibyl.trading.festina import SignalValue

logger = logging.getLogger(__name__)


class FileBackedSource:
    """Base for SignalSource adapters that read pre-computed scores from disk.

    Subclasses set the class attributes `name` and `halflife_days`. Override
    `_normalize` if min-max-to-signed is not the right mapping for the
    source's raw values (e.g. a count-based signal that's already in
    [0, 1] and should be centered around its median rather than its range).

    Caveat on the default `_normalize`: cross-sectional min-max on the
    previous run uses the previous artifact's own min/max, not the current
    run's. A ticker's acceleration therefore conflates its intrinsic rank
    change with universe-composition shifts between runs. For a slowly-
    evolving universe (e.g. S&P 500 membership) the practical impact is
    small, but override with a percentile-rank-based normalizer if you
    need composition invariance.
    """

    # Enforced at class-creation time by __init_subclass__ below.
    name: ClassVar[str]
    halflife_days: ClassVar[float]

    def __init_subclass__(cls, **kwargs: object) -> None:
        # Fail at class-definition time if a subclass forgets the contract.
        # Without this guard, a missing class attribute surfaces as a buried
        # AttributeError during fetch(), which is much harder to diagnose.
        super().__init_subclass__(**kwargs)
        if not isinstance(getattr(cls, "name", None), str):
            raise TypeError(f"{cls.__name__} must declare class attribute 'name: str'")
        halflife = getattr(cls, "halflife_days", None)
        if not isinstance(halflife, (int, float)) or isinstance(halflife, bool):
            raise TypeError(f"{cls.__name__} must declare class attribute 'halflife_days: float'")
        if halflife <= 0:
            raise ValueError(f"{cls.__name__}.halflife_days must be positive, got {halflife}")

    def __init__(
        self,
        predictions_path: Path | str,
        previous_predictions_path: Path | str | None = None,
    ) -> None:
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
        missing. The composite's `min_sources` guard handles the gap.
        """
        if not self._predictions_path.exists():
            logger.warning(
                "%s predictions file not found: %s",
                self.name,
                self._predictions_path,
            )
            return {}

        # Any artifact-parsing failure is logged and returns {} so the
        # weekly run stays alive — a single corrupt source file should
        # not tear down a multi-source briefing. The composite's
        # min_sources guard handles the gap.
        try:
            payload = json.loads(self._predictions_path.read_text())
            scores_by_ticker: dict[str, float] = payload["scores"]
            observed_at = datetime.fromisoformat(payload["as_of"])
            # Optional per-ticker uncertainty width. Missing/partial -> 0.0
            # (no shrink), preserving scores-only artifacts byte-for-byte.
            uncertainty_by_ticker: dict[str, float] = payload.get("uncertainty") or {}
        except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
            logger.warning(
                "%s artifact at %s is malformed (%s); source produces no readings",
                self.name,
                self._predictions_path,
                exc,
            )
            return {}

        if not scores_by_ticker:
            return {}

        prev_scores = self._load_previous_scores()

        magnitudes_now = self._normalize(scores_by_ticker)
        magnitudes_prev = self._normalize(prev_scores) if prev_scores else {}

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
            acceleration = 0.0 if raw_delta is None else (raw_delta - mean_delta) / sigma_delta
            # Coerce uncertainty to a finite, non-negative width; a malformed
            # entry degrades to 0.0 (no shrink) rather than failing the source.
            raw_unc = uncertainty_by_ticker.get(ticker, 0.0)
            try:
                unc = float(raw_unc)
            except (TypeError, ValueError):
                unc = 0.0
            if not math.isfinite(unc) or unc < 0.0:
                unc = 0.0
            result[ticker] = SignalValue(
                magnitude=magnitudes_now[ticker],
                decay=decay,
                acceleration=acceleration,
                source=self.name,
                observed_at=observed_at,
                uncertainty=unc,
            )
        return result

    def _load_previous_scores(self) -> dict[str, float]:
        if not self._previous_predictions_path or not self._previous_predictions_path.exists():
            return {}
        payload = json.loads(self._previous_predictions_path.read_text())
        scores: dict[str, float] = payload.get("scores", {})
        return scores

    def _normalize(self, raw_scores: dict[str, float]) -> dict[str, float]:
        """Default normalization: min-max across the artifact universe then
        shift to signed [-1, +1]. Constant universe → all zeros.

        Override for sources whose raw values don't benefit from cross-
        sectional min-max (e.g. already-normalized probabilities, count-
        based flows where 0 is a meaningful center).
        """
        return _min_max_to_signed(raw_scores)


def _min_max_to_signed(raw_scores: dict[str, float]) -> dict[str, float]:
    """Min-max normalize across the universe to signed [-1, +1]."""
    if not raw_scores:
        return {}
    values = list(raw_scores.values())
    s_min, s_max = min(values), max(values)
    span = s_max - s_min
    if span == 0.0:
        return dict.fromkeys(raw_scores, 0.0)
    return {ticker: 2.0 * (score - s_min) / span - 1.0 for ticker, score in raw_scores.items()}


def _mean_and_sigma(values) -> tuple[float, float]:
    """Sample mean and corrected-sample-sigma. Sigma floored at 1e-9 to
    avoid tiny-variance explosions. Returns (0.0, 1.0) on empty input."""
    vals = list(values)
    n = len(vals)
    if n == 0:
        return 0.0, 1.0
    mean = sum(vals) / n
    if n < 2:
        return mean, 1.0
    var = sum((v - mean) ** 2 for v in vals) / (n - 1)
    sigma = math.sqrt(var) if var > 0 else 1.0
    return mean, max(sigma, 1e-9)
