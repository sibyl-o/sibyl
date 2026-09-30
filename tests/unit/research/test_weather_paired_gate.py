"""RSI PR-3b: the paired, event-level weather promotion gate (the pure module).

Each test names the design row it pins (DESIGN rev 3, §2-§3). The module is pure, so
these build its inputs directly; the tournament and round-script wiring is tested
where it lives.
"""

from __future__ import annotations

import dataclasses
import math
import random
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pytest

from sibyl.research import weather_paired_gate as G

SPEC = G.PAIRED_GATE_V1
FAMILY = "weather_logit_blend_v1"
T0 = datetime(2026, 10, 5, 7, 30)


def _key(i: int, *, dates: int = 7, start: date = date(2026, 10, 1)) -> str:
    """Event i, on one of ``dates`` target dates; the city suffix keeps keys distinct."""
    return f"WX:DAILY_HIGH:{(start + timedelta(days=i % dates)).isoformat()}:C{i}"


def _events(gains: list[float], *, b0: float = 0.5, n_cells: int = 5, start: int = 0,
            dates: int = 7) -> list[list[Any]]:  # fmt: skip
    return [[_key(start + i, dates=dates), b0, b0 - g, n_cells] for i, g in enumerate(gains)]


def _gains(n: int, mean: float, sd: float, seed: int) -> list[float]:
    rng = random.Random(seed)
    return [mean + sd * rng.gauss(0.0, 1.0) for _ in range(n)]


def _family(n: int, *, seed: int, k: int = 12, lift: float = 0.0,
            noise: float = 0.01) -> dict[str, list[float]]:  # fmt: skip
    """k correlated θ: one common per-event factor, scaled per θ, plus ``noise``.
    θ ``d00`` is lifted by ``lift`` on every event."""
    rng = random.Random(seed)
    common = [0.05 + 0.06 * rng.gauss(0.0, 1.0) for _ in range(n)]
    fam: dict[str, list[float]] = {}
    for j in range(k):
        scale = 0.6 + 0.8 * j / max(k - 1, 1)
        fam[f"d{j:02d}"] = [
            c * scale + noise * rng.gauss(0.0, 1.0) + (lift if j == 0 else 0.0) for c in common
        ]
    return fam


def _matrix(fam: dict[str, list[float]], *, b0: float = 0.5, n_cells: int = 5,
            start: int = 0) -> dict[str, Any]:  # fmt: skip
    n = len(next(iter(fam.values())))
    return {
        "events": [[_key(start + i), b0, n_cells] for i in range(n)],
        "b_ch": {d: [b0 - g for g in gs] for d, gs in fam.items()},
    }


def _paired(gains: list[float], **kw: Any) -> dict[str, Any]:
    return {"baseline_brier": 0.5, "events": _events(gains, **kw)}


def _bound(gains: list[float], matrix: Any, *, digest: str = "d00", k: int | None = 12,
           round_at: str = "2026-10-05T07:30:00+00:00", spec: G.PairedGateSpec = SPEC,
           **kw: Any) -> G.RoundBound:  # fmt: skip
    events = G.parse_paired(_paired(gains, **kw))
    assert events is not None
    return G.round_lower_bound(
        events, G.parse_matrix(matrix), digest=digest, k=k, spec=spec, family_tag=FAMILY,
        round_at=round_at,
    )  # fmt: skip


def _spaced(newer: str, older: str) -> bool:
    a, b = datetime.fromisoformat(newer), datetime.fromisoformat(older)
    return abs((a - b).total_seconds()) >= 6 * 86400


# ── §1: the spec ─────────────────────────────────────────────────────────────────────


def _perturb(v: Any) -> Any:
    if isinstance(v, bool):
        return not v
    if isinstance(v, int):
        return v + 1
    if isinstance(v, float):
        return v + 0.01
    return v + "x"


@pytest.mark.parametrize("name", [f.name for f in dataclasses.fields(G.PairedGateSpec)])
def test_the_spec_digest_moves_with_every_field(name):
    old = getattr(SPEC, name)
    new = _perturb(old)
    assert new != old, "the perturbation must differ from the value it replaces"
    assert dataclasses.replace(SPEC, **{name: new}).digest() != SPEC.digest()


def test_the_v1_spec_is_the_designs():
    assert (SPEC.delta, SPEC.alpha, SPEC.n_boot) == (0.02, 0.05, 10_000)
    assert (SPEC.bootstrap_unit, SPEC.date_basis) == ("event", "target")
    assert (SPEC.min_events_per_round, SPEC.min_events, SPEC.min_dates) == (10, 60, 7)
    assert SPEC.multiplicity == "maxstat_bootstrap_t_joint"


# ── the records ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "paired",
    [
        None,
        [],
        {},
        {"events": []},
        {"events": [["k", 0.5, 0.4]]},
        {"events": [[1, 0.5, 0.4, 5]]},
        {"events": [["k", 0.5, 1.2, 5]]},
        {"events": [["k", float("nan"), 0.4, 5]]},
        {"events": [["k", 0.5, 0.4, 0]]},
        {"events": [["k", 0.5, 0.4, True]]},
        {"events": [["k", True, 0.4, 5]]},
        {"events": [["k", 0.5, 0.4, 5], ["k", 0.5, 0.3, 5]]},
    ],
)
def test_a_malformed_paired_record_is_no_evidence(paired):
    assert G.parse_paired(paired) is None


def test_a_paired_record_parses_to_its_gains():
    (ev,) = G.parse_paired({"events": [["WX:DAILY_HIGH:2026-10-01:NY", 0.3, 0.1, 4]]})
    assert ev == G.PairedEvent("WX:DAILY_HIGH:2026-10-01:NY", 0.3, 0.1, 4)
    assert ev.gain == pytest.approx(0.2)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"events": [], "b_ch": {"d": []}},
        {"events": [["k", 0.5, 5]], "b_ch": {}},
        {"events": [["k", 0.5, 5]], "b_ch": {"d": [0.4, 0.4]}},
        {"events": [["k", 0.5, 5]], "b_ch": {"d": [1.5]}},
        {"events": [["k", 0.5, 5], ["k", 0.5, 5]], "b_ch": {"d": [0.4, 0.4]}},
    ],
)
def test_a_malformed_matrix_is_none(raw):
    assert G.parse_matrix(raw) is None


def test_the_target_date_is_parsed_from_the_event_key():
    assert G.parse_target_date("WX:DAILY_HIGH:2026-09-22:NY") == date(2026, 9, 22)
    for bad in ("WX:DAILY_HIGH:2026-13-22:NY", "WX:DAILY_LOW:2026-09-22:NY", "x"):
        assert G.parse_target_date(bad) is None


# ── G2: the per-round lower bound ──────────────────────────────────────────────────


def test_nine_events_are_too_small_and_ten_are_judged():
    assert _bound([0.3] * 9, None).code == G.ROUND_TOO_SMALL
    ten = _bound(_gains(10, 0.3, 0.02, 1), None)
    assert ten.code is None and ten.passed and ten.method == "bonferroni"


@pytest.mark.parametrize("k", [None, 0])
def test_an_unreadable_k_refuses_as_insufficient(k):
    """No count, or a count of 0 with a θ being judged (unreachable through the door),
    is not a divisor: refused, never divided by."""
    b = _bound(_gains(20, 0.3, 0.02, 1), None, k=k)
    assert b.code == G.FAMILY_COUNT_UNREADABLE and G.FAMILY_COUNT_UNREADABLE in G.INSUFFICIENT_CODES


def test_bonferroni_k1_passes_where_k12_refuses():
    gains = _gains(20, 0.05, 0.08, 11)
    one, twelve = _bound(gains, None, k=1), _bound(gains, None, k=12)
    assert one.lb is not None and twelve.lb is not None
    assert one.lb > SPEC.delta >= twelve.lb, "precondition: the data sit between the two"
    assert one.passed and not twelve.passed and twelve.code == G.PAIRED_LB_BELOW_DELTA


def _own_quantile(gains: list[float], round_at: str, q: float) -> float:
    """The q-quantile of this θ's replicate means on the round's resample, from the gains
    as the gate computes them (b_base - b_ch off the paired record)."""
    events = G.parse_paired(_paired(gains))
    assert events is not None
    keys = [e.key for e in events]
    idx = G.bootstrap_indices(G.bootstrap_seed(FAMILY, round_at, keys, SPEC), len(keys),
                              SPEC.n_boot)  # fmt: skip
    own = np.asarray([e.gain for e in events])
    return float(np.quantile(own[idx].mean(axis=1), q))


def test_an_uncorrected_pass_that_the_family_correction_refuses():
    """The max-stat's reason to exist: θ d00's own 5% bound clears delta, and the bound
    corrected for the 12 θ it was tried alongside does not."""
    at = "2026-10-05T07:30:00+00:00"
    fam = _family(20, seed=11, lift=0.02, noise=0.05)
    b = _bound(fam["d00"], _matrix(fam), round_at=at)
    assert b.method == "maxstat" and b.lb is not None
    assert _own_quantile(fam["d00"], at, SPEC.alpha) > SPEC.delta >= b.lb
    assert not b.passed and b.code == G.PAIRED_LB_BELOW_DELTA


def test_the_reverse_a_corrected_pass_passes():
    fam = _family(20, seed=3, lift=0.06)
    b = _bound(fam["d00"], _matrix(fam))
    assert b.method == "maxstat" and b.passed and b.lb is not None and b.lb > SPEC.delta


def test_every_theta_of_a_round_is_judged_on_one_resample():
    """FOLD 1: one joint bootstrap per round. Two θ of the same round get the same
    critical value; the seed takes no digest at all."""
    fam = _family(20, seed=3)
    m = _matrix(fam)
    a, b = _bound(fam["d00"], m, digest="d00"), _bound(fam["d05"], m, digest="d05")
    assert a.crit == b.crit and a.crit is not None
    assert "digest" not in G.bootstrap_seed.__code__.co_varnames


def test_a_rerun_reproduces_the_bound_exactly_and_another_round_resamples():
    fam = _family(20, seed=3, lift=0.06)
    m = _matrix(fam)
    first = _bound(fam["d00"], m)
    G.bootstrap_indices.cache_clear()
    again = _bound(fam["d00"], m)
    assert again == first
    later = _bound(fam["d00"], m, round_at="2026-10-12T07:30:00+00:00")
    assert later.lb != first.lb and later.crit != first.crit


def test_the_identity_changes_nothing_about_c_and_cannot_pass():
    """FOLD 3: a zero-se θ is excluded from the max, and refused."""
    fam = _family(20, seed=3, lift=0.06)
    without = _bound(fam["d00"], _matrix(fam))
    fam_id = {**fam, "identity": [0.0] * 20}
    with_id = _bound(fam["d00"], _matrix(fam_id))
    assert with_id.crit == without.crit and with_id.lb == without.lb
    ident = _bound([0.0] * 20, _matrix(fam_id), digest="identity")
    assert not ident.passed and ident.code == G.PAIRED_LB_BELOW_DELTA
    assert "zero se: excluded from the max" in ident.detail


def test_float_round_off_is_still_zero_se():
    """The identity's real gains are round-off, not exact zeros: here one ulp of 0.5
    either way, a gain of about 1e-16 that must not be studentized into noise."""
    ulp = [0.5 - math.nextafter(0.5, 1.0 if i % 2 else 0.0) for i in range(20)]
    assert all(g != 0.0 for g in ulp)
    fam = {**_family(20, seed=3, lift=0.06), "identity": ulp}
    ident = _bound(fam["identity"], _matrix(fam), digest="identity")
    assert "zero se: excluded from the max" in ident.detail


def _indep_t(mm: float, m: float, s_rep: float) -> float:
    """One replicate entry's studentized shift, in plain Python: a zero-se entry is scored
    by the sign of its shift (C1), never dropped."""
    if s_rep > G.ZERO_SE_TOL:
        return (mm - m) / s_rep
    return math.inf if mm - m > G.ZERO_SE_TOL else -math.inf if mm - m < -G.ZERO_SE_TOL else 0.0


def _indep_crit(ts: list[float], q: float) -> float:
    """The ``q`` quantile (linear when every value is finite; the UPPER bracketing order
    statistic when ANY value is infinite), floored at 0 (C1b), in plain Python."""
    v = sorted(ts)
    if all(math.isfinite(x) for x in v):
        c = float(np.quantile(np.asarray(ts), q, method="linear"))
    else:
        c = v[math.ceil(q * (len(v) - 1))]
    return max(c, 0.0)


def _indep_bootstrap_t_lb(gains: list[float], round_at: str, tail: float) -> float:
    """F4's bound, recomputed here in plain Python (no call to the module's statistic):
    the per-θ studentized bootstrap-t on the round's resample."""
    events = G.parse_paired(_paired(gains))
    assert events is not None
    g = [e.gain for e in events]
    n = len(g)
    keys = [e.key for e in events]
    idx = G.bootstrap_indices(G.bootstrap_seed(FAMILY, round_at, keys, SPEC), n, SPEC.n_boot)
    m = sum(g) / n
    se = math.sqrt(sum((x - m) ** 2 for x in g) / (n - 1)) / math.sqrt(n)
    ts = []
    for row in idx.tolist():
        xs = [g[i] for i in row]
        mm = sum(xs) / n
        s_rep = math.sqrt(sum((x - mm) ** 2 for x in xs) / (n - 1)) / math.sqrt(n)
        ts.append(_indep_t(mm, m, s_rep))
    return m - _indep_crit(ts, 1 - tail) * se


def _bonferroni_12(gains: list[float]) -> float:
    """G-B5: every fallback reason's bound is the bootstrap-t at alpha / K (K = 12), never
    the uncorrected alpha nor a percentile."""
    return _indep_bootstrap_t_lb(gains, "2026-10-05T07:30:00+00:00", SPEC.alpha / 12)


def test_a_matrix_short_of_k_falls_back_to_bonferroni_over_k():
    """K counts retired θ too: 11 rows against K=12 is not the family, so the bound is
    Bonferroni with the divisor 12, named in the reason."""
    fam = _family(20, seed=3, lift=0.06)
    short = {d: g for d, g in fam.items() if d != "d11"}
    b = _bound(fam["d00"], _matrix(short), k=12)
    assert b.method == "bonferroni" and "covers 11 of K=12" in b.detail
    assert b.lb == pytest.approx(
        _indep_bootstrap_t_lb(fam["d00"], "2026-10-05T07:30:00+00:00", SPEC.alpha / 12), rel=1e-12
    )


def test_a_matrix_of_k_rows_that_misses_a_family_digest_falls_back():
    """The count alone is not coverage: 12 rows, one a stranger, while a family θ is
    missing. With the registry's digests the gap is seen."""
    fam = _family(20, seed=3, lift=0.06)
    swapped = {**{d: g for d, g in fam.items() if d != "d11"}, "stranger": fam["d11"]}
    events = G.parse_paired(_paired(fam["d00"]))
    assert events is not None
    b = G.round_lower_bound(
        events, G.parse_matrix(_matrix(swapped)), digest="d00", k=12, spec=SPEC,
        family_tag=FAMILY, round_at="2026-10-05T07:30:00+00:00", family_digests=frozenset(fam),
    )  # fmt: skip
    assert b.method == "bonferroni" and "lacks 1 of the family's 12 digests" in b.detail
    assert b.lb == pytest.approx(_bonferroni_12(fam["d00"]), rel=1e-12)  # G-B5: the VALUE
    control = _bound(fam["d00"], _matrix(fam))
    assert control.method == "maxstat"


