"""P-A9-3 pins: the d_max split-half statistic, its stratified cluster
bootstrap, tau derivation, and the §7.1 verdict predicate — all pure, all
computed off an in-memory :class:`A7Corpus`.

Corpora are built with ``test_a7_corpus.py``'s own ``_full_round`` (which
builds its rows with that module's ``_row``), IMPORTED rather than copied.
A local copy of the A7 row schema would be the second-source defect class
this lineage names explicitly (see ``A7Corpus.unique_triples``' docstring on
the copied ``_strictly_monotone``): a future row-schema change must BREAK
these tests, not silently leave them asserting against a stale shape. The
``unit.<pkg>`` import path is the repo's established cross-test convention
(cf. ``tests/unit/trading/sleeves/test_broker_seam.py``).
"""

from __future__ import annotations

import math
import random

import pytest

from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
from unit.research.rsi_experiment.test_a7_corpus import _full_round

# ---------------- Step 1/2: parity_rates / d_values / d_max / breaching --


def _split_half_f_corpus():
    """One round, k_pairs=1 (cidx 0 even / cidx 1 odd), h_blocks=2,
    slots=2. Stream ``f`` splits 3-gated/1-abstained on the even unit and
    1-gated/3-abstained on the odd unit (d=0.5 on both gated_scored and
    abstained); ``a_own``/``a_null`` are uniform (d=0 everywhere)."""

    def status_fn(stream, cidx, b, s):
        idx = b * 2 + s
        if stream != "f":
            return "gated_scored"
        if cidx == 0:  # even/parity0: 3 gated, 1 abstained
            return "gated_scored" if idx < 3 else "abstained"
        return "gated_scored" if idx < 1 else "abstained"  # odd: 1 gated, 3 abstained

    rows = _full_round(0, n_units=2, blocks=2, slots=2, status_fn=status_fn)
    return A7Corpus(rows, k_pairs=1, h_blocks=2, slots_per_block=2)


class TestParityRatesAndDValues:
    def test_d_values_exact_known_counts(self):
        from sibyl.research.rsi_experiment.a9_stats import d_values, parity_rates

        corpus = _split_half_f_corpus()
        rates = parity_rates(corpus)
        dv = d_values(rates)

        assert dv[("f", "gated_scored")] == pytest.approx(0.5)
        assert dv[("f", "abstained")] == pytest.approx(0.5)
        for cls in ("duplicate", "invalid_artifact", "ineligible", "error"):
            assert dv[("f", cls)] == pytest.approx(0.0)
        for stream in ("a_own", "a_null"):
            for cls in (
                "gated_scored",
                "abstained",
                "duplicate",
                "invalid_artifact",
                "ineligible",
                "error",
            ):
                assert dv[(stream, cls)] == pytest.approx(0.0)

    def test_d_max_is_the_worst_cell(self):
        from sibyl.research.rsi_experiment.a9_stats import d_max, parity_rates

        corpus = _split_half_f_corpus()
        assert d_max(parity_rates(corpus)) == pytest.approx(0.5)

    def test_breaching_keys_matches_hand_derived_set(self):
        from sibyl.research.rsi_experiment.a9_stats import breaching_keys, parity_rates

        corpus = _split_half_f_corpus()
        rates = parity_rates(corpus)
        assert breaching_keys(rates, 0.4) == frozenset({("f", "gated_scored"), ("f", "abstained")})

    def test_breaching_keys_boundary_equal_is_not_breaching(self):
        """d == band is NOT a breach — strict >, mirrors the frozen check."""
        from sibyl.research.rsi_experiment.a9_stats import breaching_keys, parity_rates

        corpus = _split_half_f_corpus()
        rates = parity_rates(corpus)
        assert breaching_keys(rates, 0.5) == frozenset()


# ---------------- Step 3/4: stratified cluster bootstrap ------------------


def _heterogeneous_corpus():
    """2 rounds, k_pairs=2 (4 units, 2 even/2 odd), h_blocks=2, slots=2 —
    48/4=... 4 trajectories per arm, varied composition so bootstrap
    resampling produces real variance."""
    statuses = [
        "gated_scored",
        "abstained",
        "duplicate",
        "invalid_artifact",
        "ineligible_identity",
        "error",
    ]

    def status_fn(stream, cidx, b, s):
        idx = (cidx * 13 + b * 7 + s * 3 + len(stream)) % len(statuses)
        return statuses[idx]

    rows = _full_round(0, n_units=4, blocks=2, slots=2, status_fn=status_fn) + _full_round(
        1, n_units=4, blocks=2, slots=2, status_fn=status_fn
    )
    return A7Corpus(rows, k_pairs=2, h_blocks=2, slots_per_block=2)


