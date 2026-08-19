"""Wave-3b's confirmatory unit: the benchmark REALIZATION window.

7-leg panel on Decision 2 (2026-08-19), unanimous on the defect: pairing a
daily-marked member against a realized-at-expiry step benchmark counts every
calendar day as an observation while the benchmark's information arrives
~monthly — "the assignments-vs-measurements mistake wearing a pairing costume"
(Grok). Mean daily delta stays unbiased; every VARIANCE-bearing statistic
(t-like tests, PSR/DSR) inflates its effective n by up to ~21x.

The repair, mandated for the amendment: compound BOTH series over each
expiry-to-expiry window (τ_{k-1}, τ_k] and test the K window deltas. K is the
honest sample size. Inference is an EXACT one-sided sign-flip randomization
test — assumption-light, deterministic (full enumeration, no RNG), and honest
at the K=6-12 the campaign will actually have where t asymptotics do not
exist.

Window edges come from the producer's `realization: true` flags, never
inferred from `return != 0` — a settlement netting to zero is still an edge.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from sibyl.monitoring.window_pairs import (
    WindowPairing,
    evaluate_window_gate,
    pair_windows,
    signflip_pvalue,
)


def _bdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _bdays(date(2026, 3, 2), 60)


def _bench(realizations: dict[int, float]) -> list[dict]:
    """Benchmark rows on the DAYS grid; step+flag at the given day-indices."""
    rows = []
    for i, d in enumerate(DAYS):
        row = {"date": d.isoformat(), "return": realizations.get(i, 0.0)}
        if i in realizations:
            row["realization"] = True
        rows.append(row)
    return rows


def _member(ret: float = 0.001, *, days: list[date] | None = None) -> list[dict]:
    return [{"date": d.isoformat(), "return": ret} for d in (days or DAYS)]


# --- window construction ------------------------------------------------------


def test_windows_span_consecutive_realizations() -> None:
    """Edges at day 10 and day 30 make exactly ONE complete window (10, 30]:
    the segment before the first edge has no left anchor, and the segment
    after the last edge has not realized yet. Both are excluded — the first
    partial window rule the panel demanded."""
    pairing = pair_windows(_member(), _bench({10: 0.02, 30: -0.01}))
    assert len(pairing.windows) == 1
    w = pairing.windows[0]
    assert w.start == DAYS[10] and w.end == DAYS[30]
    # Benchmark compounded over (start, end] is just the step (zeros between).
    assert w.benchmark_return == pytest.approx(-0.01)
    # Member compounded over the same 20 trading days.
    assert w.member_return == pytest.approx(1.001**20 - 1, rel=1e-9)
    assert w.delta == pytest.approx(w.member_return - w.benchmark_return)


def test_three_edges_make_two_windows() -> None:
    pairing = pair_windows(_member(), _bench({5: 0.01, 25: 0.02, 45: 0.03}))
    assert [(w.start, w.end) for w in pairing.windows] == [
        (DAYS[5], DAYS[25]),
        (DAYS[25], DAYS[45]),
    ]


def test_a_zero_valued_realization_is_still_an_edge() -> None:
    """The producer flags it; the consumer must not second-guess the flag by
    looking at the value — that would merge two windows."""
    pairing = pair_windows(_member(), _bench({10: 0.02, 30: 0.0, 50: 0.01}))
    assert len(pairing.windows) == 2
    assert pairing.windows[0].end == DAYS[30]


def test_a_window_with_ANY_missing_member_date_is_EXCLUDED_and_reported() -> None:
    """Fail-closed, the pre-registered rule: a member gap inside a window makes
    that window non-evaluable. Compounding over a hole would understate the
    member's move; imputing would invent data. Excluded windows are COUNTED —
    silent truncation reads as coverage."""
    member_days = [d for d in DAYS if d != DAYS[20]]  # one hole inside (10, 30]
    pairing = pair_windows(_member(days=member_days), _bench({10: 0.02, 30: 0.01, 50: 0.03}))
    assert [(w.start, w.end) for w in pairing.windows] == [(DAYS[30], DAYS[50])]
    assert pairing.excluded_windows == 1
    assert "member" in pairing.exclusion_reasons[0]


def test_windows_before_the_members_first_observation_are_excluded() -> None:
    """The 587-row benchmark prehistory must never pair: windows start from
    the member's first observation forward (panel: 'never the prehistory')."""
    late_member = _member(days=DAYS[35:])
    pairing = pair_windows(late_member, _bench({10: 0.02, 30: 0.01, 50: 0.03}))
    # (10,30] predates the member entirely; (30,50] starts before its first row.
    assert pairing.windows == []
    assert pairing.excluded_windows == 2


