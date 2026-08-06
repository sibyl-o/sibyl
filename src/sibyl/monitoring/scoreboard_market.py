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

So the COVERAGE half is scored RAW: each side's un-normalized window mass is its own
stated P(outcome lands in this window), and it is scored against what happened. A side
claiming less coverage than the outcome warrants is penalised, which is the honest
result.

The renormalization rule is therefore not "never" but "never for the UNCONDITIONAL
question". See the decomposition section below: once the metric is split, the shape
half is explicitly conditional on Y in W, and there normalizing is REQUIRED for
propriety. One convention per question, rather than one convention forced onto two
different questions.

``scoreboard_metrics.ranked_probability_score`` therefore cannot serve the coverage
half: it does ``p = p / total`` internally, which would erase the very quantity
coverage measures. ``raw_cumulative_rps`` is the non-renormalizing sibling, retained
as a DIAGNOSTIC; ``conditional_rps`` delegates to the standard scorer for the shape
half, so shape numbers stay comparable to every other RPS in the package.

RELATION TO ``PARTITION_SUM_TOL``. The pre-registered partition gate
(``scoreboard_metrics.partition_sum_coherent``) DROPS any ladder whose probabilities do
not sum to 1 within 0.01. That gate is correct for its own path — scoring a FULL
partition — and must not be applied here, where the window deliberately sums to ~0.99
and, under bid/ask vig, sometimes above 1.0 (228 of 722 live ladders do). The rule,
stated once so the three conventions cannot be confused:

    FULL-PARTITION path  -> gate on partition_sum_coherent, score normalized RPS.
    QUOTED-WINDOW coverage -> never call it; score raw window mass vs the indicator.
    QUOTED-WINDOW shape    -> never call it; normalize WITHIN the window, then RPS.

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

(361/149 are the SQL audit's counts. Running the builder over the same rows yields 363
ladders / 150 events per model: it RETAINS the outcome-outside-window cases the audit
query did not count as eligible, and rejects a handful for non-contiguity and
non-unique-winner. Both figures are correct for their stage; they are not a
discrepancy.)

=== THE DECOMPOSITION: COVERAGE + CONDITIONAL SHAPE ===

An earlier revision of this module scored ONE number — raw cumulative RPS over the
window — and dropped any ladder whose outcome fell outside it. That was wrong twice,
and the 2026-08-05 panel review caught both. The corrected design reports TWO terms.

DEFECT 1, PROPRIETY. Evaluating a raw un-normalized window only when the outcome is
inside it is not a proper score for the forecast being made. Minimizing
``E[(CDF_pred(k) − CDF_obs(k))²]`` gives ``CDF_pred(k) = P(Y ≤ k | Y ∈ W)``, which
reaches 1 at the top of the window. So the score is minimized by the CONDITIONAL
distribution, NOT by the truthful unconditional subvector (which sums to P(Y ∈ W) < 1).
A model that correctly allocated mass outside the window was penalised as though that
mass were necessarily wrong.

DEFECT 2, SELECTION. Dropping outcome-outside-window ladders conditions on the
outcome, and asymmetrically. If the model correctly moves mass into a tail the market
does not quote and that tail WINS, the ladder was dropped and the model's win deleted.
If the quoted region wins, the ladder was kept and the model penalised for its lower
window mass. The market's failure to cover the winning region was never scored at all.
That is a selection mechanism favouring the market — and it pushed in exactly the
direction of the conclusion the metric was drawing, which is the worst possible
direction for a bias to run.

THE FIX, which resolves both:

  COVERAGE (``coverage_brier``) — a proper binary score on "does the outcome land in
  the quoted window", using each side's own un-normalized window mass as its stated
  probability for that event. Computed over EVERY ladder, including outside-window
  ones. This is where the market's failure to quote the winning region finally costs
  it something, and it is why nothing needs to be dropped.

  SHAPE (``conditional_rps``) — ordinary NORMALIZED RPS over in-window ladders only.
  Conditional on Y ∈ W the proper score IS the conditional distribution, so here
  normalizing is required rather than merely permitted.

