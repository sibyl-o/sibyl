"""VS-10 paired-lever trial — the decision rule, pinned.

Every branch must be REACHABLE (a rule whose KILL can never fire is not a rule — the
floored-statistic lesson), every rail is a pinned VALUE, the primary statistic must be
able to go negative, an artifact must BE what its slot says it is, and INVALID is a
recorded outcome — never a traceback and never a silent HOLD. The null is simulated once
here with the same classification path the decision uses.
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
    classify,
    count_meta_features,
    decide,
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
    names: tuple[str, ...] | None = None,
    meta_cols: tuple[str, ...] | None = None,
    cohorts: dict | None = COHORTS,
    keys: tuple[str, ...] = KEYS,
    basis: str | None = SHARED_CALENDAR_BASIS,
    series_basis: str | None = SHARED_CALENDAR_BASIS,
    rank_ic: float | None = None,
    rank_ic_ir: float = 1.0,
    n_periods: int | None = None,
    random_state: int | None = None,
    use_meta: bool | None = None,
    adopted: tuple[str, ...] = (),
    best_iteration: int | None = 13,
) -> ArmRun:
    is_t = arm == "treatment"
    if names is None:
        names = (*BASE_NAMES, *META_COLS) if is_t else BASE_NAMES
    if meta_cols is None:
        meta_cols = META_COLS if is_t else ()
    ics_t = tuple(float(x) for x in ics)
    return ArmRun(
        arm=arm,
        seed=seed,
        output_dir=f"/trial/{arm}_seed{seed}",
        rank_ic=float(np.mean(ics_t)) if rank_ic is None else rank_ic,
        rank_ic_ir=rank_ic_ir,
        n_periods=len(ics_t) if n_periods is None else n_periods,
        basis=basis,
        series_basis=series_basis,
        period_keys=keys,
        ics=ics_t,
        n_per_period=tuple([len(TICKERS)] * len(ics_t)),
        feature_names=names,
        meta_feature_columns=meta_cols,
        best_iteration=best_iteration,
        random_state=seed if random_state is None else random_state,
        use_meta_features=is_t if use_meta is None else use_meta,
        injected_adopted_features=adopted,
        cohorts=cohorts,
        artifact_sha256={},
    )


def _series(level: float) -> list[float]:
    # A deterministic wiggle around `level` so per-date deltas are not all identical.
    return [level + (0.005 if i % 2 else -0.005) for i in range(N)]


def _arms(
    delta_by_seed: dict[int, float],
    *,
    base_level: float = 0.06,
    base_shift: dict | None = None,
):
    base_shift = base_shift or {}
    baseline = [
        _run("baseline", s, _series(base_level + base_shift.get(s, 0.0))) for s in PINNED.seeds
    ]
    treatment = [
        _run("treatment", s, _series(base_level + base_shift.get(s, 0.0) + delta_by_seed[s]))
        for s in PINNED.seeds
    ]
    return baseline, treatment


# --------------------------------------------------------------------------- #
#  Pinned values                                                               #
# --------------------------------------------------------------------------- #


def test_pinned_thresholds_are_the_preregistered_values() -> None:
    assert PINNED == TrialThresholds(
        seeds=(42, 7, 101),
        n_periods_min=45,
        n_periods_max=55,
        basis_required="shared_calendar_cross_section",
        leak_tripwire_abs_rank_ic=0.1200,
        noise_floor_max=0.0100,
        kill_delta=-0.0200,
        proceed_delta=0.0200,
        proceed_treatment_rank_ic=0.0563,
        aggregate_series_tolerance=0.0001,
    )
    assert REPORTED_GATE_BAR_IR == 1.88
    assert "gate_bar_rank_ic_ir" not in TrialThresholds.__dataclass_fields__


# --------------------------------------------------------------------------- #
#  pair_runs / noise_floor                                                     #
# --------------------------------------------------------------------------- #


def test_pair_runs_delta_is_unfloored_and_unrounded() -> None:
    b = _run("baseline", 42, _series(0.05))
    t = _run("treatment", 42, _series(0.02))
    pd_ = pair_runs(t, b)
    assert pd_.n_dates == N and pd_.date_set_equal and pd_.cohort_mismatch_dates == ()
    assert pd_.mean_delta == pytest.approx(-0.03)


def test_pair_runs_flags_date_set_and_ticker_cohort_mismatch() -> None:
    b = _run("baseline", 42, _series(0.05))
    other = dict(COHORTS)
    other[KEYS[3]] = (*TICKERS[:-1], "ZZZ")  # same COUNT, different names
    t = _run("treatment", 42, _series(0.05)[:-1], keys=KEYS[:-1], cohorts=other)
    pd_ = pair_runs(t, b)
    assert not pd_.date_set_equal
    assert pd_.n_dates == N - 1
    assert pd_.cohort_mismatch_dates == (KEYS[3],)
    # A run without cohorts cannot vouch for pairing on any date.
    assert len(pair_runs(replace(t, cohorts=None), b).cohort_mismatch_dates) == N - 1


def test_noise_floor_is_sd_times_sqrt_two_over_k() -> None:
    runs = [_run("baseline", s, _series(v)) for s, v in zip((42, 7, 101), (0.01, 0.02, 0.03))]
    sd, floor = noise_floor(runs)
    assert sd == pytest.approx(0.01)
    assert floor == pytest.approx(0.01 * math.sqrt(2 / 3))
    assert all(math.isnan(x) for x in noise_floor(runs[:1]))


# --------------------------------------------------------------------------- #
#  decide — branches                                                           #
# --------------------------------------------------------------------------- #


def test_no_effect_is_hold_with_zero_delta_and_reports_the_aa_scatter() -> None:
    baseline, treatment = _arms({42: 0.0, 7: 0.0, 101: 0.0})
    v = decide(baseline, treatment)
    assert v.branch == "HOLD"
    assert v.stats["D"] == 0.0 and v.stats["D_raw"] == 0.0
    assert v.stats["noise_floor"] == 0.0 and v.stats["D_AA_max"] == 0.0
    assert set(v.stats["D_per_seed"]) == {"42", "7", "101"}
    assert v.stats["best_iteration_per_seed"]["42"] == {"baseline": 13, "treatment": 13}
    assert v.stats["base_feature_jaccard_per_seed"]["42"] == 1.0


def test_kill_requires_consistent_harm() -> None:
    baseline, treatment = _arms({42: -0.03, 7: -0.03, 101: -0.03})
    v = decide(baseline, treatment)
    assert v.branch == "KILL", v.reasons
    assert v.stats["D"] == pytest.approx(-0.03)
    # One seed-pair positive → not consistent → HOLD, and the reason says why.
    baseline, treatment = _arms({42: -0.05, 7: -0.05, 101: +0.02})
    v = decide(baseline, treatment)
    assert v.branch == "HOLD"
    assert any("not consistent harm" in r for r in v.reasons)


def test_proceed_requires_all_three_conditions() -> None:
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03})
    v = decide(baseline, treatment)
    assert v.branch == "PROCEED", v.reasons
    assert v.stats["S_T"] >= 0.0563
    # (a) D below the rail → HOLD
    assert decide(*_arms({42: 0.015, 7: 0.015, 101: 0.015})).branch == "HOLD"
    # (b) one pair negative → HOLD even though D=+0.03 and S_T clears the bar
    v = decide(*_arms({42: 0.05, 7: 0.05, 101: -0.01}))
    assert v.branch == "HOLD" and any("every seed-pair positive" in r for r in v.reasons)
    # (c) treatment below the frozen bar → HOLD even with a clean +0.03
    v = decide(*_arms({42: 0.03, 7: 0.03, 101: 0.03}, base_level=0.01))
    assert v.branch == "HOLD" and v.stats["S_T"] < 0.0563
    assert any("gate bar" in r for r in v.reasons)


def test_gate_bar_is_the_strict_value_not_the_ratio_gate() -> None:
    # S_T = 0.0540 clears equities_gate's 0.95×0.0563 = 0.0535 but NOT this bar.
    v = decide(*_arms({42: 0.03, 7: 0.03, 101: 0.03}, base_level=0.024))
    assert v.stats["S_T"] == pytest.approx(0.054, abs=1e-4)
    assert v.branch == "HOLD"


def test_statistics_are_compared_at_four_decimals_round_half_even() -> None:
    for eps, expected in ((4e-5, "PROCEED"), (6e-5, "HOLD")):
        d = 0.02 - eps
        v = decide(*_arms({42: d, 7: d, 101: d}))
        assert v.branch == expected
        assert v.stats["D_raw"] == pytest.approx(d, abs=1e-9)  # unrounded is published


def test_degenerate_treatment_without_meta_columns_is_hold_not_a_verdict() -> None:
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03})
    treatment[1] = replace(treatment[1], feature_names=BASE_NAMES, meta_feature_columns=())
    v = decide(baseline, treatment)
    assert v.branch == "HOLD"
    assert any("degenerate treatment" in r and "[7]" in r for r in v.reasons)
    assert v.stats["n_meta_kept_per_treatment_seed"]["7"] == 0


# --------------------------------------------------------------------------- #
#  decide — validity (INVALID is recorded, never raised, never a silent HOLD)  #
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
            "baseline carries 1 meta",
        ),
        (lambda b, t: (b[:2], t), "baseline seeds"),
        (lambda b, t: (b, t[:2]), "treatment seeds"),
        (lambda b, t: ([*b, b[0]], t), "duplicate seed"),
        (lambda b, t: (t, b), "into the 'baseline' slot"),
        (
            lambda b, t: (b, [replace(t[0], period_keys=(*KEYS[:-1], "2030-01-01")), *t[1:]]),
            "scored dates differ",
        ),
        (
            lambda b, t: (
                b,
                [replace(t[0], cohorts={**COHORTS, KEYS[0]: (*TICKERS[:-1], "ZZZ")}), *t[1:]],
            ),
            "ticker cohort differs",
        ),
        (lambda b, t: (b, [replace(t[0], cohorts=None), *t[1:]]), "no per-date cohorts"),
        (lambda b, t: (b, [replace(t[0], injected_adopted_features=("x",)), *t[1:]]), "adopted"),
        (lambda b, t: ([replace(b[0], rank_ic=b[0].rank_ic + 0.01), *b[1:]], t), "disagrees"),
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
    # Baseline seeds at 0.00 / 0.05 / 0.10 → sd 0.05 → floor 0.041 > 0.01.
    baseline, treatment = _arms(
        {42: 0.0, 7: 0.0, 101: 0.0}, base_level=0.0, base_shift={42: 0.0, 7: 0.05, 101: 0.10}
    )
    v = decide(baseline, treatment)
    assert v.branch == "INVALID"
    assert any("noise floor" in r for r in v.reasons)
    rep = feasibility_report(baseline)
    assert rep["feasible"] is False
    assert rep["noise_floor"] == pytest.approx(0.05 * math.sqrt(2 / 3), abs=1e-4)
    assert set(rep["D_AA_pairs"]) == {"7-42", "7-101", "42-101"}


def test_feasibility_report_passes_a_tight_baseline() -> None:
    baseline, _ = _arms({42: 0.0, 7: 0.0, 101: 0.0}, base_shift={42: 0.0, 7: 0.005, 101: 0.01})
    rep = feasibility_report(baseline)
    assert rep["feasible"] is True
    assert rep["noise_floor"] <= PINNED.noise_floor_max
    assert rep["best_iteration"] == {"7": 13, "42": 13, "101": 13}


# --------------------------------------------------------------------------- #
#  classify is the single implementation the simulation shares                 #
# --------------------------------------------------------------------------- #


def _reference_branch(ic_b: list[float], ic_t: list[float]) -> str:
    """The pre-registration's prose, re-implemented independently for the test."""
    k = len(ic_b)
    floor = float(np.std(ic_b, ddof=1)) * math.sqrt(2 / k)
    if round(floor, 4) > 0.01 or any(abs(x) > 0.12 for x in (*ic_b, *ic_t)):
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
        mu = rng.uniform(-0.02, 0.09)
        delta = rng.uniform(-0.06, 0.06)
        sd = rng.choice([0.002, 0.005, 0.01, 0.03])
        ic_b = list(mu + sd * rng.standard_normal(3))
        ic_t = list(mu + delta + sd * rng.standard_normal(3))
        baseline = [_run("baseline", s, [v] * N) for s, v in zip(PINNED.seeds, ic_b, strict=True)]
        treatment = [_run("treatment", s, [v] * N) for s, v in zip(PINNED.seeds, ic_t, strict=True)]
        branch = decide(baseline, treatment).branch
        assert branch == _reference_branch(ic_b, ic_t)
        seen.add(branch)
    assert seen == {"INVALID", "KILL", "HOLD", "PROCEED"}  # every branch reachable


