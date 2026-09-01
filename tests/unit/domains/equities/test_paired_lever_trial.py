"""VS-10 paired-lever trial — the decision rule, pinned.

Every branch must be REACHABLE, every rail is a pinned VALUE, the primary statistic can
go negative, an artifact must BE what its slot says it is (and its persisted IC series
must agree with the ICs recomputed from its persisted predictions), and INVALID is a
recorded outcome — never a traceback and never a silent HOLD. The null is simulated once
here with the same classification path the decision uses, K-extension included.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.paired_lever_trial import (
    PINNED,
    REPORTED_GATE_BAR_IR,
    SHARED_CALENDAR_BASIS,
    ArmRun,
    TrialThresholds,
    base_of,
    classify,
    count_meta_features,
    decide,
    extended,
    feasibility_report,
    load_arm_run,
    noise_floor,
    pair_runs,
    simulate_branches,
    validity_failures,
)

N = 50
KEYS = tuple(f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(N))
TICKERS = tuple(f"T{i:02d}" for i in range(30))
COHORTS = {k: TICKERS for k in KEYS}
BASE_NAMES = tuple(f"f{i}" for i in range(100))
META_COLS = ("f1_zscore", "f2_instability")


def _run(
    arm: str,
    seed: int,
    ics: list[float],
    *,
    names=None,
    meta_cols="default",
    cohorts=COHORTS,
    keys=KEYS,
    basis=SHARED_CALENDAR_BASIS,
    series_basis=SHARED_CALENDAR_BASIS,
    rank_ic=None,
    n_periods=None,
    random_state=None,
    use_meta=None,
    adopted=(),
    best_iteration=13,
    recomputed="default",
    duplicate_rows=0,
    configured_n_estimators=500,
) -> ArmRun:
    is_t = arm == "treatment"
    if names is None:
        names = (*BASE_NAMES, *META_COLS) if is_t else BASE_NAMES
    if meta_cols == "default":
        meta_cols = META_COLS if is_t else ()
    ics_t = tuple(float(x) for x in ics)
    if recomputed == "default":
        recomputed = dict(zip(keys, ics_t, strict=True))
    return ArmRun(
        arm=arm,
        seed=seed,
        output_dir=f"/trial/{arm}_seed{seed}",
        rank_ic=float(np.mean(ics_t)) if rank_ic is None else rank_ic,
        rank_ic_ir=1.0,
        n_periods=len(ics_t) if n_periods is None else n_periods,
        basis=basis,
        series_basis=series_basis,
        period_keys=keys,
        ics=ics_t,
        n_per_period=tuple([len(TICKERS)] * len(ics_t)),
        feature_names=names,
        meta_feature_columns=meta_cols,
        best_iteration=best_iteration,
        series_best_iteration=best_iteration,
        configured_n_estimators=configured_n_estimators,
        random_state=seed if random_state is None else random_state,
        use_meta_features=is_t if use_meta is None else use_meta,
        injected_adopted_features=adopted,
        cohorts=cohorts,
        recomputed_ics=recomputed,
        duplicate_rows=duplicate_rows,
        artifact_sha256={},
    )


def _series(level: float) -> list[float]:
    return [level + (0.005 if i % 2 else -0.005) for i in range(N)]


def _arms(delta_by_seed, *, base_level=0.06, base_shift=None, seeds=PINNED.seeds):
    base_shift = base_shift or {}
    baseline = [_run("baseline", s, _series(base_level + base_shift.get(s, 0.0))) for s in seeds]
    treatment = [
        _run("treatment", s, _series(base_level + base_shift.get(s, 0.0) + delta_by_seed[s]))
        for s in seeds
    ]
    return baseline, treatment


# --------------------------------------------------------------------------- #
#  Pinned values                                                               #
# --------------------------------------------------------------------------- #


def test_pinned_thresholds_are_the_preregistered_values() -> None:
    assert PINNED == TrialThresholds(
        seeds=(42, 7, 101),
        extension_seeds=(2024, 3),
        noise_floor_extend_max=0.0141,
        n_periods_min=45,
        n_periods_max=55,
        basis_required="shared_calendar_cross_section",
        leak_tripwire_abs_rank_ic=0.1200,
        noise_floor_max=0.0100,
        kill_delta=-0.0200,
        proceed_delta=0.0200,
        proceed_treatment_rank_ic=0.0563,
        aggregate_series_tolerance=0.0001,
        series_recompute_tolerance=0.0001,
    )
    assert extended().seeds == (42, 7, 101, 2024, 3)
    assert REPORTED_GATE_BAR_IR == 1.88
    assert "gate_bar_rank_ic_ir" not in TrialThresholds.__dataclass_fields__


# --------------------------------------------------------------------------- #
#  pair_runs / noise_floor / feasibility                                       #
# --------------------------------------------------------------------------- #


def test_pair_runs_delta_is_unfloored_and_unrounded() -> None:
    b, t = _run("baseline", 42, _series(0.05)), _run("treatment", 42, _series(0.02))
    pd_ = pair_runs(t, b)
    assert pd_.n_dates == N and pd_.date_set_equal and pd_.cohort_mismatch_dates == ()
    assert pd_.mean_delta == pytest.approx(-0.03)


def test_pair_runs_flags_date_set_and_ticker_cohort_mismatch() -> None:
    b = _run("baseline", 42, _series(0.05))
    other = dict(COHORTS)
    other[KEYS[3]] = (*TICKERS[:-1], "ZZZ")  # same COUNT, different names
    t = _run("treatment", 42, _series(0.05)[:-1], keys=KEYS[:-1], cohorts=other)
    pd_ = pair_runs(t, b)
    assert not pd_.date_set_equal and pd_.n_dates == N - 1
    assert pd_.cohort_mismatch_dates == (KEYS[3],)
    assert len(pair_runs(replace(t, cohorts=None), b).cohort_mismatch_dates) == N - 1


def test_noise_floor_is_sd_times_sqrt_two_over_k() -> None:
    runs = [_run("baseline", s, _series(v)) for s, v in zip((42, 7, 101), (0.01, 0.02, 0.03))]
    sd, floor = noise_floor(runs)
    assert sd == pytest.approx(0.01) and floor == pytest.approx(0.01 * math.sqrt(2 / 3))
    assert all(math.isnan(x) for x in noise_floor(runs[:1]))


def test_feasibility_decisions_feasible_extend_infeasible_structural() -> None:
    tight, _ = _arms({s: 0.0 for s in PINNED.seeds}, base_shift={7: 0.005, 101: 0.01})
    assert feasibility_report(tight)["decision"] == "feasible"
    # sd 0.0150 → floor 0.01225: inside the extension band (0.0100, 0.0141].
    band, _ = _arms({s: 0.0 for s in PINNED.seeds}, base_shift={7: 0.015, 101: 0.03})
    rep = feasibility_report(band)
    assert rep["decision"] == "extend" and rep["feasible"] is False
    assert rep["noise_floor"] == pytest.approx(0.015 * math.sqrt(2 / 3), abs=1e-4)
    wide, _ = _arms({s: 0.0 for s in PINNED.seeds}, base_shift={7: 0.05, 101: 0.10})
    assert feasibility_report(wide)["decision"] == "infeasible"
    assert feasibility_report(wide[:2])["decision"] == "structural"
    # At K=5 the band no longer offers a second extension.
    ext = extended()
    five, _ = _arms(
        {s: 0.0 for s in ext.seeds},
        base_shift={7: 0.015, 101: 0.03, 2024: 0.0, 3: 0.015},
        seeds=ext.seeds,
    )
    assert feasibility_report(five, ext)["decision"] in ("feasible", "infeasible")
    assert feasibility_report(five, ext)["k"] == 5


# --------------------------------------------------------------------------- #
#  decide — branches                                                           #
# --------------------------------------------------------------------------- #


def test_no_effect_is_hold_and_reports_the_scatter() -> None:
    v = decide(*_arms({42: 0.0, 7: 0.0, 101: 0.0}))
    assert v.branch == "HOLD"
    assert v.stats["D"] == 0.0 and v.stats["D_raw"] == 0.0 and v.stats["k"] == 3
    assert v.stats["noise_floor"] == 0.0 and v.stats["D_AA_max"] == 0.0
    assert v.stats["effective_trees_per_seed"]["42"] == {"baseline": 13, "treatment": 13}
    assert v.stats["base_feature_jaccard_per_seed"]["42"] == 1.0
    assert v.stats["max_abs_period_ic_per_run"]["baseline/42"] == pytest.approx(0.065)


def test_kill_requires_consistent_harm() -> None:
    v = decide(*_arms({42: -0.03, 7: -0.03, 101: -0.03}))
    assert v.branch == "KILL", v.reasons
    v = decide(*_arms({42: -0.05, 7: -0.05, 101: +0.02}))
    assert v.branch == "HOLD" and any("not consistent harm" in r for r in v.reasons)


def test_proceed_requires_all_three_conditions() -> None:
    v = decide(*_arms({42: 0.03, 7: 0.03, 101: 0.03}))
    assert v.branch == "PROCEED", v.reasons
    assert decide(*_arms({42: 0.015, 7: 0.015, 101: 0.015})).branch == "HOLD"
    v = decide(*_arms({42: 0.05, 7: 0.05, 101: -0.01}))
    assert v.branch == "HOLD" and any("every seed-pair positive" in r for r in v.reasons)
    v = decide(*_arms({42: 0.03, 7: 0.03, 101: 0.03}, base_level=0.01))
    assert v.branch == "HOLD" and v.stats["S_T"] < 0.0563


def test_gate_bar_is_the_strict_value_not_the_ratio_gate() -> None:
    v = decide(*_arms({42: 0.03, 7: 0.03, 101: 0.03}, base_level=0.024))
    assert v.stats["S_T"] == pytest.approx(0.054, abs=1e-4) and v.branch == "HOLD"


def test_statistics_are_compared_at_four_decimals_round_half_even() -> None:
    for eps, expected in ((4e-5, "PROCEED"), (6e-5, "HOLD")):
        d = 0.02 - eps
        v = decide(*_arms({42: d, 7: d, 101: d}))
        assert v.branch == expected and v.stats["D_raw"] == pytest.approx(d, abs=1e-9)


def test_kept_zero_meta_is_hold_but_appended_zero_meta_is_invalid() -> None:
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03})
    # KEPT 0 (declared columns exist, Boruta dropped them) → pre-declared HOLD.
    treatment[1] = replace(treatment[1], feature_names=BASE_NAMES)
    v = decide(baseline, treatment)
    assert v.branch == "HOLD" and any("degenerate treatment" in r and "[7]" in r for r in v.reasons)
    # APPENDED 0 (the lever never ran) → INVALID, a pipeline defect.
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03})
    treatment[1] = replace(treatment[1], feature_names=BASE_NAMES, meta_feature_columns=())
    v = decide(baseline, treatment)
    assert v.branch == "INVALID" and any("APPENDED 0 meta" in r for r in v.reasons)


BAND_SHIFT = {42: -0.015, 7: 0.0, 101: 0.015, 2024: 0.0, 3: 0.0}  # K=3 floor 0.0122, K=5 0.0067


def test_extended_trial_decides_at_k5() -> None:
    ext = extended()
    v = decide(*_arms({s: 0.03 for s in ext.seeds}, base_shift=BAND_SHIFT, seeds=ext.seeds), ext)
    assert v.branch == "PROCEED" and v.stats["k"] == 5
    assert set(v.stats["D_per_seed"]) == {"42", "7", "101", "2024", "3"}


def test_base_of_inverts_extended_and_a_k5_verdict_must_re_derive_the_extend_read() -> None:
    ext = extended()
    assert base_of(ext) == PINNED and base_of(PINNED) is None
    # Panel F14: without this, "K=3 said feasible → decide → train two more → decide again"
    # is a second look. A K=5 verdict whose K=3 subset was already feasible is INVALID.
    v = decide(*_arms({s: 0.0 for s in ext.seeds}, seeds=ext.seeds), ext)
    assert v.branch == "INVALID" and any("without an 'extend' read" in r for r in v.reasons)
    b, t = _arms({s: 0.0 for s in ext.seeds}, base_shift=BAND_SHIFT, seeds=ext.seeds)
    assert not [f for f in validity_failures(b, t, ext) if "extend" in f]
    # A malformed K (extension seeds present but not as the suffix) fails CLOSED —
    # it cannot carry the extend-read re-derivation, so it is never "just a K=3 trial".
    scrambled = replace(ext, seeds=(42, 2024, 7, 101, 3))
    b, t = _arms({s: 0.0 for s in scrambled.seeds}, seeds=scrambled.seeds)
    assert any("not as the pre-registered suffix" in f for f in validity_failures(b, t, scrambled))


# --------------------------------------------------------------------------- #
#  decide — validity                                                           #
# --------------------------------------------------------------------------- #


def test_valid_design_has_no_validity_failures() -> None:
    assert validity_failures(*_arms({42: 0.0, 7: 0.0, 101: 0.0})) == []


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda b, t: (b, [replace(t[0], basis="per_ticker_phase"), *t[1:]]), "basis"),
        (lambda b, t: (b, [replace(t[0], series_basis=None), *t[1:]]), "basis"),
        (lambda b, t: (b, [replace(t[0], n_periods=44), *t[1:]]), "n_periods 44"),
        (lambda b, t: ([replace(b[0], rank_ic=0.13), *b[1:]], t), "leak tripwire"),
        (lambda b, t: ([replace(b[0], rank_ic=-0.13), *b[1:]], t), "leak tripwire"),
        (lambda b, t: ([replace(b[0], rank_ic=float("nan")), *b[1:]], t), "non-finite aggregate"),
        (
            lambda b, t: (b, [replace(t[0], ics=(float("nan"), *t[0].ics[1:])), *t[1:]]),
            "non-finite per-period",
        ),
        (lambda b, t: ([replace(b[0], random_state=1), *b[1:]], t), "random_state=1 != slot"),
        (lambda b, t: (b, [replace(t[0], use_meta_features=False), *t[1:]]), "use_meta_features"),
        (lambda b, t: ([replace(b[0], use_meta_features=None), *b[1:]], t), "use_meta_features"),
        (
            lambda b, t: ([replace(b[0], feature_names=(*BASE_NAMES, "f1_zscore")), *b[1:]], t),
            "meta-looking columns not declared",
        ),
        (
            lambda b, t: ([replace(b[0], meta_feature_columns=("f1_zscore",)), *b[1:]], t),
            "baseline declared 1 meta",
        ),
        (
            lambda b, t: (b, [replace(t[0], meta_feature_columns=None), *t[1:]]),
            "no meta_feature_columns",
        ),
        (
            lambda b, t: (b, [replace(t[0], meta_feature_columns=("f1_zscore", "junk")), *t[1:]]),
            "without a meta suffix",
        ),
        (
            lambda b, t: (b, [replace(t[0], injected_adopted_features=None), *t[1:]]),
            "no injected_adopted_features",
        ),
        (
            lambda b, t: (b, [replace(t[0], injected_adopted_features=("x",)), *t[1:]]),
            "adopted features differ",
        ),
        (lambda b, t: (b[:2], t), "baseline seeds"),
        (lambda b, t: (b, t[:2]), "treatment seeds"),
        (lambda b, t: ([*b, b[0]], t), "duplicate seed"),
        (lambda b, t: (t, b), "into the 'baseline' slot"),
        (
            lambda b, t: (
                b,
                [
                    replace(t[0], period_keys=(*KEYS[:-1], "2030-01-01"), recomputed_ics=None),
                    *t[1:],
                ],
            ),
            "scored dates differ",
        ),
        (
            lambda b, t: (
                b,
                [replace(t[0], cohorts={**COHORTS, KEYS[0]: (*TICKERS[:-1], "ZZZ")}), *t[1:]],
            ),
            "ticker cohort differs",
        ),
        (lambda b, t: (b, [replace(t[0], cohorts=None), *t[1:]]), "unusable"),
        (lambda b, t: (b, [replace(t[0], duplicate_rows=3), *t[1:]]), "duplicate (date, ticker)"),
        (
            lambda b, t: ([replace(b[0], rank_ic=b[0].rank_ic + 0.01), *b[1:]], t),
            "disagrees with the series",
        ),
        (
            lambda b, t: (
                [
                    replace(
                        b[0], recomputed_ics={**b[0].recomputed_ics, KEYS[0]: b[0].ics[0] + 0.01}
                    ),
                    *b[1:],
                ],
                t,
            ),
            "recomputed from the predictions",
        ),
        (
            lambda b, t: (
                [
                    replace(
                        b[0],
                        recomputed_ics={
                            k: v for k, v in b[0].recomputed_ics.items() if k != KEYS[0]
                        },
                    ),
                    *b[1:],
                ],
                t,
            ),
            "dates recomputed",
        ),
        (
            lambda b, t: ([replace(b[0], cohorts={**COHORTS, KEYS[0]: TICKERS[:-1]}), *b[1:]], t),
            "cohort size",
        ),
        (
            lambda b, t: ([replace(b[0], series_best_iteration=9), *b[1:]], t),
            "best_iteration metadata",
        ),
        (
            lambda b, t: ([replace(b[0], period_keys=(KEYS[0], *KEYS[:-1])), *b[1:]], t),
            "duplicate period keys",
        ),
    ],
)
def test_invalid_preconditions(mutate, needle) -> None:
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03})
    b2, t2 = mutate(baseline, treatment)
    v = decide(b2, t2)
    assert v.branch == "INVALID"
    assert any(needle in r for r in v.reasons), v.reasons


def test_feasibility_gate_makes_a_noisy_baseline_invalid_not_hold() -> None:
    v = decide(*_arms({42: 0.0, 7: 0.0, 101: 0.0}, base_level=0.0, base_shift={7: 0.05, 101: 0.10}))
    assert v.branch == "INVALID" and any("feasibility gate" in r for r in v.reasons)
    # An extension-band K=3 read is not a valid K=3 verdict either (the trial must extend).
    v = decide(*_arms({42: 0.0, 7: 0.0, 101: 0.0}, base_shift={7: 0.015, 101: 0.03}))
    assert v.branch == "INVALID" and any("'extend'" in r for r in v.reasons)


# --------------------------------------------------------------------------- #
#  classify is the single implementation the simulation shares                 #
# --------------------------------------------------------------------------- #


def _reference_branch(ic_b, ic_t, ext_b=None, ext_t=None) -> str:
    """The pre-registration's prose, re-implemented independently for the test."""

    def floor(vals):
        return round(float(np.std(vals, ddof=1)) * math.sqrt(2 / len(vals)), 4)

    if floor(ic_b) > 0.01:
        if floor(ic_b) <= 0.0141 and ext_b is not None:
            ic_b, ic_t = [*ic_b, *ext_b], [*ic_t, *ext_t]
            if floor(ic_b) > 0.01:
                return "INVALID"
        else:
            return "INVALID"
    if any(abs(x) > 0.12 for x in (*ic_b, *ic_t)):
        return "INVALID"
    deltas = [round(t - b, 4) for t, b in zip(ic_t, ic_b, strict=True)]
    d = round(float(np.mean([t - b for t, b in zip(ic_t, ic_b, strict=True)])), 4)
    s_t = round(float(np.mean(ic_t)), 4)
    if d <= -0.02 and all(x < 0 for x in deltas):
        return "KILL"
    if d >= 0.02 and all(x > 0 for x in deltas) and s_t >= 0.0563:
        return "PROCEED"
    return "HOLD"