def _all_arms_internally_identical_corpus():
    """Every (stream, parity) arm's own trajectories are byte-identical to
    each other (though arms differ from one another) — status depends
    only on (stream, parity, slot-within-trajectory), never on round or
    the specific collection_index beyond its parity."""

    def status_fn(stream, cidx, b, s):
        parity = cidx % 2
        idx = b * 2 + s
        if stream == "f":
            if parity == 0:
                return "gated_scored" if idx < 3 else "abstained"
            return "gated_scored" if idx < 1 else "abstained"
        if stream == "a_own":
            return "gated_scored"
        return "duplicate"  # a_null

    rows = _full_round(0, n_units=4, blocks=2, slots=2, status_fn=status_fn) + _full_round(
        1, n_units=4, blocks=2, slots=2, status_fn=status_fn
    )
    return A7Corpus(rows, k_pairs=2, h_blocks=2, slots_per_block=2)


class TestStratifiedClusterBootstrap:
    def test_determinism_same_seed_identical_boots(self):
        from sibyl.research.rsi_experiment.a9_stats import stratified_cluster_bootstrap

        corpus = _heterogeneous_corpus()
        boots_a = stratified_cluster_bootstrap(corpus, b=40, rng=random.Random(7))
        boots_b = stratified_cluster_bootstrap(corpus, b=40, rng=random.Random(7))
        assert boots_a == boots_b

    def test_different_seed_can_diverge(self):
        from sibyl.research.rsi_experiment.a9_stats import stratified_cluster_bootstrap

        corpus = _heterogeneous_corpus()
        boots_a = stratified_cluster_bootstrap(corpus, b=40, rng=random.Random(1))
        boots_b = stratified_cluster_bootstrap(corpus, b=40, rng=random.Random(2))
        assert boots_a != boots_b

    def test_all_identical_trajectories_arms_give_zero_variance(self):
        """When every arm's own trajectories are internally identical, the
        stratified (per-arm) bootstrap must reproduce the EXACT same
        d_max on every replicate, regardless of which specific
        (identical) trajectories were drawn — this is what "resampling
        only permutes trajectories WITHIN each arm" buys: rows never leak
        in from a different, heterogeneous arm."""
        from sibyl.research.rsi_experiment.a9_stats import (
            d_max,
            parity_rates,
            stratified_cluster_bootstrap,
        )

        corpus = _all_arms_internally_identical_corpus()
        expected = d_max(parity_rates(corpus))
        boots = stratified_cluster_bootstrap(corpus, b=25, rng=random.Random(99))
        assert boots == [expected] * 25
        assert expected == pytest.approx(0.5)


class _CountingRandom(random.Random):
    def __init__(self, seed):
        super().__init__(seed)
        self.randrange_calls = 0

    def randrange(self, *args, **kwargs):
        self.randrange_calls += 1
        return super().randrange(*args, **kwargs)


class TestBootstrapDrawBudget:
    def test_resample_is_len_preserving_per_arm(self):
        # Registered literal (review M8): each arm redraws EXACTLY as many
        # trajectories as it holds — b * sum(arm sizes) randrange draws,
        # no more, no fewer. An m-1 (or m+1) mutant changes this count.
        from sibyl.research.rsi_experiment.a9_stats import (
            _precompute_arm_counts,
            stratified_cluster_bootstrap,
        )

        corpus = _heterogeneous_corpus()
        expected_per_replicate = sum(len(v) for v in _precompute_arm_counts(corpus.rows).values())
        b = 7
        rng = _CountingRandom(11)
        stratified_cluster_bootstrap(corpus, b=b, rng=rng)
        assert rng.randrange_calls == b * expected_per_replicate


class TestQ90:
    def test_pinned_index_convention(self):
        from sibyl.research.rsi_experiment.a9_stats import q90

        boots = [i / 1000 for i in range(1000)]
        assert q90(boots) == 900 / 1000

    def test_floor_not_round_or_ceil_when_the_index_is_fractional(self):
        """B=1000 does NOT discriminate the convention — 0.90*1000 is the
        whole number 900, so floor/round/ceil all agree there and the pin
        above passes under any of them (caught by mutating floor->round).
        B=15 puts the index at 13.5, where floor=13 but round=14 (banker's)
        and ceil=14, so this case is what actually pins ``floor``."""
        from sibyl.research.rsi_experiment.a9_stats import q90

        boots = [float(i) for i in range(15)]
        assert math.floor(0.90 * 15) == 13
        assert round(0.90 * 15) == 14  # the mutant this case exists to kill
        assert q90(boots) == 13.0

    def test_single_element(self):
        from sibyl.research.rsi_experiment.a9_stats import q90

        assert q90([5.0]) == 5.0

    def test_unsorted_input_is_sorted_first(self):
        from sibyl.research.rsi_experiment.a9_stats import q90

        boots = list(reversed([i / 10 for i in range(10)]))
        assert q90(boots) == q90(sorted(boots))

    def test_empty_raises(self):
        from sibyl.research.rsi_experiment.a9_stats import q90

        with pytest.raises(ValueError):
            q90([])


