"""Expiry-to-expiry window pairing — Wave-3b's confirmatory unit.

WHY WINDOWS AND NOT DAYS. The Wave-3b comparator (`benchmark_putwrite_v2`)
realizes P&L only at expiry: its daily series is zero on ~95% of days with a
step at each settlement. Pairing a daily-marked member against that step and
feeding the deltas to any variance-bearing statistic counts every calendar day
as an observation while the benchmark's information arrives ~monthly — the
effective sample size for the contrast is the number of REALIZATIONS, not the
number of days (7-leg panel on Decision 2, 2026-08-19, unanimous; the
count-assignments-not-measurements lesson). Mean daily delta is unbiased;
every t-like statistic, PSR and DSR computed on daily deltas is not.

So the confirmatory unit is the window between consecutive benchmark
realizations: compound BOTH series over (τ_{k-1}, τ_k], subtract, and test the
K window deltas. K — typically 6-12 in a first look — is the honest n.

THE RULES, each pre-registered by amendment #2 and pinned by a test:

* window edges come from the producer's ``realization: true`` flags, never
  inferred from ``return != 0`` (a settlement netting to zero is still an
  edge; value-inference would merge two windows);
* the segment before the first edge and after the last edge are PARTIAL and
  excluded;
* windows are paired from the member's first observation forward — the
  benchmark's prehistory never pairs;
* a member gap inside a window excludes that window, counted and reasoned —
  compounding over a hole understates the member, imputing invents data,
  silent truncation reads as coverage;
* inference is the EXACT one-sided sign-flip randomization test — full
  enumeration, no RNG, assumption-light, and honest at small K where t
  asymptotics do not exist;
* the K floor is a REQUIRED argument. It is a pre-registration decision, and
  code must not carry an opinion the protocol owns.

Daily pairs (``scoreboard_pairs.strategy_paired_daily``) remain available as
DESCRIPTIVE diagnostics only — they carry no Wave-3b decision authority.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from itertools import product

__all__ = [
    "RealizationWindow",
    "WindowGateVerdict",
    "WindowPairing",
    "evaluate_window_gate",
    "pair_windows",
    "signflip_pvalue",
]

# Full enumeration is exact and cheap through 2^20; beyond that the caller has
# more windows than any first look will ever see, and refusing loudly beats a
# silent switch to an approximation nobody pre-registered.
_MAX_EXACT_K = 20


@dataclass(frozen=True)
class RealizationWindow:
    """One (τ_{k-1}, τ_k] window with both series compounded over it."""

    start: date  # exclusive: the PRIOR realization date
    end: date  # inclusive: this realization date
    member_return: float
    benchmark_return: float

    @property
    def delta(self) -> float:
        return self.member_return - self.benchmark_return


@dataclass(frozen=True)
class WindowPairing:
    """The evaluable windows plus an honest account of what was dropped."""

    windows: list[RealizationWindow]
    excluded_windows: int = 0
    exclusion_reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class WindowGateVerdict:
    """Ships the values it was derived from (the doctor/probe convention)."""

    evaluable: bool
    n_windows: int
    k_floor: int
    mean_delta: float | None
    p_value: float | None
    reason: str


def _parse_rows(rows: list[dict], *, series: str) -> dict[date, float]:
    """Parse and REFUSE malformed producer output (panel round 3).

    * a non-finite return poisons the sign-flip enumeration — every comparison
      with NaN is False, nothing counts (including the identity), and the test
      returned p = 0.0: the strongest possible verdict, manufactured;
    * a return <= -1 is a wealth factor <= 0 — the sleeve base is isolated
      precisely so NAV cannot cross zero, so this is producer breakage;
    * duplicate dates double-compound the same day into both legs (and
      duplicate edges would mint phantom zero-delta windows that push K over
      the floor). Refusal, not dedup: quietly picking one row is choosing
      evidence.
    """
    out: dict[date, float] = {}
    for r in rows:
        d = date.fromisoformat(str(r["date"]))
        v = float(r["return"])
        if not math.isfinite(v):
            raise ValueError(f"{series} return on {d} is not finite ({v!r})")
        if v <= -1.0:
            raise ValueError(f"{series} return on {d} is <= -1 ({v!r}) — wealth factor <= 0")
        if d in out:
            raise ValueError(f"{series} has a duplicate row for {d}")
        out[d] = v
    return out


def pair_windows(member_rows: list[dict], benchmark_rows: list[dict]) -> WindowPairing:
    """Pair member and benchmark over the benchmark's realization windows."""
    member = _parse_rows(member_rows, series="member")
    bench = _parse_rows(benchmark_rows, series="benchmark")
    # Only the JSON literal true is an edge — truthiness would mint a window
    # edge from a serialization accident ("false" is a truthy string).
    edges = sorted(
        date.fromisoformat(str(r["date"])) for r in benchmark_rows if r.get("realization") is True
    )
    bench_dates = sorted(bench)

    member_first = min(member) if member else None
    windows: list[RealizationWindow] = []
    excluded = 0
    reasons: list[str] = []

    for start, end in zip(edges, edges[1:]):
        grid = [d for d in bench_dates if start < d <= end]
        if member_first is None or start < member_first:
            # The benchmark's prehistory: the member was not observing yet.
            excluded += 1
            reasons.append(
                f"({start}, {end}]: precedes the member's first observation "
                f"({member_first}) — the benchmark prehistory never pairs"
            )
            continue
        missing = [d for d in grid if d not in member]
        if missing:
            excluded += 1
            reasons.append(
                f"({start}, {end}]: member has no row for {len(missing)} of "
                f"{len(grid)} dates (first: {missing[0]}) — compounding across "
                "the hole would fabricate the member return; not evaluable"
            )
            continue
        # The SYMMETRIC hole (panel round 3, 6 of 7 legs): a member row on a
        # date the BENCHMARK grid lacks would silently vanish from the
        # compounding with no exclusion counted. Same-grid is a contract, not
        # an assumption — enforce it per window.
        orphans = [d for d in member if start < d <= end and d not in bench]
        if orphans:
            excluded += 1
            reasons.append(
                f"({start}, {end}]: benchmark grid lacks {len(orphans)} member "
                f"date(s) (first: {orphans[0]}) — the member's return there "
                "would silently vanish from the compounding; not evaluable"
            )
            continue
        m_ret = 1.0
        b_ret = 1.0
        for d in grid:
            m_ret *= 1.0 + member[d]
            b_ret *= 1.0 + bench[d]
        windows.append(
            RealizationWindow(
                start=start,
                end=end,
                member_return=m_ret - 1.0,
                benchmark_return=b_ret - 1.0,
            )
        )

    return WindowPairing(windows=windows, excluded_windows=excluded, exclusion_reasons=reasons)