def test_classify_rounds_once_and_returns_the_checks() -> None:
    branch, checks = classify([0.0300, 0.0300, 0.0300], 0.08)
    assert branch == "PROCEED" and checks["S_T >= gate bar"]
    branch, _ = classify([-0.03, -0.03, -0.03], 0.01)
    assert branch == "KILL"
    branch, checks = classify([0.03, 0.03, -0.001], 0.08)
    assert branch == "HOLD" and not checks["every seed-pair positive"]


def test_simulation_is_deterministic_when_noise_is_zero() -> None:
    hi = simulate_branches(mu_baseline=0.03, true_delta=0.05, sd_draw=0.0, n_sims=100)
    assert hi["P_PROCEED"] == 1.0
    lo = simulate_branches(mu_baseline=0.03, true_delta=-0.05, sd_draw=0.0, n_sims=100)
    assert lo["P_KILL"] == 1.0
    flat = simulate_branches(mu_baseline=0.03, true_delta=0.0, sd_draw=0.0, n_sims=100)
    assert flat["P_HOLD"] == 1.0
    leak = simulate_branches(mu_baseline=0.15, true_delta=0.0, sd_draw=0.0, n_sims=100)
    assert leak["P_INVALID_leak"] == 1.0 and leak["P_INVALID"] == 1.0