def test_a_matrix_that_disagrees_with_the_paired_record_falls_back():
    fam = _family(20, seed=3, lift=0.06)
    m = _matrix(fam)
    m["b_ch"]["d00"][4] -= 0.001
    b = _bound(fam["d00"], m)
    assert b.method == "bonferroni" and "disagrees with the paired record" in b.detail
    assert b.lb == pytest.approx(_bonferroni_12(fam["d00"]), rel=1e-12)  # G-B5: the VALUE


def test_a_matrix_over_other_events_falls_back():
    fam = _family(20, seed=3, lift=0.06)
    b = _bound(fam["d00"], _matrix(fam, start=100))
    assert b.method == "bonferroni" and "events are not this round's" in b.detail
    assert b.lb == pytest.approx(_bonferroni_12(fam["d00"]), rel=1e-12)  # G-B5: the VALUE


def test_a_matrix_without_this_digest_falls_back():
    fam = _family(20, seed=3, lift=0.06)
    b = _bound(fam["d00"], _matrix(fam), digest="dzz")
    assert b.method == "bonferroni" and "no row for this digest" in b.detail
    assert b.lb == pytest.approx(_bonferroni_12(fam["d00"]), rel=1e-12)  # G-B5: the VALUE


# ── G1 and G3: the streak ───────────────────────────────────────────────────────────


def _week(i: int, gains: list[float] | None, *, start: int | None = None, ic: float | None = 0.9,
          paired: Any = "auto", matrix: Any = None) -> G.RoundInput:  # fmt: skip
    at = (T0 + timedelta(days=7 * i)).isoformat() + "+00:00"
    s = 30 * i if start is None else start
    p = _paired(gains, start=s) if paired == "auto" and gains is not None else paired
    return G.RoundInput(at, ic, p, matrix)


def _streak(rounds: list[G.RoundInput], *, k: int = 1) -> tuple[Any, ...]:
    return G.paired_streak(rounds, digest="d00", k=k, spec=SPEC, family_tag=FAMILY,
                           streak_required=3, spaced=_spaced)  # fmt: skip


PASS = [0.2 + 0.001 * i for i in range(30)]
FAIL = [0.0 + 0.001 * i for i in range(30)]


def test_three_spaced_disjoint_passes_are_a_streak():
    counted, stop, _, _ = _streak([_week(0, PASS), _week(1, PASS), _week(2, PASS)])
    assert len(counted) == 3 and stop is None


def test_two_passes_are_not_a_streak():
    v = G.assess([_week(0, PASS), _week(1, PASS)], digest="d00", k=1, r2_verdict="PASS",
                 spec=SPEC, family_tag=FAMILY, streak_required=3, spaced=_spaced)  # fmt: skip
    # F5: every counted round passed and the rounds ran out: still accumulating, no
    # judgement (INSUFFICIENT), never "tried and failed".
    assert v.code == G.PAIRED_STREAK_INCOMPLETE and len(v.streak) == 2
    assert G.PAIRED_STREAK_INCOMPLETE in G.INSUFFICIENT_CODES


def test_a_failing_middle_round_ends_the_streak():
    counted, stop, _, _ = _streak([_week(0, PASS), _week(1, FAIL), _week(2, PASS)])
    assert len(counted) == 1 and stop == G.PAIRED_LB_BELOW_DELTA


def test_an_unpaired_scored_round_is_no_evidence_and_ends_the_streak():
    """G1: the seam a hand-injected round passes through (it passes _round_counts)."""
    counted, stop, _, _ = _streak([_week(0, PASS), _week(1, None, paired=None), _week(2, PASS)])
    assert len(counted) == 1 and stop == G.PAIRED_MISSING
    control, stop2, _, _ = _streak([_week(0, PASS), _week(1, PASS), _week(2, PASS)])
    assert len(control) == 3 and stop2 is None


def test_an_unpaired_round_behind_a_pass_is_the_verdict_not_a_short_streak():
    """Through assess: the walk stopped at a round with no evidence, so no judgement was
    rendered on the streak. PAIRED_MISSING (INSUFFICIENT), not STREAK_BELOW_REQUIRED
    (FAIL)."""
    v = G.assess([_week(0, PASS), _week(1, None, paired=None), _week(2, PASS)], digest="d00",
                 k=1, r2_verdict="PASS", spec=SPEC, family_tag=FAMILY, streak_required=3,
                 spaced=_spaced)  # fmt: skip
    assert v.code == G.PAIRED_MISSING and len(v.streak) == 1


def test_an_unscored_round_ends_the_streak():
    counted, stop, _, _ = _streak([_week(0, PASS), _week(1, PASS, ic=None), _week(2, PASS)])
    assert len(counted) == 1 and stop == G.PAIRED_STREAK_INCOMPLETE


def test_two_passes_within_six_days_count_once():
    close = G.RoundInput((T0 + timedelta(days=14, hours=-30)).isoformat() + "+00:00", 0.9,
                         _paired(PASS, start=500))  # fmt: skip
    counted, _, _, _ = _streak([_week(0, PASS), _week(1, PASS), close])
    # Newest first: the close round counts, week 1 sits 5.75 days before it and is
    # skipped, and week 0 counts.
    assert [c.round_at for c in counted] == [close.round_at, _week(0, PASS).round_at]


def test_a_round_sharing_an_event_with_the_previous_streak_round_does_not_extend_it():
    overlap = _week(1, PASS, start=30 * 2 + 29)  # its first event is week 2's last
    counted, _, _, _ = _streak([_week(0, PASS), overlap, _week(2, PASS)])
    assert [c.round_at for c in counted] == [_week(2, PASS).round_at, _week(0, PASS).round_at]
    disjoint = _week(1, PASS, start=30 * 2 + 30)
    control, _, _, _ = _streak([_week(0, PASS), disjoint, _week(2, PASS)])
    assert len(control) == 3


def test_the_newest_rounds_failure_is_the_verdict():
    v = G.assess([_week(0, PASS), _week(1, PASS), _week(2, FAIL)], digest="d00", k=1,
                 r2_verdict="PASS", spec=SPEC, family_tag=FAMILY, streak_required=3,
                 spaced=_spaced)  # fmt: skip
    assert v.code == G.PAIRED_LB_BELOW_DELTA and v.streak == ()


# ── G4: the evidence floor ─────────────────────────────────────────────────────────


def _sr(events: list[list[Any]], i: int = 0) -> G.StreakRound:
    evs = G.parse_paired({"events": events})
    assert evs is not None
    b = G.RoundBound(True, None, "maxstat", len(evs), 12)
    return G.StreakRound((T0 + timedelta(days=7 * i)).isoformat(), evs, b)


@pytest.mark.parametrize(
    ("n", "dates", "ok"), [(60, 7, True), (59, 7, False), (60, 6, False), (61, 8, True)]
)
def test_the_floor_is_sixty_events_on_seven_target_dates(n, dates, ok):
    kept, code, _ = G.evidence_floor([_sr(_events([0.1] * n, dates=dates))], SPEC)
    assert (kept is not None) is ok
    assert code == (None if ok else G.EVIDENCE_FLOOR_UNMET)


def test_the_same_events_in_two_rounds_count_once():
    ev = _events([0.1] * 30)
    kept, code, detail = G.evidence_floor([_sr(ev, 0), _sr(ev, 1)], SPEC)
    assert code == G.EVIDENCE_FLOOR_UNMET and detail.startswith("30 events")


@pytest.mark.parametrize("field_", [1, 2, 3])
def test_two_records_of_one_event_that_disagree_refuse(field_):
    ev = _events([0.1] * 60)
    other = [list(e) for e in ev]
    other[5][field_] = other[5][field_] + (1 if field_ == 3 else 0.01)
    kept, code, _ = G.evidence_floor([_sr(ev, 0), _sr(other, 1)], SPEC)
    assert kept is None and code == G.EVENT_RECORDS_DISAGREE


def test_an_event_without_a_target_date_does_not_count():
    ev = _events([0.1] * 60)
    ev[0][0] = "WX:DAILY_HIGH:not-a-date:C0"
    kept, code, detail = G.evidence_floor([_sr(ev)], SPEC)
    assert code == G.EVIDENCE_FLOOR_UNMET and detail.startswith("59 events")


# ── G5: climatology ────────────────────────────────────────────────────────────────


def _pe(b_ch: float, n: int, i: int = 0) -> G.PairedEvent:
    return G.PairedEvent(_key(i), 0.5, b_ch, n)


def test_climatology_is_the_constant_one_yes_forecast():
    evs = [_pe(0.1, 4, 0), _pe(0.1, 2, 1)]
    c = (1 / 4 + 1 / 2) / 2
    want = (((c - 1) ** 2 + 3 * c * c) / 4 + ((c - 1) ** 2 + c * c) / 2) / 2
    assert G.climatology_brier(evs) == pytest.approx(want)


def test_a_challenger_equal_to_climatology_is_refused():
    evs = [_pe(0.0, 4, i) for i in range(4)]
    clim = G.climatology_brier(evs)
    equal = [dataclasses.replace(e, b_ch=clim) for e in evs]
    assert G.climatology_floor(equal)[0] == G.CLIMATOLOGY_FLOOR
    below = [dataclasses.replace(e, b_ch=math.nextafter(clim, 0.0)) for e in evs]
    assert G.climatology_floor(below)[0] is None


def test_climatology_matches_the_venue_scorers_base_rate_brier(tmp_path, monkeypatch):
    """PARITY: from ``paired`` alone, the same number ``score_round_for_weather_venue``
    reports as ``base_rate_brier`` on the same events."""
    import re

    from .test_weather_challenger import BASE, EV_A, EV_B, _payload, _register, _scorer, _setup
    from .test_weather_venue_fitness import AS_OF, _db_of

    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    scorer = _scorer(monkeypatch, _db_of(EV_A, EV_B))
    base = scorer(_payload(t, BASE), AS_OF)
    ch = scorer(_payload(t, spec.name), AS_OF)
    events = G.parse_paired(ch.paired)
    assert events is not None and len(events) == base.n_observations
    reported = float(re.search(r"base_rate_brier=([0-9.]+)", base.notes).group(1))
    assert G.climatology_brier(events) == pytest.approx(reported, abs=5e-5)


# ── G6: R2 ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("verdict", "code"),
    [("PASS", None), ("FAIL", G.R2_NOT_PASS), ("VOID", G.R2_NOT_PASS), (None, G.R2_UNMEASURED),
     ("pass", G.R2_NOT_PASS)],
)  # fmt: skip
def test_only_an_r2_pass_permits(verdict, code):
    assert G.r2_permits(verdict)[0] == code


# ── assess: the order, and the pass ────────────────────────────────────────────────


def _good(n: int) -> list[float]:
    """Gains of 0.45-0.47 on b_base 0.5: b_ch about 0.04, below climatology's 0.16."""
    return [0.45 + 0.001 * j for j in range(n)]


def _good_rounds(*, n: int = 25, start: int = 0) -> list[G.RoundInput]:
    return [_week(i, _good(n), start=start + n * i) for i in range(3)]


def _assess(rounds: list[G.RoundInput], r2: str | None = "PASS", k: int | None = 1) -> Any:
    return G.assess(rounds, digest="d00", k=k, r2_verdict=r2, spec=SPEC, family_tag=FAMILY,
                    streak_required=3, spaced=_spaced)  # fmt: skip


def test_a_full_pass():
    v = _assess(_good_rounds())
    assert v.passed and v.code == G.PAIRED_GATE_PASS and len(v.streak) == 3
    assert v.snapshot["k"] == 1 and v.snapshot["r2_verdict"] == "PASS"
    assert len(v.snapshot["streak"]) == 3 and v.snapshot["spec_digest"] == SPEC.digest()


def test_a_streak_below_the_floor_is_insufficient():
    v = _assess(_good_rounds(n=15))
    assert v.code == G.EVIDENCE_FLOOR_UNMET and G.EVIDENCE_FLOOR_UNMET in G.INSUFFICIENT_CODES


def test_r2_is_asked_last():
    assert _assess(_good_rounds(), r2=None).code == G.R2_UNMEASURED
    assert _assess(_good_rounds(), r2="FAIL").code == G.R2_NOT_PASS


def test_a_challenger_worse_than_climatology_fails():
    # Gains 0.05-0.074 on b_base 0.95: they pass G2 (non-zero se), and b_ch about 0.89
    # is far above climatology's 0.16.
    rounds = [
        _week(i, None, paired={"events": [[_key(25 * i + j), 0.95, 0.9 - 0.001 * j, 5] for j in range(25)]})
        for i in range(3)
    ]  # fmt: skip
    assert _assess(rounds).code == G.CLIMATOLOGY_FLOOR


def test_the_snapshot_moves_with_its_inputs():
    a, b = _assess(_good_rounds(), k=1), _assess(_good_rounds(), k=2)
    assert a.snapshot["k"] != b.snapshot["k"]
    c = _assess(_good_rounds(start=500))
    assert [s["event_set_sha256"] for s in c.snapshot["streak"]] != [
        s["event_set_sha256"] for s in a.snapshot["streak"]
    ]


# ── the tournament wiring (bar v3) ─────────────────────────────────────────────────


def _v3_tour(tmp_path, monkeypatch, gains_by_theta, *, r2: str | None = "PASS",
             rounds: int = 3, drift: float = 0.001, n_cells: int = 5,
             weeks: dict[Any, set[int]] | None = None,
             override: dict[tuple[Any, int], list[float]] | None = None,
             pred_std: float = 0.2) -> tuple[Any, ...]:  # fmt: skip
    """A WeatherTournament with the baseline and one registered θ per entry of
    ``gains_by_theta`` ((a, b) -> 25 per-event gains), scored weekly after registration.
    Every round carries each θ's paired record and ONE family matrix over all of them;
    ``trials_registry`` and ``r2_verdict`` are attached as the round script attaches
    them. Each round's gains move by ``drift``, so the round ICs differ (an ic_ir).
    ``override[(theta, week)]`` replaces that θ's gains in that week (its paired record
    and its matrix row alike)."""
    from sibyl.research.tournament import RoundResult

    from .test_weather_challenger import BASE, REG, _register, _setup

    wp, t, reg = _setup(tmp_path, monkeypatch)
    specs = {theta: _register(wp, t, reg, tmp_path, *theta) for theta in gains_by_theta}
    t.trials_registry = reg
    t.r2_verdict = r2
    for i in range(rounds):
        at = (REG + timedelta(days=1 + 7 * i)).isoformat()
        keys = [_key(25 * i + j) for j in range(25)]
        t.record_round(RoundResult(BASE, at, 0.5, 25, 125, pred_std=0.2))
        b_ch: dict[str, list[float]] = {}
        for theta, gains in gains_by_theta.items():
            spec = specs[theta]
            gains = (override or {}).get((theta, i), gains)
            row = [0.5 - g - drift * i for g in gains]
            b_ch[spec.predictor_digest] = row
            if weeks is not None and i not in weeks.get(theta, set(range(rounds))):
                continue  # this θ was not scored that week (registered later, say)
            paired = {
                "baseline_brier": 0.5,
                "events": [[k, 0.5, b, n_cells] for k, b in zip(keys, row, strict=True)],
            }
            t.record_round(RoundResult(spec.name, at, 1 - sum(row) / 25, 25, 125, pred_std=pred_std,
                                       predictor_digest=spec.predictor_digest, paired=paired))  # fmt: skip
        t.state.family_matrices[at] = {"events": [[k, 0.5, n_cells] for k in keys], "b_ch": b_ch}
    t.state.save(t.state_path)
    return wp, t, reg, specs


def _decide(t: Any, reg: Any) -> dict[str, Any]:
    return {
        d.challenger_name: d
        for d in t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    }


def _good25(shift: float = 0.0) -> list[float]:
    return [0.40 + shift + 0.002 * j for j in range(25)]


