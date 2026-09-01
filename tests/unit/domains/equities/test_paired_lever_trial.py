"""VS-10 paired-lever trial — the decision rule, pinned.

Every branch must be REACHABLE (a rule whose KILL can never fire is not a rule — the
floored-statistic lesson), every threshold is a pinned VALUE, and the primary statistic
must be able to go negative. The null is simulated once here so the pre-registration's
error-rate table is a test, not a claim.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from sibyl.domains.equities.paired_lever_trial import (
    PINNED,
    SHARED_CALENDAR_BASIS,
    ArmRun,
    TrialThresholds,
    count_meta_features,
    decide,
    load_arm_run,
    pair_runs,
    simulate_branches,
    validity_failures,
)

N = 50
KEYS = tuple(f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(N))
BASE_NAMES = tuple(f"f{i}" for i in range(100))
META_NAMES = (*BASE_NAMES, "f1_zscore", "f2_instability")


def _run(
    arm: str,
    seed: int,
    ics: list[float],
    *,
    names: tuple[str, ...] | None = None,
    n_per: tuple[int, ...] | None = None,
    keys: tuple[str, ...] = KEYS,
    basis: str | None = SHARED_CALENDAR_BASIS,
    rank_ic: float | None = None,
    n_periods: int | None = None,
) -> ArmRun:
    if names is None:
        names = META_NAMES if arm == "treatment" else BASE_NAMES
    ics_t = tuple(float(x) for x in ics)
    return ArmRun(
        arm=arm,
        seed=seed,
        output_dir=f"/tmp/{arm}_seed{seed}",
        rank_ic=float(sum(ics_t) / len(ics_t)) if rank_ic is None else rank_ic,
        rank_ic_ir=1.0,
        n_periods=len(ics_t) if n_periods is None else n_periods,
        basis=basis,
        period_keys=keys,
        ics=ics_t,
        n_per_period=n_per if n_per is not None else tuple([431] * len(ics_t)),
        feature_names=names,
        best_iteration=13,
    )


def _series(level: float) -> list[float]:
    # A deterministic wiggle around `level` so per-date deltas are not all identical.
    return [level + (0.01 if i % 2 else -0.01) for i in range(N)]


def _arms(
    delta_by_seed: dict[int, float], *, base_level: float = 0.06, base_shift: dict | None = None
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
        n_periods_required=50,
        basis_required="shared_calendar_cross_section",
        max_cohort_mismatch_dates=5,
        invalid_rank_ic_ceiling=0.1000,
        kill_delta=-0.0200,
        proceed_delta=0.0200,
        proceed_treatment_rank_ic=0.0563,
        gate_bar_rank_ic_ir=1.88,
        min_seeds=2,
    )


# --------------------------------------------------------------------------- #
#  pair_runs                                                                   #
# --------------------------------------------------------------------------- #


def test_pair_runs_delta_is_unfloored_and_per_date() -> None:
    b = _run("baseline", 42, _series(0.05))
    t = _run("treatment", 42, _series(0.02))
    pd_ = pair_runs(t, b)
    assert pd_.n_dates == N
    assert pd_.date_set_equal
    assert pd_.cohort_mismatch_dates == 0
    assert pd_.mean_delta == pytest.approx(-0.03)
    assert all(d == pytest.approx(-0.03) for d in pd_.deltas)


def test_pair_runs_reports_date_set_and_cohort_mismatch() -> None:
    b = _run("baseline", 42, _series(0.05))
    shorter = KEYS[:-1]
    t = _run(
        "treatment",
        42,
        _series(0.05)[:-1],
        keys=shorter,
        n_per=tuple([431] * (N - 7) + [430] * 6),
    )
    pd_ = pair_runs(t, b)
    assert not pd_.date_set_equal
    assert pd_.n_dates == N - 1
    assert pd_.cohort_mismatch_dates == 6


# --------------------------------------------------------------------------- #
#  decide — branches                                                           #
# --------------------------------------------------------------------------- #


def test_no_effect_is_hold_with_zero_delta() -> None:
    baseline, treatment = _arms({42: 0.0, 7: 0.0, 101: 0.0})
    v = decide(baseline, treatment)
    assert v.branch == "HOLD"
    assert v.stats["D"] == 0.0
    assert v.stats["D_AA_max"] == 0.0
    assert set(v.stats["D_per_seed"]) == {"42", "7", "101"}


def test_kill_requires_consistent_harm_beyond_the_aa_spread() -> None:
    baseline, treatment = _arms({42: -0.03, 7: -0.03, 101: -0.03})
    v = decide(baseline, treatment)
    assert v.branch == "KILL", v.reasons
    assert v.stats["D"] == pytest.approx(-0.03)

    # One seed-pair positive → not consistent → HOLD, and the reason says why.
    baseline, treatment = _arms({42: -0.05, 7: -0.05, 101: +0.02})
    v = decide(baseline, treatment)
    assert v.branch == "HOLD"
    assert any("KILL not met" in r for r in v.reasons)

    # Harm inside the A/A spread → HOLD: baseline seeds differ by 0.04, harm is 0.03
    # (levels kept at/below the 0.10 validity ceiling so this is a HOLD, not INVALID).
    baseline, treatment = _arms(
        {42: -0.03, 7: -0.03, 101: -0.03}, base_shift={42: 0.0, 7: 0.04, 101: 0.0}
    )
    v = decide(baseline, treatment)
    assert v.branch == "HOLD", v.reasons
    assert v.stats["D_AA_max"] == pytest.approx(0.04)
    assert any("A/A spread" in r for r in v.reasons)


def test_proceed_requires_all_four_conditions() -> None:
    # All four hold: D=+0.03 ≥ 0.02, every pair positive, D_AA_max=0 < D, S_T ≈ 0.09 ≥ 0.0563.
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03})
    v = decide(baseline, treatment)
    assert v.branch == "PROCEED", v.reasons
    assert v.stats["S_T"] >= 0.0563

    # (a) D below proceed_delta → HOLD
    baseline, treatment = _arms({42: 0.015, 7: 0.015, 101: 0.015})
    assert decide(baseline, treatment).branch == "HOLD"

    # (b) one pair negative → HOLD even though D=+0.03 ≥ 0.02 and S_T=0.06 ≥ bar
    baseline, treatment = _arms({42: 0.05, 7: 0.05, 101: -0.01}, base_level=0.03)
    v = decide(baseline, treatment)
    assert v.branch == "HOLD", v.reasons
    assert v.stats["D"] == pytest.approx(0.03)
    assert any("every seed-pair positive" in r for r in v.reasons)

    # (c) gain inside the A/A spread → HOLD (baseline seeds spread by 0.05, gain 0.03;
    # levels kept at/below the 0.10 ceiling and S_T above the bar so ONLY D_AA fails)
    baseline, treatment = _arms(
        {42: 0.03, 7: 0.03, 101: 0.03}, base_level=0.02, base_shift={42: 0.0, 7: 0.05, 101: 0.0}
    )
    v = decide(baseline, treatment)
    assert v.branch == "HOLD", v.reasons
    assert v.stats["S_T"] >= 0.0563
    assert any("D_AA_max" in r for r in v.reasons)

    # (d) treatment below the frozen gate bar → HOLD even with a clean +0.03
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03}, base_level=0.01)
    v = decide(baseline, treatment)
    assert v.branch == "HOLD"
    assert v.stats["S_T"] < 0.0563
    assert any("gate bar" in r for r in v.reasons)


def test_gate_bar_is_the_strict_value_not_the_ratio_gate() -> None:
    # S_T = 0.0540 clears equities_gate's 0.95×0.0563 = 0.0535 but NOT this bar.
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03}, base_level=0.024)
    v = decide(baseline, treatment)
    assert v.stats["S_T"] == pytest.approx(0.054, abs=1e-4)
    assert v.branch == "HOLD"


def test_statistics_are_compared_at_four_decimals() -> None:
    # D = 0.02 - 4e-5 rounds to 0.0200 → satisfies proceed_delta at the pinned precision;
    # D = 0.02 - 6e-5 rounds to 0.0199 → does not. Pinned values, not float dust.
    for eps, expected in ((4e-5, "PROCEED"), (6e-5, "HOLD")):
        d = 0.02 - eps
        baseline, treatment = _arms({42: d, 7: d, 101: d})
        assert decide(baseline, treatment).branch == expected


# --------------------------------------------------------------------------- #
#  decide — validity                                                           #
# --------------------------------------------------------------------------- #


def test_valid_design_has_no_validity_failures() -> None:
    baseline, treatment = _arms({42: 0.0, 7: 0.0, 101: 0.0})
    assert validity_failures(baseline, treatment) == []


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda b, t: (b, [replace(t[0], basis="per_ticker_phase"), *t[1:]]), "basis"),
        (lambda b, t: (b, [replace(t[0], n_periods=49), *t[1:]]), "n_periods 49"),
        (lambda b, t: ([replace(b[0], rank_ic=0.11), *b[1:]], t), "guilty-on-sight"),
        (lambda b, t: (b, [replace(t[0], feature_names=BASE_NAMES), *t[1:]]), "0 meta-feature"),
        (lambda b, t: (b[:2], t), "baseline seeds"),
        (lambda b, t: (b, t[:2]), "treatment seeds"),
        (
            lambda b, t: (b, [replace(t[0], period_keys=(*KEYS[:-1], "2030-01-01")), *t[1:]]),
            "scored dates differ",
        ),
        (
            lambda b, t: (
                b,
                [replace(t[0], n_per_period=tuple([431] * (N - 6) + [1] * 6)), *t[1:]],
            ),
            "cohort mismatch on 6 dates",
        ),
    ],
)
def test_invalid_preconditions(mutate, needle) -> None:
    baseline, treatment = _arms({42: 0.03, 7: 0.03, 101: 0.03})
    b2, t2 = mutate(baseline, treatment)
    v = decide(b2, t2)
    assert v.branch == "INVALID"
    assert any(needle in r for r in v.reasons), v.reasons


def test_duplicate_or_wrong_arm_is_an_error_not_a_verdict() -> None:
    baseline, treatment = _arms({42: 0.0, 7: 0.0, 101: 0.0})
    with pytest.raises(ValueError, match="duplicate seed"):
        decide([*baseline, baseline[0]], treatment)
    with pytest.raises(ValueError, match="expected arm"):
        decide(treatment, baseline)


def test_min_seeds_makes_a_single_seed_invalid() -> None:
    thr = replace(PINNED, seeds=(42,))
    b = [_run("baseline", 42, _series(0.05))]
    t = [_run("treatment", 42, _series(0.09))]
    v = decide(b, t, thr)
    assert v.branch == "INVALID"
    assert any("min_seeds" in r for r in v.reasons)


# --------------------------------------------------------------------------- #
#  The null, simulated once                                                    #
# --------------------------------------------------------------------------- #


def test_simulated_null_hold_is_modal_and_both_screens_are_reachable() -> None:
    null = simulate_branches(mu_baseline=0.02, true_delta=0.0, sd_draw=0.03, n_sims=20_000)
    assert null["P_HOLD"] > 0.8
    assert 0.0 < null["P_KILL"] < 0.10
    assert 0.0 < null["P_PROCEED_ex_ST"] < 0.10
    # Symmetric evidentiary bar: KILL and PROCEED-ex-bar fire at similar null rates.
    assert abs(null["P_KILL"] - null["P_PROCEED_ex_ST"]) < 0.03

    harm = simulate_branches(mu_baseline=0.02, true_delta=-0.08, sd_draw=0.03, n_sims=20_000)
    assert harm["P_KILL"] > 0.7
    gain = simulate_branches(mu_baseline=0.05, true_delta=0.08, sd_draw=0.03, n_sims=20_000)
    assert gain["P_PROCEED"] > 0.7


def test_count_meta_features() -> None:
    assert count_meta_features(BASE_NAMES) == 0
    assert count_meta_features(META_NAMES) == 2
    assert count_meta_features(["x_trend", "trend_x", "y_zscore_", "z_instability"]) == 2


# --------------------------------------------------------------------------- #
#  load_arm_run                                                                #
# --------------------------------------------------------------------------- #


def _write_artifacts(root, *, with_series: bool = True, misaligned: bool = False) -> None:
    root.mkdir(parents=True)
    (root / "metadata.json").write_text(
        json.dumps(
            {
                "metrics": {
                    "rank_ic": 0.05,
                    "rank_ic_ir": 1.2,
                    "n_periods": 3,
                    "basis": SHARED_CALENDAR_BASIS,
                },
                "best_iteration": 7,
            }
        )
    )
    (root / "feature_names.json").write_text(json.dumps(["a", "b", "a_zscore"]))
    if with_series:
        (root / "rank_ic_per_period.json").write_text(
            json.dumps(
                {
                    "period_keys": ["2025-01-01", "2025-01-08", "2025-01-15"],
                    "ics": [0.04, 0.05, 0.06],
                    "n_per_period": [431, 431] if misaligned else [431, 431, 430],
                    "basis": SHARED_CALENDAR_BASIS,
                    "best_iteration": 7,
                }
            )
        )


def test_load_arm_run_reads_sidecars(tmp_path) -> None:
    _write_artifacts(tmp_path / "treatment_seed42")
    run = load_arm_run(tmp_path / "treatment_seed42", arm="treatment", seed=42)
    assert run.rank_ic == 0.05
    assert run.n_periods == 3
    assert run.basis == SHARED_CALENDAR_BASIS
    assert run.ics == (0.04, 0.05, 0.06)
    assert run.n_per_period == (431, 431, 430)
    assert run.best_iteration == 7
    assert run.n_meta_features == 1


def test_load_arm_run_refuses_without_the_series_sidecar(tmp_path) -> None:
    _write_artifacts(tmp_path / "baseline_seed42", with_series=False)
    with pytest.raises(FileNotFoundError, match="rank_ic_per_period.json"):
        load_arm_run(tmp_path / "baseline_seed42", arm="baseline", seed=42)


def test_load_arm_run_refuses_a_misaligned_series(tmp_path) -> None:
    _write_artifacts(tmp_path / "baseline_seed42", misaligned=True)
    with pytest.raises(ValueError, match="misaligned"):
        load_arm_run(tmp_path / "baseline_seed42", arm="baseline", seed=42)


def test_load_arm_run_rejects_unknown_arm(tmp_path) -> None:
    with pytest.raises(ValueError, match="arm must be one of"):
        load_arm_run(tmp_path, arm="control", seed=1)