def signflip_pvalue(deltas: list[float]) -> float:
    """Exact one-sided (greater) SIGN-FLIP randomization p-value.

    Deliberately not called a "Fisher randomization test" (panel round 3): no
    randomized assignment mechanism exists here. Exactness rests on the
    pre-registered SYMMETRY assumption — under H0 the window deltas are
    symmetric about zero and exchangeable in sign, which non-overlapping
    realization windows support and amendment #2 registers explicitly.

    p = the fraction of all 2^K sign assignments whose sum is >= the observed
    sum (equivalent to means; K is fixed), the identity included, so p is
    never 0 and never flatters. `math.fsum` on BOTH sides — exactly rounded
    and order-independent, so genuine ties bit-agree and no tolerance band is
    needed (an epsilon is an unregistered tie rule). Deterministic: full
    enumeration, no RNG; a verdict re-runs to the identical digit.
    """
    for x in deltas:
        if not math.isfinite(x):
            raise ValueError(f"non-finite delta {x!r} — refuse, never a p-value")
    if not deltas:
        raise ValueError("no deltas — an empty sample has no p-value, not p=1")
    k = len(deltas)
    if k > _MAX_EXACT_K:
        raise ValueError(
            f"{k} windows exceeds the exact-enumeration bound ({_MAX_EXACT_K}); "
            "a pre-registered approximation is required, not a silent switch"
        )
    observed = math.fsum(deltas)
    at_least = 0
    for signs in product((1.0, -1.0), repeat=k):
        if math.fsum(s * d for s, d in zip(signs, deltas)) >= observed:
            at_least += 1
    return float(at_least) / float(2**k)


def evaluate_window_gate(pairing: WindowPairing, *, k_floor: int) -> WindowGateVerdict:
    """The Wave-3b evaluability gate, in window units.

    "≥30 daily rows" against a step series is 0-2 real observations — the
    M2-shaped trap. Below the pre-registered K the gate refuses to produce a
    p-value at all, because a number that exists gets quoted.
    """
    if k_floor < 1:
        raise ValueError(
            f"k_floor={k_floor} — the floor is the protocol's number and 0 is not a floor"
        )
    n = len(pairing.windows)
    if n < k_floor:
        return WindowGateVerdict(
            evaluable=False,
            n_windows=n,
            k_floor=k_floor,
            mean_delta=None,
            p_value=None,
            reason=(
                f"{n} complete paired windows < the pre-registered floor {k_floor} "
                f"({pairing.excluded_windows} excluded) — no p-value is produced"
            ),
        )
    deltas = [w.delta for w in pairing.windows]
    return WindowGateVerdict(
        evaluable=True,
        n_windows=n,
        k_floor=k_floor,
        mean_delta=sum(deltas) / n,
        p_value=signflip_pvalue(deltas),
        reason=f"{n} complete paired windows >= floor {k_floor}",
    )
