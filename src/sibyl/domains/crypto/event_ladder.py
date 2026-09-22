"""Coherent band-probability decomposition over a Kalshi scalar-bracket event.

The crypto bracket mis-spec fix turns "answer the wrong question" (a single
threshold P(S>K)) into a coherent PMF over an event's bracket ladder. The
adversarial design review rejected the naive two-call ``P(S>floor)-P(S>cap)``
because a discriminative model's outputs have no joint constraint: the two
calls can violate monotonicity and the band probability can go negative or
degenerate, worst exactly at the at-the-money bracket. This module is the
endorsed fix.

Given an event split into one ``less`` bottom tail (S <= cap), N ``between``
brackets [floor, cap], and one ``greater`` top tail (S >= floor), the boundaries
are the sorted set of all floor/cap strikes ``b_0 < b_1 < ... < b_{m-1}``. For
any predictor of ``p_above(b) = P(S > b)`` we:

  1. evaluate ``p_above`` at every boundary,
  2. isotonic-regularize it to be non-increasing in the strike (PAVA) — a true
     survival function must be monotone; this is what makes the decomposition
     coherent,
  3. read each bracket's probability off the regularized ladder:
       less  (S <= cap)        = 1 - p_above(cap)
       between (floor..cap)     = p_above(floor) - p_above(cap)
       greater (S >= floor)     = p_above(floor)

The bracket probabilities then telescope to ~1 across the event by construction.
A monotone source (e.g. the Black-Scholes lognormal CDF) leaves the isotonic
step a no-op; a non-monotone source (XGBoost / a DL expert) is corrected, and
the number of violations it had is reported so callers can monitor model
incoherence (PR6 dashboard metric).

"By construction" holds only when the markets ARE a partition. The telescoping
identity needs one ``less`` tail, contiguous ``between`` rungs and one
``greater`` tail; five overlapping tails under one event, a capped ladder with a
gap, or a rung skipped for a missing bound all yield a perfectly monotone
survival curve — zero isotonic violations — and a mass sum of anything at all
(#2298 measured 2.5 against ``n_violations == 0``). So the mass is checked
separately: :attr:`LadderResult.mass_violation` fires when Σp is not 1 within
:data:`MASS_TOL`. The two diagnostics answer different questions and are never
folded together — a caller may legitimately care about one and not the other.

WHY THE TWO CANNOT BE FOLDED, stated as the mechanism rather than the outcome.
An earlier version of this docstring said a non-monotone source over a complete
partition is "isotonic-corrected back to Σp = 1". That conclusion is right and
the reason was wrong, which four reviewers caught independently. It is the
TELESCOPING that makes the sum 1, not PAVA::

    (1 − S(b₀)) + Σᵢ (S(bᵢ) − S(bᵢ₊₁)) + S(b_m) = 1

and that identity holds for ANY boundary values whatsoever — monotone or not —
because every interior term appears once with each sign. PAVA's job is to stop a
band coming out NEGATIVE; it never moves the total.

The practical consequence, stated with the qualification it needs: **a mass
defect can only come from the market set, never from the model — PROVIDED every
band is a difference of per-boundary survival values.** An earlier version said
this unqualified and four reviewers independently supplied the counterexample.
The telescoping absorbs a clamp applied to the SURVIVAL, because clamped
S-values still telescope; it does not absorb a clamp applied to the BAND masses
after differencing. A survival that escapes [0, 1] can produce a band above 1,
and clipping that band breaks the cancellation — the model would then move the
total. Today it cannot: the only clip here is `max(0.0, min(1.0, p))` and it is
a no-op FOR FINITE INPUTS, because PAVA leaves the curve non-increasing so
`pa[floor] >= pa[cap]` gives band >= 0, and band <= 1 follows from PAVA
preserving its input range while the survival values are constructed in [0, 1]
(measured across complete partitions at ATM, deep-OTM and deep-ITM: deviation
0.000e+00). Monotonicity alone buys only the lower bound; the upper one needs
that range premise, which is why it is stated rather than implied. The
qualification is therefore a constraint on future edits, not a live hole: keep
the bound on the curve, not on the bands.

DO NOT DELETE THE CLIP. It is a no-op for finite inputs and load-bearing for
NaN, which is the one input where the paragraph above does not hold — and the
direction is the opposite of what it looks like. Measured 2026-09-22 in CPython:
`min(1.0, nan)` returns 1.0, because min keeps its first argument when the
comparison is false. So a NaN survival does not propagate as NaN; the clip turns
each poisoned band into 1.0, two adjacent bands go to 1.0, the total lands far
from 1 (2.2 on a 3-band ladder) and the MASS CHECK FIRES. Remove the clip, as a
reviewer proposed in order to "let NaN blow up the mass sum and fail loudly",
and NaN reaches the check instead, where `abs(nan - 1.0) > MASS_TOL` is False —
the check goes quiet and the defect ships silently. The clip is what makes a NaN
curve fail CLOSED.

WHAT Σp ≈ 1 DOES NOT PROVE. It is necessary, not sufficient. Two overlapping
tails under a flat-0.5 survival sum to exactly 1.0 and this check stays quiet on
a blatant non-partition; so does the expired-event shape in #2309, where the
certain winner is priced 0 and the mass is split across two certain losers. This
field detects a class of non-partition. It does not certify a partition, and it
says nothing at all about whether the survival model is right.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

# Probabilities are clamped into this open interval (never a hard 0/1 on a
# settle-able bracket).
_P_MIN = 1e-4
_P_MAX = 1.0 - 1e-4

# How far Σp may sit from 1 before the ladder is declared NOT a partition. This
# is a float-rounding allowance, not a policy: the telescoping sum over an
# m-boundary ladder carries ~m·ε ≈ 1e-14 of rounding, eight orders below this.
# Do not widen it to quiet a counter — a counter that fires is reporting a
# non-partition, which is the fact it exists to report.
#
# The lower bound needs the honest version. An earlier comment said "the
# smallest mass any real gap or overlap moves is orders above it", which is
# false as written: a gap in the deep tail moves arbitrarily little, and a
# reviewer measured a $1 gap at the mode of a daily BTC density at ~1.6e-4 —
# above the tolerance, but by two orders, not many. The defensible claim is
# narrower: a defect that MATTERS is detected, and one below this tolerance is
# immaterial to any price by the same argument that makes it undetectable.
#
# Pinned from BOTH sides, because it is the decision boundary of this whole
# check: test_the_tolerance_is_numerical_not_policy fails if it is widened to
# 1e-3, test_the_tolerance_is_pinned_from_BELOW_too fails if it is narrowed.
# Measured before those existed, 1e-13 left the entire suite green.
#
# The window those two leave is [5e-7, 2e-6), measured rather than asserted, and
# the endpoints are not symmetric — an earlier comment wrote it as the open
# interval (5e-7, 2e-6) and was wrong at the bottom. The quiet case's realised
# defect is 4.999999999588667e-07, so `dev > 5e-7` is false and MASS_TOL = 5e-7
# SURVIVES; the firing case's is 1.999999999946489e-06, so `dev > 2e-6` is false
# and MASS_TOL = 2e-6 does NOT. One reviewer got the lower endpoint right and
# another got the upper one wrong in the same round; both were settled by
# running it. A factor-of-four window is what a two-sided bracket buys.
#
# `>` rather than `>=` below is not pinned and cannot be: reaching
# |Σp − 1| == MASS_TOL exactly needs a float x with |x − 1.0| == 1e-6 exactly,
# and the rounding in constructing such an x destroys the equality (measured:
# 1.0 − (1.0 − 1e-6) is 1.0000000000287557e-06). The two spellings differ on a
# set no input can reach.
MASS_TOL = 1e-6


def pav_non_increasing(values: list[float]) -> list[float]:
    """Pool-Adjacent-Violators projection onto the non-increasing cone.

    Returns the least-squares closest non-increasing sequence to ``values``.
    Equivalent to running standard isotonic regression on the reversed input.
    """
    n = len(values)
    if n <= 1:
        return list(values)
    # Blocks of (sum, count); merge while the previous block's mean is LESS
    # than the current (a violation of non-increasing order).
    block_sum: list[float] = []
    block_cnt: list[int] = []
    for v in values:
        block_sum.append(float(v))
        block_cnt.append(1)
        while len(block_sum) > 1 and (block_sum[-2] / block_cnt[-2]) < (
            block_sum[-1] / block_cnt[-1]
        ):
            s = block_sum.pop()
            c = block_cnt.pop()
            block_sum[-1] += s
            block_cnt[-1] += c
    out: list[float] = []
    for s, c in zip(block_sum, block_cnt, strict=True):
        out.extend([s / c] * c)
    return out


def _clamp(p: float) -> float:
    return max(_P_MIN, min(_P_MAX, p))


@dataclass
class LadderResult:
    """Coherent per-bracket probabilities + coherence diagnostics."""

    probs: dict[str, float]  # ticker → P(bracket settles YES)
    boundaries: list[float] = field(default_factory=list)
    p_above_raw: list[float] = field(default_factory=list)  # at boundaries, pre-isotonic
    p_above_iso: list[float] = field(default_factory=list)  # post-isotonic
    n_violations: int = 0  # boundaries where raw broke monotonicity (model incoherence)
    # Σ over all event brackets. ≈1 is NECESSARY for a partition, not sufficient
    # — an earlier comment here said "iff", and two overlapping tails at 0.5
    # apiece sum to exactly 1.0. See the module docstring.
    prob_sum: float = 0.0
    # Σp is not 1 within MASS_TOL: the markets are NOT a partition (overlapping
    # rungs, a gapped ladder, a rung skipped for a missing bound, or nothing
    # placeable at all). Independent of `n_violations` — a monotone source over
    # a non-partition has zero monotonicity breaks and any mass whatsoever, and
    # a non-monotone source over a complete partition is isotonic-corrected back
    # to Σp = 1. Neither field implies the other (#2298).
    mass_violation: bool = False


def _market_bounds(market: dict[str, Any]) -> tuple[str | None, float | None, float | None]:
    st = market.get("strike_type")
    floor = market.get("floor_strike")
    if floor is None:
        floor = market.get("floor")
    cap = market.get("cap_strike")
    if cap is None:
        cap = market.get("cap")
    return (
        st,
        (float(floor) if floor is not None else None),
        (float(cap) if cap is not None else None),
    )


def band_probabilities(
    markets: list[dict[str, Any]],
    p_above: Callable[[float], float],
    *,
    ticker_key: str = "ticker",
) -> LadderResult:
    """Coherent band probabilities for every market in one event.

    Args:
        markets: the event's markets, each a dict with ``strike_type``
            (greater/less/between) and ``floor_strike``/``cap_strike`` (or the
            ``floor``/``cap`` aliases used in ContractMetadata.extra) and a
            ticker under ``ticker_key``.
        p_above: ``p_above(boundary) -> P(S > boundary)`` for the underlying at
            settle. Called once per distinct boundary (results reused across
            brackets that share a boundary). May be non-monotone; it is
            isotonic-corrected.
        ticker_key: dict key holding each market's identifier.

    Returns:
        :class:`LadderResult` with per-ticker probabilities + diagnostics.
    """
    # Distinct boundaries across the whole event, ascending.
    boundary_set: set[float] = set()
    for m in markets:
        _, floor, cap = _market_bounds(m)
        if floor is not None:
            boundary_set.add(floor)
        if cap is not None:
            boundary_set.add(cap)
    boundaries = sorted(boundary_set)

    raw = [float(p_above(b)) for b in boundaries]
    iso = pav_non_increasing(raw)
    n_violations = sum(1 for i in range(1, len(raw)) if raw[i] > raw[i - 1] + 1e-12)
    pa = {b: iso[i] for i, b in enumerate(boundaries)}

    probs: dict[str, float] = {}
    prob_sum = 0.0
    for m in markets:
        st, floor, cap = _market_bounds(m)
        ticker = m.get(ticker_key) or m.get("contract_id") or ""
        if st == "greater" and floor is not None:
            p = pa[floor]
        elif st == "less" and cap is not None:
            p = 1.0 - pa[cap]
        elif st == "between" and floor is not None and cap is not None:
            p = pa[floor] - pa[cap]
        else:
            # Unknown / un-typed market: skip (can't place on the ladder).
            continue
        # No clamp here: the telescoping decomposition over a monotone (isotonic)
        # ladder is already a valid PMF in [0, 1] that sums to ~1. Clamping would
        # inflate Σ across the many far-OTM brackets and break coherence; callers
        # that need a trade-safe [0.01, 0.99] bound apply it at point of use.
        p = max(0.0, min(1.0, p))
        probs[ticker] = p
        prob_sum += p

    return LadderResult(
        probs=probs,
        boundaries=boundaries,
        p_above_raw=raw,
        p_above_iso=iso,
        n_violations=n_violations,
        prob_sum=prob_sum,
        mass_violation=abs(prob_sum - 1.0) > MASS_TOL,
    )


def band_probability_single(
    *,
    strike_type: str,
    floor: float | None,
    cap: float | None,
    p_above: Callable[[float], float],
) -> float:
    """Single-contract coherent band probability (degenerate 1-bracket ladder).

    For a monotone ``p_above`` (e.g. the BS lognormal survival function) the
    isotonic step is a no-op and this is exactly the digital spread
    ``N(d2_floor) - N(d2_cap)`` for a between bracket. A guard enforces
    ``p_above(floor) >= p_above(cap)`` so a non-monotone source never yields a
    negative band probability.
    """
    if strike_type == "greater" and floor is not None:
        return _clamp(p_above(floor))
    if strike_type == "less" and cap is not None:
        return _clamp(1.0 - p_above(cap))
    if strike_type == "between" and floor is not None and cap is not None:
        pf = p_above(floor)
        pc = p_above(cap)
        if pc > pf:  # monotonicity guard (incoherent source)
            pf, pc = max(pf, pc), min(pf, pc)
        return _clamp(pf - pc)
    raise ValueError(f"cannot place strike_type={strike_type!r} floor={floor} cap={cap} on ladder")


def lognormal_p_above(
    spot: float, vol: float, tte_years: float, rate: float = 0.0
) -> Callable[[float], float]:
    """``p_above(K) = N(d2)`` under risk-neutral lognormal dynamics.

    The Black-Scholes survival function P(S_T > K). Monotone non-increasing in
    K by construction, so it feeds :func:`band_probabilities` /
    :func:`band_probability_single` as a coherent source with zero isotonic
    corrections. Returns a closed-over callable.
    """
    import math

    def _p(strike: float) -> float:
        if strike <= 0 or spot <= 0 or vol <= 0 or tte_years <= 0:
            return 0.5
        d2 = (math.log(spot / strike) + (rate - 0.5 * vol * vol) * tte_years) / (
            vol * math.sqrt(tte_years)
        )
        return 0.5 * (1.0 + math.erf(d2 / math.sqrt(2.0)))

    return _p


def event_boundaries(markets: Iterable[dict[str, Any]]) -> list[float]:
    """Sorted distinct floor/cap boundaries for an event's markets."""
    s: set[float] = set()
    for m in markets:
        _, floor, cap = _market_bounds(m)
        if floor is not None:
            s.add(floor)
        if cap is not None:
            s.add(cap)
    return sorted(s)