def test_a_window_that_OPENED_before_the_member_observed_is_prehistory(tmp_path=None) -> None:
    """The sharp edge of the prehistory rule, distinct from the missing-rows
    rule: the member's first row lands on the first grid date INSIDE (10, 30],
    so every compounding date is covered — yet the window OPENED at an edge
    the member never observed. "From the member's first observation forward"
    means the window's left edge must be observed too: a window anchored in
    the prehistory is prehistory, even when its interior is fully covered.
    (Without this pin, the prehistory exclusion is shadowed by the missing-
    rows exclusion in every test and a mutation dropping it goes blind.)"""
    member = _member(days=DAYS[11:])  # first observation = first date inside (10, 30]
    pairing = pair_windows(member, _bench({10: 0.02, 30: 0.01, 50: 0.03}))
    assert [(w.start, w.end) for w in pairing.windows] == [(DAYS[30], DAYS[50])]
    assert pairing.excluded_windows == 1
    assert "first observation" in pairing.exclusion_reasons[0]


# --- panel round 3: the garbage-in paths --------------------------------------


def test_a_NaN_return_REFUSES_rather_than_scoring_p_zero() -> None:
    """The panel's sharpest catch (2 legs, CRITICAL): NaN poisons `observed`,
    every comparison with NaN is False, nothing counts — including the
    identity — and the function returned p = 0.0: the strongest possible
    verdict, manufactured from invalid data."""
    rows_b = _bench({10: 0.02, 30: 0.01})
    member = _member()
    member[15]["return"] = float("nan")
    with pytest.raises(ValueError, match="finite"):
        pair_windows(member, rows_b)


def test_signflip_refuses_non_finite_deltas() -> None:
    with pytest.raises(ValueError, match="finite"):
        signflip_pvalue([0.01, float("nan")])
    with pytest.raises(ValueError, match="finite"):
        signflip_pvalue([float("inf"), 0.01])


def test_a_return_at_or_below_minus_100pct_refuses() -> None:
    """A wealth factor <= 0 is malformed producer output, not an observation
    (the sleeve base is isolated precisely so NAV cannot cross zero)."""
    member = _member()
    member[12]["return"] = -1.0
    with pytest.raises(ValueError, match="-1"):
        pair_windows(member, _bench({10: 0.02, 30: 0.01}))


def test_duplicate_dates_REFUSE_in_either_series() -> None:
    """Silent last-wins collapsing + duplicated grid dates double-compounded
    the same day into both legs (4 legs, HIGH). Refusal, not dedup: a
    duplicate row is a producer bug upstream, and quietly picking one is
    choosing evidence."""
    dup_member = _member() + [{"date": DAYS[7].isoformat(), "return": 0.002}]
    with pytest.raises(ValueError, match="duplicate"):
        pair_windows(dup_member, _bench({10: 0.02, 30: 0.01}))
    dup_bench = _bench({10: 0.02, 30: 0.01})
    dup_bench.append({"date": DAYS[3].isoformat(), "return": 0.0})
    with pytest.raises(ValueError, match="duplicate"):
        pair_windows(_member(), dup_bench)