def test_simulated_null_screens_fire_rarely_and_infeasible_noise_is_invalid() -> None:
    tight = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.005, n_sims=20_000)
    assert tight["P_INVALID_noise"] < 0.05 and tight["P_HOLD_given_valid"] > 0.99
    edge = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.0125, n_sims=20_000)
    assert 0.2 < edge["P_INVALID_noise"] < 0.6
    assert edge["P_HOLD_given_valid"] > 0.9
    assert 0.0 < edge["P_KILL_given_valid"] < 0.06
    assert 0.0 < edge["P_PROCEED_ex_ST_given_valid"] < 0.06
    noisy = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.03, n_sims=20_000)
    assert noisy["P_INVALID_noise"] > 0.5  # the weekly across-draw scatter is infeasible
    harm = simulate_branches(mu_baseline=0.02, true_delta=-0.06, sd_draw=0.005, n_sims=20_000)
    assert harm["P_KILL"] > 0.9
    gain = simulate_branches(mu_baseline=0.03, true_delta=0.05, sd_draw=0.005, n_sims=20_000)
    assert gain["P_PROCEED"] > 0.9
    assert simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.005)["n_sims"] == 40_000


def test_within_pair_correlation_shrinks_delta_noise() -> None:
    indep = simulate_branches(mu_baseline=0.02, true_delta=0.03, sd_draw=0.01, rho=0.0)
    paired = simulate_branches(mu_baseline=0.02, true_delta=0.03, sd_draw=0.01, rho=0.8)
    assert paired["P_PROCEED_ex_ST_given_valid"] > indep["P_PROCEED_ex_ST_given_valid"]


