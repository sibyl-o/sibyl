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


def _parse_rows(rows: list[dict]) -> dict[date, float]:
    return {date.fromisoformat(str(r["date"])): float(r["return"]) for r in rows}


def pair_windows(member_rows: list[dict], benchmark_rows: list[dict]) -> WindowPairing:
    """Pair member and benchmark over the benchmark's realization windows."""
    member = _parse_rows(member_rows)
    edges = sorted(
        date.fromisoformat(str(r["date"])) for r in benchmark_rows if r.get("realization")
    )
    bench_dates = sorted(date.fromisoformat(str(r["date"])) for r in benchmark_rows)
    bench = _parse_rows(benchmark_rows)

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
                f"{len(grid)} dates (first: {missing[0]}) — compounding over a "
                "hole understates the member; the window is not evaluable"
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
    """Exact one-sided (greater) sign-flip randomization p-value.

    Under H0 (member adds nothing; deltas symmetric about zero) every sign
    assignment is equally likely. p = the fraction of all 2^K assignments
    whose mean is >= the observed mean — the identity assignment included, so
    p is never 0 and never flatters. Deterministic: full enumeration, no RNG,
    which a pre-registered verdict can be re-run to the exact same digit.
    """
    if not deltas:
        raise ValueError("no deltas — an empty sample has no p-value, not p=1")
    k = len(deltas)
    if k > _MAX_EXACT_K:
        raise ValueError(
            f"{k} windows exceeds the exact-enumeration bound ({_MAX_EXACT_K}); "
            "a pre-registered approximation is required, not a silent switch"
        )
    observed = float(sum(deltas))
    at_least = 0
    for signs in product((1.0, -1.0), repeat=k):
        if sum(s * d for s, d in zip(signs, deltas)) >= observed - 1e-15:
            at_least += 1
    return float(at_least) / float(2**k)


def evaluate_window_gate(pairing: WindowPairing, *, k_floor: int) -> WindowGateVerdict:
    """The Wave-3b evaluability gate, in window units.

    "≥30 daily rows" against a step series is 0-2 real observations — the
    M2-shaped trap. Below the pre-registered K the gate refuses to produce a
    p-value at all, because a number that exists gets quoted.
    """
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
