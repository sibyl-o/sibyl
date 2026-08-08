"""Tests for the two-arm experiment's power and calibration machinery.

The load-bearing test here is the first one. Everything else checks that the
simulator behaves; that one records why the simulator had to exist.
"""

from __future__ import annotations

import pytest

from sibyl.research.rsi_power import (
    OBF_FINAL_ALPHA_ONE_SIDED,
    TrajectorySpec,
    delta_min_from_nulls,
    min_achievable_p,
    power,
    run_experiment,
    sign_flip_p,
    smallest_k_for_alpha,
)


class TestStructuralFloor:
    def test_the_original_one_trajectory_design_could_never_have_won(self) -> None:
        """THE finding. K=1 admits two relabelings, so min p = 0.5.

        The pre-registration as written ran ONE adaptive trajectory against ONE
        frozen trajectory and treated its twelve blocks as replicates. Under a
        randomization test whose unit is the thing the treatment was actually
        assigned to — the trajectory pair — that design cannot return a p-value
        below 0.5 at ANY effect size. It was structurally incapable of
        producing the result it was built to look for, and no amount of data
        collection would have fixed it.

        Pseudoreplication is usually described as a significance-inflating
        error. Here it ran the other way: resampling events would have inflated
        confidence, while the honest unit reveals there was no test at all.
        """
        assert min_achievable_p(1) == 0.5

    def test_five_pairs_is_the_floor_for_a_ONE_sided_alpha_005(self) -> None:
        assert min_achievable_p(4) == pytest.approx(0.0625)  # cannot reach 0.05
        assert min_achievable_p(5) == pytest.approx(0.03125)  # just clears
        assert smallest_k_for_alpha(0.05) == 5

    def test_the_protocols_own_two_sided_alpha_moves_the_floor_to_six(self) -> None:
        """§2 declares TWO-sided alpha = 0.05, and the floor is not the same.

        The first version of this module tested one-sided at 0.05 — a bar twice
        as permissive as the protocol's own — which inflated every power figure
        and reported K=5 as the floor (GLM, CRITICAL). Two-sided, K=5's floor is
        2/32 = 0.0625 and cannot reach 0.05 at all; the true floor is K=6.
        """
        assert min_achievable_p(5, one_sided=False) == pytest.approx(0.0625)
        assert min_achievable_p(6, one_sided=False) == pytest.approx(0.03125)
        assert smallest_k_for_alpha(0.05, one_sided=False) == 6

    def test_floor_halves_with_each_added_pair(self) -> None:
        for k in range(1, 12):
            assert min_achievable_p(k + 1) == pytest.approx(min_achievable_p(k) / 2)

    def test_two_sided_floor_is_twice_the_one_sided(self) -> None:
        assert min_achievable_p(6, one_sided=False) == pytest.approx(2 * min_achievable_p(6))


class TestSignFlipInference:
    def test_p_is_never_zero(self) -> None:
        """The observed assignment is in its own null reference set. A
        permutation test that can return 0 is reporting a certainty it did not
        earn."""
        assert sign_flip_p([1.0] * 8) > 0.0

    def test_all_positive_deltas_give_the_floor(self) -> None:
        assert sign_flip_p([0.3] * 6) == pytest.approx(min_achievable_p(6))

    def test_symmetric_deltas_are_unremarkable(self) -> None:
        assert sign_flip_p([0.2, -0.2, 0.2, -0.2, 0.2, -0.2]) > 0.3

    def test_sign_matters_not_just_magnitude(self) -> None:
        """A uniformly NEGATIVE effect must not read as significant on a
        one-sided test for a positive one."""
        assert sign_flip_p([-0.3] * 6) == pytest.approx(1.0)

    def test_empty_is_not_significant(self) -> None:
        assert sign_flip_p([]) == 1.0

    def test_the_sampled_branch_also_never_returns_zero(self) -> None:
        """Above K=20 the test samples instead of enumerating, and that branch
        has its own continuity correction.

        Caught by mutation testing: removing `+1` from the sampled path left
        every test green, because none of them used more than 20 pairs. An
        uncorrected sampled p-value can report exactly 0 — a certainty no
        finite number of draws can establish.
        """
        p = sign_flip_p([1.0] * 24)  # 24 > 20, forces the sampling branch
        assert p > 0.0
        assert p < 0.01  # still decisive, just not impossibly so

    def test_enumerated_and_sampled_branches_agree_near_the_boundary(self) -> None:
        """The two branches must estimate the same quantity; a discontinuity at
        K=20 would mean the reported p depends on which code path ran."""
        deltas = [0.1, -0.05, 0.2, 0.15, -0.02, 0.08] * 3  # K=18, enumerated
        enumerated = sign_flip_p(deltas)
        sampled = sign_flip_p(deltas + [0.0, 0.0, 0.0])  # K=21, sampled; zeros are neutral
        assert abs(enumerated - sampled) < 0.05


