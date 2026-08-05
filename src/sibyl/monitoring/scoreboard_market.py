"""Market-vs-model comparison on the quoted grid — the ADR-027 edge-vs-market number.

Every other scoreboard in this package compares a model to ANOTHER MODEL. This one
compares a model to THE MARKET, which is the quantity ADR-027 actually mandates: not
"is v16b better than its predecessor" but "does either of them beat the price you
could have traded against."

WHY THIS COULD NOT BE BUILT BEFORE. It needs a real market quote stamped on the same
ledger row as the model's probability, at the same tick. That producer landed
2026-08-02 (``quote_bid_cents`` / ``quote_ask_cents`` / ``quote_observed_at`` on
``alpha_event_ledger``); there is not one quoted row before that date.

=== THE CENTRAL DESIGN DECISION: NO RENORMALIZATION, EITHER SIDE ===

A crypto scalar-bracket event is a partition of ~128 brackets. The market quotes only
a handful of them — measured over the live cohort, a median of 4, carrying a median
0.990 of probability mass, clustered at the money. So the comparison happens on a
QUOTED WINDOW: a contiguous run of brackets both sides have an opinion about.

The tempting move is to renormalize each side's window to sum to 1 and score the two
normalized vectors. That is wrong, and it is wrong in the specific way this repo keeps
getting burned by: it manufactures a forecast neither party made. Renormalizing asserts
either that the unquoted mass is zero, or that it should be redistributed pro-rata
across the window — a distributional claim the data does not support. It is only
legitimate CONDITIONAL on the outcome landing inside the window, which is a fact you do
not know at forecast time. Rejected 6/6 by panel consult 2026-08-02.

So both vectors are scored RAW. The consequence is that a side which allocates less
mass to the window than the outcome deserves is PENALISED for it, which is the honest
result: if the model puts 60% of its mass in the window where the outcome lands 98% of
the time, it is worse-calibrated than a market putting 99% there, and the score must
say so.

``scoreboard_metrics.ranked_probability_score`` CANNOT be used here. It does
``p = p / total`` internally (scoreboard_metrics.py, in ``ranked_probability_score``),
which would silently renormalize BOTH vectors and reintroduce exactly the defect this
module exists to avoid. ``raw_cumulative_rps`` below is the deliberate,
non-renormalizing sibling. This is not duplication to be refactored away — the two
functions differ precisely in the property under test.

RELATION TO ``PARTITION_SUM_TOL``. The pre-registered partition gate
(``scoreboard_metrics.partition_sum_coherent``) DROPS any ladder whose probabilities do
not sum to 1 within 0.01. That gate is correct for its own path — scoring a FULL
partition — and must not be applied here, where the window deliberately sums to ~0.99
and, under bid/ask vig, sometimes above 1.0 (228 of 722 live ladders do). The rule,
stated once so the two conventions cannot be confused:

    FULL-PARTITION path  -> gate on partition_sum_coherent, score normalized RPS.
    QUOTED-WINDOW path   -> never call it, score raw cumulative RPS.

An event is on the quoted-window path iff it has >= MIN_QUOTED_BRACKETS live market
quotes. The paths are disjoint by construction and neither reinterprets the other's
numbers.

=== QUOTE POLARITY: WHY NO CONVERSION IS APPLIED HERE ===

There is a live polarity trap one column over, and it is worth stating why it does not
apply. ``market_price_cents`` is the TRADED-SIDE price: a YES entry pays the ask, a NO
entry costs ``100 - bid``. About 99% of settled crypto ledger rows are NO-side, so any
reader treating that column as P(YES) gets an inverted baseline —
``scoreboard.canonical_market_p_yes_cents`` exists to complement it, and
``tests/unit/monitoring/test_scoreboard_market_polarity.py`` pins both directions.

This module reads ``quote_bid_cents`` / ``quote_ask_cents`` instead, which are the RAW
two-sided YES touch (``paper_client`` assigns ``quote_bid_cents = yes_bid_cents``; see
``crypto_bracket_fields.scanned_quote_cents``, whose whole reason for storing both
sides is to avoid adding a second convention to the traded-side column). So
``(bid + ask) / 200`` IS P(YES) and must NOT be complemented.

The arithmetic corroborates the code, which is the check worth keeping: measured market
mass over a ~4-bracket window is 0.990. Under a P(NO) orientation four near-the-money
brackets would sum to ~3.0. A future edit that starts complementing here will show up
immediately as a mass around 3, not as a subtly wrong score.

=== THE CLUSTERING CONSTRAINT (measured, not assumed) ===

The live cohort pairs perfectly on the tick: 361 eligible ladders per model, all 361
matching the other model on BOTH ``event_ticker`` and ``predicted_at``. But those 361
ladders span only 149 DISTINCT EVENTS — ~2.4 snapshots each — and every snapshot of one
event SHARES ITS OUTCOME. They are strongly correlated, not independent. Treating
n=361 as the sample size would overstate power by roughly the snapshot multiple, which
is the fictional-bar anti-pattern wearing a new hat: a number that looks like evidence
because of how it was counted.

So the CI clusters on ``event_ticker`` (``_date_cluster_bootstrap_mean_ci``, reused
from the binary-ledger matcher — it is generic over the cluster key). ``n_events`` is
reported alongside ``n_ladders`` and is the honest denominator.

(361/149 are the SQL audit's counts, taken before this module's own eligibility drops.
Running the builder over the same rows yields 357 ladders / 148 events per model — the
difference is the 12 outcome-outside-window and 4 non-contiguous rejections listed
below. Both figures are correct for their stage; they are not a discrepancy.)

=== WHAT THIS METRIC IS CONDITIONAL ON, stated plainly ===

A ladder is scored only when the realized bracket lies INSIDE the quoted window. When
it lands outside, the partial cumulative of the observed indicator is identically zero
across the window whether the outcome was above or below it, so RPS loses the
directional information that is its entire reason for existing over Brier. Those
ladders are DROPPED AND COUNTED (``n_dropped_outcome_outside_window``), never silently
skipped.

Measured on the live cohort this costs 12 of 722 ladders (1.7%). The residual
conditioning is real and is reported, not argued away: this is edge-vs-market
CONDITIONAL on the outcome landing in the market's quoted window. The delta remains a
valid paired comparison because both sides are scored on identical events — the
conditioning narrows the population, it does not bias the difference.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np

from sibyl.monitoring.scoreboard_metrics import (
    DEFAULT_BOOTSTRAP_N,
    DEFAULT_BOOTSTRAP_SEED,
    DEFAULT_CONFIDENCE,
)

__all__ = [
    "MIN_MARKET_MASS",
    "MIN_QUOTED_BRACKETS",
    "MARKET_METRIC_KIND",
    "MarketComparison",
    "QuotedLadder",
    "build_quoted_ladders",
    "raw_cumulative_rps",
]

# ── pre-registered eligibility knobs ────────────────────────────────────────────
# All three are PRE-REGISTERED so they cannot be tuned to the data after the fact
# (docs/preregistration/2026-08-19-decision-protocol.md).

# A window narrower than 3 brackets carries almost no ordinal information — RPS over
# 2 categories collapses toward Brier. Measured: 622 of 736 quoted live ladders sit in
# the 3-5 band, so this is where the data is, not a bar set to admit it.
MIN_QUOTED_BRACKETS = 3

# The window must carry most of the market's probability. Gating on MARKET mass rather
# than MODEL mass is deliberate and load-bearing: gating on the model's mass would make
# eligibility a function of the very thing under test, so a model could buy its way
# into (or out of) the sample by moving its own probabilities.
MIN_MARKET_MASS = 0.85

# Registered in scoreboard_pairs._HIGHER_IS_BETTER as higher-is-better. The reported
# delta is (market_rps - model_rps), so POSITIVE = the model beat the market.
MARKET_METRIC_KIND = "edge_vs_market"

# Drop reasons. Every ladder that enters the builder leaves it either scored or counted
# under exactly one of these — silence is never an outcome (ADR-021 honest-or-empty).
DROP_TOO_FEW_QUOTES = "too_few_quotes"
DROP_NOT_CONTIGUOUS = "quotes_not_contiguous"
DROP_MARKET_MASS_LOW = "market_mass_below_floor"
DROP_NO_UNIQUE_WINNER = "no_unique_winner"
DROP_OUTCOME_OUTSIDE_WINDOW = "outcome_outside_window"
DROP_BAD_MODEL_PROBS = "model_probs_non_finite"


def raw_cumulative_rps(probs: Any, realized_idx: int) -> float | None:
    """Ranked Probability Score over a quoted window, WITHOUT renormalization.

    ``probs`` are per-bracket YES probabilities in ASCENDING strike order over the
    window (not the full ladder). ``realized_idx`` is the 0-based index WITHIN THE
    WINDOW of the bracket that settled YES.

        RPS_raw = (1 / (M-1)) · Σ_{k=0}^{M-1} (CDF_pred(k) − CDF_obs(k))²

    Two deliberate departures from ``scoreboard_metrics.ranked_probability_score``:

    1. **No ``p / total``.** The vector is scored as emitted. A window summing to 0.90
       is a forecast that placed 10% of its mass outside the window, and the score
       reflects that rather than pretending the mass was never claimed.

    2. **The k = M-1 term is INCLUDED.** The normalized scorer drops it because after
       renormalization it is identically zero. Here it is exactly the term that prices
       mass leakage: ``(Σp − 1)²`` when the outcome is in-window. Dropping it would
       make the function blind to the one error this module exists to detect.

    The ``(M-1)`` denominator is kept rather than ``M`` so that a window which DOES sum
    to 1 scores identically to the standard normalized RPS — the two agree exactly on
    their common domain, which is what makes cross-reading them safe. The cost is that
    the value is bounded by ``M/(M-1)`` rather than 1 and can slightly exceed 1 for a
    badly-leaking forecast; that is a real error being reported, not an artifact.

    Returns ``None`` on a degenerate window (fewer than 2 brackets, ``realized_idx``
    out of range, or any non-finite probability) — never a fabricated number.
    """
    p = np.asarray(probs, dtype=float)
    m = int(p.size)
    if m < 2 or realized_idx < 0 or realized_idx >= m:
        return None
    if not bool(np.all(np.isfinite(p))):
        return None
    cdf_pred = np.cumsum(p)
    cdf_obs = (np.arange(m) >= realized_idx).astype(float)
    return float(np.sum((cdf_pred - cdf_obs) ** 2) / (m - 1))


@dataclass(frozen=True)
class QuotedLadder:
    """One eligible ladder: model and market scored over the identical quoted window.

    ``model_probs`` and ``market_probs`` are the SAME length, in the SAME ascending
    strike order, covering the SAME contracts — the pairing is exact by construction,
    not by tolerance. ``realized_idx`` indexes into both.
    """

    event_ticker: str
    model_id: str
    model_version: int
    predicted_at: datetime
    contract_ids: tuple[str, ...]
    model_probs: tuple[float, ...]
    market_probs: tuple[float, ...]
    realized_idx: int
    # Size of the FULL partition this window was cut from — context for how narrow
    # the comparison is (live median: 4 quoted out of ~128).
    n_full_brackets: int

    @property
    def model_rps(self) -> float | None:
        return raw_cumulative_rps(self.model_probs, self.realized_idx)

    @property
    def market_rps(self) -> float | None:
        return raw_cumulative_rps(self.market_probs, self.realized_idx)

    @property
    def delta(self) -> float | None:
        """market_rps − model_rps. POSITIVE = the model beat the market.

        RPS is lower-is-better, so subtracting the model's score from the market's
        makes the sign convention match the rest of the scoreboard package (positive
        = the thing under test is better).
        """
        mk, md = self.market_rps, self.model_rps
        if mk is None or md is None:
            return None
        return mk - md

    @property
    def market_mass(self) -> float:
        return float(sum(self.market_probs))

    @property
    def model_mass(self) -> float:
        return float(sum(self.model_probs))


def _bracket_sort_key(row: dict[str, Any]) -> tuple[float, float]:
    """Ascending strike order: ``less`` tail first, ``between`` by floor, ``greater`` last.

    Mirrors the ``ORDER BY floor_strike NULLS FIRST`` used by the cohort audit, but
    stated explicitly here because a silent disagreement between the ordering that
    built the window and the ordering that indexed the winner would misplace
    ``realized_idx`` — the cumulative would be taken over a permuted vector and every
    score would be quietly wrong.
    """
    floor = row.get("floor_strike")
    strike_type = (row.get("strike_type") or "").lower()
    if strike_type == "less" or floor is None:
        return (0.0, -math.inf)
    if strike_type == "greater":
        return (2.0, float(floor))
    return (1.0, float(floor))


def _mid_prob(row: dict[str, Any]) -> float | None:
    """Market mid as a probability in [0, 1], or None if not genuinely quoted.

    ``quote_ask_cents > 0`` is the liveness test: a row carrying 0/0 has the columns
    populated but no tradable market behind them, and treating that as "the market
    says 0%" would let dead brackets vote in the mass gate.
    """
    bid, ask = row.get("quote_bid_cents"), row.get("quote_ask_cents")
    if bid is None or ask is None:
        return None
    try:
        b, a = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(b) and math.isfinite(a)) or a <= 0:
        return None
    return (b + a) / 200.0


def build_quoted_ladders(
    rows: list[dict[str, Any]],
    *,
    min_quoted: int = MIN_QUOTED_BRACKETS,
    min_market_mass: float = MIN_MARKET_MASS,
) -> tuple[list[QuotedLadder], Counter[str]]:
    """Group ledger rows into ladders and cut each one's quoted window.

    A LADDER is ``(event_ticker, model_id, model_version, predicted_at)`` — the
    table's own ``alpha_event_ledger_natural_key`` with ``contract_id`` generalised to
    ``event_ticker``. Grouping by ``event_ticker`` ALONE conflates models and
    snapshots: it produced a "winners per event" mode of FIVE on a partition where
    exactly one bracket can settle YES, and the resulting 22%-winner-quoted statistic
    was an artifact that nearly killed this whole comparator. The key is not a
    preference; a wrong one is silently unfalsifiable.

    Returns ``(ladders, drops)`` where ``drops`` counts every rejected ladder by
    reason. The caller MUST surface the counts — an eligibility filter whose
    rejections are invisible is indistinguishable from one that is broken.
    """
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for r in rows:
        key = (
            r.get("event_ticker"),
            r.get("model_id"),
            r.get("model_version"),
            r.get("predicted_at"),
        )
        if None in key:
            continue
        grouped.setdefault(key, []).append(r)

    ladders: list[QuotedLadder] = []
    drops: Counter[str] = Counter()

    for (event_ticker, model_id, model_version, predicted_at), group in grouped.items():
        ordered = sorted(group, key=_bracket_sort_key)

        # Exactly one bracket of the FULL partition must have settled YES. Zero means
        # unsettled or a single-contract prediction that is not a partition at all
        # (24,534 such rows exist from a pre-2026-07-23 recording regime); more than
        # one is structurally impossible and means the grouping key is wrong.
        winner_positions = [i for i, r in enumerate(ordered) if r.get("outcome") is True]
        if len(winner_positions) != 1:
            drops[DROP_NO_UNIQUE_WINNER] += 1
            continue
        winner_pos = winner_positions[0]

        quoted_positions = [i for i, r in enumerate(ordered) if _mid_prob(r) is not None]
        if len(quoted_positions) < min_quoted:
            drops[DROP_TOO_FEW_QUOTES] += 1
            continue

        # Contiguity: the window must be a consecutive run of the full ladder. A gap
        # would make the cumulative sum skip a bracket, so CDF_pred(k) would no longer
        # be "mass at or below strike k" and the score would be meaningless.
        lo, hi = quoted_positions[0], quoted_positions[-1]
        if quoted_positions != list(range(lo, hi + 1)):
            drops[DROP_NOT_CONTIGUOUS] += 1
            continue

        window = ordered[lo : hi + 1]
        # Structural backstop, not dead code. It is unreachable WHILE the contiguity
        # gate above stands — but mutation testing confirms that deleting that gate
        # routes a holed window straight here rather than into the score, where a
        # None would become a TypeError or, worse, a silently mis-summed cumulative.
        # The redundancy is the point: two independent reasons a hole cannot be
        # scored. (# pragma: no cover because correct code never reaches it.)
        market_probs = [_mid_prob(r) for r in window]
        if any(mp is None for mp in market_probs):  # pragma: no cover
            drops[DROP_NOT_CONTIGUOUS] += 1
            continue
        market = [float(mp) for mp in market_probs if mp is not None]

        if sum(market) < min_market_mass:
            drops[DROP_MARKET_MASS_LOW] += 1
            continue

        if not (lo <= winner_pos <= hi):
            drops[DROP_OUTCOME_OUTSIDE_WINDOW] += 1
            continue

        model: list[float] = []
        bad = False
        for r in window:
            raw = r.get("predicted_prob")
            try:
                v = float(raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                bad = True
                break
            if not math.isfinite(v):
                bad = True
                break
            model.append(v)
        if bad:
            drops[DROP_BAD_MODEL_PROBS] += 1
            continue

        ladders.append(
            QuotedLadder(
                event_ticker=str(event_ticker),
                model_id=str(model_id),
                model_version=int(model_version),  # type: ignore[arg-type]
                predicted_at=predicted_at,  # type: ignore[arg-type]
                contract_ids=tuple(str(r.get("contract_id")) for r in window),
                model_probs=tuple(model),
                market_probs=tuple(market),
                realized_idx=winner_pos - lo,
                n_full_brackets=len(ordered),
            )
        )

    return ladders, drops


# The window must be pulled with its FULL ladder, not just the quoted rows: locating
# the winner's position requires the complete strike ordering, and `n_full_brackets`
# records how narrow the comparison is. The inner GROUP BY finds ladders carrying
# enough live quotes; the outer join then re-reads every bracket of those ladders.
#
# `quote_ask_cents > 0` appears in the INNER query only. That is deliberate: it selects
# which LADDERS qualify, while the outer read still returns dead/unquoted brackets so
# the ordering and the winner's absolute position stay intact. Filtering it outside
# would silently renumber the ladder and misplace `realized_idx`.
_QUOTED_LADDER_SQL = """
WITH eligible AS (
    SELECT event_ticker, model_id, model_version, predicted_at
    FROM alpha_event_ledger
    WHERE domain = 'crypto'
      AND COALESCE(is_backtest, false) = false
      AND NOT COALESCE(quarantined, false)
      AND event_ticker IS NOT NULL
      AND predicted_at >= %s
      AND quote_bid_cents IS NOT NULL
      AND quote_ask_cents IS NOT NULL
      AND quote_ask_cents > 0
    GROUP BY 1, 2, 3, 4
    HAVING count(*) >= %s
)
SELECT l.event_ticker, l.model_id, l.model_version, l.predicted_at, l.contract_id,
       l.predicted_prob, l.quote_bid_cents, l.quote_ask_cents, l.outcome,
       l.floor_strike, l.cap_strike, l.strike_type