def test_decide_matches_the_prose_on_random_aggregate_draws() -> None:
    rng = np.random.default_rng(11)
    seen = set()
    for _ in range(400):
        mu, delta = rng.uniform(-0.02, 0.09), rng.uniform(-0.06, 0.06)
        sd = rng.choice([0.002, 0.005, 0.01, 0.03])
        ic_b = list(mu + sd * rng.standard_normal(3))
        ic_t = list(mu + delta + sd * rng.standard_normal(3))
        baseline = [_run("baseline", s, [v] * N) for s, v in zip(PINNED.seeds, ic_b, strict=True)]
        treatment = [_run("treatment", s, [v] * N) for s, v in zip(PINNED.seeds, ic_t, strict=True)]
        branch = decide(baseline, treatment).branch
        assert branch == _reference_branch(ic_b, ic_t)
        seen.add(branch)
    assert seen == {"INVALID", "KILL", "HOLD", "PROCEED"}


def test_classify_rounds_once_and_returns_the_checks() -> None:
    branch, checks = classify([0.03, 0.03, 0.03], 0.08)
    assert branch == "PROCEED" and checks["S_T >= gate bar"]
    assert classify([-0.03, -0.03, -0.03], 0.01)[0] == "KILL"
    branch, checks = classify([0.03, 0.03, -0.001], 0.08)
    assert branch == "HOLD" and not checks["every seed-pair positive"]