This does not contradict the no-renormalization rule above; it locates it. Renormalizing
is illegitimate for the UNCONDITIONAL question (it fabricates coverage the forecaster
never claimed) and required for the CONDITIONAL one. Splitting the metric is what makes
each half answerable with the right convention. ``raw_cumulative_rps`` survives as a
labelled DIAGNOSTIC only — never the headline.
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


def conditional_rps(probs: Any, realized_idx: int) -> float | None:
    """Normalized RPS over the window — the SHAPE half of the decomposition.

    Evaluated only when the outcome is IN the window, where the proper score is
    minimized by the CONDITIONAL distribution ``P(Y=j | Y in W)`` (which sums to 1).
    So here — and ONLY here — normalizing is not merely permissible but required for
    propriety. See the module docstring's decomposition section for why this does not
    contradict the no-renormalization rule governing the coverage half.

    Delegates to the package's standard scorer so shape numbers are directly
    comparable to every other RPS in the scoreboard.
    """
    from sibyl.monitoring.scoreboard_metrics import ranked_probability_score

    p = np.asarray(probs, dtype=float)
    if p.size < 2 or not bool(np.all(np.isfinite(p))):
        return None
    total = float(p.sum())
    if not np.isfinite(total) or total <= 0:
        return None
    return ranked_probability_score(p, realized_idx)


def coverage_brier(window_mass: float, outcome_in_window: bool) -> float | None:
    """Brier score on the binary event "the outcome lands in the quoted window".

    The COVERAGE half. ``window_mass`` is the forecaster's own un-normalized mass over
    the window, which IS its stated probability for that binary event — so this is a
    proper score on a claim each side genuinely made, and it is computable for EVERY
    ladder including the ones whose outcome fell outside.

    That last property is what removes the selection bias: a model that correctly
    moved mass to an unquoted tail now WINS the coverage term when that tail settles,
    instead of having its win deleted by a drop.
    """
    if not math.isfinite(window_mass):
        return None
    return float((window_mass - (1.0 if outcome_in_window else 0.0)) ** 2)