def test_a_v3_pass_promotes_to_shadow_and_never_to_production(tmp_path, monkeypatch):
    """G1-G6 through the real tournament path, then G7: shadow only."""
    from sibyl.research.tournament import ReasonCode

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    d = _decide(t, reg)[spec.name]
    assert d.promoted is True and d.reason.code == ReasonCode.PAIRED_GATE_PASS, d.reason
    assert reg.get(spec.name).status == "shadow_production"
    assert reg.get_production("weather") is None


# ── RSI S3-pre: the freeze, fail-closed reads, experimental only (S3 design v3.1 F1-F3) ─


class _Unreadable:
    """The real registry, except that one read raises (a PG blip on a Monday)."""

    def __init__(self, reg: Any, broken: str) -> None:
        self._reg, self._broken = reg, broken

    def __getattr__(self, name: str) -> Any:
        if name == self._broken:

            def _raise(*a: Any, **k: Any) -> Any:
                raise RuntimeError("connection reset")

            return _raise
        return getattr(self._reg, name)


def test_a_passer_never_sweeps_the_theta_in_flight_in_shadow(tmp_path, monkeypatch):
    """F1 (EXP3's shape). θ_A holds the weather shadow tier: its single look-1 is in
    flight. θ_B clears every gate. On the old code θ_B was promoted, and promote()
    deprecated θ_A: its pre-registered trial abandoned with no recorded decision. The
    FREEZE withholds θ_B, and θ_A stays. θ_A itself (a passer too) keeps the base loop's
    idempotent-skip record (round 2: "empty OR already holds the selected θ")."""
    from sibyl.research.tournament import ReasonCode, WeatherTournament

    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25(shift=0.03)}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    held, passer = specs[(0.5, 0.5)], specs[(0.25, 0.25)]
    reg.promote(held.name, "shadow_production")
    decisions = _decide(t, reg)
    assert not any(d.promoted for d in decisions.values()), decisions
    assert decisions[passer.name].reason.code == ReasonCode.SHADOW_OCCUPIED
    assert WeatherTournament._outcome_for(decisions[passer.name]) == "INSUFFICIENT"
    assert held.name in str(decisions[passer.name].reason)
    assert decisions[held.name].reason == "already shadow_production (idempotent skip)"
    assert reg.get(held.name).status == "shadow_production"
    assert reg.get(passer.name).status == "experimental"


@pytest.mark.parametrize("tier", ["paper_active", "production", "deprecated"])
def test_a_passer_not_experimental_is_never_moved(tmp_path, monkeypatch, tier: str):
    """N1 and F16. A θ that reached paper_active (Edge A) or production, and still passes
    the Monday round, was "promoted" back to shadow every week, emptying the tier it held.
    A deprecated θ is never resurrected either."""
    from sibyl.research.tournament import ReasonCode

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    reg.promote(spec.name, tier)
    d = _decide(t, reg)[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.NOT_EXPERIMENTAL, d.reason
    assert reg.get(spec.name).status == tier


def test_a_served_top_passer_does_not_block_the_next(tmp_path, monkeypatch):
    """F2. The filter runs BEFORE the ranking. θ_hi (the higher bound) is in paper_active;
    θ_lo is experimental and the shadow tier is empty. On the old code θ_hi was the run's
    one selection (and was re-shadowed), and θ_lo was NOT_SELECTED. Now θ_hi is withheld
    and θ_lo is promoted."""
    from sibyl.research.tournament import ReasonCode

    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25(shift=0.03)}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    hi, lo = specs[(0.25, 0.25)], specs[(0.5, 0.5)]
    reg.promote(hi.name, "paper_active")
    decisions = _decide(t, reg)
    assert decisions[lo.name].promoted is True, decisions[lo.name].reason
    assert decisions[hi.name].reason.code == ReasonCode.NOT_EXPERIMENTAL
    assert reg.get(hi.name).status == "paper_active"
    assert reg.get(lo.name).status == "shadow_production"


class _SecondGetRaises:
    """The real registry, except that the SECOND ``get`` of one model raises: the hook's
    read succeeds, and the base loop's own read, after the ranking, does not."""

    def __init__(self, reg: Any, model_id: str) -> None:
        self._reg, self._model_id, self._n = reg, model_id, 0

    def get(self, model_id: str) -> Any:
        if model_id == self._model_id:
            self._n += 1
            if self._n >= 2:
                raise RuntimeError("connection reset")
        return self._reg.get(model_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._reg, name)


def test_the_base_loops_own_status_read_fails_closed_for_weather(tmp_path, monkeypatch, caplog):
    """Round 2 [CODE] HIGH. The hook reads the passer's status; the base loop then reads it
    AGAIN. That second read failed OPEN (registered, promoted, silently). For weather it
    now withholds, REGISTRY_UNREADABLE, with a WARNING. Every other domain keeps the
    fail-open read (test_auto_promote.test_registry_get_raising_fails_open)."""
    import logging

    from sibyl.research.tournament import ReasonCode, WeatherTournament

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        d = _decide(t, _SecondGetRaises(reg, spec.name))[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.REGISTRY_UNREADABLE, d.reason
    assert WeatherTournament._outcome_for(d) == "INSUFFICIENT"
    assert reg.get(spec.name).status == "experimental"
    assert any("fails closed" in r.getMessage() for r in caplog.records)


class _OneUnreadable:
    """The real registry, except that every ``get`` of one model raises."""

    def __init__(self, reg: Any, model_id: str) -> None:
        self._reg, self._model_id = reg, model_id

    def get(self, model_id: str) -> Any:
        if model_id == self._model_id:
            raise RuntimeError("connection reset")
        return self._reg.get(model_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._reg, name)


def test_one_unreadable_passer_neither_blocks_the_healthy_one_nor_gets_through(
    tmp_path, monkeypatch
):
    """Round 2 [TEST]: per-passer REGISTRY_UNREADABLE. θ_hi (the higher bound, so the one
    selection on a fail-open read) cannot be read; θ_lo can. θ_hi is withheld, and θ_lo
    is promoted."""
    from sibyl.research.tournament import ReasonCode

    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25(shift=0.03)}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    hi, lo = specs[(0.25, 0.25)], specs[(0.5, 0.5)]
    decisions = _decide(t, _OneUnreadable(reg, hi.name))
    assert decisions[lo.name].promoted is True, decisions[lo.name].reason
    assert decisions[hi.name].reason.code == ReasonCode.REGISTRY_UNREADABLE
    assert reg.get(hi.name).status == "experimental"
    assert reg.get(lo.name).status == "shadow_production"


@pytest.mark.parametrize("broken", ["get", "get_shadow_production"])
def test_an_unreadable_registry_promotes_nothing(tmp_path, monkeypatch, caplog, broken: str):
    """F3 (EXP4's shape). The base loop's status read fails OPEN (it promotes when get()
    raises; pinned for every domain in test_auto_promote). For weather a read that fails,
    of the passer's status or of the shadow tier, withholds, loudly."""
    import logging

    from sibyl.research.tournament import ReasonCode

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        d = _decide(t, _Unreadable(reg, broken))[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.REGISTRY_UNREADABLE, d.reason
    assert reg.get(spec.name).status == "experimental"
    assert any(r.levelno == logging.WARNING and "could not be read" in r.getMessage()
               for r in caplog.records)  # fmt: skip


def test_one_promotion_per_run_the_higher_bound_wins(tmp_path, monkeypatch):
    """D3: two passers, exactly one promote(), to the higher corrected lower bound; the
    other is NOT_SELECTED, archived INSUFFICIENT."""
    from sibyl.research.tournament import ReasonCode, WeatherTournament

    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25(shift=0.03)}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    decisions = _decide(t, reg)
    hi, lo = specs[(0.25, 0.25)], specs[(0.5, 0.5)]
    assert decisions[hi.name].promoted is True
    assert decisions[lo.name].promoted is False
    assert decisions[lo.name].reason.code == ReasonCode.NOT_SELECTED
    assert WeatherTournament._outcome_for(decisions[lo.name]) == "INSUFFICIENT"
    assert reg.get(lo.name).status == "experimental"


def test_equal_bounds_go_to_the_lower_digest_every_time(tmp_path, monkeypatch):
    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25()}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    first = min(specs.values(), key=lambda s: s.predictor_digest)
    for _ in range(2):
        promoted = [n for n, d in _decide(t, reg).items() if d.promoted]
        assert promoted in ([first.name], [])  # the second pass finds it already shadow
    assert reg.get(first.name).status == "shadow_production"
    other = next(s for s in specs.values() if s is not first)
    assert reg.get(other.name).status == "experimental"


def test_r2_not_measured_is_insufficient_through_the_tournament(tmp_path, monkeypatch):
    from sibyl.research.tournament import ReasonCode, WeatherTournament

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()}, r2=None)
    (spec,) = specs.values()
    d = _decide(t, reg)[spec.name]
    assert not d.promoted and d.reason.code == ReasonCode.R2_UNMEASURED
    assert WeatherTournament._outcome_for(d) == "INSUFFICIENT"


def test_no_registry_means_no_k_and_no_promotion(tmp_path, monkeypatch):
    from sibyl.research.tournament import ReasonCode

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    t.trials_registry = None
    (spec,) = specs.values()
    assert _decide(t, reg)[spec.name].reason.code == ReasonCode.FAMILY_COUNT_UNREADABLE


def test_k_from_the_registry_counts_retired_theta_and_sets_the_divisor(tmp_path, monkeypatch):
    """§3: K is the registry's family count, retired rows included. A matrix that misses a
    retired θ's row falls back to Bonferroni over that K, named in the snapshot."""
    from sibyl.research.tournament import ReasonCode

    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25(), (0.0, 1.0): _good25()}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    retired = specs[(0.0, 1.0)]
    t.deactivate_challenger(retired.name, registry=reg)
    for m in t.state.family_matrices.values():
        del m["b_ch"][retired.predictor_digest]
    assert wp.family_trial_count(reg) == 3
    _decide(t, reg)
    verdict = t._paired_verdict(specs[(0.5, 0.5)].name, T_SPEC())
    assert verdict.snapshot["k"] == 3
    assert {s["method"] for s in verdict.snapshot["streak"]} == {"bonferroni"}
    assert [s["coverage"] for s in verdict.snapshot["streak"]] == [[2, 3]] * 3
    assert verdict.code == ReasonCode.PAIRED_GATE_PASS.value  # the gains clear even α/3


def T_SPEC() -> G.PairedGateSpec:
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR, paired_gate_spec

    spec = paired_gate_spec(WEATHER_PROMOTION_BAR)
    assert spec is not None
    return spec


def test_a_degenerate_round_set_is_uncomputable_under_v3_and_a_fail_under_v2(tmp_path, monkeypatch):
    """D1: identical round ICs leave no ic_ir; the base DSR is then computed from a
    substituted 0.0 and served as a FAIL. Under v3 it is DSR_UNCOMPUTABLE, INSUFFICIENT.
    Under v2 (no paired gate) the decision is what it was."""
    from sibyl.research.tournament import (
        WEATHER_PROMOTION_BAR_V2,
        ReasonCode,
        Tournament,
        WeatherTournament,
    )

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()}, drift=0.0)
    (spec,) = specs.values()
    entry = next(e for e in t.compute_leaderboard() if e.challenger_name == spec.name)
    assert entry.ic_ir is None
    _, base = Tournament.is_auto_promotable(t, entry, streak_required=0)
    assert base.code == ReasonCode.DSR_BELOW_FLOOR
    ok, reason = t.is_auto_promotable(entry)
    assert not ok and reason.code == ReasonCode.DSR_UNCOMPUTABLE
    assert WeatherTournament._outcome_for(_decide(t, reg)[spec.name]) == "INSUFFICIENT"
    t.PROMOTION_BAR = WEATHER_PROMOTION_BAR_V2
    t.AUTO_PROMOTE_STREAK_REQUIRED = t.promotion_streak_required = 4
    # Under v2 the base asks its own four-round lead streak first, so give the entry one:
    # only then does the v2 decision reach the DSR, and D1 must not rewrite it there.
    led = dataclasses.replace(entry, consecutive_lead_rounds=4)
    _, v2_base = Tournament.is_auto_promotable(t, led)
    assert v2_base.code == ReasonCode.DSR_BELOW_FLOOR, "precondition: v2 reaches the DSR"
    _, v2 = t.is_auto_promotable(led)
    assert v2.code == ReasonCode.DSR_BELOW_FLOOR