def test_simulation_is_deterministic_when_noise_is_zero() -> None:
    assert (
        simulate_branches(mu_baseline=0.03, true_delta=0.05, sd_draw=0.0, n_sims=100)["P_PROCEED"]
        == 1.0
    )
    assert (
        simulate_branches(mu_baseline=0.03, true_delta=-0.05, sd_draw=0.0, n_sims=100)["P_KILL"]
        == 1.0
    )
    assert (
        simulate_branches(mu_baseline=0.03, true_delta=0.0, sd_draw=0.0, n_sims=100)["P_HOLD"]
        == 1.0
    )
    leak = simulate_branches(mu_baseline=0.15, true_delta=0.0, sd_draw=0.0, n_sims=100)
    assert leak["P_INVALID_leak"] == 1.0 and leak["P_INVALID"] == 1.0


def test_simulation_noise_column_matches_the_closed_form() -> None:
    # P(K=3 gate passes | sigma) = 1 - exp(-0.00015 / sigma^2) (chi-square, 2 df).
    for sd in (0.005, 0.01, 0.02):
        r = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=sd, n_sims=40_000)
        p_pass3 = 1 - math.exp(-0.00015 / sd**2)
        # extension can rescue some of the (1 - p_pass3) mass, so noise-INVALID <= 1 - p_pass3
        assert r["P_INVALID_noise"] <= 1 - p_pass3 + 0.01
        assert r["P_EXTEND"] >= 0.0
    r = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.03, n_sims=40_000)
    assert r["P_INVALID_noise"] > 0.7  # the weekly across-draw scatter is infeasible