FROM alpha_event_ledger l
JOIN eligible e
  ON l.event_ticker = e.event_ticker AND l.model_id = e.model_id
 AND l.model_version = e.model_version AND l.predicted_at = e.predicted_at
WHERE l.domain = 'crypto'
  AND COALESCE(l.is_backtest, false) = false
  AND NOT COALESCE(l.quarantined, false)
ORDER BY l.event_ticker, l.model_id, l.model_version, l.predicted_at,
         l.floor_strike NULLS FIRST
"""


def load_quoted_rows(
    db: Any,
    *,
    since: datetime,
    min_quoted: int = MIN_QUOTED_BRACKETS,
) -> list[dict[str, Any]]:
    """Read every bracket of every crypto ladder carrying >= ``min_quoted`` live quotes.

    ``since`` is required, not defaulted: quote capture began 2026-08-02 and there is
    no quoted row before it, so an unbounded read would scan the full ledger to return
    the same rows. Making the caller state the window keeps that cost visible.
    """
    return list(db.fetch_all_dicts(_QUOTED_LADDER_SQL, (since, int(min_quoted))))


@dataclass(frozen=True)
class MarketComparison:
    """Model-vs-market edge over the quoted grid, with an honest denominator.

    ``mean_delta`` is (market RPS − model RPS) averaged over scored ladders; POSITIVE
    means the model beat the market. ``n_events`` — NOT ``n_ladders`` — is the
    effective sample size, because snapshots of one event share its outcome.
    """

    model_id: str
    model_version: int
    metric_kind: str
    higher_is_better: bool
    n_ladders: int
    n_events: int
    mean_delta: float | None
    delta_ci_low: float | None
    delta_ci_high: float | None
    mean_model_rps: float | None
    mean_market_rps: float | None
    mean_market_mass: float | None
    mean_model_mass: float | None
    mean_window_size: float | None
    drops: dict[str, int]
    sufficient: bool
    low_sample: bool
    min_events: int
    notes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "metric_kind": self.metric_kind,
            "higher_is_better": self.higher_is_better,
            "n_ladders": self.n_ladders,
            "n_events": self.n_events,
            "mean_delta": self.mean_delta,
            "delta_ci_low": self.delta_ci_low,
            "delta_ci_high": self.delta_ci_high,
            "mean_model_rps": self.mean_model_rps,
            "mean_market_rps": self.mean_market_rps,
            "mean_market_mass": self.mean_market_mass,
            "mean_model_mass": self.mean_model_mass,
            "mean_window_size": self.mean_window_size,
            "drops": dict(self.drops),
            "sufficient": self.sufficient,
            "low_sample": self.low_sample,
            "min_events": self.min_events,
            "notes": dict(self.notes),
        }


# Minimum DISTINCT EVENTS before the comparison is allowed to report a verdict.
# Deliberately expressed in events, not ladders — see the clustering constraint in the
# module docstring. At the measured ~20-30 distinct events/day accrual this is reached
# around mid-August, which is where the pre-registered 2026-08-19 decision date already
# sits; the bar was not chosen to be convenient, it is where power arrives.
MIN_EVENTS_FOR_VERDICT = 100


def compare_to_market(
    ladders: list[QuotedLadder],
    drops: Counter[str],
    *,
    model_id: str,
    model_version: int,
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N,
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
    min_events: int = MIN_EVENTS_FOR_VERDICT,
) -> MarketComparison:
    """Aggregate scored ladders into the edge-vs-market verdict.

    The CI clusters on ``event_ticker``: an iid bootstrap over per-ladder deltas would
    treat 2.4 snapshots of one event as 2.4 independent observations and manufacture
    significance. Same argument, same primitive, as the same-day-games clustering in
    ``binary_paired_comparison_ledger``.
    """
    # Import here rather than at module scope: scoreboard_pairs is a 1900-line module
    # and this one must stay importable by lightweight callers (doctor probes, CLI)
    # without dragging in the whole paired-comparison stack.
    from sibyl.monitoring.scoreboard_pairs import _date_cluster_bootstrap_mean_ci

    scored = [(lad, lad.delta) for lad in ladders]
    usable = [(lad, d) for lad, d in scored if d is not None]
    deltas = [d for _, d in usable]
    events = [lad.event_ticker for lad, _ in usable]
    n_events = len(set(events))

    if not usable:
        return MarketComparison(
            model_id=model_id,
            model_version=model_version,
            metric_kind=MARKET_METRIC_KIND,
            higher_is_better=True,
            n_ladders=0,
            n_events=0,
            mean_delta=None,
            delta_ci_low=None,
            delta_ci_high=None,
            mean_model_rps=None,
            mean_market_rps=None,
            mean_market_mass=None,
            mean_model_mass=None,
            mean_window_size=None,
            drops=dict(drops),
            sufficient=False,
            low_sample=True,
            min_events=min_events,
            notes={"reason": "no scoreable ladders"},
        )

    ci_low, ci_high = _date_cluster_bootstrap_mean_ci(
        deltas,
        events,
        bootstrap_n=bootstrap_n,
        seed=bootstrap_seed,
        confidence=confidence,
    )
    model_rps = [lad.model_rps for lad, _ in usable if lad.model_rps is not None]
    market_rps = [lad.market_rps for lad, _ in usable if lad.market_rps is not None]

    return MarketComparison(
        model_id=model_id,
        model_version=model_version,
        metric_kind=MARKET_METRIC_KIND,
        higher_is_better=True,
        n_ladders=len(usable),
        n_events=n_events,
        mean_delta=float(np.mean(deltas)),
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        mean_model_rps=float(np.mean(model_rps)) if model_rps else None,
        mean_market_rps=float(np.mean(market_rps)) if market_rps else None,
        mean_market_mass=float(np.mean([lad.market_mass for lad, _ in usable])),
        mean_model_mass=float(np.mean([lad.model_mass for lad, _ in usable])),
        mean_window_size=float(np.mean([len(lad.market_probs) for lad, _ in usable])),
        drops=dict(drops),
        sufficient=n_events >= min_events,
        low_sample=n_events < min_events,
        min_events=min_events,
        notes={},
    )