class TestDeriveTau:
    def test_tie_break_toward_larger_cell(self):
        from sibyl.research.rsi_experiment.a9_stats import derive_tau

        tau_min, tau, binding_cell = derive_tau({0.5: 0.05, 1.0: 0.09, 2.0: 0.09})
        assert tau_min == pytest.approx(0.09)
        assert binding_cell == 2.0
        assert tau == pytest.approx(0.09)

    def test_ceil_to_three_decimals_never_tightens(self):
        from sibyl.research.rsi_experiment.a9_stats import derive_tau

        tau_min, tau, binding_cell = derive_tau({0.5: 0.05, 1.0: 0.07123, 2.0: 0.03})
        assert tau_min == pytest.approx(0.07123)
        assert binding_cell == 1.0
        assert tau == pytest.approx(0.072)
        assert tau >= tau_min

    def test_exact_multiple_of_grid_is_unchanged(self):
        from sibyl.research.rsi_experiment.a9_stats import derive_tau

        tau_min, tau, _ = derive_tau({0.5: 0.08, 1.0: 0.02})
        assert tau == pytest.approx(0.08)

    def test_empty_raises(self):
        from sibyl.research.rsi_experiment.a9_stats import derive_tau

        with pytest.raises(ValueError):
            derive_tau({})


class TestVerdict:
    """Truth table over the four registered sub-conditions, toggled
    independently: band [0.030, 0.130], window tau_min<=0.100,
    FF [0.05, 0.15], pow_ >= 0.80."""

    def test_all_pass_is_valid(self):
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.08, tau=0.08, ff_gate=0.10, pow_=0.85) == "VALID"

    def test_all_pass_except_power_is_vacuous(self):
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.08, tau=0.08, ff_gate=0.10, pow_=0.50) == "VALID_BUT_VACUOUS"

    def test_band_breach_low_is_invalid_even_with_power(self):
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.02, tau=0.02, ff_gate=0.10, pow_=0.99) == "INVALID"

    def test_band_breach_high_is_invalid(self):
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.20, tau=0.20, ff_gate=0.10, pow_=0.99) == "INVALID"

    def test_window_breach_is_invalid(self):
        """tau_min in-band (<=0.130) but above the 0.100 window."""
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.11, tau=0.11, ff_gate=0.10, pow_=0.99) == "INVALID"

    def test_ff_gate_breach_is_invalid(self):
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.08, tau=0.08, ff_gate=0.02, pow_=0.99) == "INVALID"

    def test_multiple_breaches_still_invalid_never_vacuous(self):
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.02, tau=0.02, ff_gate=0.90, pow_=0.10) == "INVALID"

    def test_bounds_are_inclusive(self):
        """Band lower bound (0.030) and the window ceiling (0.100, which
        binds tighter than the band's own upper bound of 0.130) are both
        inclusive, as is the FF-gate window."""
        from sibyl.research.rsi_experiment.a9_stats import verdict

        assert verdict(tau_min=0.030, tau=0.030, ff_gate=0.05, pow_=0.80) == "VALID"
        assert verdict(tau_min=0.100, tau=0.100, ff_gate=0.15, pow_=0.80) == "VALID"


# ---------------- Step 5: diagnostics --------------------------------------