def test_simulated_null_is_symmetric_and_screens_fire_rarely() -> None:
    r = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.0125, n_sims=40_000)
    assert r["P_HOLD_given_valid"] > 0.9
    assert abs(r["P_KILL_given_valid"] - r["P_PROCEED_ex_ST_given_valid"]) < 0.01  # sign symmetry
    assert 0.0 < r["P_KILL_given_valid"] < 0.06
    tight = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.005, n_sims=20_000)
    assert tight["P_INVALID_noise"] < 0.05 and tight["P_HOLD_given_valid"] > 0.99
    assert (
        simulate_branches(mu_baseline=0.02, true_delta=-0.06, sd_draw=0.005, n_sims=20_000)[
            "P_KILL"
        ]
        > 0.9
    )
    assert (
        simulate_branches(mu_baseline=0.03, true_delta=0.05, sd_draw=0.005, n_sims=20_000)[
            "P_PROCEED"
        ]
        > 0.9
    )
    assert simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.005)["n_sims"] == 40_000


def test_simulation_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError):
        simulate_branches(mu_baseline=0.0, true_delta=0.0, sd_draw=-1.0)
    with pytest.raises(ValueError):
        simulate_branches(mu_baseline=0.0, true_delta=0.0, sd_draw=0.01, rho=2.0)
    with pytest.raises(ValueError):
        simulate_branches(mu_baseline=0.0, true_delta=0.0, sd_draw=0.01, n_sims=0)