def test_the_archived_verdict_carries_the_paired_snapshot(tmp_path, monkeypatch):
    """D6, on the real archive path: K, each streak round's event-set hash and method,
    the R2 verdict, and the run's selection. A changed input moves it."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    t.r2_meta = {"status": "PASS", "sql_blob": "abc1234", "look": "2026-09-26 08:00:00",
                 "classifier": "r2-weather-classifier-v1", "detail": "R2 pass"}  # fmt: skip
    _decide(t, reg)
    snap = next(r for r in rows if r["subject_id"] == spec.name)["reason_detail"]["paired_gate"]
    assert snap["k"] == 1 and snap["r2_verdict"] == "PASS" and snap["selected"] == spec.name
    assert snap["code"] == "paired_gate_pass" and len(snap["streak"]) == 3
    assert all(len(s["event_set_sha256"]) == 16 for s in snap["streak"])
    assert [s["coverage"] for s in snap["streak"]] == [[1, 1]] * 3, "digests present / K"
    assert {s["method"] for s in snap["streak"]} == {"maxstat"}, "the round's matrix was used"
    assert snap["r2"] == t.r2_meta and snap["r2"]["sql_blob"] == "abc1234"
    base_row = next(r for r in rows if r["subject_id"] != spec.name)
    assert "paired_gate" not in base_row["reason_detail"], "the baseline never reached it"
    rows.clear()
    t.r2_verdict = "FAIL"
    reg.get(spec.name).status = "experimental"
    _decide(t, reg)
    moved = next(r for r in rows if r["subject_id"] == spec.name)["reason_detail"]["paired_gate"]
    assert moved["r2_verdict"] == "FAIL" != snap["r2_verdict"] and moved["code"] == "r2_not_pass"


def test_family_matrices_are_saved_only_when_set(tmp_path):
    """Other domains' state files stay byte-identical: the key is omitted while empty,
    and a set matrix survives a save and a load."""
    import json

    from sibyl.research.tournament import TournamentState

    s = TournamentState()
    s.save(tmp_path / "a.json")
    assert "family_matrices" not in json.loads((tmp_path / "a.json").read_text())
    s.family_matrices["2026-10-01T00:00:00+00:00"] = {
        "events": [["k", 0.5, 5]],
        "b_ch": {"d": [0.4]},
    }
    s.save(tmp_path / "b.json")
    back = TournamentState.load(tmp_path / "b.json")
    assert back.family_matrices == s.family_matrices


# ── the family matrix (FOLD 6) ─────────────────────────────────────────────────────


def _two_registered(tmp_path, monkeypatch, *, second_at: Any = None) -> tuple[Any, ...]:
    from .test_weather_challenger import REG, _register, _setup

    wp, t, reg = _setup(tmp_path, monkeypatch)
    a = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    if second_at is not None:
        monkeypatch.setattr(wp, "_utcnow", lambda: second_at)
    b = _register(wp, t, reg, tmp_path, 0.25, 0.25)
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    return wp, t, reg, a, b


def test_each_challengers_paired_record_is_its_row_of_the_matrix(tmp_path, monkeypatch):
    """PARITY. The round's matrix, from ONE load, holds every family θ, and each
    challenger's persisted paired record equals its row: same events, same b_base,
    same b_ch, same cell counts. Both are built by one function."""
    from sibyl.research import weather_fitness as wf

    from .test_weather_challenger import EV_A, EV_B, _payload, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    wp, t, reg, a, b = _two_registered(tmp_path, monkeypatch)
    db = _db_of(EV_A, EV_B)
    scorer = _scorer(monkeypatch, db)
    matrix = wf.score_family_round(
        predictors=wp.family_predictors(reg), registered_at=b.registered_at, as_of=AS_OF, db=db
    )
    assert isinstance(matrix, dict) and set(matrix["b_ch"]) == {
        a.predictor_digest,
        b.predictor_digest,
    }
    parsed = G.parse_matrix(matrix)
    assert parsed is not None
    for spec in (a, b):
        events = G.parse_paired(scorer(_payload(t, spec.name), AS_OF).paired)
        assert events is not None
        assert G._matrix_problem(parsed, events, spec.predictor_digest, 2, None) is None
        assert [
            [e.key, e.b_base, e.b_ch, e.n_cells] for e in events
        ] == [
            [k, base, row, n]
            for (k, base, n), row in zip(parsed.events, parsed.b_ch[spec.predictor_digest], strict=True)
        ]  # fmt: skip


def test_a_retired_theta_keeps_its_row(tmp_path, monkeypatch):
    """The family is a deterministic transform of recorded inputs: a retired θ is still
    predicted, so K and the matrix cover it."""
    from sibyl.research import weather_fitness as wf

    from .test_weather_challenger import EV_A, EV_B
    from .test_weather_venue_fitness import AS_OF, _db_of

    wp, t, reg, a, b = _two_registered(tmp_path, monkeypatch)
    t.deactivate_challenger(a.name, registry=reg)
    matrix = wf.score_family_round(
        predictors=wp.family_predictors(reg), registered_at=b.registered_at, as_of=AS_OF,
        db=_db_of(EV_A, EV_B),
    )  # fmt: skip
    assert isinstance(matrix, dict) and a.predictor_digest in matrix["b_ch"]


def test_a_row_outside_the_committed_list_has_no_predictor(tmp_path, monkeypatch):
    """Written around the door: the matrix cannot predict it, so it misses it and the gate
    falls back to Bonferroni over K (fail-closed)."""
    from .test_weather_challenger import REG

    wp, t, reg, a, b = _two_registered(tmp_path, monkeypatch)
    predictor = wp.canonical_predictor(1.1, 0.2)
    digest = wp.predictor_digest(predictor)
    reg.register(
        wp.model_entry_for(wp.challenger_name(digest), predictor, digest,
                           registered_at=REG.isoformat(), models_root=tmp_path / "m")
    )  # fmt: skip
    assert wp.family_trial_count(reg) == 3
    assert set(wp.family_predictors(reg)) == {a.predictor_digest, b.predictor_digest}


def test_a_predictor_that_does_not_reproduce_its_digest_gets_no_row(tmp_path, monkeypatch):
    from sibyl.research import weather_fitness as wf

    from .test_weather_challenger import EV_A, EV_B
    from .test_weather_venue_fitness import AS_OF, _db_of

    wp, t, reg, a, b = _two_registered(tmp_path, monkeypatch)
    forged = {**wp.family_predictors(reg), "f" * 64: wp.canonical_predictor(0.5, 0.5)}
    matrix = wf.score_family_round(predictors=forged, registered_at=b.registered_at, as_of=AS_OF,
                                   db=_db_of(EV_A, EV_B))  # fmt: skip
    assert isinstance(matrix, dict) and "f" * 64 not in matrix["b_ch"] and len(matrix["b_ch"]) == 2


def test_an_earlier_registration_sees_more_events_and_falls_back(tmp_path, monkeypatch):
    """One event set per round: the latest registration's. A θ registered EARLIER, whose
    paired record holds an event predicted in between, no longer matches the matrix, so
    its bound is Bonferroni, named, rather than a max-stat on a different event set."""
    from sibyl.research import weather_fitness as wf

    from .test_weather_challenger import EV_A, EV_B, REG, _payload, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of, _event

    ev_c = _event(23, {"B67.5": 0.2, "B69.5": 0.5, "T70": 0.3}, "B69.5",
                  mids={"B67.5": 10, "B69.5": 60, "T70": 30})  # fmt: skip
    # Passes are predicted at 12:00Z on their day: 09-21 (EV_B), 09-22 (EV_A), 09-23. b is
    # registered at 09-21 13:00Z, after EV_B's pass; a at REG, before all three.
    wp, t, reg, a, b = _two_registered(
        tmp_path, monkeypatch, second_at=datetime(2026, 9, 21, 13, 0, tzinfo=REG.tzinfo)
    )
    db = _db_of(EV_A, EV_B, ev_c)
    scorer = _scorer(monkeypatch, db)
    early = G.parse_paired(scorer(_payload(t, a.name), AS_OF).paired)
    late = G.parse_paired(scorer(_payload(t, b.name), AS_OF).paired)
    matrix = wf.score_family_round(
        predictors=wp.family_predictors(reg), registered_at=b.registered_at, as_of=AS_OF, db=db
    )
    assert isinstance(matrix, dict), matrix
    parsed = G.parse_matrix(matrix)
    assert early is not None and late is not None and parsed is not None
    assert (len(early), len(late), len(parsed.events)) == (3, 2, 2)
    assert G._matrix_problem(parsed, early, a.predictor_digest, 2, None) == (
        "the matrix's events are not this round's"
    )
    assert G._matrix_problem(parsed, late, b.predictor_digest, 2, None) is None


def test_the_weekly_main_records_the_rounds_matrix(tmp_path, monkeypatch, capsys):
    """Through the real weekly path: the round's matrix lands in the state under the
    round's as_of, and the run says so. A dry run records none."""
    import sys
    from unittest.mock import MagicMock

    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    from sibyl.research import weather_predictor as wp

    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    from sibyl.models.registry import ModelRegistry

    reg = ModelRegistry(backend="json")
    spec = wp.register_weather_challenger(
        t,
        reg,
        a=0.5,
        b=0.5,
        models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )
    mod = _round_script()
    argv = ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF]
    monkeypatch.setattr(sys, "argv", [*argv, "--dry-run"])
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert mod.main() == 0
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert tr.get_tournament("weather").state.family_matrices == {}
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "[tour-round] weather family matrix: 1 θ x 2 events" in out
    monkeypatch.setattr(tr, "_INSTANCES", {})
    matrices = tr.get_tournament("weather").state.family_matrices
    assert set(matrices) == {AS_OF} and set(matrices[AS_OF]["b_ch"]) == {spec.predictor_digest}


def test_a_failed_matrix_costs_the_matrix_not_the_round(tmp_path, monkeypatch, capsys):
    import sys
    from unittest.mock import MagicMock

    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_fitness as wf
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    from sibyl.research import weather_predictor as wp

    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    from sibyl.models.registry import ModelRegistry

    wp.register_weather_challenger(
        t, ModelRegistry(backend="json"), a=0.5, b=0.5, models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )  # fmt: skip

    def boom(**kw: Any) -> Any:
        raise RuntimeError("population load failed")

    monkeypatch.setattr(wf, "score_family_round", boom)
    monkeypatch.setattr(
        sys,
        "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF],
    )
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    out = capsys.readouterr().out
    assert "weather family matrix: FAILED RuntimeError: population load failed" in out
    assert "[tour-round] OK challenger=" in out


def test_the_round_script_uses_the_latest_roster_registration(tmp_path, monkeypatch):
    """record_family_matrix's events are those of the roster θ registered LAST, so every
    event is forward of every roster θ: here 2 events, where the earlier θ alone sees 3."""
    from .test_weather_challenger import EV_A, EV_B, REG, _round_script
    from .test_weather_venue_fitness import AS_OF, _db_of, _event

    ev_c = _event(23, {"B67.5": 0.2, "B69.5": 0.5, "T70": 0.3}, "B69.5",
                  mids={"B67.5": 10, "B69.5": 60, "T70": 30})  # fmt: skip
    wp, t, reg, a, b = _two_registered(
        tmp_path, monkeypatch, second_at=datetime(2026, 9, 21, 13, 0, tzinfo=REG.tzinfo)
    )
    t.trials_registry = reg
    note = _round_script().record_family_matrix(
        tournament=t, as_of=AS_OF, window_days=None, db=_db_of(EV_A, EV_B, ev_c)
    )
    assert note == "2 θ x 2 events"
    assert [e[0] for e in t.state.family_matrices[AS_OF]["events"]] == [
        "WX:DAILY_HIGH:2026-09-22:NY", "WX:DAILY_HIGH:2026-09-23:NY",
    ]  # fmt: skip


# ── the optional-stopping bound's premise, measured (DESIGN §2; tau's ruling 2026-09-26) ──


@pytest.mark.slow
@pytest.mark.parametrize("n_events", [10, 20])
def test_at_the_delta_boundary_some_theta_passes_at_most_alpha_of_rounds(n_events):
    """REQUIRED (tau 2026-09-26). With every θ's true gain EXACTLY delta, the rate of rounds
    in which ANY θ of a correlated 12-θ family passes G2 is at most alpha, within 3
    Monte-Carlo standard errors. At 10 events (G2's minimum) and at 20.

    The family is synthetic and Gaussian: a common per-event factor scaled per θ, like the
    blends of two inputs the real family is, plus noise. It runs on the module's own
    resample and bounds (``bootstrap_indices``, ``maxstat_bounds``) with ``n_boot`` 1000
    for speed; the rate is a property of the statistic, not of B. FOLD 2's first
    statistic failed this (0.112 at 10 events, 0.079 at 20)."""
    spec = dataclasses.replace(SPEC, n_boot=1000)
    rounds = 1200
    mc_se = math.sqrt(SPEC.alpha * (1 - SPEC.alpha) / rounds)
    assert 3 * mc_se < 0.02, "enough rounds to resolve the tolerance"
    hits = 0
    for r in range(rounds):
        rng = random.Random(7000 + r)
        common = [rng.gauss(0.0, 0.05) for _ in range(n_events)]
        fam = {
            f"d{j:02d}": [SPEC.delta + c * (0.6 + 0.8 * j / 11) + 0.02 * rng.gauss(0.0, 1.0) for c in common]
            for j in range(12)
        }  # fmt: skip
        matrix = G.parse_matrix(_matrix(fam))
        assert matrix is not None
        keys = [e[0] for e in matrix.events]
        idx = G.bootstrap_indices(
            G.bootstrap_seed(FAMILY, f"r{r}", keys, spec), n_events, spec.n_boot
        )
        bounds, _, _ = G.maxstat_bounds(matrix, idx, spec)
        hits += any(lb is not None and lb > spec.delta for lb in bounds.values())
    assert hits / rounds <= SPEC.alpha + 3 * mc_se, hits / rounds
    # NON-DEGENERACY (T1): a statistic that never passes would meet the bound above too.
    assert hits / rounds > 0.01, hits / rounds


def test_round_lower_bound_reads_its_bound_from_the_family_bounds():
    """The one path: G2's bound for a θ is its entry of maxstat_bounds on the round's
    resample (the FWER test above measures that function)."""
    fam = _family(20, seed=3, lift=0.06)
    b = _bound(fam["d00"], _matrix(fam))
    at = "2026-10-05T07:30:00+00:00"
    keys = [_key(i) for i in range(20)]
    idx = G.bootstrap_indices(G.bootstrap_seed(FAMILY, at, keys, SPEC), 20, SPEC.n_boot)
    matrix = G.parse_matrix(_matrix(fam))
    assert matrix is not None
    bounds, crit, n_live = G.maxstat_bounds(matrix, idx, SPEC)
    assert (b.lb, b.crit, n_live) == (bounds["d00"], crit, 12)


# ── round 1 (tau's adjudication 2026-09-26): the pins the verify stage proved missing ──


def test_f1_a_round_sharing_an_event_with_an_older_counted_round_is_skipped():
    """F1: G3's disjointness is against EVERY counted round, not only the last one.
    Newest first: week 2 (events 0-29) counts, week 1 (60-89) counts, and week 0 repeats
    week 2's events, so it is skipped although it is disjoint from week 1."""
    counted, stop, _, _ = _streak([_week(0, PASS, start=0), _week(1, PASS, start=60),
                                _week(2, PASS, start=0)])  # fmt: skip
    assert [c.round_at for c in counted] == [_week(2, PASS).round_at, _week(1, PASS).round_at]
    assert stop is None


def test_f1_a_round_sharing_an_event_with_only_the_newest_counted_round_is_skipped():
    """The other side: week 0 (59-88) shares event 59 with week 1 (30-59), the round
    counted LAST, and nothing with week 2 (0-29), the round counted first."""
    counted, _, _, _ = _streak([_week(0, PASS, start=59), _week(1, PASS, start=30),
                             _week(2, PASS, start=0)])  # fmt: skip
    assert len(counted) == 2
    control, _, _, _ = _streak([_week(0, PASS, start=60), _week(1, PASS, start=30),
                             _week(2, PASS, start=0)])  # fmt: skip
    assert len(control) == 3


def test_f4_a_zero_se_theta_on_the_bonferroni_path_is_refused():
    b = _bound([0.3] * 20, None)
    assert b.method == "bonferroni" and not b.passed and b.lb is None
    assert b.code == G.PAIRED_LB_BELOW_DELTA and "zero se, cannot pass" in b.detail


def test_f5_a_streak_broken_by_a_judged_failure_is_a_fail():
    """F5, the FAIL side: a failing round behind a pass is a judgement, so a short streak
    there is STREAK_BELOW_REQUIRED, which is not a no-judgement code."""
    v = _assess([_week(0, PASS), _week(1, FAIL), _week(2, PASS)])
    assert v.code == G.STREAK_BELOW_REQUIRED and len(v.streak) == 1
    assert G.STREAK_BELOW_REQUIRED not in G.INSUFFICIENT_CODES


def test_f5_an_unscored_round_behind_a_pass_is_insufficient():
    v = _assess([_week(0, PASS), _week(1, PASS, ic=None), _week(2, PASS)])
    assert v.code == G.PAIRED_STREAK_INCOMPLETE and len(v.streak) == 1


def test_f6_the_resample_cache_is_small():
    assert G.bootstrap_indices.cache_info().maxsize == 8


def _indep_maxstat(fam: dict[str, list[float]], round_at: str) -> tuple[float, dict[str, float]]:
    """T1: the max-stat's critical value and bounds, recomputed in plain Python (no call
    to the module's statistic): per replicate, the max over θ of each θ's mean shift
    studentized by ITS OWN replicate se; c is the 1 - alpha quantile."""
    n = len(next(iter(fam.values())))
    keys = [_key(i) for i in range(n)]
    idx = G.bootstrap_indices(G.bootstrap_seed(FAMILY, round_at, keys, SPEC), n, SPEC.n_boot)
    # The gate judges the events in KEY order (#2381), and `_key` cycles its date, so
    # index order is not key order: the gains are laid out as the gate lays them out.
    order = sorted(range(n), key=lambda i: keys[i])
    gains = {
        d: [0.5 - (0.5 - gs[i]) for i in order] for d, gs in fam.items()
    }  # as the matrix holds them
    mean = {d: sum(g) / n for d, g in gains.items()}
    se = {d: math.sqrt(sum((x - mean[d]) ** 2 for x in g) / (n - 1)) / math.sqrt(n)
          for d, g in gains.items()}  # fmt: skip
    ts = []
    for row in idx.tolist():
        best = -math.inf
        for d, g in gains.items():
            xs = [g[i] for i in row]
            mm = sum(xs) / n
            s_rep = math.sqrt(sum((x - mm) ** 2 for x in xs) / (n - 1)) / math.sqrt(n)
            best = max(best, _indep_t(mm, mean[d], s_rep))
        ts.append(best)
    c = _indep_crit(ts, 1 - SPEC.alpha)
    return c, {d: mean[d] - c * se[d] for d in gains}