@dataclass(frozen=True)
class QuotedLadder:
    """One eligible ladder: model and market scored over the identical quoted window.

    ``model_probs`` and ``market_probs`` are the SAME length, in the SAME ascending
    strike order, covering the SAME contracts — the pairing is exact by construction,
    not by tolerance.

    ``realized_idx`` is the winner's index WITHIN the window, or ``None`` when the
    outcome fell OUTSIDE it. A ``None`` ladder is NOT discarded: it still carries the
    coverage term, which is precisely the case where the market's failure to quote the
    winning region must be scored against it.
    """

    event_ticker: str
    model_id: str
    model_version: int
    predicted_at: datetime
    contract_ids: tuple[str, ...]
    model_probs: tuple[float, ...]
    market_probs: tuple[float, ...]
    realized_idx: int | None
    # Size of the FULL partition this window was cut from — context for how narrow
    # the comparison is (live median: 4 quoted out of ~128).
    n_full_brackets: int

    @property
    def outcome_in_window(self) -> bool:
        return self.realized_idx is not None

    # ── COVERAGE half: defined for EVERY ladder ────────────────────────────────
    @property
    def model_coverage_brier(self) -> float | None:
        return coverage_brier(self.model_mass, self.outcome_in_window)

    @property
    def market_coverage_brier(self) -> float | None:
        return coverage_brier(self.market_mass, self.outcome_in_window)

    @property
    def coverage_delta(self) -> float | None:
        """market − model coverage Brier. POSITIVE = model covered better."""
        mk, md = self.market_coverage_brier, self.model_coverage_brier
        return None if mk is None or md is None else mk - md

    # ── SHAPE half: defined only when the outcome is in the window ─────────────
    @property
    def model_shape_rps(self) -> float | None:
        i = self.realized_idx
        return None if i is None else conditional_rps(self.model_probs, i)

    @property
    def market_shape_rps(self) -> float | None:
        i = self.realized_idx
        return None if i is None else conditional_rps(self.market_probs, i)

    @property
    def shape_delta(self) -> float | None:
        """market − model conditional RPS. POSITIVE = model's shape was better."""
        mk, md = self.market_shape_rps, self.model_shape_rps
        return None if mk is None or md is None else mk - md

    # ── DIAGNOSTIC ONLY: the un-decomposed raw score ───────────────────────────
    @property
    def model_rps(self) -> float | None:
        """Raw cumulative RPS. NOT the headline — improper for the conditional
        evaluation (see module docstring). Retained because the mass-vs-shape
        decomposition is easier to sanity-check against it."""
        i = self.realized_idx
        return None if i is None else raw_cumulative_rps(self.model_probs, i)

    @property
    def market_rps(self) -> float | None:
        i = self.realized_idx
        return None if i is None else raw_cumulative_rps(self.market_probs, i)

    @property
    def delta(self) -> float | None:
        mk, md = self.market_rps, self.model_rps
        return None if mk is None or md is None else mk - md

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
    # strike_type is checked BEFORE the null-floor fallback. Ordering them the other
    # way ("less" or floor is None -> bottom) silently sorts a `greater` tail carrying
    # a null floor to the BOTTOM of the ladder instead of the top, which misplaces
    # `realized_idx` for every bracket after it — wrong, and wrong without raising.
    # Live data never carries that combination (738/738 `greater` rows have a floor,
    # 738/738 `less` rows do not), so this is latent rather than active; it is ordered
    # defensively because the failure mode is silent.
    if strike_type == "greater":
        return (2.0, float(floor) if floor is not None else math.inf)
    if strike_type == "less" or floor is None:
        return (0.0, -math.inf)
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

        # The outcome landing outside the window is NOT a rejection — it is an
        # OBSERVATION, and the most informative one available: it is exactly the case
        # where the market failed to quote the winning region. Dropping it (as this
        # module did until the 2026-08-05 panel review) deletes the model's wins
        # whenever the model correctly moved mass to an unquoted tail, while retaining
        # every case where the model is penalised for lower window mass — a selection
        # mechanism that biases the delta TOWARD the market, in the same direction as
        # the conclusion the metric was drawing.
        #
        # Retained with realized_idx=None: it scores in the COVERAGE term and is
        # excluded only from SHAPE, where it genuinely has no meaning (the observed
        # partial cumulative is identically zero whether the outcome fell above or
        # below the window, so RPS cannot see the direction).
        in_window = lo <= winner_pos <= hi
        if not in_window:
            drops[DROP_OUTCOME_OUTSIDE_WINDOW] += 1  # counted as a NOTE, not a rejection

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
                realized_idx=(winner_pos - lo) if in_window else None,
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
    """Model-vs-market edge, DECOMPOSED into coverage and conditional shape.

    Two deltas, both sign-normalized so POSITIVE = the model beat the market:

    ``coverage_delta`` — market minus model Brier on "does the outcome land in the
    quoted window". Computed over EVERY ladder, including the ones whose outcome fell
    outside. This is the term that scores the market's failure to quote the winning
    region, and its presence is what keeps the comparison unbiased.

    ``shape_delta`` — market minus model NORMALIZED RPS, over in-window ladders only.
    Conditional on the outcome being in the window, the proper score is minimized by
    the conditional distribution, so normalizing here is required rather than merely
    allowed.

    ``n_events`` — NOT ``n_ladders`` — is the effective sample size, because snapshots
    of one event share its outcome. ``n_days`` gates regime diversity separately: 100
    events inside one four-day regime is not 100 temporally diverse events.
    """

    model_id: str
    model_version: int
    metric_kind: str
    higher_is_better: bool
    # denominators
    n_ladders: int
    n_events: int
    n_days: int
    n_in_window: int
    n_events_in_window: int
    # coverage half (all ladders)
    coverage_delta: float | None
    coverage_ci_low: float | None
    coverage_ci_high: float | None
    mean_model_coverage_brier: float | None
    mean_market_coverage_brier: float | None
    # shape half (in-window ladders)
    shape_delta: float | None
    shape_ci_low: float | None
    shape_ci_high: float | None
    mean_model_shape_rps: float | None
    mean_market_shape_rps: float | None
    # descriptive
    observed_in_window_rate: float | None
    mean_market_mass: float | None
    mean_model_mass: float | None
    mean_window_size: float | None
    # diagnostic: the un-decomposed raw score (improper — never the headline)
    diagnostic_raw_delta: float | None
    drops: dict[str, int]
    sufficient: bool
    low_sample: bool
    min_events: int
    min_days: int
    notes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "metric_kind": self.metric_kind,
            "higher_is_better": self.higher_is_better,
            "n_ladders": self.n_ladders,
            "n_events": self.n_events,
            "n_days": self.n_days,
            "n_in_window": self.n_in_window,
            "n_events_in_window": self.n_events_in_window,
            "coverage_delta": self.coverage_delta,
            "coverage_ci_low": self.coverage_ci_low,
            "coverage_ci_high": self.coverage_ci_high,
            "mean_model_coverage_brier": self.mean_model_coverage_brier,
            "mean_market_coverage_brier": self.mean_market_coverage_brier,
            "shape_delta": self.shape_delta,
            "shape_ci_low": self.shape_ci_low,
            "shape_ci_high": self.shape_ci_high,
            "mean_model_shape_rps": self.mean_model_shape_rps,
            "mean_market_shape_rps": self.mean_market_shape_rps,
            "observed_in_window_rate": self.observed_in_window_rate,
            "mean_market_mass": self.mean_market_mass,
            "mean_model_mass": self.mean_model_mass,
            "mean_window_size": self.mean_window_size,
            "diagnostic_raw_delta": self.diagnostic_raw_delta,
            "drops": dict(self.drops),
            "sufficient": self.sufficient,
            "low_sample": self.low_sample,
            "min_events": self.min_events,
            "min_days": self.min_days,
            "notes": dict(self.notes),
        }