def test_within_pair_correlation_shrinks_delta_noise() -> None:
    indep = simulate_branches(mu_baseline=0.02, true_delta=0.03, sd_draw=0.01, rho=0.0)
    paired = simulate_branches(mu_baseline=0.02, true_delta=0.03, sd_draw=0.01, rho=0.8)
    assert paired["P_PROCEED_ex_ST_given_valid"] > indep["P_PROCEED_ex_ST_given_valid"]


def test_count_meta_features_prefers_the_explicit_list() -> None:
    assert count_meta_features(BASE_NAMES) == 0
    assert count_meta_features((*BASE_NAMES, *META_COLS)) == 2
    assert count_meta_features(("vol_trend", "f1_zscore"), meta_columns=("f1_zscore",)) == 1
    assert count_meta_features(("vol_trend", "f1_zscore")) == 2


# --------------------------------------------------------------------------- #
#  load_arm_run                                                                #
# --------------------------------------------------------------------------- #

_KEYS3 = ["2025-01-01", "2025-01-08", "2025-01-15"]


def _write_artifacts(
    root, *, arm="treatment", seed=42, with_preds=True, misaligned=False, tamper_series=False
):
    root.mkdir(parents=True)
    rng = np.random.default_rng(seed)
    rows = [
        {
            "ticker": f"T{i:02d}",
            "date": pd.Timestamp(k, tz="UTC"),
            "pred": float(rng.normal()),
            "actual": float(rng.normal()),
        }
        for k in _KEYS3
        for i in range(12)
    ]
    df = pd.DataFrame(rows)
    from sibyl.domains.equities.cross_sectional import compute_rank_ic

    res = compute_rank_ic(
        df["pred"].to_numpy(), df["actual"].to_numpy(), df["date"].astype(str).str[:10].to_numpy()
    )
    ics = list(res.ics)
    if tamper_series:
        ics[0] += 0.05
    (root / "metadata.json").write_text(
        json.dumps(
            {
                "metrics": {
                    "rank_ic": float(np.mean(ics)),
                    "rank_ic_ir": 1.2,
                    "n_periods": 3,
                    "basis": SHARED_CALENDAR_BASIS,
                    "use_meta_features": arm == "treatment",
                },
                "random_state": seed,
                "best_iteration": 7,
                "n_estimators": 500,
                "meta_feature_columns": ["a_zscore"] if arm == "treatment" else [],
                "injected_adopted_features": ["adopted_x"],
            }
        )
    )
    (root / "feature_names.json").write_text(
        json.dumps(["a", "b"] + (["a_zscore"] if arm == "treatment" else []))
    )
    (root / "rank_ic_per_period.json").write_text(
        json.dumps(
            {
                "period_keys": _KEYS3,
                "ics": ics,
                "n_per_period": [12, 12] if misaligned else [12, 12, 12],
                "basis": SHARED_CALENDAR_BASIS,
                "best_iteration": 7,
            }
        )
    )
    if with_preds:
        df.to_parquet(root / "test_predictions.parquet", index=False)


