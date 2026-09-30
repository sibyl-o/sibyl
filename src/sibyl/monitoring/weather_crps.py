"""CRPS-over-the-ladder forecast-skill metric for the weather domain (ADR-021).

**STATUS: prototype for operator review (task #52-weather). NOT wired into the
live scoreboard subscriber.** This is a "forever" measurement-design decision —
the proper scoring rule for a weather forecast — so it ships as a reviewable,
exhaustively-tested standalone module first. ``compute_weather_crps_scoreboard``
mirrors ``scoreboard.compute_scalar_bracket_scoreboard``'s pipeline so that, once
the operator approves the math and the y-derivation choice, wiring it is a small,
mechanical follow-up (see :func:`subscriber_integration_stub`).

Why CRPS, and not the other two scoreboard scorers
--------------------------------------------------
Weather contracts are a *nested cumulative threshold ladder* per ``(city, date,
metric)``: e.g. ``KXHIGHNY-26JUN29-T79`` is ``P(high temp ≥ 79)`` and
``KXHIGHDEN-26JUN29-B83.5`` is ``P(high temp < 83.5)``. The model is forecasting
ONE underlying scalar (the day's high temperature) and the legs are a
*discretized CDF* of that scalar. This is neither of the shapes the existing
scoreboard already handles, so neither of their scorers is correct here:

* **Per-threshold Brier (the binary scorer)** is *false precision*: all legs
  derive from ONE temperature, so they are not independent binaries. Worse, it is
  **denser-ladder biased** — describing the SAME belief with more contracts
  inflates the summed score, so a model's "skill" would change when the exchange
  lists more strikes. Rejected.
* **RPS (the crypto scalar-bracket scorer)** assumes a *mutually-exclusive
  partition* where EXACTLY ONE bracket settles YES. A cumulative ladder is not a
  partition — ``T79`` and ``T80`` can BOTH settle YES — so RPS is inapplicable.

The proper score for a discretized CDF forecast of a scalar is the **Continuous
Ranked Probability Score (CRPS)**. We compute it in its discrete-distribution
("energy") form, which is *width-correct*: it is the panel-mandated answer to the
denser-ladder bias.

The metric (panel specification)
--------------------------------
1. **Unify to one CDF.** Contracts are a mix of ``T`` (``≥ t``, an exceedance
   ``P(Y ≥ t)``) and ``B`` (``< t``, a CDF value ``P(Y < t)``). Convert every leg
   to a consistent **exceedance** form ``p_i = P(Y ≥ t_i)`` (a ``B``/``<t`` leg
   maps ``prob → 1 − prob`` and its settled YES → an exceedance NO). Order
   thresholds ascending; ``p_i`` must be non-increasing in ``t``.

2. **Reconstruct the discrete distribution.** With the exceedance ladder padded
   by ``p_bottom = 1`` (below the lowest threshold) and ``p_{M+1} = 0`` (above the
   highest), the probability mass in each step is ``m_i = p_i − p_{i+1}``. Atoms
   sit at the threshold locations ``t_i`` (the panel formula's ``t_i``); the
   sub-threshold mass ``1 − p_1`` sits at a bottom sentinel ``s`` (see DESIGN
   CHOICES). Masses sum to 1 by construction.

3. **CRPS (energy / discrete form).** With atoms ``a_k`` (the sentinel + the
   thresholds) and masses ``m_k``::

       CRPS = Σ_k m_k·|a_k − y|  −  ½·Σ_k Σ_l m_k·m_l·|a_k − a_l|

   where ``y`` is the realized value. This equals ``E_F|X − y| − ½·E_F|X − X'|``
   for ``X, X' ~ F`` iid — always ``≥ 0``, zero iff ``F`` is a point mass at ``y``,
   **lower is better**. It rewards putting probability mass NEAR the realized
   temperature (a forecast 1°F off scores far better than one 10°F off), which
   per-threshold Brier cannot see.

DESIGN CHOICES (documented for the operator — see also the PR body open questions)
----------------------------------------------------------------------------------
* **Realized-value derivation (boundary).** When the raw realized value is not on
  the ledger, we derive ``y`` from *which thresholds settled YES*. Exceedance is
  monotone (``Y ≥ t`` is monotone in ``t``), so the settled pattern is a step:
  YES for every ``t_i ≤ Y``, NO above. ``Y`` lies in the gap between the
  highest-YES threshold ``t_k`` and the lowest-NO threshold ``t_{k+1}``. We use
  the **lower boundary** ``y = t_k`` (the highest threshold that settled YES).
  This is the choice that makes a perfect step forecast score EXACTLY 0 (its mass
  atom sits at ``t_k`` too, the left-endpoint convention). All-NO (``Y`` below the
  ladder) → ``y = s`` (the bottom sentinel); all-YES (``Y`` above) → ``y = t_M``.
  An explicit ``realized_value`` on the row is preferred when present (more
  precise than the boundary, which rounds ``Y`` down to the nearest strike).
* **Left-endpoint atoms (the panel ``t_i``).** Mass ``m_i`` sits at the lower
  threshold ``t_i`` of its step. This is the only placement under which a perfect
  forecast scores exactly 0 *and* the score is **exactly invariant** to redundant
  ladder subdivision (see the width-invariance test): describing the SAME belief
  with more contracts does not change the CRPS. A midpoint placement is smoother
  vs. a continuous truth but loses the exact perfect-forecast-zero and the exact
  redundancy invariance, so it is rejected.
* **Bottom sentinel (DECISION 2, operator-approved 2026-06-29).** The sub-threshold
  mass ``1 − p_1`` needs a finite location below ``t_1`` (clamping it to ``t_1`` would
  discard ``p_1``'s information). We place it at ``s = t_1 − (t_2 − t_1)`` (one gap
  below the lowest threshold), **clamped up to a per-metric physical floor** so a
  bounded metric (snow/precip/wind, ``≥ 0``) never extrapolates to a physically-
  impossible negative sentinel (temperature is unbounded below ⇒ no clamp). We do NOT
  require ``p_1 = 1`` (that would silently DROP legitimate events — an exclusion
  hazard); instead the sentinel is kept and its influence is made MEASURABLE via the
  ``n_sub_threshold_mass_events`` / ``n_y_below_ladder`` health counters. For a
  well-formed ladder ``p_1 ≈ 1`` so the sentinel is inert; it only bites for forecasts
  that leave real mass below the lowest offered strike.
* **Per metric, never blended.** Temperature CRPS (degrees) and rain/snow CRPS
  (inches) live on different scales; a single blended weather score is
  meaningless. ``compute_weather_crps_scoreboard`` scores ONE metric family
  (``daily_high`` here, end-to-end) at a time and carries the ``metric`` label;
  the others (``daily_low``/``snowfall``/``precipitation``/``wind_speed``) route
  identically with their own series key.

All functions are pure and NumPy-only (no scipy), reusing
:func:`sibyl.monitoring.scoreboard_metrics.bootstrap_mean_ci` for the
over-events CI so the CI machinery is the single shared implementation.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np

from sibyl.monitoring.scoreboard_metrics import (
    DEFAULT_BOOTSTRAP_N,
    DEFAULT_BOOTSTRAP_SEED,
    DEFAULT_CONFIDENCE,
    bootstrap_mean_ci,
    brier_score,
    expected_calibration_error,
)

logger = logging.getLogger(__name__)

__all__ = [
    "weather_crps",
    "bottom_sentinel",
    "unify_legs_to_exceedance",
    "derive_realized_value",
    "is_coherent_exceedance",
    "WeatherLeg",
    "WeatherCrpsResult",
    "compute_weather_crps_scoreboard",
    "weather_crps_sidecar_record",
    "subscriber_integration_stub",
    "SCALAR_BASIS",
    "SCALAR_BASES",
]

#: The scalars a metric may name under ADR-026 Amendment 2026-09-23, condition (2): the
#: venue's own settlement value, or ours rounded half away from zero to the venue's
#: published precision (weather: whole °F).
SCALAR_BASES = ("venue_expiration_value", "realized_value_venue_rounded")

#: Which of SCALAR_BASES this metric is computed on. ``None`` = not named. Today the code
#: scores ``realized_value`` (our observation, unrounded) or derives it from the settled
#: ladder, and neither is one of SCALAR_BASES, so the metric is VOID whatever R2d says.
#: Name a basis only together with the code that reads it and a test that proves it.
#: The v1.1 scorecard's M5 (scripts/verify_release_criteria.sh) reads this line as text:
#: keep it one line, in this form.
SCALAR_BASIS: str | None = None

# Probabilities are coherent within this tolerance (float noise / 1-cent rounding
# on a 0-1 implied-prob ladder). A drop of more than this between adjacent
# ascending thresholds is treated as a genuine CDF incoherence, not noise.
_MONOTONE_TOL = 1e-6


def bottom_sentinel(thresholds: np.ndarray, *, floor: float | None = None) -> float:
    """Location for the sub-threshold mass ``1 − p_1`` — one gap below ``t_1``.

    ``s = t_1 − (t_2 − t_1)``, clamped UP to ``floor`` when given (DECISION 2, panel
    refinement): a bounded metric (snowfall / precipitation / wind, ``≥ 0``) must not
    place its sub-threshold atom at a physically-impossible negative value — e.g. a
    snowfall ladder ``[0.1, 1.0]`` would otherwise extrapolate the sentinel to
    ``−0.8 in``. Temperature has no physical floor (``floor=None`` ⇒ unclamped). Kept
    in ONE place so the metric's atom location and the all-NO realized-value derivation
    use the IDENTICAL sentinel (with the SAME floor) — else a perfect "below the
    ladder" forecast would not score 0.
    """
    t = np.asarray(thresholds, dtype=float)
    s = float(t[0] - (t[1] - t[0]))
    if floor is not None and s < floor:
        return float(floor)
    return s


def weather_crps(
    thresholds: Any,
    exceedance_probs: Any,
    realized_value: float,
    *,
    floor: float | None = None,
) -> float:
    """Discrete-distribution (energy-form) CRPS for one weather-ladder forecast.

    ``thresholds`` — ascending ``t_1 < … < t_M`` (``M ≥ 2``). ``exceedance_probs``
    — ``p_i = P(Y ≥ t_i)``, expected non-increasing in ``[0, 1]`` (the caller gates
    coherence; this function computes the energy formula faithfully for whatever
    masses the exceedances imply). ``realized_value`` — the realized scalar ``y``
    (e.g. the actual daily high temperature), used *literally* in ``|a_k − y|``;
    it is NOT snapped to the ladder, which is what makes the score invariant to
    ladder density (see the module docstring). ``floor`` bounds the bottom sentinel
    for physically-bounded metrics (DECISION 2) — pass the SAME floor the caller used
    when deriving ``y`` so the all-below-ladder perfect forecast still scores 0.

    Returns the CRPS in the units of ``thresholds`` (degrees for temperature),
    **lower is better**, ``≥ 0`` for a coherent (monotone) forecast and ``0`` iff
    all mass sits at ``y``. Raises ``ValueError`` on ``M < 2``, a length mismatch,
    or non-finite input.
    """
    t = np.asarray(thresholds, dtype=float)
    p = np.asarray(exceedance_probs, dtype=float)
    if t.shape != p.shape:
        raise ValueError(f"thresholds/probs length mismatch: {t.shape} vs {p.shape}")
    if t.size < 2:
        raise ValueError("weather_crps requires at least 2 thresholds (a ladder)")
    if not np.all(np.isfinite(t)) or not np.all(np.isfinite(p)):
        raise ValueError("non-finite threshold or probability")
    if not np.isfinite(realized_value):
        raise ValueError("non-finite realized_value")
    if not np.all(np.diff(t) > 0):
        raise ValueError("thresholds must be strictly ascending")

    # Reconstruct masses. p padded with p_{M+1}=0 (top tail). Interior/top masses
    # m_i = p_i - p_{i+1} sit at the thresholds t_i. The sub-threshold mass
    # m_0 = 1 - p_1 sits at the bottom sentinel s.
    s = bottom_sentinel(t, floor=floor)
    p_ext = np.concatenate([p, [0.0]])
    m_interior = p_ext[:-1] - p_ext[1:]  # length M, mass at each t_i
    m_bottom = 1.0 - p[0]
    atoms = np.concatenate([[s], t])
    masses = np.concatenate([[m_bottom], m_interior])

    # Energy form: E|X - y| - 1/2 E|X - X'|.
    term1 = float(np.sum(masses * np.abs(atoms - float(realized_value))))
    pair_dist = np.abs(atoms[:, None] - atoms[None, :])
    term2 = 0.5 * float(masses @ pair_dist @ masses)
    return term1 - term2


@dataclass(frozen=True)
class WeatherLeg:
    """One unified ladder leg: a threshold, its exceedance probability/outcome.

    ``exceedance_prob`` is ``P(Y ≥ threshold)`` (a ``B``/``<t`` contract has
    already been converted: ``1 − prob``). ``exceedance_outcome`` is whether
    ``Y ≥ threshold`` actually happened (a ``B`` contract's settled YES becomes an
    exceedance NO). ``None`` outcome = not yet settled.
    """

    threshold: float
    exceedance_prob: float
    exceedance_outcome: bool | None


def _to_bool(v: Any) -> bool | None:
    return None if v is None else bool(v)


# A partition's cells must total 1. The tolerance absorbs 1-cent rounding on an implied
# probability ladder and float noise, and nothing else: a forecast that misses by more
# than this is not a distribution, whatever its shape.
_MASS_TOLERANCE = 0.02


def unify_legs_to_exceedance(
    legs: list[dict[str, Any]],
) -> list[WeatherLeg] | None:
    """Convert a Kalshi weather event's legs into an ascending exceedance ladder.

    A Kalshi weather event is a PARTITION, not a threshold ladder. Fetched from the venue
    2026-09-18, ``KXHIGHCHI-26SEP18`` in full::

        T70     less     cap=70     "is less than 70 degrees"
        B70.5   between  [70, 71]   "is between 70-71 degrees"
        B72.5   between  [72, 73]
        B74.5   between  [74, 75]
        B76.5   between  [76, 77]
        T77     greater  floor=77   "is greater than 77 degrees"

    The intervals step by TWO and are disjoint, so over integer temperatures the event is
    exhaustive and mutually exclusive — ``{<=69} {70,71} {72,73} {74,75} {76,77} {>=78}``
    — and exactly one leg settles YES. It is the same object as a crypto scalar bracket.

    THIS FUNCTION PREVIOUSLY ASSUMED A THRESHOLD LADDER: ``T`` meant ``Y >= t`` and ``B``
    meant ``Y < t``, read off the ticker letter. Both are false. ``T`` is the ``less``
    tail at the bottom of the ladder and the ``greater`` tail at the top, so the letter
    carries no direction at all; ``B`` is an interval, which is a probability MASS and has
    no single exceedance.

    The consequence was not a rounding error. For a CORRECT and confident 95F forecast on
    the ladder above, the old reading produced ``[0.0, 1.0, 1.0, 1.0, 1.0, 1.0]`` — an
    exceedance curve that RISES with the threshold. CRPS was being integrated over
    something that is not a distribution. Measured against the venue's own determinations,
    the ticker-letter reading agreed 48.0% of the time; the geometry below agrees 85.3%,
    and 99.3% once the observation is more than 2F from a flip point.

    Geometry is read from LADDER POSITION, which is derivable and was verified against
    every real event in the ledger (216 of 216 complete events have the two ``T`` tails
    bracketing the ``B`` intervals; not one has the threshold-ladder arrangement):

      * a ``T`` strictly below every ``B``  -> the ``less`` bottom tail   (YES iff Y < t)
      * a ``T`` strictly above every ``B``  -> the ``greater`` top tail   (YES iff Y > t)
      * ``B{x}.5``                          -> the interval ``[x, x+1]``

    A ``T`` that is neither above nor below all the intervals cannot be placed, and an
    event with no intervals cannot place its tails at all. Both return ``None``. That is
    deliberate: an unplaceable leg is undecidable, and guessing its direction is exactly
    the defect this rewrite removes.

    ``P(Y >= t)`` is then the sum of the masses whose support lies entirely at or above
    ``t``. Thresholds are the interval floors plus the top tail's first integer, so the
    ladder lands on the boundaries the partition actually has.

    Returns ``None`` — rejecting the whole event — when the geometry cannot be
    established, when a threshold or probability is missing, or when more than one leg
    settled YES (a partition has exactly one winner; two is incoherent settlement data).
    """
    parsed: list[tuple[float, str, float, bool | None]] = []
    for leg in legs:
        thr = leg.get("threshold")
        prob = leg.get("predicted_prob")
        if thr is None or prob is None:
            return None
        # No `or "T"` default. A missing direction is undecidable, and defaulting it is
        # the same guess — "assume at-or-above" — that inverted every bottom tail. An
        # unrecognised letter is rejected too: this PR's own parser can emit venue
        # `strike_type` values ("less"/"greater"/"between"), and silently filing those as
        # tails would be the letter bug wearing the venue's vocabulary.
        raw_direction = leg.get("direction")
        if raw_direction is None:
            return None
        letter = str(raw_direction).upper()
        if letter not in ("T", "B"):
            return None
        thr_f, prob_f = float(thr), float(prob)
        # NaN and the infinities are not thresholds or probabilities. Without this they
        # reach `math.floor` (which RAISES on NaN, killing the whole scoreboard batch) or
        # slip through every placement comparison, since each one is False for NaN.
        if not (math.isfinite(thr_f) and math.isfinite(prob_f)):
            return None
        parsed.append((thr_f, letter, prob_f, _to_bool(leg.get("outcome"))))

    intervals = [(t, p, o) for t, letter, p, o in parsed if letter == "B"]
    tails = [(t, p, o) for t, letter, p, o in parsed if letter != "B"]
    if not intervals:
        # With no intervals there is nothing to place the tails against.
        return None

    b_lo = min(t for t, _p, _o in intervals)
    b_hi = max(t for t, _p, _o in intervals)

    less_tail: tuple[float, float, bool | None] | None = None
    greater_tail: tuple[float, float, bool | None] | None = None
    for t, p, o in tails:
        if t < b_lo:
            if less_tail is not None:
                return None  # two bottom tails is not a ladder we can read
            less_tail = (t, p, o)
        elif t > b_hi:
            if greater_tail is not None:
                return None
            greater_tail = (t, p, o)
        else:
            return None  # a T inside the interval range cannot be placed

    # Each `B{x}.5` covers [floor(x), floor(x) + 1]. Sorted by floor, ascending.
    brackets = sorted(((math.floor(t), p, o) for t, p, o in intervals), key=lambda x: x[0])
    floors = [f for f, _p, _o in brackets]
    if len(set(floors)) != len(floors):
        return None  # duplicate interval floors — incoherent event

    # The cells must be CONTIGUOUS at the venue's 2-degree pitch. Two separate things
    # depend on it and neither is obvious:
    #
    #  * A gap means a cell is simply absent, and `_mass_at_or_above` then sums as if the
    #    ladder were continuous — the missing cell's temperatures are scored as though
    #    they could not occur. The mass check above does NOT catch this: a model that
    #    skips a cell can still emit masses totalling 1.
    #  * `_exceeded` compares the winning bracket's FLOOR against each threshold, which is
    #    exact only while the winner's own CAP is never itself a threshold. At a 2-degree
    #    pitch the next floor is `f + 2 > f + 1`, so the cap is never emitted. At a
    #    1-degree pitch it would be, and a realization at the cap would read as NOT
    #    exceeded — a wrong answer with no symptom.
    if any(b - a != 2 for a, b in zip(floors, floors[1:], strict=False)):
        return None

    # Exactly one leg settles YES in a partition.
    winners: list[tuple[str, float]] = []
    if less_tail is not None and less_tail[2]:
        winners.append(("less", less_tail[0]))
    for f, _p, o in brackets:
        if o:
            winners.append(("bracket", float(f)))
    if greater_tail is not None and greater_tail[2]:
        winners.append(("greater", greater_tail[0]))
    if len(winners) > 1:
        return None  # more than one leg settled YES — incoherent settlement data
    winner = winners[0] if winners else None

    # The cells of a partition must carry a total mass of 1: exactly one settles YES, so
    # a coherent forecast's per-cell probabilities sum to one. Measured on the production
    # ledger 2026-09-18, across all 315 settled weather_v2 events, they do NOT:
    #
    #     min 1.602   p10 2.112   MEDIAN 3.459   p90 3.753   max 4.600
    #     within 0.02 of 1.0:  0 / 315
    #
    # (Converting with the `side` column makes it worse, median 3.710, so this is not the
    # P(bet side)-vs-P(YES) defect — the model simply emits independent per-contract
    # marginals and never normalises them across the event.)
    #
    # Without this check the construction below is arithmetically fine and returns
    # `P(Y >= t) > 1` — 302 of those 315 events did. CRPS over a non-distribution is the
    # same class of number as the one this rewrite exists to retire, so the event is
    # REFUSED rather than normalised. Normalising would silently rescale a forecast the
    # model never made and hand back a plausible figure with nothing behind it.
    total_mass = sum(p for _f, p, _o in brackets)
    if less_tail is not None:
        total_mass += less_tail[1]
    if greater_tail is not None:
        total_mass += greater_tail[1]
    if not math.isclose(total_mass, 1.0, abs_tol=_MASS_TOLERANCE):
        return None

    # The top tail must sit exactly one pitch above the last cell, for the same reason:
    # it is the cut that makes the partition exhaustive, and anything else leaves a hole
    # or an overlap that `_exceeded` cannot resolve.
    top_threshold = math.floor(greater_tail[0]) + 1 if greater_tail is not None else None
    if top_threshold is not None and top_threshold != floors[-1] + 2:
        return None
    thresholds: list[float] = [float(f) for f in floors]
    if top_threshold is not None:
        thresholds.append(float(top_threshold))

    def _mass_at_or_above(t: float) -> float:
        total = sum(p for f, p, _o in brackets if f >= t)
        if greater_tail is not None and top_threshold is not None and top_threshold >= t:
            total += greater_tail[1]
        return total

    def _exceeded(t: float) -> bool | None:
        if winner is None:
            return None
        kind, value = winner
        if kind == "less":
            return False  # the high was below the whole ladder
        if kind == "greater":
            return True  # the high was above the whole ladder
        return value >= t  # the winning bracket's floor decides it

    unified = [WeatherLeg(float(t), float(_mass_at_or_above(t)), _exceeded(t)) for t in thresholds]
    return unified


def is_coherent_exceedance(
    probs: np.ndarray,
    *,
    tol: float = _MONOTONE_TOL,
) -> bool:
    """True iff the exceedance vector is a coherent (non-increasing) CDF.

    ``P(Y ≥ t)`` must not INCREASE as ``t`` rises. A rise beyond ``tol`` means the
    legs do not describe a single coherent CDF (a misquote, a stale leg, or a
    mis-unified ``B`` contract) — the event is surfaced (counted) but never scored,
    because a non-monotone ladder yields negative reconstructed masses and a
    meaningless "CRPS".
    """
    p = np.asarray(probs, dtype=float)
    if p.size < 2:
        return False
    return bool(np.all(np.diff(p) <= tol))


def derive_realized_value(
    thresholds: np.ndarray,
    exceedance_outcomes: list[bool],
    *,
    floor: float | None = None,
) -> float | None:
    """Derive the realized scalar ``y`` from the settled exceedance step.

    Exceedance outcomes (``Y ≥ t_i``) must be a monotone step — YES for a prefix
    of (low) thresholds, NO after — because ``Y ≥ t`` is monotone in ``t``. ``y``
    is the **lower boundary** of the gap ``Y`` fell in:

    * highest-YES threshold ``t_k`` when ``1 ≤ k ≤ M`` YES legs (``y = t_k``);
    * the bottom sentinel ``s`` when ZERO YES (``Y`` is below the ladder);
    * (all-YES is the ``k = M`` case above → ``y = t_M``).

    Returns ``None`` if the outcomes are not a monotone step (incoherent
    settlement — e.g. ``[YES, NO, YES]``), which the caller counts and skips.
    """
    t = np.asarray(thresholds, dtype=float)
    outs = list(exceedance_outcomes)
    if len(outs) != t.size or t.size < 2:
        return None
    n_yes = sum(1 for o in outs if o)
    # Monotone-step check: the first n_yes must be YES, the rest NO.
    expected = [i < n_yes for i in range(len(outs))]
    if outs != expected:
        return None
    if n_yes == 0:
        return bottom_sentinel(t, floor=floor)
    return float(t[n_yes - 1])  # highest-YES threshold (the lower boundary)


@dataclass(frozen=True)
class WeatherCrpsResult:
    """Event-level CRPS forecast skill for one ``(model, version, domain, metric)``.

    ``metric`` is the weather contract family (``daily_high`` …) — results are
    ALWAYS per-metric, never blended across scales. The headline is the mean
    per-event ``crps`` (in the metric's units; **lower is better**) with a
    bootstrap CI resampled OVER EVENTS.
    """

    model_id: str
    model_version: int
    domain: str
    metric: str
    horizon_bucket: str
    window_days: int
    computed_at: datetime
    window_anchor: datetime | None
    metric_kind: str  # always 'crps'
    units: str  # 'degrees' | 'inches' | 'mph' — never mix in one series
    n_events: int  # complete coherent ladders scored (the CRPS denominator)
    n_legs: int  # ladder legs across the scored events
    crps: float | None  # mean per-event CRPS, lower=better
    crps_ci_low: float | None
    crps_ci_high: float | None
    brier: float | None  # per-leg Brier — calibration DIAGNOSTIC only, not headline
    ece: float | None
    health: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "domain": self.domain,
            "metric": self.metric,
            "horizon_bucket": self.horizon_bucket,
            "window_days": self.window_days,
            "computed_at": self.computed_at.isoformat(),
            "window_anchor": self.window_anchor.isoformat() if self.window_anchor else None,
            "metric_kind": self.metric_kind,
            "units": self.units,
            "n_events": self.n_events,
            "n_legs": self.n_legs,
            "crps": self.crps,
            "crps_ci_low": self.crps_ci_low,
            "crps_ci_high": self.crps_ci_high,
            "brier": self.brier,
            "ece": self.ece,
            "health": dict(self.health),
        }


# Units per weather metric family (contract_type). Surfaced so a reader/portal
# never plots degrees and inches on one axis.
_METRIC_UNITS: dict[str, str] = {
    "daily_high": "degrees",
    "daily_low": "degrees",
    "snowfall": "inches",
    "precipitation": "inches",
    "wind_speed": "mph",
}

# Physical floor per metric family for the bottom-sentinel clamp (DECISION 2, panel
# refinement). A bounded metric (inches / mph, ``≥ 0``) must not extrapolate its
# sub-threshold sentinel to a physically-impossible negative value; temperature is
# unbounded below (``None`` ⇒ no clamp). ``.get(metric)`` returns None for unknown
# families, which is the safe (unclamped) default.
_METRIC_FLOOR: dict[str, float | None] = {
    "daily_high": None,
    "daily_low": None,
    "snowfall": 0.0,
    "precipitation": 0.0,
    "wind_speed": 0.0,
}

# Forecast mass below the lowest strike (``1 − p_1``) above this is "material" — the
# event is counted in ``n_sub_threshold_mass_events`` so the sentinel's influence on
# the score is measurable (DECISION 2: keep the sentinel, but make it visible).
_SUBTHRESHOLD_MASS_EPS = 1e-3


def _earlier(a: Any, b: Any) -> bool:
    """True if timestamp ``a`` is strictly earlier than ``b`` (None sorts last)."""
    if a is None:
        return False
    if b is None:
        return True
    try:
        return bool(a < b)
    except TypeError:
        return False


def _max_settled_at(rows: list[dict[str, Any]]) -> datetime | None:
    settled = [s for r in rows if (s := r.get("settled_at")) is not None]
    return max(settled) if settled else None


def _parse_weather_row(row: dict[str, Any]) -> dict[str, Any] | None:
    """Enrich a ledger row with ``event_id``/``threshold``/``direction``/``metric``.

    Prefers explicit stamped columns; falls back to the shared
    ``WeatherContractParser`` on the ``contract_id``. Fail-soft — a row that
    cannot be parsed returns ``None`` and is skipped (counted as unparseable).
    """
    out = dict(row)
    have_explicit = (
        out.get("threshold") is not None
        and out.get("weather_metric")
        and out.get("scalar_bracket_event_id")
    )
    if not have_explicit:
        cid = out.get("contract_id")
        if not cid:
            return None
        try:
            from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id
            from sibyl.domains.weather.parser import WeatherContractParser

            meta = WeatherContractParser().parse(str(cid))
            if meta is None:
                return None
            out.setdefault("threshold", meta.extra.get("threshold"))
            out.setdefault("direction", meta.extra.get("direction", "T"))
            out.setdefault("weather_metric", meta.contract_type)
            eid = out.get("scalar_bracket_event_id") or scalar_bracket_event_id(str(cid))
            out["scalar_bracket_event_id"] = eid
        except Exception:  # pragma: no cover - parser import/parse guard
            return None
    if out.get("threshold") is None or not out.get("scalar_bracket_event_id"):
        return None
    return out


def compute_weather_crps_scoreboard(
    rows: list[dict[str, Any]],
    *,
    model_id: str,
    model_version: int,
    domain: str,
    metric: str,
    window_days: int = 365,
    horizon_bucket: str = "all",
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N,
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
    n_bins: int = 10,
    computed_at: datetime | None = None,
) -> WeatherCrpsResult:
    """Event-level CRPS scoreboard for a SINGLE weather metric (pure, DB-free).

    Mirrors ``scoreboard.compute_scalar_bracket_scoreboard``'s pipeline:

      1. **Filter** to the target ``metric`` family (``daily_high`` …) and parse
         each row to ``(event_id, threshold, direction)``.
      2. **Group** rows by ``(city, date, metric)`` event id.
      3. **Dedup to the decision-time snapshot** — one row per contract, the
         EARLIEST ``predicted_at`` (the forecast the position was opened on), not
         the latest rescan (``record_prediction`` fires every scan).
      4. **Unify** mixed ``T``/``B`` legs to a single ascending exceedance CDF.
      5. **Coherence/completeness gate** — require ``≥ 2`` distinct thresholds,
         all legs settled, a non-increasing (coherent) exceedance CDF, and a
         monotone-step settled pattern (so ``y`` is locatable). Rejected events are
         COUNTED (``n_incoherent`` / ``n_incomplete``), never fabricated.
      6. **Per-event CRPS** — derive ``y`` (explicit ``realized_value`` if present,
         else the boundary derivation), compute :func:`weather_crps`.
      7. **Aggregate** — mean per-event CRPS (headline, lower=better) with a
         bootstrap CI resampled OVER EVENTS, plus a per-leg Brier/ECE calibration
         DIAGNOSTIC (never the headline — it is denser-ladder biased).

    KNOWN LIMITATION (measured, not silent): step (5) drops any event with an
    unsettled leg, so a never-resolving contract excludes its event from the CRPS
    forever — a non-random exclusion. It is surfaced in
    ``health['n_incomplete_events']`` so a rising exclusion rate is measurable.
    """
    computed_at = computed_at or datetime.now(UTC)
    units = _METRIC_UNITS.get(metric, "unknown")
    window_anchor = _max_settled_at(rows)

    # (1) parse + filter to the metric family.
    events: dict[str, list[dict[str, Any]]] = {}
    n_unparseable = 0
    for r in rows:
        parsed = _parse_weather_row(r)
        if parsed is None:
            n_unparseable += 1
            continue
        if parsed.get("weather_metric") != metric:
            continue
        eid = str(parsed["scalar_bracket_event_id"])
        events.setdefault(eid, []).append(parsed)

    # Physical floor for the bottom sentinel (DECISION 2): one lookup per call (metric
    # is fixed), passed identically to the y-derivation and the score so the
    # all-below-ladder perfect forecast still scores 0.
    floor = _METRIC_FLOOR.get(metric)

    per_event_crps: list[float] = []
    diag_prob: list[float] = []  # per-leg exceedance P, for the Brier/ECE diagnostic
    diag_out: list[float] = []
    scored_eids: list[str] = []
    n_incoherent = 0
    n_incomplete = 0
    n_legs_scored = 0
    # DECISION-1/2 visibility counters (a biased/sentinel-leaning denominator must be
    # measurable): explicit-vs-fallback y mix, realized-below-ladder events (sentinel
    # bites the realized side), and material sub-threshold forecast mass.
    n_explicit_y = 0
    n_fallback_y = 0
    n_y_below_ladder = 0
    n_sub_threshold_mass_events = 0

    for eid, erows in events.items():
        # (3) dedup to decision-time: one row per contract, earliest predicted_at.
        by_contract: dict[str, dict[str, Any]] = {}
        for r in erows:
            cid = str(r.get("contract_id") or r.get("threshold"))
            cur = by_contract.get(cid)
            if cur is None or _earlier(r.get("predicted_at"), cur.get("predicted_at")):
                by_contract[cid] = r
        legs_raw = list(by_contract.values())

        # (4) unify T/B -> ascending exceedance.
        unified = unify_legs_to_exceedance(legs_raw)
        if unified is None or len(unified) < 2:
            n_incoherent += 1
            continue

        thresholds = np.asarray([leg.threshold for leg in unified], dtype=float)
        probs = np.asarray([leg.exceedance_prob for leg in unified], dtype=float)
        outcomes = [leg.exceedance_outcome for leg in unified]

        # (5a) completeness: every leg settled.
        if any(o is None for o in outcomes):
            n_incomplete += 1
            continue
        # (5b) coherence: non-increasing exceedance CDF.
        if not is_coherent_exceedance(probs):
            n_incoherent += 1
            continue

        # (6) realized value: explicit (the true observed scalar — DECISION 1,
        # width-invariant) if present, else the ladder-density-dependent boundary
        # fallback. The explicit/fallback mix is counted so heavy fallback reliance
        # (a conditional bias risk) is visible.
        explicit_y = next(
            (r.get("realized_value") for r in erows if r.get("realized_value") is not None),
            None,
        )
        if explicit_y is not None:
            y: float | None = float(explicit_y)
            n_explicit_y += 1
        else:
            y = derive_realized_value(thresholds, [bool(o) for o in outcomes], floor=floor)
            if y is not None:
                n_fallback_y += 1
        if y is None:
            n_incoherent += 1  # non-monotone settled step — cannot locate y
            continue

        # Sentinel-influence visibility (DECISION 2): realized below the lowest strike
        # (the sentinel region is load-bearing) and material sub-threshold forecast mass.
        if y < float(thresholds[0]):
            n_y_below_ladder += 1
        if (1.0 - float(probs[0])) > _SUBTHRESHOLD_MASS_EPS:
            n_sub_threshold_mass_events += 1

        crps = weather_crps(thresholds, probs, y, floor=floor)
        per_event_crps.append(crps)
        scored_eids.append(eid)
        n_legs_scored += len(unified)
        for leg in unified:
            diag_prob.append(leg.exceedance_prob)
            diag_out.append(1.0 if leg.exceedance_outcome else 0.0)

    n_events = len(per_event_crps)
    crps_mean = float(np.mean(per_event_crps)) if per_event_crps else None
    crps_lo, crps_hi = (
        bootstrap_mean_ci(
            np.asarray(per_event_crps, dtype=float),
            bootstrap_n=bootstrap_n,
            seed=bootstrap_seed,
            confidence=confidence,
        )
        if n_events >= 2
        else (None, None)
    )
    brier_diag: float | None = None
    ece_diag: float | None = None
    if diag_prob:
        dp = np.asarray(diag_prob, dtype=float)
        do = np.asarray(diag_out, dtype=float)
        brier_diag = brier_score(do, dp)
        ece_diag = float(expected_calibration_error(do, dp, n_bins=n_bins))

    health = {
        "n_events": n_events,
        "n_incoherent_events": n_incoherent,
        "n_incomplete_events": n_incomplete,
        "n_unparseable_rows": n_unparseable,
        "n_legs_scored": n_legs_scored,
        "window_days": window_days,
        "metric": metric,
        "units": units,
        # DECISION-1/2 visibility: explicit-vs-fallback y mix (heavy fallback ⇒
        # conditional-bias risk), realized-below-ladder events + material sub-threshold
        # mass (the sentinel's influence on the score).
        "n_explicit_y": n_explicit_y,
        "n_fallback_y": n_fallback_y,
        "n_y_below_ladder": n_y_below_ladder,
        "n_sub_threshold_mass_events": n_sub_threshold_mass_events,
        "sentinel_floor": floor,
        # Per-leg Brier is denser-ladder biased; it is a calibration diagnostic
        # here, never the headline (which is event-level CRPS).
        "brier_is_diagnostic_only": True,
        "scored_event_ids": tuple(scored_eids),
    }
    return WeatherCrpsResult(
        model_id=model_id,
        model_version=model_version,
        domain=domain,
        metric=metric,
        horizon_bucket=horizon_bucket,
        window_days=window_days,
        computed_at=computed_at,
        window_anchor=window_anchor,
        metric_kind="crps",
        units=units,
        n_events=n_events,
        n_legs=n_legs_scored,
        crps=crps_mean,
        crps_ci_low=crps_lo,
        crps_ci_high=crps_hi,
        brier=brier_diag,
        ece=ece_diag,
        health=health,
    )


def weather_crps_sidecar_record(result: WeatherCrpsResult) -> dict[str, Any]:
    """Portal-parseable JSONL line for a weather-CRPS series (one per metric).

    ``metric_kind='crps'`` + ``units`` tell the portal which axis to use — a
    CRPS series is **lower is better** and in the metric's own units (degrees /
    inches), so it must NOT be plotted on the Brier/IC axis nor blended across
    metrics. The legacy ``rank_ic`` key is deliberately ``None`` (a weather CDF
    forecast has no single rank-IC) so a reader keying on it shows "no IC"
    (honest) rather than a fabricated number.
    """
    return {
        "model_id": result.model_id,
        "model_version": result.model_version,
        "domain": result.domain,
        "metric": result.metric,
        "metric_kind": "crps",
        "units": result.units,
        "value": result.crps,  # the plotted value (lower is better)
        "ci_low": result.crps_ci_low,
        "ci_high": result.crps_ci_high,
        "ci_metric": "crps",
        "n_events": result.n_events,
        "rank_ic": None,  # honest: no single IC for a CDF forecast
        "brier_diagnostic": result.brier,
        "computed_at": result.computed_at.isoformat(),
        "window_anchor": result.window_anchor.isoformat() if result.window_anchor else None,
        "health": dict(result.health),
    }


def subscriber_integration_stub(*_args: Any, **_kwargs: Any) -> None:
    """STUB — how weather would route through the live scoreboard subscriber.

    DELIBERATELY NOT IMPLEMENTED (task #52-weather: prototype for operator review,
    no live measurement change). When the operator approves the metric + the
    y-derivation choice, wiring is a mechanical follow-up:

    1. **Config.** Add a ``weather_crps_domains`` (or ``crps_domains``) tuple to
       ``ScoreboardConfig`` — a THIRD routing class alongside ``domains`` (binary
       Brier/IC) and ``scalar_bracket_domains`` (RPS). Do NOT add ``weather`` to
       either existing tuple: its score is neither per-row Brier nor partition RPS.
       Keep it OUT of ``live_trader._LEDGER_DOMAINS`` until the operator also
       approves the ladder-geometry stamp on the ledger.

    2. **Ledger geometry.** ``record_prediction`` must stamp, per weather leg,
       ``threshold`` (float), ``direction`` (``T``/``B``), the weather metric
       family, and the ``scalar_bracket_event_id`` — so the subscriber need not
       re-parse contract ids. (``_parse_weather_row`` already falls back to the
       parser, so the stamp is an optimization, not a hard dependency.)

    3. **Subscriber branch.** In ``ScoreboardSubscriber.on_settlement``, when the
       settling domain is in the CRPS routing class, read the rolling window of
       settled weather legs and call ``compute_weather_crps_scoreboard`` ONCE PER
       METRIC FAMILY present (degrees and inches never share a series). Persist
       one ``model_performance_series`` point per ``(model, version, domain,
       metric)`` and mirror ``weather_crps_sidecar_record`` to
       ``data/weather/rolling_ic.jsonl`` (keyed so the per-metric series do not
       collide — e.g. a ``metric`` column in the natural key / filename).

    4. **Per-event recompute dedup.** Reuse the ``scored_event_ids`` /
       ``window_anchor`` dedup the scalar-bracket path already uses (every leg of a
       ladder settles ~together; without it the panel re-scores a completed event
       once per co-settling leg).

    5. **Migration.** A ``metric`` discriminator column on
       ``model_performance_series`` (so weather's per-metric rows do not collide
       with each other or with single-metric domains). Deferred — no migration in
       this prototype.
    """
    raise NotImplementedError(
        "weather CRPS subscriber wiring is intentionally deferred — operator review "
        "of the measurement design first (task #52-weather). See this docstring."
    )
