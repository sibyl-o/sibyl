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

# Identifies the default cross-sectional normalizer in the composite config hash
# (runner._hash_composite_config). The normalizer is part of the "signal blend":
# changing it reshapes every composite, so runs before/after must hash distinctly
# or the composite-IC backtest would splice two incomparable magnitude regimes
# under one history. Bump this string if the default _normalize changes.
DEFAULT_NORMALIZER_NAME = "percentile_rank"


class FileBackedSource:
    """Base for SignalSource adapters that read pre-computed scores from disk.

    Subclasses set the class attributes `name` and `halflife_days`. The default
    `_normalize` is cross-sectional **percentile-rank** to signed [-1, +1]
    (outlier-immune, composition-robust). Override it only if the source's raw
    values shouldn't be cross-sectionally ranked — e.g. an already-calibrated
    probability whose absolute level, not its rank, is the signal; the
    outlier-fragile `_min_max_to_signed` remains available for such cases.

    Note on acceleration: `fetch` re-normalizes both the current and previous
    artifacts each run, so a ticker's acceleration is a rank delta. Percentile-
    rank makes this delta composition-robust (the exact property cross-sectional
    rank was chosen for) — a universe-membership change shifts every percentile
    slightly, but far less than min-max, which a single new extreme can swing.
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
        """Default normalization: percentile-rank across the artifact universe,
        shifted to signed [-1, +1]. Constant universe → all zeros.

        Percentile-rank (not min-max) is the default because a single extreme
        raw value collapses min-max toward the universe median — e.g. one
        options-flow print ~900× the median crushed every other name to the
        negative half, deflating the whole composite below the conviction gate
        and silently emptying the Festina book (2026-06-09 dormancy). Rank is
        outlier-immune (an extreme value is just "rank 1.0") and composition-
        robust, the property the class docstring already prescribes.

        Override for sources whose raw values shouldn't be cross-sectionally
        ranked (e.g. an already-calibrated probability where the absolute level,
        not the rank, carries the signal) — `_min_max_to_signed` remains
        available for that.
        """
        return _percentile_rank_to_signed(raw_scores)


def _percentile_rank_to_signed(raw_scores: dict[str, float]) -> dict[str, float]:
    """Percentile-rank normalize across the universe to signed [-1, +1].

    Each ticker maps to ``2·p − 1`` where ``p`` is its average-rank percentile in
    [0, 1] (min → −1, max → +1, median → 0). Tied raw values share their average
    rank. A constant or single-element universe → all zeros (the median). Unlike
    `_min_max_to_signed`, a lone outlier cannot dominate: it is simply the top
    rank, and the rest of the universe still spreads uniformly across [−1, +1].
    """
    # Drop non-finite raw scores BEFORE ranking. A NaN sorts unpredictably (all
    # NaN comparisons are False), which would corrupt every other ticker's rank
    # in a key-order-dependent way. And unlike min-max — where a NaN propagates
    # to a NaN magnitude that trips SignalValue's fail-loud finite guard — a
    # silently-misranked finite value would slip past it. So a non-finite raw
    # score yields NO reading for that ticker (treated as missing, absorbed by
    # the composite's redistribution), with a logged warning for visibility.
    finite = {t: v for t, v in raw_scores.items() if math.isfinite(v)}
    dropped = len(raw_scores) - len(finite)
    if dropped:
        logger.warning("percentile-rank: dropped %d non-finite raw score(s)", dropped)
    n = len(finite)
    if n == 0:
        return {}
    if n == 1:
        return dict.fromkeys(finite, 0.0)
    ordered = sorted(finite.items(), key=lambda kv: kv[1])
    denom = n - 1
    ranks: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and ordered[j + 1][1] == ordered[i][1]:
            j += 1  # extend the tie group [i, j]
        avg_pos = (i + j) / 2.0  # average rank shared by the tie group
        signed = 2.0 * (avg_pos / denom) - 1.0
        for k in range(i, j + 1):
            ranks[ordered[k][0]] = signed
        i = j + 1
    return ranks


def _min_max_to_signed(raw_scores: dict[str, float]) -> dict[str, float]:
    """Min-max normalize across the universe to signed [-1, +1].

    Retained for sources that override `_normalize` to opt out of percentile-rank.
    Outlier-fragile: a single extreme value collapses the rest toward the median.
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