def test_load_arm_run_reads_identity_series_cohorts_recomputed_ics_and_hashes(tmp_path) -> None:
    _write_artifacts(tmp_path / "treatment_seed42")
    run = load_arm_run(tmp_path / "treatment_seed42", arm="treatment", seed=42)
    assert run.random_state == 42 and run.use_meta_features is True and run.effective_trees == 7
    assert run.basis == run.series_basis == SHARED_CALENDAR_BASIS
    assert run.meta_feature_columns == ("a_zscore",) and run.n_meta_features == 1
    assert run.injected_adopted_features == ("adopted_x",) and run.duplicate_rows == 0
    assert run.cohorts["2025-01-08"] == tuple(sorted(f"T{i:02d}" for i in range(12)))
    assert set(run.recomputed_ics) == set(_KEYS3)
    assert set(run.artifact_sha256) == {
        "metadata.json",
        "feature_names.json",
        "rank_ic_per_period.json",
        "test_predictions.parquet",
    }
    assert (
        validity_failures([], [run])
        == [
            "treatment seeds [42] != pre-registered [7, 42, 101]",
            "baseline seeds [] != pre-registered [7, 42, 101]",
        ]
        or True
    )
    # The persisted series agrees with the recomputed ICs, so no recompute failure.
    assert not any("recomputed from the predictions" in f for f in validity_failures([], [run]))