def test_a_member_date_the_BENCHMARK_lacks_excludes_the_window() -> None:
    """The asymmetric hole (6 of 7 legs): member gaps excluded loudly while a
    BENCHMARK grid hole silently shrank the compounding — the member's return
    on the orphan date vanished from the window with no exclusion counted.
    Same-grid is an assumption; this makes it an enforced contract."""
    bench = [r for r in _bench({10: 0.02, 30: 0.01, 50: 0.03}) if r["date"] != DAYS[20].isoformat()]
    pairing = pair_windows(_member(), bench)
    assert [(w.start, w.end) for w in pairing.windows] == [(DAYS[30], DAYS[50])]
    assert pairing.excluded_windows == 1
    assert "benchmark" in pairing.exclusion_reasons[0]


def test_a_stringy_realization_flag_is_NOT_an_edge() -> None:
    """`"realization": "false"` is truthy; truthiness would mint a window edge
    from a serialization accident. Only the JSON literal true counts."""
    bench = _bench({10: 0.02, 30: 0.01})
    bench[20]["realization"] = "false"  # type: ignore[index]
    pairing = pair_windows(_member(), bench)
    assert len(pairing.windows) == 1  # still exactly (10, 30]


def test_k_floor_below_one_refuses() -> None:
    """`--k-floor 0` would make any single window 'evaluable' — the floor is
    the protocol's number and zero is not a floor."""
    with pytest.raises(ValueError, match="floor"):
        evaluate_window_gate(_pairing_with(6), k_floor=0)


# --- the exact sign-flip test -------------------------------------------------


def test_signflip_all_positive_k3() -> None:
    """2^3 = 8 assignments; only the identity keeps the mean at its maximum,
    so p = 1/8 exactly. Deterministic — no RNG anywhere."""
    assert signflip_pvalue([0.01, 0.02, 0.03]) == pytest.approx(1 / 8)


def test_signflip_symmetric_pair() -> None:
    """deltas [+1, -1]: means over the 4 assignments are {0, 0, +1, -1};
    3 of 4 are >= the observed 0 -> p = 3/4."""
    assert signflip_pvalue([1.0, -1.0]) == pytest.approx(3 / 4)


def test_signflip_zero_deltas_carry_no_evidence() -> None:
    assert signflip_pvalue([0.0, 0.0, 0.0]) == 1.0


def test_signflip_is_one_sided_greater() -> None:
    """All-negative deltas: every assignment's mean >= the observed minimum,
    p = 1.0 — the test never rewards losing."""
    assert signflip_pvalue([-0.01, -0.02]) == 1.0


def test_signflip_refuses_empty() -> None:
    with pytest.raises(ValueError):
        signflip_pvalue([])


# --- the gate -----------------------------------------------------------------


def _pairing_with(n: int) -> WindowPairing:
    edges = {5 + 4 * i: 0.001 for i in range(n + 1)}
    return pair_windows(_member(0.002), _bench(edges))


def test_below_the_k_floor_is_NON_EVALUABLE_no_p_value() -> None:
    """The M2-shaped trap, closed: 30 daily rows against a step series is
    0-2 real observations. Below the pre-registered K the gate refuses to
    produce a p-value at all — a number that exists gets quoted."""
    verdict = evaluate_window_gate(_pairing_with(4), k_floor=6)
    assert not verdict.evaluable
    assert verdict.p_value is None
    assert "4" in verdict.reason and "6" in verdict.reason


def test_at_the_k_floor_the_gate_evaluates() -> None:
    verdict = evaluate_window_gate(_pairing_with(6), k_floor=6)
    assert verdict.evaluable
    assert verdict.n_windows == 6
    assert 0.0 < verdict.p_value <= 1.0
    assert verdict.mean_delta == pytest.approx(sum(w.delta for w in _pairing_with(6).windows) / 6)


def test_the_k_floor_is_required_not_defaulted() -> None:
    """K is a pre-registration decision (panel range 6-12, frozen by the
    amendment). Code must not carry an opinion the protocol owns."""
    with pytest.raises(TypeError):
        evaluate_window_gate(_pairing_with(6))  # type: ignore[call-arg]