def test_t1_the_critical_value_matches_an_independent_computation():
    at = "2026-10-05T07:30:00+00:00"
    fam = _family(15, seed=21, k=4, lift=0.04)
    c, lbs = _indep_maxstat(fam, at)
    b = _bound(fam["d00"], _matrix(fam), k=4, round_at=at)
    assert b.method == "maxstat" and b.crit is not None and b.lb is not None
    assert b.crit == pytest.approx(c, rel=1e-9) and b.lb == pytest.approx(lbs["d00"], rel=1e-9)
    assert c > 1.0, "a real critical value, not a degenerate one"


def test_t2_every_part_of_the_seed_moves_the_resample():
    """The seed hashes the family tag, the round, the event SET and the spec: each part
    moves the resample on its own. The event order does not (a set)."""
    at = "2026-10-05T07:30:00+00:00"
    keys = [_key(i) for i in range(20)]
    base = G.bootstrap_seed(FAMILY, at, keys, SPEC)
    moved = {
        "family_tag": G.bootstrap_seed(FAMILY + "_v2", at, keys, SPEC),
        "round_at": G.bootstrap_seed(FAMILY, "2026-10-12T07:30:00+00:00", keys, SPEC),
        "event keys": G.bootstrap_seed(FAMILY, at, [_key(i) for i in range(1, 21)], SPEC),
        "spec": G.bootstrap_seed(FAMILY, at, keys, dataclasses.replace(SPEC, delta=0.03)),
    }
    first = G.bootstrap_indices(base, 20, 50)
    for part, seed in moved.items():
        assert seed != base, part
        assert not np.array_equal(G.bootstrap_indices(seed, 20, 50), first), part
    assert G.bootstrap_seed(FAMILY, at, keys[::-1], SPEC) == base


def test_t3_every_theta_is_resampled_on_the_same_indices():
    """Inside maxstat_bounds: a θ that is another θ shifted by a constant has the same
    studentized replicate on the SAME indices, so adding it leaves c unchanged. On
    different indices per θ the max of the two would raise c."""
    at = "2026-10-05T07:30:00+00:00"
    (g,) = _family(20, seed=3, k=1).values()
    one = G.parse_matrix(_matrix({"d00": g}))
    pair = G.parse_matrix(_matrix({"d00": g, "d01": [x + 0.01 for x in g]}))
    assert one is not None and pair is not None
    idx = G.bootstrap_indices(G.bootstrap_seed(FAMILY, at, [_key(i) for i in range(20)], SPEC),
                              20, SPEC.n_boot)  # fmt: skip
    _, c1, n1 = G.maxstat_bounds(one, idx, SPEC)
    bounds, c2, n2 = G.maxstat_bounds(pair, idx, SPEC)
    assert (n1, n2) == (1, 2)
    assert c2 == pytest.approx(c1, rel=1e-9)
    assert bounds["d01"] == pytest.approx(bounds["d00"] + 0.01, rel=1e-9)


@pytest.mark.parametrize("path", ["maxstat", "bonferroni"])
def test_t4_a_bound_equal_to_delta_is_refused_and_one_ulp_above_passes(monkeypatch, path):
    """G2 is STRICT: LB > delta. Pinned on both paths with the bound monkeypatched to
    exactly delta, then to the next float above it."""
    fam = _family(20, seed=3, lift=0.06)
    for lb, want in ((SPEC.delta, False), (math.nextafter(SPEC.delta, 1.0), True)):
        if path == "maxstat":
            monkeypatch.setattr(G, "maxstat_bounds",
                                lambda m, idx, spec, lb=lb: ({d: lb for d in fam}, 2.0, 12))  # fmt: skip
            b = _bound(fam["d00"], _matrix(fam))
        else:
            monkeypatch.setattr(G, "own_bootstrap_t_lb", lambda g, idx, tail, lb=lb: lb)
            b = _bound(fam["d00"], None)
        assert b.method == path and b.lb == lb
        assert b.passed is want and b.code == (None if want else G.PAIRED_LB_BELOW_DELTA)


def test_t5_a_small_nonzero_se_is_in_the_max_and_can_pass():
    """ZERO_SE_TOL catches round-off (about 1e-16), not a real θ whose gains barely vary:
    se about 1e-7 here. Such a θ is in the max and its bound is judged."""
    rng = random.Random(5)
    tiny = [0.3 + 5e-7 * rng.gauss(0.0, 1.0) for _ in range(20)]
    fam = {**_family(20, seed=3, lift=0.06), "tiny": tiny}
    events = G.parse_paired(_paired(tiny))
    assert events is not None
    se = float(np.std([e.gain for e in events], ddof=1)) / math.sqrt(20)
    assert 1e-8 < se < 1e-6, se
    b = _bound(tiny, _matrix(fam), digest="tiny", k=13)
    assert b.method == "maxstat" and b.passed and b.lb == pytest.approx(0.3, abs=1e-5)
    assert "over 13 of 13" in b.detail


def _promote_calls(monkeypatch, reg: Any) -> list[tuple[str, str]]:
    """Every attempted move into a tier: a ``promote``, or a ``transition`` (RSI S3a-1 (b):
    the weather flip is a conditional transition), whether or not it wrote."""
    calls: list[tuple[str, str]] = []
    real, real_transition = reg.promote, reg.transition

    def spy(model_id: str, to_status: str = "production") -> None:
        calls.append((model_id, to_status))
        real(model_id, to_status=to_status)

    def transition_spy(model_id: str, **kw: Any) -> bool:
        calls.append((model_id, kw["to"]))
        return real_transition(model_id, **kw)

    monkeypatch.setattr(reg, "promote", spy)
    monkeypatch.setattr(reg, "transition", transition_spy)
    return calls


def test_t6a_the_first_run_promotes_exactly_the_selection(tmp_path, monkeypatch):
    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25()}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    first = min(specs.values(), key=lambda s: s.predictor_digest)
    calls = _promote_calls(monkeypatch, reg)
    promoted = [n for n, d in _decide(t, reg).items() if d.promoted]
    assert promoted == [first.name]
    assert calls == [(first.name, "shadow_production")]


def test_t6b_the_selection_is_the_higher_bound_not_the_higher_mean(tmp_path, monkeypatch):
    """A higher mean gain with a wider spread has the LOWER corrected bound: the bound
    decides, not the mean (nor the leaderboard's order, which is the mean's)."""
    from sibyl.research.tournament import ReasonCode

    wide = [0.42 + (0.07 if j % 2 else -0.07) for j in range(25)]
    tight = [0.40 + 0.0004 * j for j in range(25)]
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): wide, (0.25, 0.25): tight})
    w, n = specs[(0.5, 0.5)], specs[(0.25, 0.25)]
    vw, vn = t._paired_verdict(w.name, T_SPEC()), t._paired_verdict(n.name, T_SPEC())
    assert vw.passed and vn.passed, (vw.code, vn.code)
    assert vw.streak[0].bound.mean > vn.streak[0].bound.mean, (
        "precondition: wide has the higher mean"
    )
    assert vw.streak[0].bound.lb < vn.streak[0].bound.lb, "precondition: tight has the higher bound"
    assert t.compute_leaderboard()[0].challenger_name != n.name, "precondition: tight is not first"
    calls = _promote_calls(monkeypatch, reg)
    decisions = _decide(t, reg)
    assert calls == [(n.name, "shadow_production")]
    assert decisions[w.name].reason.code == ReasonCode.NOT_SELECTED


def test_t6c_a_gate_reacher_that_fails_never_blocks_the_passer(tmp_path, monkeypatch):
    """A MIXED board: the θ with the higher bound reached the paired gate but has two
    scored rounds of three, so it does not pass. The passer is promoted, not refused
    NOT_SELECTED behind a θ that cannot be promoted."""
    from sibyl.research.tournament import ReasonCode

    gains = {(0.5, 0.5): _good25(shift=0.05), (0.25, 0.25): _good25()}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains, weeks={(0.5, 0.5): {1, 2}})
    hi, ok = specs[(0.5, 0.5)], specs[(0.25, 0.25)]
    v_hi, v_ok = t._paired_verdict(hi.name, T_SPEC()), t._paired_verdict(ok.name, T_SPEC())
    assert v_hi.code == ReasonCode.PAIRED_STREAK_INCOMPLETE.value and v_ok.passed
    assert v_hi.streak[0].bound.lb > v_ok.streak[0].bound.lb, (
        "precondition: the failer ranks higher"
    )
    calls = _promote_calls(monkeypatch, reg)
    decisions = _decide(t, reg)
    assert decisions[hi.name].reason.code == ReasonCode.PAIRED_STREAK_INCOMPLETE, (
        "precondition: the failer reached the paired gate"
    )
    assert calls == [(ok.name, "shadow_production")]
    assert decisions[ok.name].promoted is True


def test_t6d_three_passers_one_promotion(tmp_path, monkeypatch):
    from sibyl.research.tournament import ReasonCode

    gains = {
        (0.5, 0.5): _good25(),
        (0.25, 0.25): _good25(shift=0.02),
        (0.0, 1.0): _good25(shift=0.01),
    }
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains)
    top = specs[(0.25, 0.25)]
    calls = _promote_calls(monkeypatch, reg)
    decisions = _decide(t, reg)
    assert calls == [(top.name, "shadow_production")]
    others = [s.name for s in specs.values() if s is not top]
    assert {decisions[n].reason.code for n in others} == {ReasonCode.NOT_SELECTED}


@pytest.mark.parametrize(
    ("kw", "code", "outcome"),
    [
        ({"n_cells": 50}, "climatology_floor", "FAIL"),  # climatology 0.0196 < b_ch ~0.08
        ({"rounds": 2}, "paired_streak_incomplete", "INSUFFICIENT"),
    ],
    ids=["fail-class", "insufficient-class"],
)
def test_t7_each_class_reaches_the_archived_row(tmp_path, monkeypatch, kw, code, outcome):
    """End to end, one code per class: the paired gate's code becomes the archived row's
    reason, and its class the row's outcome."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **k: rows.append(k))
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()}, **kw)
    (spec,) = specs.values()
    _decide(t, reg)
    row = next(r for r in rows if r["subject_id"] == spec.name)
    assert row["reason_detail"]["paired_gate"]["code"] == code
    assert row["outcome"] == outcome


def test_t11_a_retired_theta_registered_later_does_not_move_the_event_set(tmp_path, monkeypatch):
    """record_family_matrix reads the ACTIVE roster's latest registration. b, registered
    later and now retired, no longer sets the round's events (a's three do); its row
    stays in the matrix (the family counts retired θ)."""
    from .test_weather_challenger import EV_A, EV_B, REG, _round_script
    from .test_weather_venue_fitness import AS_OF, _db_of, _event

    ev_c = _event(23, {"B67.5": 0.2, "B69.5": 0.5, "T70": 0.3}, "B69.5",
                  mids={"B67.5": 10, "B69.5": 60, "T70": 30})  # fmt: skip
    wp, t, reg, a, b = _two_registered(
        tmp_path, monkeypatch, second_at=datetime(2026, 9, 21, 13, 0, tzinfo=REG.tzinfo)
    )
    t.trials_registry = reg
    t.deactivate_challenger(b.name, registry=reg)
    note = _round_script().record_family_matrix(
        tournament=t, as_of=AS_OF, window_days=None, db=_db_of(EV_A, EV_B, ev_c)
    )
    assert note == "2 θ x 3 events"
    assert b.predictor_digest in t.state.family_matrices[AS_OF]["b_ch"]


def test_f2_a_rerun_replaces_the_rounds_matrix_and_a_failed_one_drops_it(tmp_path, monkeypatch):
    """F2: a re-run's matrix REPLACES the round's, and a re-run that yields none leaves
    the round with none (the gate then falls back to Bonferroni over K), never with the
    earlier run's rows. Both on disk too."""
    from sibyl.research.tournament import TournamentState

    from .test_weather_challenger import EV_A, EV_B, _round_script
    from .test_weather_venue_fitness import AS_OF, _db_of, _event

    ev_c = _event(23, {"B67.5": 0.2, "B69.5": 0.5, "T70": 0.3}, "B69.5",
                  mids={"B67.5": 10, "B69.5": 60, "T70": 30})  # fmt: skip
    wp, t, reg, a, b = _two_registered(tmp_path, monkeypatch)
    t.trials_registry = reg
    mod = _round_script()

    def run(*events: Any) -> str:
        return mod.record_family_matrix(tournament=t, as_of=AS_OF, window_days=None,
                                        db=_db_of(*events))  # fmt: skip

    assert run(EV_A, EV_B) == "2 θ x 2 events"
    assert run(EV_A, EV_B, ev_c) == "2 θ x 3 events"
    assert len(TournamentState.load(t.state_path).family_matrices[AS_OF]["events"]) == 3
    assert run(EV_A).startswith("no matrix:")
    assert AS_OF not in t.state.family_matrices
    assert AS_OF not in TournamentState.load(t.state_path).family_matrices


@pytest.mark.parametrize("exc", [RuntimeError, ValueError, KeyError])
def test_f2_a_matrix_step_that_raises_drops_the_earlier_runs_matrix(tmp_path, monkeypatch, capsys,
                                                                     exc):  # fmt: skip
    """F2 through the real weekly main: a stale matrix for the round, then a matrix step
    that raises, of any Exception class (G-Ta). The round keeps its scores (G-Tc) and
    loses the stale matrix, and ANOTHER round's matrix is untouched (G-Tb)."""
    import sys
    from unittest.mock import MagicMock

    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_fitness as wf
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    from sibyl.research import weather_predictor as wp

    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    from sibyl.models.registry import ModelRegistry

    wp.register_weather_challenger(
        t, ModelRegistry(backend="json"), a=0.5, b=0.5, models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )  # fmt: skip
    t.state.family_matrices[AS_OF] = {"events": [["stale", 0.5, 5]], "b_ch": {"d": [0.4]}}
    other = {"events": [["older", 0.5, 5]], "b_ch": {"d": [0.3]}}
    t.state.family_matrices["2026-09-01T07:30:00+00:00"] = other
    t.state.save(t.state_path)

    def boom(**kw: Any) -> Any:
        raise exc("population load failed")

    monkeypatch.setattr(wf, "score_family_round", boom)
    monkeypatch.setattr(
        sys, "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF],
    )  # fmt: skip
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    assert f"weather family matrix: FAILED {exc.__name__}" in capsys.readouterr().out
    monkeypatch.setattr(tr, "_INSTANCES", {})
    state = tr.get_tournament("weather").state
    assert AS_OF not in state.family_matrices
    assert state.family_matrices["2026-09-01T07:30:00+00:00"] == other
    assert [r for r in state.rounds if r.get("round_at") == AS_OF], "the round's scores stand"