def test_count_meta_features_prefers_the_explicit_list() -> None:
    assert count_meta_features(BASE_NAMES) == 0
    assert count_meta_features((*BASE_NAMES, *META_COLS)) == 2
    # A base column that happens to end in a suffix is NOT meta when the list is known.
    assert count_meta_features(("vol_trend", "f1_zscore"), meta_columns=("f1_zscore",)) == 1
    assert count_meta_features(("vol_trend", "f1_zscore")) == 2  # suffix fallback


# --------------------------------------------------------------------------- #
#  load_arm_run                                                                #
# --------------------------------------------------------------------------- #


def _write_artifacts(
    root,
    *,
    arm: str = "treatment",
    seed: int = 42,
    with_preds: bool = True,
    misaligned: bool = False,
) -> None:
    root.mkdir(parents=True)
    keys = ["2025-01-01", "2025-01-08", "2025-01-15"]
    (root / "metadata.json").write_text(
        json.dumps(
            {
                "metrics": {
                    "rank_ic": 0.05,
                    "rank_ic_ir": 1.2,
                    "n_periods": 3,
                    "basis": SHARED_CALENDAR_BASIS,
                    "use_meta_features": arm == "treatment",
                },
                "random_state": seed,
                "best_iteration": 7,
                "meta_feature_columns": ["a_zscore"] if arm == "treatment" else [],
                "injected_adopted_features": ["adopted_x"],
            }
        )
    )
    names = ["a", "b"] + (["a_zscore"] if arm == "treatment" else [])
    (root / "feature_names.json").write_text(json.dumps(names))
    (root / "rank_ic_per_period.json").write_text(
        json.dumps(
            {
                "period_keys": keys,
                "ics": [0.04, 0.05, 0.06],
                "n_per_period": [12, 12] if misaligned else [12, 12, 11],
                "basis": SHARED_CALENDAR_BASIS,
                "best_iteration": 7,
            }
        )
    )
    if with_preds:
        rows = [
            {"ticker": f"T{i}", "date": pd.Timestamp(k, tz="UTC"), "pred": 0.1, "actual": 0.2}
            for k in keys
            for i in range(12)
        ]
        pd.DataFrame(rows).to_parquet(root / "test_predictions.parquet", index=False)