class TestPower:
    def test_false_positive_rate_is_controlled_at_the_frozen_design(self) -> None:
        """The property the whole gate rests on, at the config A2 freezes.

        Type I error must sit at or below the NOMINAL one-sided final boundary
        (0.0240), not merely below some loose bar. Checked against the real
        decision rule — two-sided alpha spent by O'Brien-Fleming over two looks,
        intersection-union at each — because that rule changed after the panel
        reviewed the module, and an unsound rule would be undetectable from the
        power figures alone.

        Measured well below nominal (~0.008): discreteness, the OBF boundary and
        the IUT conjunction each push the same way. Conservative is the safe
        direction for a promotion gate.
        """
        fpr = power(
            true_slope=0.0,
            base_rate=0.15,
            k_pairs=12,
            n_blocks=12,
            interim_block=6,
            replicates=200,
            seed=11,
        )
        assert fpr <= OBF_FINAL_ALPHA_ONE_SIDED, fpr

    def test_type_one_error_is_not_an_artifact_of_one_base_rate(self) -> None:
        """A rule that controls Type I only near a 0.15 pass rate would be
        controlling it by accident."""
        for base in (0.05, 0.50):
            fpr = power(
                true_slope=0.0,
                base_rate=base,
                k_pairs=12,
                n_blocks=12,
                interim_block=6,
                replicates=150,
                seed=13,
            )
            assert fpr <= OBF_FINAL_ALPHA_ONE_SIDED, (base, fpr)

    def test_power_rises_with_effect_size(self) -> None:
        weak = power(
            true_slope=0.005, base_rate=0.15, k_pairs=8, n_blocks=12, replicates=150, seed=2
        )
        strong = power(
            true_slope=0.020, base_rate=0.15, k_pairs=8, n_blocks=12, replicates=150, seed=2
        )
        assert strong > weak

    def test_power_rises_with_more_pairs(self) -> None:
        few = power(
            true_slope=0.010, base_rate=0.15, k_pairs=5, n_blocks=12, replicates=150, seed=4
        )
        many = power(
            true_slope=0.010, base_rate=0.15, k_pairs=10, n_blocks=12, replicates=150, seed=4
        )
        assert many > few

    def test_the_chosen_design_has_usable_power(self) -> None:
        """K=12, H=12 under the protocol's OWN rule — the configuration A2
        freezes. Pinned so a later edit cannot quietly drop it below the power
        it was sold on.

        K was raised from 8 after the one-sided/two-sided correction: at K=8 the
        corrected power against a +12pp rise is 0.60, well short of the
        conventional 0.80.
        """
        p = power(
            true_slope=0.010,
            base_rate=0.15,
            k_pairs=12,
            n_blocks=12,
            interim_block=6,
            replicates=150,
            seed=7,
        )
        assert p >= 0.80, p

    def test_the_conjunction_is_strictly_harder_than_dominance_alone(self) -> None:
        """Intersection-union costs power, and must — that is the point.

        A dominance-only test is satisfied by both arms DECLINING with A
        declining more slowly, which is not the claim in §2 (Kimi). Requiring
        A's own slope to clear as well can only shrink the rejection region.
        """
        res = run_experiment(
            adaptive=TrajectorySpec(0.15, 0.02),
            frozen=TrajectorySpec(0.15, 0.0),
            k_pairs=8,
            n_blocks=12,
            seed=5,
        )
        assert res.significant(alpha=0.024) is (res.p_dominance <= 0.024 and res.p_a_rises <= 0.024)
        # and the conjunction can never fire where dominance alone would not
        assert not (res.significant(alpha=0.024) and res.p_dominance > 0.024)

    def test_both_arms_declining_is_not_an_rsi_result(self) -> None:
        """THE case the second conjunct exists for.

        Both arms fall, A more slowly. Dominance is strongly satisfied — A beats
        F — but A did not RISE, so the claim is false and the conjunction must
        refuse it.
        """
        res = run_experiment(
            adaptive=TrajectorySpec(0.60, -0.005),  # declining
            frozen=TrajectorySpec(0.60, -0.030),  # declining faster
            k_pairs=10,
            n_blocks=12,
            seed=3,
        )
        assert res.p_dominance < 0.05, "A should dominate F here"
        assert res.p_a_rises > 0.05, "but A did not rise"
        assert res.significant(alpha=0.024) is False

    def test_a_short_horizon_is_underpowered_even_with_enough_pairs(self) -> None:
        """Why the interim at block 6 is an interim and not an early exit."""
        short = power(
            true_slope=0.015, base_rate=0.15, k_pairs=8, n_blocks=6, replicates=150, seed=5
        )
        full = power(
            true_slope=0.015, base_rate=0.15, k_pairs=8, n_blocks=12, replicates=150, seed=5
        )
        assert short < full