def test_t8_the_weekly_main_hands_the_gate_its_r2_registry_and_matrix(tmp_path, monkeypatch):
    """T8: the REAL main() on a v3 tournament, with R2 measured through the real
    measure_r2 and classifier on an injected runner (no database). The base strict gates
    are opened for this test only, so one round reaches the paired gate: what is under
    test is what the gate RECEIVES, which a consumer never driven would never show."""
    import sys
    from unittest.mock import MagicMock

    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_r2 as W
    from sibyl.research.tournament import ChallengerSpec, Reason, ReasonCode, Tournament

    from ..scripts.test_release_criteria_r_rows import _clean_r2
    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
    from .test_weather_r2 import _Run
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.delenv(W.DISABLE_ENV, raising=False)
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    from sibyl.research import weather_predictor as wp

    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    from sibyl.models.registry import ModelRegistry

    spec = wp.register_weather_challenger(
        t, ModelRegistry(backend="json"), a=0.5, b=0.5, models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )  # fmt: skip
    real_measure = W.measure_r2
    runner = _Run(out=_clean_r2())
    monkeypatch.setattr(W, "measure_r2", lambda root, **kw: real_measure(root, run=runner))
    monkeypatch.setattr(Tournament, "is_auto_promotable",
                        lambda self, e, **kw: (True, Reason(ReasonCode.STRICT_GATES_PASS)))  # fmt: skip
    seen: list[dict[str, Any]] = []
    real_assess = G.assess

    def spy(rounds: Any, **kw: Any) -> Any:
        seen.append({"rounds": list(rounds), **kw})
        return real_assess(rounds, **kw)

    monkeypatch.setattr(G, "assess", spy)
    monkeypatch.setattr(
        sys, "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF],
    )  # fmt: skip
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    assert runner.calls, "R2 was measured through the injected runner"
    (call,) = [c for c in seen if c["digest"] == spec.predictor_digest]
    assert call["r2_verdict"] == "PASS"
    assert call["k"] == 1 and call["family_digests"] == frozenset({spec.predictor_digest})
    (rnd,) = call["rounds"]
    assert rnd.round_at == AS_OF and rnd.paired is not None
    assert rnd.matrix is not None and set(rnd.matrix["b_ch"]) == {spec.predictor_digest}


# ── round 2, batch 1 (tau's adjudication 2026-09-26): C1, C2, C4 and the verified survivors ──


@pytest.mark.parametrize(
    ("gains", "k"),
    [([0.025] * 9 + [0.0], 1), ([0.025] * 9 + [0.0], 12), ([0.021] * 29 + [0.0], 12)],
    ids=["n10-K1", "n10-K12", "n30-K12"],
)
@pytest.mark.parametrize("path", ["maxstat", "bonferroni"])
def test_c1_a_minority_event_shape_never_passes_on_either_path(gains, k, path):
    """C1, the measured fail-open: the replicates that miss the minority event are
    constant (se* = 0) and above the mean. DROPPED, they left only t* <= 0, and the bound
    collapsed onto the mean (0.0225 > delta: passed). Scored by sign, they are +inf, in
    about a third of the replicates, so c is +inf here and nothing passes."""
    mean = sum(gains) / len(gains)
    assert mean > SPEC.delta, "precondition: the mean alone would pass"
    if path == "maxstat":
        # The family: the same shape shifted by a constant per θ, which leaves every
        # studentized replicate unchanged (T3), so the max over θ cannot hide the shape.
        fam = {f"d{j:02d}": [g + 1e-4 * j for g in gains] for j in range(k)}
        b = _bound(gains, _matrix(fam), k=k)
    else:
        b = _bound(gains, None, k=k)
    assert b.method == path and b.passed is False and b.code == G.PAIRED_LB_BELOW_DELTA
    assert b.lb is not None and b.mean is not None and b.lb <= b.mean


@pytest.mark.parametrize("path", ["maxstat", "bonferroni"])
def test_c1b_the_critical_value_is_floored_at_zero(monkeypatch, path):
    """The invariant LB <= the observed mean: a negative critical value counts as 0."""
    monkeypatch.setattr(G, "_quantile", lambda values, q: -1.0)
    fam = _family(20, seed=3, lift=0.06)
    b = _bound(fam["d00"], _matrix(fam) if path == "maxstat" else None)
    assert b.method == path and b.mean is not None
    assert b.lb == pytest.approx(b.mean, abs=1e-15)
    if path == "maxstat":
        assert b.crit == 0.0


def test_c1_a_zero_se_entry_is_scored_by_its_sign_never_dropped():
    """+inf above the mean, -inf below, 0 within ZERO_SE_TOL of it; a non-zero se is
    studentized as before."""
    m = 0.2
    # Each tolerance pinned from both sides: 1e-13 inside it is 0, 2e-12 outside is ±inf.
    rep_mean = np.array([0.3, 0.1, m, m + 1e-13, m - 1e-13, m + 2e-12, m - 2e-12, 0.25])
    rep_se = np.array([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.05])
    z = G._studentized(rep_mean, rep_se, m)
    assert z.tolist()[:7] == [math.inf, -math.inf, 0.0, 0.0, 0.0, math.inf, -math.inf]
    assert z[7] == pytest.approx(1.0)


def test_c1_the_quantile_takes_the_upper_order_statistic_at_an_infinite_bracket():
    """Linear interpolation between infinities is NaN; the upper order statistic is the
    conservative critical value. All-finite values are unchanged (numpy's linear)."""
    assert G._quantile(np.array([0.0, 1.0, math.inf, math.inf]), 0.95) == math.inf
    assert G._quantile(np.array([-math.inf, 1.0, 2.0, 3.0]), 0.2) == 1.0
    finite = np.array([0.0, 1.0, 2.0, 5.0])
    assert G._quantile(finite, 0.95) == float(np.quantile(finite, 0.95, method="linear"))


def test_c1_a_discrete_shape_matches_the_independent_computation():
    """The sign-scored statistic against the plain-Python reference, where the degenerate
    replicates sit BELOW the mean (a missed high minority event, about a third of them):
    kept at -inf they hold the upper quantile's position; dropped, they moved it. The
    bound stays finite, so this pins the quantile, not the +inf case."""
    gains = [0.0] * 11 + [0.3]
    b = _bound(gains, None, k=12)
    assert b.lb is not None and math.isfinite(b.lb)
    assert b.lb == pytest.approx(_indep_bootstrap_t_lb(gains, AT, SPEC.alpha / 12), rel=1e-12)


AT = "2026-10-05T07:30:00+00:00"


def test_c4_no_replicate_is_a_refusal_not_an_index_error():
    g = np.asarray(_gains(20, 0.1, 0.05, 1))
    empty = np.zeros((0, 20), dtype=np.int64)
    assert G.own_bootstrap_t_lb(g, empty, 0.05) is None
    m = G.parse_matrix(_matrix(_family(20, seed=3)))
    assert m is not None
    bounds, crit, n_live = G.maxstat_bounds(m, empty, SPEC)
    assert set(bounds.values()) == {None} and n_live == 0 and math.isnan(crit)


def test_c2_g2_judges_only_the_dated_events():
    """C2: G2 is computed on the events G4 and G5 keep, those with a target date. Here 20
    undated events with gains of -0.4 would sink the mean; and 9 dated events are too
    few, however many undated ones pad them."""
    undated = [[f"XX:{i}", 0.5, 0.9, 5] for i in range(20)]
    at = T0.isoformat() + "+00:00"
    dated = _events(PASS[:12])
    counted, stop, _, _ = _streak([G.RoundInput(at, 0.9, {"events": dated + undated})])
    assert stop is None and len(counted) == 1
    assert counted[0].bound.n_events == 12
    assert {e.key for e in counted[0].events} == {e[0] for e in dated}
    _, stop2, _, _ = _streak([G.RoundInput(at, 0.9, {"events": _events(PASS[:9]) + undated})])
    assert stop2 == G.ROUND_TOO_SMALL


def test_c2_the_family_matrix_is_restricted_to_the_same_dated_events():
    """An undated event in both the paired record and the matrix: the max-stat path is
    kept, on the dated events only, with the bound of the round without it."""
    fam = _family(20, seed=3, lift=0.06)
    m = _matrix(fam)
    m["events"].append(["XX:u", 0.5, 5])
    for row in m["b_ch"].values():
        row.append(0.4)
    paired = _paired(fam["d00"])
    paired["events"].append(["XX:u", 0.5, 0.4, 5])
    r = G.RoundInput(AT, 0.9, paired, m)
    counted, stop, _, _ = G.paired_streak([r], digest="d00", k=12, spec=SPEC, family_tag=FAMILY,
                                       streak_required=3, spaced=_spaced)  # fmt: skip
    assert stop is None and counted[0].bound.method == "maxstat"
    assert counted[0].bound.lb == _bound(fam["d00"], _matrix(fam)).lb


@pytest.mark.parametrize(
    ("value", "usable"), [(-1e-9, False), (0.0, True), (1.0, True), (1.0 + 1e-9, False)]
)
def test_g_ra_a_brier_outside_zero_one_is_unusable(value, usable):
    """G-Ra: both bounds, both sides of each, in the paired record and the matrix."""
    assert (G.parse_paired({"events": [[_key(0), 0.5, value, 5]]}) is not None) is usable
    assert (G.parse_paired({"events": [[_key(0), value, 0.5, 5]]}) is not None) is usable
    assert (
        G.parse_matrix({"events": [[_key(0), value, 5]], "b_ch": {"d": [0.5]}}) is not None
    ) is usable
    assert (
        G.parse_matrix({"events": [[_key(0), 0.5, 5]], "b_ch": {"d": [value]}}) is not None
    ) is usable


def test_g_sd_an_unscored_newest_round_does_not_count_even_with_a_passing_record():
    counted, stop, _, _ = _streak([_week(0, PASS), _week(1, PASS), _week(2, PASS, ic=None)])
    assert counted == () and stop == G.PAIRED_STREAK_INCOMPLETE


def test_g_sd_a_scored_newest_round_without_a_paired_record_ends_the_streak():
    counted, stop, _, _ = _streak([_week(0, PASS), _week(1, PASS), _week(2, None, paired=None)])
    assert counted == () and stop == G.PAIRED_MISSING


def test_t2b_a_spec_change_beyond_delta_moves_the_seed():
    """The seed hashes spec.digest(), every field: not only delta."""
    keys = [_key(i) for i in range(20)]
    base = G.bootstrap_seed(FAMILY, AT, keys, SPEC)
    for change in ({"alpha": 0.1}, {"n_boot": SPEC.n_boot + 1}, {"version": SPEC.version + "x"}):
        assert G.bootstrap_seed(FAMILY, AT, keys, dataclasses.replace(SPEC, **change)) != base, (
            change
        )


def test_t6e_a_fail_class_blocker_never_blocks_the_passer(tmp_path, monkeypatch):
    """Grok's T6 variant: the θ with the higher bound reached the paired gate and FAILED
    (its oldest week fails G2, so its streak is short: STREAK_BELOW_REQUIRED, a
    judgement). The passer is promoted."""
    from sibyl.research.tournament import ReasonCode

    gains = {(0.5, 0.5): _good25(shift=0.05), (0.25, 0.25): _good25()}
    low = [0.0 + 0.002 * j for j in range(25)]
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains, override={((0.5, 0.5), 0): low})
    hi, ok = specs[(0.5, 0.5)], specs[(0.25, 0.25)]
    v_hi, v_ok = t._paired_verdict(hi.name, T_SPEC()), t._paired_verdict(ok.name, T_SPEC())
    assert v_hi.code == ReasonCode.STREAK_BELOW_REQUIRED.value and v_ok.passed
    assert G.STREAK_BELOW_REQUIRED not in G.INSUFFICIENT_CODES, "precondition: a FAIL class"
    assert v_hi.streak[0].bound.lb > v_ok.streak[0].bound.lb, (
        "precondition: the failer ranks higher"
    )
    calls = _promote_calls(monkeypatch, reg)
    decisions = _decide(t, reg)
    assert decisions[hi.name].reason.code == ReasonCode.STREAK_BELOW_REQUIRED
    assert calls == [(ok.name, "shadow_production")] and decisions[ok.name].promoted is True


def _weekly_main(tmp_path, monkeypatch, runner: Any, *, gates_pass: bool) -> tuple[Any, ...]:
    """T8's harness: the REAL weekly main() on a v3 tournament, with R2 measured through
    the real measure_r2 and classifier on ``runner`` (no database, no command), and the
    base strict gates opened. ``gates_pass`` also stubs G1-G5 of the pure module to pass,
    so R2 ALONE decides whether the gate passes, and a PASS can reach a promotion."""
    import sys
    from unittest.mock import MagicMock

    from sibyl.models.registry import ModelRegistry
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_r2 as W
    from sibyl.research.tournament import ChallengerSpec, Reason, ReasonCode, Tournament

    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.delenv(W.DISABLE_ENV, raising=False)
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    from sibyl.research import weather_predictor as wp

    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    spec = wp.register_weather_challenger(
        t, ModelRegistry(backend="json"), a=0.5, b=0.5, models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )  # fmt: skip
    real_measure = W.measure_r2
    monkeypatch.setattr(W, "measure_r2", lambda root, **kw: real_measure(root, run=runner))
    monkeypatch.setattr(Tournament, "is_auto_promotable",
                        lambda self, e, **kw: (True, Reason(ReasonCode.STRICT_GATES_PASS)))  # fmt: skip
    promoted: list[tuple[str, str]] = []
    real_promote = ModelRegistry.promote

    def promote(self: Any, model_id: str, to_status: str = "production") -> Any:
        promoted.append((model_id, to_status))
        return real_promote(self, model_id, to_status=to_status)

    monkeypatch.setattr(ModelRegistry, "promote", promote)
    real_transition = ModelRegistry.transition

    def transition(self: Any, model_id: str, **kw: Any) -> bool:
        promoted.append((model_id, kw["to"]))  # the weather flip (RSI S3a-1 (b))
        return real_transition(self, model_id, **kw)

    monkeypatch.setattr(ModelRegistry, "transition", transition)
    if gates_pass:
        ev = G.PairedEvent(_key(0), 0.5, 0.1, 5)
        sr = G.StreakRound(
            AS_OF, (ev,), G.RoundBound(True, None, "maxstat", 30, 1, mean=0.4, lb=0.3)
        )
        monkeypatch.setattr(G, "paired_streak", lambda rounds, **kw: ((sr, sr, sr), None, "", sr))
        monkeypatch.setattr(G, "evidence_floor", lambda streak, spec: ((ev,), None, "stub floor"))
        monkeypatch.setattr(G, "climatology_floor", lambda events: (None, "stub climatology"))
    seen: list[dict[str, Any]] = []
    real_assess = G.assess

    def spy(rounds: Any, **kw: Any) -> Any:
        seen.append({"rounds": list(rounds), **kw})
        return real_assess(rounds, **kw)

    monkeypatch.setattr(G, "assess", spy)
    monkeypatch.setattr(
        sys, "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF],
    )  # fmt: skip
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    (call,) = [c for c in seen if c["digest"] == spec.predictor_digest]
    return call, spec, promoted


def test_t_d_the_weekly_round_judges_with_the_bars_streak_and_one_round_never_promotes(
    tmp_path, monkeypatch
):
    """T-d: the weekly weather path hands the gate the bar's streak (3), not 1. One scored
    round, whatever it holds, never promotes."""
    from ..scripts.test_release_criteria_r_rows import _clean_r2
    from .test_weather_r2 import _Run

    call, spec, promoted = _weekly_main(
        tmp_path, monkeypatch, _Run(out=_clean_r2()), gates_pass=False
    )
    assert call["streak_required"] == 3 == T_SPEC_STREAK()
    assert len(call["rounds"]) == 1 and promoted == []


def T_SPEC_STREAK() -> int:
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR

    return WEATHER_PROMOTION_BAR.streak_required


@pytest.mark.parametrize("r2", ["PASS", "FAIL", "UNMEASURED"])
def test_t_s10_the_gate_receives_the_measured_r2_and_only_a_pass_promotes(
    tmp_path, monkeypatch, r2
):
    """T-S10: G1-G5 are stubbed to pass, so R2 alone decides. The gate receives what the
    runner measured (a FAIL capture, a failed query), never a hard-coded PASS, and only
    the PASS control promotes (to shadow)."""
    from ..scripts.test_release_criteria_r_rows import PROD_R2, _clean_r2
    from .test_weather_r2 import _Run

    runner = {
        "PASS": _Run(out=_clean_r2()),
        "FAIL": _Run(out=PROD_R2),
        "UNMEASURED": _Run(rc=2, err="psql: error: connection refused\n"),
    }[r2]
    call, spec, promoted = _weekly_main(tmp_path, monkeypatch, runner, gates_pass=True)
    assert call["r2_verdict"] == (None if r2 == "UNMEASURED" else r2)
    assert promoted == ([(spec.name, "shadow_production")] if r2 == "PASS" else [])