# Minimum DISTINCT EVENTS before the comparison may report a verdict. Expressed in
# events, not ladders — see the clustering constraint in the module docstring.
MIN_EVENTS_FOR_VERDICT = 100

# Minimum DISTINCT CALENDAR DAYS, and it is CONJUNCTIVE with the event floor. The
# event count controls sampling noise; it says nothing about regime diversity. The
# first cohort hit 148 events inside FOUR DAYS — events that shared one volatility
# regime, one liquidity regime, one direction, and the same infrastructure. A CI built
# from them measures cross-event variability WITHIN that regime and is silent about
# uncertainty across future ones, so an event-only floor would have stamped
# `sufficient=True` on a cohort that cannot support a verdict. Unanimous panel finding
# (2026-08-05). 14 days spans at least two weekly cycles and reaches the
# pre-registered 2026-08-19 read at the measured accrual rate.
MIN_DAYS_FOR_VERDICT = 14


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
    min_days: int = MIN_DAYS_FOR_VERDICT,
) -> MarketComparison:
    """Aggregate ladders into the decomposed edge-vs-market verdict.

    Both CIs cluster on ``event_ticker``: an iid bootstrap over per-ladder deltas would
    treat 2.4 snapshots of one event as 2.4 independent observations and manufacture
    significance. Same argument, same primitive, as the same-day-games clustering in
    ``binary_paired_comparison_ledger``.

    Sufficiency is CONJUNCTIVE (events AND days) — see ``MIN_DAYS_FOR_VERDICT``.
    """
    # Import here rather than at module scope: scoreboard_pairs is a 1900-line module
    # and this one must stay importable by lightweight callers (doctor probes, CLI)
    # without dragging in the whole paired-comparison stack.
    from sibyl.monitoring.scoreboard_pairs import _date_cluster_bootstrap_mean_ci

    def _mean(vals: list[float]) -> float | None:
        return float(np.mean(vals)) if vals else None

    # COVERAGE: every ladder, in-window or not. This is the unbiased half.
    cov = [(lad, lad.coverage_delta) for lad in ladders if lad.coverage_delta is not None]
    # SHAPE: in-window ladders only, where a conditional RPS is meaningful.
    shp = [(lad, lad.shape_delta) for lad in ladders if lad.shape_delta is not None]

    n_events = len({lad.event_ticker for lad, _ in cov})
    n_days = len({lad.predicted_at.date() for lad, _ in cov if lad.predicted_at is not None})

    if not cov:
        return MarketComparison(
            model_id=model_id,
            model_version=model_version,
            metric_kind=MARKET_METRIC_KIND,
            higher_is_better=True,
            n_ladders=0,
            n_events=0,
            n_days=0,
            n_in_window=0,
            n_events_in_window=0,
            coverage_delta=None,
            coverage_ci_low=None,
            coverage_ci_high=None,
            mean_model_coverage_brier=None,
            mean_market_coverage_brier=None,
            shape_delta=None,
            shape_ci_low=None,
            shape_ci_high=None,
            mean_model_shape_rps=None,
            mean_market_shape_rps=None,
            observed_in_window_rate=None,
            mean_market_mass=None,
            mean_model_mass=None,
            mean_window_size=None,
            diagnostic_raw_delta=None,
            drops=dict(drops),
            sufficient=False,
            low_sample=True,
            min_events=min_events,
            min_days=min_days,
            notes={"reason": "no scoreable ladders"},
        )

    cov_lo, cov_hi = _date_cluster_bootstrap_mean_ci(
        [d for _, d in cov],
        [lad.event_ticker for lad, _ in cov],
        bootstrap_n=bootstrap_n,
        seed=bootstrap_seed,
        confidence=confidence,
    )
    shp_lo, shp_hi = (
        _date_cluster_bootstrap_mean_ci(
            [d for _, d in shp],
            [lad.event_ticker for lad, _ in shp],
            bootstrap_n=bootstrap_n,
            seed=bootstrap_seed,
            confidence=confidence,
        )
        if shp
        else (None, None)
    )

    raw = [lad.delta for lad, _ in shp if lad.delta is not None]

    return MarketComparison(
        model_id=model_id,
        model_version=model_version,
        metric_kind=MARKET_METRIC_KIND,
        higher_is_better=True,
        n_ladders=len(cov),
        n_events=n_events,
        n_days=n_days,
        n_in_window=len(shp),
        n_events_in_window=len({lad.event_ticker for lad, _ in shp}),
        coverage_delta=_mean([d for _, d in cov]),
        coverage_ci_low=cov_lo,
        coverage_ci_high=cov_hi,
        mean_model_coverage_brier=_mean(
            [v for lad, _ in cov if (v := lad.model_coverage_brier) is not None]
        ),
        mean_market_coverage_brier=_mean(
            [v for lad, _ in cov if (v := lad.market_coverage_brier) is not None]
        ),
        shape_delta=_mean([d for _, d in shp]),
        shape_ci_low=shp_lo,
        shape_ci_high=shp_hi,
        mean_model_shape_rps=_mean([v for lad, _ in shp if (v := lad.model_shape_rps) is not None]),
        mean_market_shape_rps=_mean(
            [v for lad, _ in shp if (v := lad.market_shape_rps) is not None]
        ),
        observed_in_window_rate=(len(shp) / len(cov)) if cov else None,
        mean_market_mass=_mean([lad.market_mass for lad, _ in cov]),
        mean_model_mass=_mean([lad.model_mass for lad, _ in cov]),
        mean_window_size=_mean([float(len(lad.market_probs)) for lad, _ in cov]),
        diagnostic_raw_delta=_mean(raw),
        drops=dict(drops),
        sufficient=n_events >= min_events and n_days >= min_days,
        low_sample=n_events < min_events or n_days < min_days,
        min_events=min_events,
        min_days=min_days,
        notes={},
    )