class TestExperimentShape:
    def test_frozen_arm_has_no_trend_by_construction(self) -> None:
        spec = TrajectorySpec(base=0.2, slope=0.0)
        assert spec.pass_prob(0) == spec.pass_prob(11)

    def test_probabilities_stay_in_range(self) -> None:
        assert TrajectorySpec(base=0.9, slope=0.5).pass_prob(10) == 1.0
        assert TrajectorySpec(base=0.1, slope=-0.5).pass_prob(10) == 0.0

    def test_result_reports_one_delta_per_pair(self) -> None:
        res = run_experiment(
            adaptive=TrajectorySpec(0.15, 0.02),
            frozen=TrajectorySpec(0.15, 0.0),
            k_pairs=6,
            n_blocks=12,
            seed=11,
        )
        assert len(res.per_pair_delta) == 6
        assert res.k_pairs == 6

    def test_seeding_is_stable_across_processes_not_just_within_one(self) -> None:
        """The reproducibility property, pinned to a LITERAL.

        The previous version of this test called `run_experiment` twice in one
        process and asserted the results matched. That passes under
        `hash((seed, pair, arm))` — which is what the code used — even though
        `str.__hash__` is salted per interpreter (PEP 456), so the simulation
        produced DIFFERENT numbers in every new process. Observed before the
        fix: 0.016643357, then 0.025664336, from identical arguments.

        A same-process comparison cannot detect that. Only a pinned literal can,
        because it is the one assertion that has to survive a fresh interpreter.
        This matters beyond tidiness: the pre-registration cites this module's
        power table as evidence, and a number a skeptic cannot recompute is not
        evidence.
        """
        res = run_experiment(
            adaptive=TrajectorySpec(0.15, 0.02),
            frozen=TrajectorySpec(0.15, 0.0),
            k_pairs=5,
            n_blocks=12,
            seed=99,
        )
        assert res.observed == pytest.approx(0.0220979021, abs=1e-9)

    def test_seed_derivation_does_not_use_salted_string_hashing(self) -> None:
        """Guards the mechanism, not just one output value.

        Pins the exact derived seed for a known (seed, pair, arm). If anyone
        reverts to `hash(...)` on a tuple containing a string, this reddens in
        the very next process.
        """
        from sibyl.research.rsi_power import _derive_seed

        first = _derive_seed(99, 0, "adaptive")
        assert first == _derive_seed(99, 0, "adaptive")
        assert first != _derive_seed(99, 0, "frozen")
        assert first != _derive_seed(99, 1, "adaptive")
        assert first == 2464978024435889177


class TestDeltaMinCalibration:
    def test_null_world_can_only_raise_the_bar(self) -> None:
        """The rule's direction is the whole point: a calibration that could
        LOWER the threshold would let a noisy pipeline argue itself an easier
        test."""
        assert delta_min_from_nulls([0.0001] * 100) == 0.005
        assert delta_min_from_nulls([]) == 0.005

    def test_a_noisy_null_world_raises_the_bar(self) -> None:
        noisy = [0.001 * i for i in range(100)]  # P95 ~ 0.094, far above the floor
        assert delta_min_from_nulls(noisy) > 0.005

    def test_uses_the_95th_percentile_not_the_max(self) -> None:
        """One freak null replicate must not set the threshold for the whole
        experiment."""
        vals = [0.0001] * 99 + [10.0]
        assert delta_min_from_nulls(vals) == 0.005