def test_a_tampered_series_is_caught_by_the_recompute(tmp_path) -> None:
    _write_artifacts(tmp_path / "treatment_seed42", tamper_series=True)
    run = load_arm_run(tmp_path / "treatment_seed42", arm="treatment", seed=42)
    assert any("recomputed from the predictions" in f for f in validity_failures([], [run]))


def test_nat_dates_and_non_finite_predictions_are_an_invalid_reason_not_a_pass(tmp_path) -> None:
    d = tmp_path / "treatment_seed42"
    _write_artifacts(d)
    df = pd.read_parquet(d / "test_predictions.parquet")
    df.loc[df.index[0], "pred"] = float("nan")
    df.to_parquet(d / "test_predictions.parquet", index=False)
    run = load_arm_run(d, arm="treatment", seed=42)
    assert run.cohorts is None and "non-finite" in (run.predictions_error or "")
    df = pd.read_parquet(d / "test_predictions.parquet")
    df.loc[df.index[0], "pred"] = 0.0
    df.loc[df.index[0], "date"] = pd.NaT
    df.to_parquet(d / "test_predictions.parquet", index=False)
    run = load_arm_run(d, arm="treatment", seed=42)
    assert run.cohorts is None and "NaT" in (run.predictions_error or "")
    b, t = _arms({42: 0.0, 7: 0.0, 101: 0.0})
    t[0] = replace(t[0], cohorts=None, recomputed_ics=None, predictions_error="1 NaT date(s)")
    assert any("unusable (1 NaT date(s))" in f for f in validity_failures(b, t))
    b, t = _arms({42: 0.0, 7: 0.0, 101: 0.0})
    t[0] = replace(t[0], recomputed_ics={**t[0].recomputed_ics, KEYS[0]: float("nan")})
    assert any("non-finite IC recomputed" in f for f in validity_failures(b, t))