# ── round 2, batch 2 (tau's verify at ce96de5ca): the tournament and round-script survivors ──


def test_t_s1_the_selection_ranks_by_the_newest_rounds_bound(tmp_path, monkeypatch):
    """T-S1: the run's one selection is the passer with the higher bound in its LATEST
    round. Here A leads in the newest round and B in the oldest."""
    gains = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25()}
    over = {((0.5, 0.5), 2): _good25(shift=0.05), ((0.25, 0.25), 0): _good25(shift=0.05)}
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains, override=over)
    a, b = specs[(0.5, 0.5)], specs[(0.25, 0.25)]
    va, vb = t._paired_verdict(a.name, T_SPEC()), t._paired_verdict(b.name, T_SPEC())
    assert va.passed and vb.passed
    assert va.streak[0].bound.lb > vb.streak[0].bound.lb, "precondition: A leads the newest"
    assert va.streak[-1].bound.lb < vb.streak[-1].bound.lb, "precondition: B leads the oldest"
    calls = _promote_calls(monkeypatch, reg)
    _decide(t, reg)
    assert calls == [(a.name, "shadow_production")]


def test_t_s3_an_unreadable_family_refuses_as_insufficient_never_raises(tmp_path, monkeypatch):
    """T-S3: a registry read that raises (any Exception) is no K: FAMILY_COUNT_UNREADABLE,
    and the decision loop completes."""
    from sibyl.research.tournament import ReasonCode

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()

    def boom(registry: Any) -> Any:
        raise RuntimeError("registry unreachable")

    monkeypatch.setattr(wp, "_family_rows", boom)
    v = t._paired_verdict(spec.name, T_SPEC())
    assert v.code == G.FAMILY_COUNT_UNREADABLE and v.snapshot["k"] is None
    assert _decide(t, reg)[spec.name].reason.code == ReasonCode.FAMILY_COUNT_UNREADABLE


def test_t_m0_no_registry_is_no_k_not_zero(tmp_path, monkeypatch):
    """T-M0: without a registry K is UNKNOWN (None), never 0."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    t.trials_registry = None
    (spec,) = specs.values()
    v = t._paired_verdict(spec.name, T_SPEC())
    assert v.snapshot["k"] is None and "unreadable (None)" in v.detail


def test_t_s4_t_s14_one_registry_read_and_the_familys_own_tag(tmp_path, monkeypatch):
    """T-S4: one verdict reads the registry ONCE (K and the digests from the same read).
    T-S14: the gate is called with the family's own tag, which seeds the resample."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    reads: list[Any] = []
    real_rows = wp._family_rows
    monkeypatch.setattr(wp, "_family_rows", lambda r: (reads.append(r), real_rows(r))[1])
    seen: list[dict[str, Any]] = []
    real_assess = G.assess
    monkeypatch.setattr(
        G, "assess", lambda rounds, **kw: (seen.append(kw), real_assess(rounds, **kw))[1]
    )
    assert t._paired_verdict(spec.name, T_SPEC()).passed
    assert len(reads) == 1
    assert seen[0]["family_tag"] == wp.FAMILY_TAG


def test_t_s18_the_bar_names_its_spec_by_the_whole_digest():
    """T-S18: a bar whose paired_gate text carries a PREFIX of the spec's digest names no
    spec (the latch holds); the whole digest names it."""
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR_V3, paired_gate_spec

    whole = WEATHER_PROMOTION_BAR_V3
    assert paired_gate_spec(whole) == SPEC
    head, digest, rest = whole.paired_gate.split(":", 2)
    for cut in (digest[:8], digest[:-1]):
        bar = dataclasses.replace(whole, paired_gate=f"{head}:{cut}:{rest}")
        assert paired_gate_spec(bar) is None, cut


def test_t_s21_the_base_pred_std_floor_still_binds_under_v3(tmp_path, monkeypatch):
    """T-S21: v3 drops only the base LEAD streak. A challenger with degenerate predictions
    (pred_std below the bar's 0.05) is refused by the base gate before the paired gate."""
    from sibyl.research.tournament import ReasonCode

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()}, pred_std=0.01)
    (spec,) = specs.values()
    calls = _promote_calls(monkeypatch, reg)
    assert _decide(t, reg)[spec.name].reason.code == ReasonCode.PRED_STD_DEGENERATE
    assert calls == []
    wp2, t2, reg2, specs2 = _v3_tour(tmp_path / "control", monkeypatch, {(0.5, 0.5): _good25()})
    (spec2,) = specs2.values()
    assert _decide(t2, reg2)[spec2.name].promoted, "control: pred_std 0.2 promotes"


class _Tour:
    """What record_family_matrix reads from a tournament: the roster, the registry and
    the state (a family matrix per round_at)."""

    def __init__(self, stamps: list[str], matrices: dict[str, Any] | None = None) -> None:
        from types import SimpleNamespace

        self.specs = [SimpleNamespace(predictor=object(), registered_at=s) for s in stamps]
        self.trials_registry = object()
        self.state = SimpleNamespace(family_matrices=dict(matrices or {}), save=lambda p: None)
        self.state_path = None

    def list_challengers(self, active_only: bool = True) -> list[Any]:
        return self.specs


def _matrix_step(
    monkeypatch, tour: _Tour, result: Any, *, window_days: int | None = 7
) -> tuple[str, dict[str, Any]]:
    from sibyl.research import weather_fitness as wf
    from sibyl.research import weather_predictor as wp

    from .test_weather_challenger import _round_script

    seen: dict[str, Any] = {}
    monkeypatch.setattr(wf, "score_family_round", lambda **kw: (seen.update(kw), result)[1])
    monkeypatch.setattr(wp, "family_predictors", lambda reg: {})
    note = _round_script().record_family_matrix(tournament=tour, as_of=AT, window_days=window_days)
    return note, seen


def test_p_r11_p_r17_the_latest_registration_is_the_latest_instant(monkeypatch):
    """P-R11: the roster's latest registration is the latest INSTANT, not the latest
    string: 09:30-04:00 (13:30Z) is later than 13:00+00:00, whose string sorts higher.
    P-R17: the round's window reaches the scorer."""
    tour = _Tour(["2026-09-21T13:00:00+00:00", "2026-09-21T09:30:00-04:00"])
    _, seen = _matrix_step(monkeypatch, tour, "stub: no matrix")
    assert seen["registered_at"] == "2026-09-21T09:30:00-04:00"
    assert seen["window_days"] == 7 and seen["as_of"] == AT


def test_p_r15_p_r16_a_new_matrix_replaces_the_rounds_whole_matrix(monkeypatch):
    """P-R15 / P-R16: the new matrix REPLACES the round's: no row of the old one is kept
    (a digest the new one lacks), even when the new one has fewer events."""
    old = {"events": [[_key(i), 0.5, 5] for i in range(3)],
           "b_ch": {"d": [0.4, 0.4, 0.4], "gone": [0.3, 0.3, 0.3]}}  # fmt: skip
    new = {"events": [[_key(i), 0.5, 5] for i in range(2)], "b_ch": {"d": [0.1, 0.2]}}
    tour = _Tour(["2026-09-21T13:00:00+00:00"], {AT: old})
    note, _ = _matrix_step(monkeypatch, tour, new)
    assert tour.state.family_matrices[AT] == new and note == "1 θ x 2 events"


def test_g_tb_a_round_without_a_matrix_drops_only_its_own(monkeypatch):
    """G-Tb: when the scorer returns no matrix, THIS round's stale one goes and every
    other round's stays."""
    older = "2026-09-28T07:30:00+00:00"
    keep = {"events": [[_key(0), 0.5, 5]], "b_ch": {"d": [0.4]}}
    tour = _Tour(["2026-09-21T13:00:00+00:00"], {AT: {"events": [], "b_ch": {}}, older: keep})
    note, _ = _matrix_step(monkeypatch, tour, "no events")
    assert note == "no matrix: no events"
    assert AT not in tour.state.family_matrices and tour.state.family_matrices[older] == keep


# ── round 2, batch 2: the gate module's survivors outside C1's rewrite ───────────────


def _keyed_week(i: int, keys: list[str], *, at: str | None = None) -> G.RoundInput:
    """A passing round (PASS's gains) on exactly these event keys."""
    events = [[k, 0.5, 0.5 - g, 5] for k, g in zip(keys, PASS, strict=False)]
    rnd = _week(i, None, paired={"events": events})
    return rnd if at is None else G.RoundInput(at, rnd.ic, rnd.paired, rnd.matrix)


@pytest.mark.parametrize("shared", [0, 15], ids=["first-key", "middle-key"])
def test_g_sa_a_round_sharing_any_one_key_of_a_counted_round_is_skipped(shared):
    """G-Sa: G3's union holds EVERY key of every counted round, not the last key only.
    Week 0 shares ONE key (not the last) with week 2, the round counted first."""
    wk2, wk1 = _week(2, PASS, start=0), _week(1, PASS, start=60)
    wk0 = _keyed_week(0, [_key(shared)] + [_key(200 + j) for j in range(29)])
    counted, stop, _, _ = _streak([wk0, wk1, wk2])
    assert [c.round_at for c in counted] == [wk2.round_at, wk1.round_at] and stop is None
    control = _keyed_week(0, [_key(300 + j) for j in range(30)])
    assert len(_streak([control, wk1, wk2])[0]) == 3


def test_g_sc_a_skipped_round_adds_nothing_to_the_union():
    """G-Sc: a passing round skipped for spacing is not evidence, so its events do not
    block an older round that shares them. Newest first: week 2 counts, a round 30 hours
    before it is skipped (not spaced), week 1 shares the skipped round's events and
    counts, and week 0 counts."""
    close_at = (T0 + timedelta(days=14, hours=-30)).isoformat() + "+00:00"
    skipped = _keyed_week(9, [_key(100 + j) for j in range(30)], at=close_at)
    wk1 = _keyed_week(1, [_key(100 + j) for j in range(30)])
    rounds = [_week(0, PASS, start=200), wk1, skipped, _week(2, PASS, start=0)]
    counted, stop, _, _ = _streak(rounds)
    assert close_at not in [c.round_at for c in counted]
    assert len(counted) == 3 and stop is None and wk1.round_at in [c.round_at for c in counted]


@pytest.mark.parametrize(
    ("rounds", "code"),
    [("empty", G.PAIRED_STREAK_INCOMPLETE), ("one-pass", G.PAIRED_STREAK_INCOMPLETE),
     ("too-small", G.ROUND_TOO_SMALL)],
    ids=["empty-history", "single-pass", "round-too-small"],
)  # fmt: skip
def test_g_se_sf_si_no_judgement_is_archived_insufficient_never_fail(rounds, code):
    """G-Se / G-Sf / G-Si: an empty history, a single passing round and a round too small
    to judge render no judgement. Their code is INSUFFICIENT, through the tournament's
    own mapping, never FAIL (the archive serves FAIL rows as "tried and failed")."""
    from sibyl.research.tournament import AutoPromoteDecision, Reason, ReasonCode, WeatherTournament

    rs = {"empty": [], "one-pass": [_week(0, PASS)], "too-small": [_week(0, PASS[:9])]}[rounds]
    v = _assess(rs)
    assert v.code == code and code in G.INSUFFICIENT_CODES
    d = AutoPromoteDecision("c", None, False, Reason(ReasonCode(code)))
    assert WeatherTournament._outcome_for(d) == "INSUFFICIENT"


def test_t2c_every_key_of_the_event_set_moves_the_seed():
    """The seed hashes the WHOLE event set: changing any one key (first, middle or last,
    after sorting) moves it."""
    keys = sorted(_key(i) for i in range(20))
    base = G.bootstrap_seed(FAMILY, AT, keys, SPEC)
    for pos in (0, 10, 19):
        changed = list(keys)
        changed[pos] = _key(500 + pos)
        assert G.bootstrap_seed(FAMILY, AT, changed, SPEC) != base, pos


def test_t_s22_each_streak_rounds_snapshot_hash_is_its_own():
    v = _assess(_good_rounds())
    assert v.passed and len(v.streak) == 3
    hashes = [s["event_set_sha256"] for s in v.snapshot["streak"]]
    assert hashes == [G.event_set_sha256([e.key for e in s.events])[:16] for s in v.streak]
    assert len(set(hashes)) == 3


def test_g_rb_a_paired_entry_of_five_fields_is_malformed():
    ok = [_key(0), 0.5, 0.4, 5]
    assert G.parse_paired({"events": [ok]}) is not None
    assert G.parse_paired({"events": [[*ok, "extra"]]}) is None
    assert G.parse_paired({"events": [ok[:3]]}) is None


def test_g_re_the_evidence_floor_counts_distinct_target_dates_across_the_streak():
    """G-Re: three rounds of 25 events, all on the SAME three target dates: 75 events on
    3 dates, below the floor of 7, however many rounds repeat them."""
    streak = [_sr(_events([0.1] * 25, dates=3, start=25 * i), i) for i in range(3)]
    kept, code, detail = G.evidence_floor(streak, SPEC)
    assert (
        kept is None and code == G.EVIDENCE_FLOOR_UNMET and "75 events on 3 target dates" in detail
    )


# ── round 2, batch 2: the last survivors of the re-run at de147bbe1 ──────────────────


def test_t2d_the_seed_is_the_specs_recipe_exactly():
    """E-8: the seed follows the spec's committed ``seed_rule``, field order included,
    recomputed here from the rule alone, so an archived bound can be re-derived (D6)."""
    import hashlib

    keys = [_key(i) for i in range(20)]
    event_set = hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()
    text = f"{FAMILY}|{AT}|{event_set}|{SPEC.digest()}"
    want = int(hashlib.sha256(text.encode()).hexdigest()[:16], 16)
    assert G.bootstrap_seed(FAMILY, AT, keys, SPEC) == want
    assert (
        SPEC.seed_rule == "sha256(family_tag|round_at|event_set_sha256|spec_digest), first 16 hex"
    )


def test_q3_the_resample_is_the_documented_stream():
    """G-Q3a: ``bootstrap_indices`` draws ``int(random.Random(seed).random() * n)``, row by
    row: pinned against an independent draw, so a re-run of an archived round reproduces
    its resample."""
    seed, n, b = 12345, 7, 5
    rng = random.Random(seed)
    want = [[int(rng.random() * n) for _ in range(n)] for _ in range(b)]
    assert G.bootstrap_indices(seed, n, b).tolist() == want


def test_q4_every_theta_of_a_round_reuses_one_cached_resample():
    """G-Q4: the round's resample is drawn once and reused for every θ (the memo)."""
    G.bootstrap_indices.cache_clear()
    fam = _family(20, seed=3, lift=0.06)
    _bound(fam["d00"], _matrix(fam))
    _bound(fam["d01"], _matrix(fam), digest="d01")
    info = G.bootstrap_indices.cache_info()
    assert (info.misses, info.hits) == (1, 1)


def test_m4_the_max_counts_only_the_live_theta():
    """G-M4: a zero-se θ (the identity) is not in the max, and the count says so."""
    fam = {**_family(20, seed=3, lift=0.06), "identity": [0.0] * 20}
    m = G.parse_matrix(_matrix(fam))
    assert m is not None
    keys = [_key(i) for i in range(20)]
    idx = G.bootstrap_indices(G.bootstrap_seed(FAMILY, AT, keys, SPEC), 20, SPEC.n_boot)
    bounds, _, n_live = G.maxstat_bounds(m, idx, SPEC)
    assert n_live == 12 and bounds["identity"] is None
    assert "over 12 of 13" in _bound(fam["d00"], _matrix(fam), k=13).detail


