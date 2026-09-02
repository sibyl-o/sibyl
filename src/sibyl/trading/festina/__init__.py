"""
Festina operating mode — conviction composite.

Rate-of-change-aware weighted aggregator over per-ticker readings from N
signal sources (Equities v7 rank, UW insider, UW dark pool, UW options flow,
analyst consensus, fundamentals, accumulation). Every signal carries three
dimensions: magnitude (current level), decay (staleness weight), and
acceleration (rate of change). A snapshot alone is not actionable — ADR-002
makes this first-class.

Pipeline:
    per-source readings -> normalize weights -> redistribute missing ->
    staleness-weight magnitudes -> blend -> ConvictionScore per ticker

Usage:
    composite = ConvictionComposite()
    by_source = {
        "equities_v7": {"AAPL": SignalValue(magnitude=0.72, ...), ...},
        "dark_pool":   {"AAPL": SignalValue(magnitude=0.31, ...), ...},
        ...
    }
    scores = composite.score(by_source)
    top = sorted(scores.values(), key=lambda s: s.composite, reverse=True)
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

logger = logging.getLogger(__name__)


# Canonical tier taxonomy, ordered best → worst. Exported so downstream
# renderers and gates don't re-encode it (review flagged duplication).
VERDICT_TIERS: tuple[str, ...] = ("HOLD", "WATCH", "TRIM", "EXIT")


def _require_tz_aware(dt: datetime, name: str) -> None:
    """Helper: fail-fast on naive datetimes at boundaries.

    Exported at module level (not underscore-prefixed in intent) so the
    runner and future entry points can reuse it. Keep the underscore
    as a convention marker that this is a validation guard, not a
    public API method.
    """
    if dt.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware, got naive datetime {dt!r}")


# Default signal weights for the Festina composite.
#
# Reweighted from Festina-Lente's six-source defaults (accumulation 0.37,
# dark pool 0.16, analyst 0.16, options flow 0.13, fundamentals 0.13, insider
# 0.12) to accommodate a seventh source: Sibyl's Equities v7 factor model.
# Equities v7: Rank IC 0.0474 / IC IR 1.331 on the ADR-028 shared-calendar basis
# (0.139 / 1.056 retired 2026-08-04; the weight rationale below rested on the
# retired pair — flag for re-tuning; IR actually ROSE). First-class signal, not a
# tiebreaker.
#
# Original 0.37 accumulation weight split ~half-and-half between accumulation
# and equities_v7 to keep the thesis that institutional flow + model signal
# lead fundamentals/analyst coverage. Other weights retained proportionally.
#
# Three OCaml-DX-derived sources (vol_term, vrp, stress_headroom) are
# included at weight 0.0 (shadow). They're plumbed end-to-end through the
# composite + CLI + systemd timer so flipping them on is a config-only
# change once their walk-forward IC is validated alongside the existing
# 10-source composite. Sum of weights stays at 1.0 — verified in
# tests/unit/trading/test_default_weights.py. (ConvictionComposite also
# normalizes on construction, so non-1.0 is functionally safe, but the
# table stays explicit at 1.0 for readability + the invariant test.)
#
# 2026-05-28 — OCaml sources promoted out of shadow (operator discretion
# per docs/runbooks/festina_ocaml_shadow_soak.md, which sets no hard gate).
# vol_term/vrp/stress_headroom move from 0.0 → the runbook's starting
# allocation (0.05/0.05/0.10 = 20% OCaml). The original 7 sources are
# re-normalized proportionally from 1.00 → 0.80 so the table still sums
# to 1.0. Operator can retune after observing live conviction.
DEFAULT_WEIGHTS: dict[str, float] = {
    "equities_v7": 0.16,
    "accumulation": 0.16,
    "dark_pool": 0.12,
    "analyst": 0.10,
    "options_flow": 0.09,
    "fundamentals": 0.09,
    "insider": 0.08,
    "vol_term": 0.05,
    "vrp": 0.05,
    "stress_headroom": 0.10,
}


@dataclass(frozen=True)
class SignalValue:
    """One source's reading for one ticker at one point in time.

    Carries all three dimensions required by ADR-002's rate-of-change thesis:
    level (magnitude), staleness weight (decay), and derivative (acceleration).
    A source producing only a snapshot is not a valid Festina input.

    Attributes:
        magnitude: Current signal level, signed and normalized. By convention
            [-1.0, +1.0] where positive = bullish for the ticker. Sources may
            produce raw values and the composite does not enforce clipping;
            callers are responsible for normalization consistent with the
            source's meaning.
        decay: Staleness weight in [0.0, 1.0]. 1.0 = freshly observed,
            approaches 0.0 as the reading ages past the config half-life.
            Sources compute this themselves based on observed_at and a
            source-specific half-life (insider activity decays slower than
            options flow, for instance).
        acceleration: Derivative of magnitude, typically z-scored over the
            source's recent history. Sign matters: positive = magnitude is
            increasing. Used for rate-of-change gating downstream.
        source: Source name matching a key in FestinaConfig.weights.
        observed_at: Timestamp of the reading.
        uncertainty: Non-negative prediction-uncertainty width for this reading
            (e.g. a Bayesian posterior std, or a credible-interval half-width).
            0.0 = no uncertainty information supplied (the default), which makes
            the downstream sizing shrink a no-op. Larger = less certain. The
            composite blends this exactly like magnitude (weight × decay) into
            ConvictionScore.uncertainty, and ConvictionAllocator can only ever
            use it to SHRINK a position, never to grow one.
    """

    magnitude: float
    decay: float
    acceleration: float
    source: str
    observed_at: datetime
    uncertainty: float = 0.0

    def __post_init__(self) -> None:
        # Fail-fast on bad data. A silent NaN in any field would propagate
        # through the composite to produce a ConvictionScore with composite=nan,
        # which verdict_from_score would then map to EXIT (all comparisons
        # with nan are False). That would silently exit live positions on a
        # single corrupted source — unacceptable.
        if not math.isfinite(self.magnitude):
            raise ValueError(f"magnitude must be finite, got {self.magnitude!r}")
        if not math.isfinite(self.decay):
            raise ValueError(f"decay must be finite, got {self.decay!r}")
        if not 0.0 <= self.decay <= 1.0:
            raise ValueError(f"decay must be in [0, 1], got {self.decay!r}")
        if not math.isfinite(self.acceleration):
            raise ValueError(f"acceleration must be finite, got {self.acceleration!r}")
        # Uncertainty is a width: must be finite and non-negative so it can only
        # reduce size. A negative value would invert the sizing shrink.
        if not math.isfinite(self.uncertainty):
            raise ValueError(f"uncertainty must be finite, got {self.uncertainty!r}")
        if self.uncertainty < 0.0:
            raise ValueError(f"uncertainty must be >= 0, got {self.uncertainty!r}")
        _require_tz_aware(self.observed_at, "observed_at")

    @property
    def effective(self) -> float:
        """Staleness-weighted magnitude (magnitude × decay)."""
        return self.magnitude * self.decay

    @staticmethod
    def decay_from_age(
        observed_at: datetime,
        half_life_days: float,
        now: datetime | None = None,
    ) -> float:
        """Exponential decay factor from observation age.

        Returns 2 ** (-age_days / half_life_days), clamped to [0, 1].
        A reading exactly at half_life old has decay=0.5.
        """
        if half_life_days <= 0:
            raise ValueError(f"half_life_days must be positive, got {half_life_days}")
        _require_tz_aware(observed_at, "observed_at")
        now = now or datetime.now(UTC)
        _require_tz_aware(now, "now")
        if observed_at > now:
            return 1.0  # future timestamps treated as fresh (clock skew tolerance)
        age_days = (now - observed_at).total_seconds() / 86400.0
        return math.pow(2.0, -age_days / half_life_days)


@dataclass(frozen=True)
class ConvictionScore:
    """Per-ticker conviction after weighted blending.

    Attributes:
        ticker: Equity symbol.
        composite: Final blended score, same sign convention as input
            magnitudes (positive = bullish).
        by_source: Per-source contribution to composite (post-weight, post-decay,
            post-redistribution). Entries always sum to composite. Caveat: an
            individual entry is `normalized_weight × magnitude × decay × (redistribution_scale)`,
            which conflates three factors. For strict attribution ("how much did
            dark_pool contribute to this score") divide `by_source[s] / composite`;
            the fraction reflects combined weight-and-staleness influence, not
            raw configured weight.
        raw_magnitudes: Per-source raw magnitudes (the pre-weight, pre-decay
            signal value from each SignalValue). Persisted alongside by_source
            so downstream consumers (autofit backfill, per-source IC studies)
            can recover the original signal without un-winding the weight ×
            decay × redistribution transform. Empty dict when the ticker had
            zero contributing sources.
        acceleration: Weighted blend of source-level accelerations. Used for
            rate-of-change gating (e.g. only act on composites whose
            acceleration agrees in sign with the composite).
        missing_sources: Sources in config.weights that had no reading for
            this ticker. Diagnostic — a high count indicates thin coverage.
        n_sources: Count of sources that contributed (len(by_source)).
        timestamp: When the composite was computed.
        uncertainty: Weight-and-decay-blended prediction uncertainty across the
            contributing sources (same transform as `composite`, on each
            source's SignalValue.uncertainty). 0.0 when no source supplied
            uncertainty. ConvictionAllocator shrinks a name's effective
            conviction by 1 / (1 + λ · uncertainty), so this can only ever
            reduce a position's size, never increase it.
    """

    ticker: str
    composite: float
    by_source: dict[str, float]
    acceleration: float
    missing_sources: tuple[str, ...]
    n_sources: int
    timestamp: datetime
    raw_magnitudes: dict[str, float] = field(default_factory=dict)
    uncertainty: float = 0.0

    def to_dict(self) -> dict[str, object]:
        """Serializable dict for the run-stored pattern (ADR-002 section 3).

        Converts datetime fields to ISO 8601 strings and tuple fields to lists
        so the payload round-trips through JSON. `by_source` and `raw_magnitudes`
        are copied so the result is independent of the underlying ConvictionScore.
        """
        return {
            "ticker": self.ticker,
            "composite": self.composite,
            "by_source": dict(self.by_source),
            "raw_magnitudes": dict(self.raw_magnitudes),
            "acceleration": self.acceleration,
            "missing_sources": list(self.missing_sources),
            "n_sources": self.n_sources,
            "timestamp": self.timestamp.isoformat(),
            "uncertainty": self.uncertainty,
        }


@dataclass(frozen=True)
class FestinaConfig:
    """Configuration for the Festina conviction composite.

    Frozen: ConvictionComposite normalizes and caches weights in __init__.
    Allowing post-construction mutation would silently diverge the cached
    view from the config. Build a new FestinaConfig if weights change.

    Attributes:
        weights: Per-source weights. Not required to sum to 1.0; the composite
            normalizes on construction. Unknown sources at score time are
            logged and ignored.
        missing_source_policy: How to handle sources that lack a reading for
            a given ticker. "redistribute" (default) rescales the remaining
            weights to sum to 1.0 so coverage gaps don't compress scores.
            "neutral" treats missing as a magnitude=0 reading, which
            penalizes thinly-covered tickers.
        min_sources: Minimum number of sources that must produce a reading
            before a ticker gets a ConvictionScore. Tickers with fewer
            sources are dropped from output.
        decay_halflife_days: Default half-life for staleness decay. Sources
            may override with their own half-life when constructing
            SignalValue.
    """

    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    missing_source_policy: Literal["redistribute", "neutral"] = "redistribute"
    min_sources: int = 3
    decay_halflife_days: float = 7.0

    def __post_init__(self) -> None:
        if self.missing_source_policy not in ("redistribute", "neutral"):
            raise ValueError(
                f"missing_source_policy must be 'redistribute' or 'neutral', "
                f"got {self.missing_source_policy!r}"
            )
        if self.min_sources < 1:
            raise ValueError(f"min_sources must be >= 1, got {self.min_sources}")
        if self.decay_halflife_days <= 0:
            raise ValueError(
                f"decay_halflife_days must be positive, got {self.decay_halflife_days}"
            )
        if not self.weights:
            raise ValueError("weights must not be empty")
        # Validate weight values first — a bad value is a clearer error than
        # "min_sources > len(weights)" if both are wrong.
        for source, weight in self.weights.items():
            if weight < 0:
                raise ValueError(f"weight for {source!r} is negative: {weight}")
        total = sum(self.weights.values())
        if total <= 0:
            raise ValueError(f"weights must have positive sum, got {total}")
        if self.min_sources > len(self.weights):
            # A ticker can have at most len(weights) contributing sources.
            # Asking for more is a config trap that silently returns empty.
            raise ValueError(
                f"min_sources ({self.min_sources}) cannot exceed number of "
                f"weights ({len(self.weights)}) — composite would never fire"
            )


class ConvictionComposite:
    """Rate-of-change-aware weighted signal aggregator.

    Takes per-ticker readings from N signal sources and produces a single
    composite score per ticker. See module docstring for usage.

    Args:
        config: Optional FestinaConfig. Defaults to DEFAULT_WEIGHTS with
            7-day half-life and "redistribute" missing-source policy.
    """

    def __init__(self, config: FestinaConfig | None = None) -> None:
        self._config = config or FestinaConfig()
        # Normalize weights so they sum to 1.0 internally.
        total = sum(self._config.weights.values())
        self._weights: dict[str, float] = {
            source: weight / total for source, weight in self._config.weights.items()
        }
        logger.debug(
            "ConvictionComposite initialized with %d sources, min_sources=%d",
            len(self._weights),
            self._config.min_sources,
        )

    @classmethod
    def default_weights(cls) -> dict[str, float]:
        """Return a copy of the default weight dict.

        Used by ADR-002 verification (`sibyl festina --verify`) and tests
        that need the canonical weights without constructing a config.
        """
        return dict(DEFAULT_WEIGHTS)

    @property
    def weights(self) -> dict[str, float]:
        """Normalized weights actually in use (sums to 1.0)."""
        return dict(self._weights)

    @property
    def config(self) -> FestinaConfig:
        return self._config

    def score(
        self,
        signals_by_source: Mapping[str, Mapping[str, SignalValue]],
        now: datetime | None = None,
    ) -> dict[str, ConvictionScore]:
        """Compute conviction scores across all tickers present in any source.

        Tickers with fewer than config.min_sources contributing sources are
        dropped. Sources not in config.weights are logged and ignored.

        Args:
            signals_by_source: Nested mapping {source_name: {ticker: SignalValue}}.
            now: Timestamp for the returned ConvictionScores. Defaults to
                current UTC time. Primarily useful for deterministic tests.

        Returns:
            dict {ticker: ConvictionScore}.
        """
        now = now or datetime.now(UTC)
        unknown = [s for s in signals_by_source if s not in self._weights]
        if unknown:
            logger.warning(
                "Ignoring %d unknown signal source(s): %s",
                len(unknown),
                ", ".join(sorted(unknown)),
            )

        # Collect the union of tickers across known sources.
        tickers: set[str] = set()
        for source, by_ticker in signals_by_source.items():
            if source in self._weights:
                tickers.update(by_ticker.keys())

        results: dict[str, ConvictionScore] = {}
        for ticker in tickers:
            score = self._score_ticker(ticker, signals_by_source, now)
            if score is not None:
                results[ticker] = score
        return results

    def _score_ticker(
        self,
        ticker: str,
        signals_by_source: Mapping[str, Mapping[str, SignalValue]],
        now: datetime,
    ) -> ConvictionScore | None:
        contributions: dict[str, float] = {}
        accel_contributions: dict[str, float] = {}
        # Uncertainty is blended with the SAME transform as magnitude
        # (weight × decay, plus the redistribution scale below) so the
        # composite's uncertainty is on the same footing as its level.
        uncertainty_contributions: dict[str, float] = {}
        # Raw magnitudes preserved alongside weighted contributions so
        # downstream per-source analysis (autofit backfill, IC studies)
        # can recover the original signal without un-winding
        # weight × decay × redistribution.
        raw_magnitudes: dict[str, float] = {}
        missing: list[str] = []

        for source, weight in self._weights.items():
            reading = signals_by_source.get(source, {}).get(ticker)
            if reading is None:
                missing.append(source)
                continue
            contributions[source] = weight * reading.magnitude * reading.decay
            accel_contributions[source] = weight * reading.acceleration
            uncertainty_contributions[source] = weight * reading.uncertainty * reading.decay
            raw_magnitudes[source] = reading.magnitude

        if len(contributions) < self._config.min_sources:
            return None

        if missing and self._config.missing_source_policy == "redistribute":
            missing_weight = sum(self._weights[s] for s in missing)
            present_weight = 1.0 - missing_weight
            # Guard against the all-zero-weight degenerate case: if every
            # present source is at weight 0.0 (e.g. only shadow OCaml sources
            # in DEFAULT_WEIGHTS were supplied), present_weight is 0 and
            # redistribution would divide by zero. Skip rescaling — the
            # composite is the (zero) sum of zero-weighted contributions,
            # which is the mathematically correct answer for "I asked for
            # signals from sources that are weighted out".
            if present_weight > 0.0:
                scale = 1.0 / present_weight
                contributions = {k: v * scale for k, v in contributions.items()}
                accel_contributions = {k: v * scale for k, v in accel_contributions.items()}
                uncertainty_contributions = {
                    k: v * scale for k, v in uncertainty_contributions.items()
                }
        # policy == "neutral": missing sources contribute 0, no rescaling.

        composite = sum(contributions.values())
        acceleration = sum(accel_contributions.values())
        uncertainty = sum(uncertainty_contributions.values())

        return ConvictionScore(
            ticker=ticker,
            composite=composite,
            by_source=dict(contributions),
            acceleration=acceleration,
            missing_sources=tuple(sorted(missing)),
            n_sources=len(contributions),
            timestamp=now,
            raw_magnitudes=dict(raw_magnitudes),
            uncertainty=uncertainty,
        )


def verdict_from_score(
    score: ConvictionScore,
    *,
    hold_threshold: float = 0.10,
    watch_threshold: float = -0.05,
    exit_threshold: float = -0.25,
) -> str:
    """Map a composite score + acceleration to a HOLD/WATCH/TRIM/EXIT verdict.

    Festina-Lente inspired but Sibyl-tuned. Acceleration modulates the static
    thresholds so that a moderately-negative score with strongly-negative
    acceleration crosses to TRIM even if it hasn't hit the static threshold.

    Thresholds on the static `composite` axis:
        >= hold_threshold              -> HOLD
        >= watch_threshold             -> WATCH
        >= exit_threshold              -> TRIM
        <  exit_threshold              -> EXIT

    Acceleration override: if acceleration < -1.0 (strong downward rate of
    change), the verdict tier drops by one (HOLD -> WATCH, WATCH -> TRIM,
    TRIM -> EXIT). If acceleration > +1.0, tier rises by one (WATCH -> HOLD,
    TRIM -> WATCH, EXIT -> TRIM). This implements the ADR-002 principle that
    rate of change is itself a signal, not just a gating input.
    """
    # VERDICT_TIERS is best→worst; verdict_from_score returns that as an
    # index into a reversed list so higher composite → higher index → HOLD.
    tiers_worst_first = tuple(reversed(VERDICT_TIERS))  # ("EXIT","TRIM","WATCH","HOLD")
    if score.composite >= hold_threshold:
        base = 3
    elif score.composite >= watch_threshold:
        base = 2
    elif score.composite >= exit_threshold:
        base = 1
    else:
        base = 0

    if score.acceleration < -1.0:
        base = max(0, base - 1)
    elif score.acceleration > 1.0:
        base = min(3, base + 1)

    return tiers_worst_first[base]