def test_load_arm_run_reads_identity_series_cohorts_and_hashes(tmp_path) -> None:
    _write_artifacts(tmp_path / "treatment_seed42")
    run = load_arm_run(tmp_path / "treatment_seed42", arm="treatment", seed=42)
    assert run.rank_ic == 0.05 and run.random_state == 42 and run.use_meta_features is True
    assert run.basis == run.series_basis == SHARED_CALENDAR_BASIS
    assert run.ics == (0.04, 0.05, 0.06) and run.best_iteration == 7
    assert run.meta_feature_columns == ("a_zscore",) and run.n_meta_features == 1
    assert run.base_feature_names == frozenset({"a", "b"})
    assert run.injected_adopted_features == ("adopted_x",)
    assert run.cohorts is not None and run.cohorts["2025-01-08"] == tuple(
        sorted(f"T{i}" for i in range(12))
    )
    assert set(run.artifact_sha256) == {
        "metadata.json",
        "feature_names.json",
        "rank_ic_per_period.json",
        "test_predictions.parquet",
    }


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


def test_loaded_run_in_the_wrong_slot_is_invalid_not_a_traceback(tmp_path) -> None:
    _write_artifacts(tmp_path / "x", arm="treatment", seed=42)
    run = load_arm_run(tmp_path / "x", arm="treatment", seed=7)  # slot seed 7, artifact 42
    fails = validity_failures([], [run])
    assert any("random_state=42 != slot seed" in f for f in fails)