# ── round 3 (tau's adjudication): the verifier's constructed survivors ──────────────


def test_b_q3_an_infinite_upper_neighbour_at_a_fraction_below_one_half():
    """B-Q3: the real quantile positions (0.05, 0.025, 0.337 of 10,000 replicates) have
    fractions below 0.5, where ``nearest`` would round DOWN to the finite statistic."""
    assert G._quantile(np.array([0.0, 1.0, 2.0, math.inf]), 0.7) == math.inf  # pos 2.1


def test_b_q9_any_infinite_value_takes_the_upper_statistic_even_at_a_finite_bracket():
    """B-Q9: the rule is ANY value infinite, not the bracket: here the bracket (1, 2) is
    finite, one value elsewhere is -inf, and the answer is the upper statistic (2), not
    the linear 1.5."""
    assert G._quantile(np.array([-math.inf, 1.0, 2.0, 3.0]), 0.5) == 2.0
    assert _indep_crit([-math.inf, 1.0, 2.0, 3.0], 0.5) == 2.0, "the reference agrees"


def test_b_s11_a_round_off_constant_replicate_is_scored_by_sign():
    """B-S11: a replicate whose draws are equal up to round-off (se* about 5e-18) is
    degenerate, scored by the sign of its shift, never studentized into a huge finite t."""
    z = G._studentized(np.array([0.3, 0.2]), np.array([5e-18, 5e-18]), 0.2)
    assert z.tolist() == [math.inf, 0.0]


def test_e9_a_plug_in_se_exactly_at_the_tolerance_is_zero_on_the_bonferroni_path(monkeypatch):
    """E-9 (not equivalent, tau's verify): ``se <= tol`` refuses at EQUALITY. The tolerance
    is set to this θ's plug-in se, computed exactly as the module computes it."""
    gains = np.asarray(_gains(20, 0.1, 0.05, 1))
    se = float(gains.std(ddof=1)) / math.sqrt(len(gains))
    idx = G.bootstrap_indices(1, 20, 200)
    assert G.own_bootstrap_t_lb(gains, idx, 0.05) is not None, (
        "control: se is above the default tolerance"
    )
    monkeypatch.setattr(G, "ZERO_SE_TOL", se)
    assert G.own_bootstrap_t_lb(gains, idx, 0.05) is None


def test_g_m3a_a_plug_in_se_exactly_at_the_tolerance_is_not_live(monkeypatch):
    """G-M3a (not equivalent): ``live = se > tol`` excludes a θ at EQUALITY, its se
    computed exactly as maxstat_bounds computes it (the column of the gain matrix)."""
    fam = _family(20, seed=3, lift=0.06)
    m = G.parse_matrix(_matrix(fam))
    assert m is not None
    digests = sorted(m.b_ch)
    base = np.asarray([e[1] for e in m.events], dtype=np.float64)
    gains = base[:, None] - np.asarray([m.b_ch[d] for d in digests], dtype=np.float64).T
    se = gains.std(axis=0, ddof=1) / math.sqrt(20)
    idx = G.bootstrap_indices(1, 20, 200)
    assert G.maxstat_bounds(m, idx, SPEC)[0]["d00"] is not None, "control"
    monkeypatch.setattr(G, "ZERO_SE_TOL", float(se[digests.index("d00")]))
    assert G.maxstat_bounds(m, idx, SPEC)[0]["d00"] is None


def test_g_sb_disjointness_is_against_every_counted_round_at_streak_four():
    """G-Sb (latent at streak 3): at streak_required=4 the fourth candidate repeats the
    events of the FIRST counted round only (not the last two), so it is skipped: 3."""
    rounds = [_week(3, PASS, start=0), _week(2, PASS, start=30), _week(1, PASS, start=60),
              _week(0, PASS, start=0)]  # fmt: skip
    counted, stop, _, _ = G.paired_streak(rounds, digest="d00", k=1, spec=SPEC, family_tag=FAMILY,
                                       streak_required=4, spaced=_spaced)  # fmt: skip
    assert [c.round_at for c in counted] == [r.round_at for r in rounds[:3]] and stop is None


# ── F1: the newest round, as G2 judged it (v1.1.1 M1/M2 read it) ─────────────────────
#
# The D6 snapshot's ``streak`` lists the COUNTED rounds, which all passed. A newest round
# that FAILED its bound, or was too small, left its bound only in the verdict's detail
# string, so an archived FAIL verdict carried no structured record of the round that
# decided it. ADR-026's v1.1.1 M1 ("≥1 θ was judged") and M2 ("K/K coverage on ≥10
# events") read ``judged`` from the Oct 5 round's archived rows.

_JUDGED_KEYS = {
    "round_at", "event_set_sha256", "n_events", "coverage", "method", "passed", "code",
    "mean", "lb", "crit",
}  # fmt: skip


def _keys_of(r: G.RoundInput) -> list[str]:
    return [e[0] for e in r.paired["events"]]


def test_a_failing_newest_round_is_recorded_structured():
    rounds = [_week(0, _good(25), start=0), _week(1, _good(25), start=25),
              _week(2, FAIL[:25], start=50)]  # fmt: skip
    v = _assess(rounds)
    assert v.code == G.PAIRED_LB_BELOW_DELTA and v.snapshot["streak"] == []
    j = v.snapshot["judged"]
    assert set(j) == _JUDGED_KEYS
    assert j["round_at"] == rounds[2].round_at
    assert j["event_set_sha256"] == G.event_set_sha256(_keys_of(rounds[2]))[:16]
    assert j["n_events"] == 25 and j["passed"] is False and j["code"] == G.PAIRED_LB_BELOW_DELTA
    assert j["method"] == "bonferroni" and j["coverage"] == [None, 1] and j["crit"] is None
    assert j["lb"] is not None and j["lb"] < SPEC.delta
    assert j["mean"] == pytest.approx(sum(FAIL[:25]) / 25)


def test_a_passing_newest_round_is_judged_and_matches_its_streak_entry():
    v = _assess(_good_rounds())
    j, newest = v.snapshot["judged"], v.snapshot["streak"][0]
    assert j["passed"] is True and j["code"] is None
    assert {k: j[k] for k in newest} == newest, "the same round, the same record"
    assert j["round_at"] == max(r.round_at for r in _good_rounds())
    assert j["mean"] == pytest.approx(sum(_good(25)) / 25), "mean on a PASSING round too"


def test_judged_is_the_newest_round_even_when_an_older_one_stops_the_walk():
    rounds = [_week(0, FAIL[:25], start=0), _week(1, _good(25), start=25),
              _week(2, _good(25), start=50)]  # fmt: skip
    v = _assess(rounds)
    assert len(v.streak) == 2
    assert v.snapshot["judged"]["round_at"] == rounds[2].round_at
    assert v.snapshot["judged"]["passed"] is True
    # The newest round's own code (None: it passed), never the code that stopped the walk.
    assert v.snapshot["judged"]["code"] is None and v.code != G.PAIRED_GATE_PASS


def test_a_too_small_newest_round_is_judged_without_a_bound():
    rounds = [_week(0, _good(25), start=0), _week(1, _good(25), start=25),
              _week(2, _good(9), start=50)]  # fmt: skip
    v = _assess(rounds)
    j = v.snapshot["judged"]
    assert v.code == G.ROUND_TOO_SMALL
    assert j["code"] == G.ROUND_TOO_SMALL and j["method"] == "none" and j["n_events"] == 9
    assert j["lb"] is None and j["passed"] is False


@pytest.mark.parametrize("newest", ["unscored", "unpaired"])
def test_a_newest_round_g2_never_reached_has_no_judged_record(newest):
    last = (_week(2, _good(25), start=50, ic=None) if newest == "unscored"
            else _week(2, None, paired=None))  # fmt: skip
    v = _assess([_week(0, _good(25), start=0), _week(1, _good(25), start=25), last])
    assert v.snapshot["judged"] is None
    assert v.code in {G.PAIRED_STREAK_INCOMPLETE, G.PAIRED_MISSING}


def test_judged_moves_with_its_round():
    a = _assess(_good_rounds()).snapshot["judged"]
    b = _assess(_good_rounds(start=500)).snapshot["judged"]
    assert a["event_set_sha256"] != b["event_set_sha256"]


def test_the_archived_verdict_carries_the_judged_round(tmp_path, monkeypatch):
    """Through the real archive path: a θ whose NEWEST week fails its family-corrected
    bound is archived with that round's structured record, not only a detail string."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    theta = (0.5, 0.5)
    wp, t, reg, specs = _v3_tour(
        tmp_path, monkeypatch, {theta: _good25()},
        override={(theta, 2): [0.001 * j for j in range(25)]},
    )  # fmt: skip
    (spec,) = specs.values()
    _decide(t, reg)
    snap = next(r for r in rows if r["subject_id"] == spec.name)["reason_detail"]["paired_gate"]
    assert snap["code"] == G.PAIRED_LB_BELOW_DELTA and snap["streak"] == []
    j = snap["judged"]
    newest = max(t.state.family_matrices)
    assert j["round_at"] == newest and j["code"] == G.PAIRED_LB_BELOW_DELTA
    assert j["method"] == "maxstat" and j["coverage"] == [1, 1] and j["n_events"] == 25
    assert j["lb"] < SPEC.delta and j["crit"] is not None and j["passed"] is False


@pytest.mark.parametrize("older", ["unscored", "unpaired"])
def test_an_older_round_that_stops_the_walk_before_g2_keeps_the_newest_judged(older):
    """The walk's early returns (an unscored or unpaired round) still carry the newest
    round's record, when that round is not the newest one."""
    stop = (_week(1, _good(25), start=25, ic=None) if older == "unscored"
            else _week(1, None, paired=None))  # fmt: skip
    rounds = [_week(0, _good(25), start=0), stop, _week(2, _good(25), start=50)]
    v = _assess(rounds)
    assert len(v.streak) == 1 and v.code in {G.PAIRED_STREAK_INCOMPLETE, G.PAIRED_MISSING}
    assert v.snapshot["judged"]["round_at"] == rounds[2].round_at
    assert v.snapshot["judged"]["passed"] is True
    assert v.snapshot["judged"]["code"] is None, "the newest round's code, not the walk's stop"


# ── F1: a non-finite bound never reaches the archive ─────────────────────────────────
#
# A round whose replicates are mostly degenerate (C1 scores them ±inf by sign) has an
# infinite critical value, so its bound is -inf. Before F1 only PASSING rounds reached
# the snapshot, and a passing bound is finite. F1 records the failing newest round too.
# Python's json.dumps writes -Infinity, which PostgreSQL's jsonb rejects ("invalid input
# syntax for type json", measured on PG 16.11). record_verdict then logs a WARNING and
# returns None: the row is lost. The snapshot must be storable: allow_nan=False is PG's
# grammar.

# Nine events share one gain and one differs: a resample draws only the nine with
# probability 0.9**10 ≈ 0.35 > alpha, so the upper quantile of T* is +inf.
DEGENERATE = [0.1] * 9 + [0.0]


def test_the_degenerate_fixture_really_has_a_non_finite_bound():
    """The premise of the two tests below, pinned: this round's bound is -inf."""
    b = _bound(DEGENERATE, None, k=1)
    assert b.method == "bonferroni" and not b.passed and b.lb is not None
    assert math.isinf(b.lb) and b.lb < 0


def test_a_non_finite_bound_is_recorded_as_none_and_the_snapshot_is_storable():
    import json

    rounds = [_week(0, _good(25), start=0), _week(1, _good(25), start=25),
              _week(2, DEGENERATE, start=50)]  # fmt: skip
    v = _assess(rounds)
    j = v.snapshot["judged"]
    assert j["code"] == G.PAIRED_LB_BELOW_DELTA and j["passed"] is False
    assert j["lb"] is None and j["method"] == "bonferroni"
    json.dumps(v.snapshot, allow_nan=False)  # raises on -Infinity: PG's jsonb would too


def test_the_archived_verdict_is_storable_when_the_bound_is_not_finite(tmp_path, monkeypatch):
    """Through the real archive path, on the family matrix (max-stat: crit is +inf too)."""
    import json

    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    theta = (0.5, 0.5)
    wp, t, reg, specs = _v3_tour(
        tmp_path, monkeypatch, {theta: _good25()},
        override={(theta, 2): [0.1] * 24 + [0.0]},
    )  # fmt: skip
    (spec,) = specs.values()
    _decide(t, reg)
    row = next(r for r in rows if r["subject_id"] == spec.name)
    j = row["reason_detail"]["paired_gate"]["judged"]
    assert j["method"] == "maxstat" and j["code"] == G.PAIRED_LB_BELOW_DELTA
    assert j["lb"] is None and j["crit"] is None
    json.dumps(row["reason_detail"], allow_nan=False)


# ── F1 review (2026-09-26): each of these pins a mutant that survived the tests above ──


@pytest.mark.parametrize("with_matrix", [False, True], ids=["bonferroni", "maxstat"])
@pytest.mark.parametrize("newest_gains", [FAIL[:25], _good(25)], ids=["failing", "passing"])
def test_judged_carries_the_bound_g2_computed_for_that_round(with_matrix, newest_gains):
    """The VALUES, not only their presence: judged's lb, crit, mean and size are the bound
    G2 computed for the newest round. A halved lb or a doubled crit survived, because the
    only value checks compared judged with a streak entry built by the same helper."""
    m = _matrix({"d00": newest_gains}, start=50) if with_matrix else None
    rounds = [_week(0, _good(25), start=0), _week(1, _good(25), start=25),
              _week(2, newest_gains, start=50, matrix=m)]  # fmt: skip
    b = _bound(newest_gains, m, k=1, round_at=rounds[2].round_at, start=50)
    j = _assess(rounds).snapshot["judged"]
    assert j["method"] == b.method == ("maxstat" if with_matrix else "bonferroni")
    assert (j["lb"], j["crit"], j["mean"], j["n_events"]) == (b.lb, b.crit, b.mean, b.n_events)
    assert j["passed"] is b.passed and j["code"] == b.code


def test_judged_hashes_the_dated_events_g2_judged_not_the_raw_record():
    """C2: G2 judges only the events with a target date, so judged hashes THAT set. A
    judged built from the raw record survived, because every fixture was dated."""
    base = _week(2, _good(25), start=50)
    undated = [[f"XX:{i}", 0.5, 0.05, 5] for i in range(20)]
    newest = G.RoundInput(
        base.round_at, base.ic, {"baseline_brier": 0.5, "events": base.paired["events"] + undated}
    )
    v = _assess([_week(0, _good(25), start=0), _week(1, _good(25), start=25), newest])
    j = v.snapshot["judged"]
    dated = G.event_set_sha256([e[0] for e in base.paired["events"]])[:16]
    assert j["event_set_sha256"] == dated == v.snapshot["streak"][0]["event_set_sha256"]
    assert j["n_events"] == 25


def test_an_unreadable_k_is_still_judged_it_is_g2_that_refuses():
    """G2 reached the round and refused it for an unreadable K: a judgement, recorded like
    any other. A judged suppressed for FAMILY_COUNT_UNREADABLE survived."""
    v = _assess(_good_rounds(), k=None)
    j = v.snapshot["judged"]
    assert v.code == G.FAMILY_COUNT_UNREADABLE
    assert j["code"] == G.FAMILY_COUNT_UNREADABLE and j["method"] == "none"
    assert j["coverage"] == [None, None] and j["lb"] is None and j["passed"] is False