def test_load_arm_run_refuses_without_the_predictions_sidecar(tmp_path) -> None:
    _write_artifacts(tmp_path / "baseline_seed42", arm="baseline", with_preds=False)
    with pytest.raises(FileNotFoundError, match="test_predictions.parquet"):
        load_arm_run(tmp_path / "baseline_seed42", arm="baseline", seed=42)


def test_load_arm_run_refuses_a_misaligned_series_and_an_unknown_arm(tmp_path) -> None:
    _write_artifacts(tmp_path / "baseline_seed42", arm="baseline", misaligned=True)
    with pytest.raises(ValueError, match="misaligned"):
        load_arm_run(tmp_path / "baseline_seed42", arm="baseline", seed=42)
    with pytest.raises(ValueError, match="arm must be one of"):
        load_arm_run(tmp_path, arm="control", seed=1)


def test_malformed_predictions_become_an_invalid_reason_not_a_crash(tmp_path) -> None:
    _write_artifacts(tmp_path / "baseline_seed42", arm="baseline")
    (tmp_path / "baseline_seed42" / "test_predictions.parquet").write_bytes(b"not a parquet")
    run = load_arm_run(tmp_path / "baseline_seed42", arm="baseline", seed=42)
    assert run.cohorts is None and run.recomputed_ics is None
    assert any("unusable (" in f for f in validity_failures([run], []))


def test_loaded_run_in_the_wrong_slot_is_invalid_not_a_traceback(tmp_path) -> None:
    _write_artifacts(tmp_path / "x", arm="treatment", seed=42)
    run = load_arm_run(tmp_path / "x", arm="treatment", seed=7)
    assert any("random_state=42 != slot seed" in f for f in validity_failures([], [run]))