class TestMonotoneAndCompositeFired:
    def test_monotone_helper_fires_on_strictly_monotone_series(self):
        from sibyl.research.rsi_experiment.a9_stats import monotone_null_fired

        def status_fn_for(g):
            def fn(stream, cidx, b, s):
                if stream != "f":
                    return "gated_scored"
                idx = b * 2 + s
                return "gated_scored" if idx < g else "abstained"

            return fn

        rows = (
            _full_round(0, n_units=2, blocks=2, slots=2, status_fn=status_fn_for(0))
            + _full_round(1, n_units=2, blocks=2, slots=2, status_fn=status_fn_for(2))
            + _full_round(2, n_units=2, blocks=2, slots=2, status_fn=status_fn_for(4))
        )
        corpus = A7Corpus(rows, k_pairs=1, h_blocks=2, slots_per_block=2)
        assert monotone_null_fired(corpus) is True

    def test_monotone_helper_does_not_fire_on_flat_series(self):
        from sibyl.research.rsi_experiment.a9_stats import monotone_null_fired

        rows = (
            _full_round(0, n_units=2, blocks=2, slots=2)
            + _full_round(1, n_units=2, blocks=2, slots=2)
            + _full_round(2, n_units=2, blocks=2, slots=2)
        )
        corpus = A7Corpus(rows, k_pairs=1, h_blocks=2, slots_per_block=2)
        assert monotone_null_fired(corpus) is False

    def test_monotone_helper_blind_to_split_half_breach(self):
        # The helper's entire point (review M12): the band is forced so wide
        # that ONLY the monotone prong can fire. A corpus with d_max == 0.5
        # and no monotone trend must therefore return False; a mutant that
        # forgets to widen the band returns True here.
        from sibyl.research.rsi_experiment.a9_stats import monotone_null_fired

        assert monotone_null_fired(_split_half_f_corpus()) is False

    def test_composite_fired_true_at_tight_band_false_at_wide_band(self):
        from sibyl.research.rsi_experiment.a9_stats import composite_fired

        corpus = _split_half_f_corpus()  # d_max == 0.5 (50pp)
        assert composite_fired(corpus, 40.0) is True
        assert composite_fired(corpus, 60.0) is False


class TestPermutationNullQ90:
    def test_determinism_same_seed(self):
        from sibyl.research.rsi_experiment.a9_stats import permutation_null_q90

        corpus = _heterogeneous_corpus()
        a = permutation_null_q90(corpus, n_perm=15, rng=random.Random(3))
        b = permutation_null_q90(corpus, n_perm=15, rng=random.Random(3))
        assert a == b

    def test_returns_finite_nonnegative_float(self):
        from sibyl.research.rsi_experiment.a9_stats import permutation_null_q90

        corpus = _heterogeneous_corpus()
        v = permutation_null_q90(corpus, n_perm=15, rng=random.Random(4))
        assert math.isfinite(v)
        assert v >= 0.0

    def test_empty_n_perm_raises(self):
        from sibyl.research.rsi_experiment.a9_stats import permutation_null_q90

        corpus = _heterogeneous_corpus()
        with pytest.raises(ValueError):
            permutation_null_q90(corpus, n_perm=0, rng=random.Random(1))


class TestPermutationArmSizePreservation:
    def test_relabel_preserves_per_stream_arm_sizes(self, monkeypatch):
        # Registered "count-preserving relabel" (review M13): every
        # permutation must hand _rates_from_counts lists whose lengths are
        # exactly the stream's original even/odd trajectory counts.
        import sibyl.research.rsi_experiment.a9_stats as a9_stats

        corpus = _heterogeneous_corpus()
        originals = a9_stats._precompute_arm_counts(corpus.rows)
        expected = {arm: len(v) for arm, v in originals.items()}
        seen: list[int] = []
        real = a9_stats._rates_from_counts

        def spy(counts):
            seen.append(len(counts))
            return real(counts)

        monkeypatch.setattr(a9_stats, "_rates_from_counts", spy)
        n_perm = 9
        a9_stats.permutation_null_q90(corpus, n_perm=n_perm, rng=random.Random(5))
        # 6 calls per permutation, in (stream even, stream odd) order per
        # stream; the multiset of lengths per permutation must equal the
        # multiset of original arm sizes.
        assert len(seen) == n_perm * 6
        expected_multiset = sorted(expected.values())
        for k in range(n_perm):
            assert sorted(seen[k * 6 : (k + 1) * 6]) == expected_multiset


class TestCrossStreamClassCorr:
    def test_shape_and_nan_safety(self):
        from sibyl.research.rsi_experiment.a9_stats import (
            cross_stream_class_corr,
            parity_rates,
        )

        corpora = [_heterogeneous_corpus(), _heterogeneous_corpus(), _split_half_f_corpus()]
        rates_list = [parity_rates(c) for c in corpora]
        result = cross_stream_class_corr(rates_list)

        assert ("gated_scored", "f", "a_own") in result
        for value in result.values():
            assert isinstance(value, float)
            # every value is either a finite correlation in [-1, 1] or NaN
            assert math.isnan(value) or -1.0 - 1e-9 <= value <= 1.0 + 1e-9

    def test_fewer_than_two_corpora_is_nan(self):
        from sibyl.research.rsi_experiment.a9_stats import (
            cross_stream_class_corr,
            parity_rates,
        )

        result = cross_stream_class_corr([parity_rates(_heterogeneous_corpus())])
        assert all(math.isnan(v) for v in result.values())
