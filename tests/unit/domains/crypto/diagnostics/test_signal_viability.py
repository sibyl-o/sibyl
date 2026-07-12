import math

from sibyl.domains.crypto.diagnostics import signal_viability as sv


def test_prediction_distribution_flags_near_constant():
    stats = sv.prediction_distribution([0.50, 0.501, 0.499, 0.50, 0.502])
    assert stats.n == 5
    assert stats.std < 0.02
    assert stats.frac_in_dead_zone == 1.0
    assert stats.near_constant is True


def test_prediction_distribution_healthy_spread_not_constant():
    stats = sv.prediction_distribution([0.1, 0.9, 0.2, 0.8, 0.5])
    assert stats.near_constant is False
    assert stats.frac_in_dead_zone == 0.2  # only the 0.5


def test_brier_perfect_is_zero():
    assert sv.brier([1.0, 0.0, 1.0], [1, 0, 1]) == 0.0


def test_brier_constant_half_on_balanced_is_quarter():
    assert math.isclose(sv.brier([0.5, 0.5, 0.5, 0.5], [1, 0, 1, 0]), 0.25)


def test_brier_skill_constant_predictor_is_zero():
    # predicting the base rate exactly => zero skill over the constant benchmark
    outcomes = [1, 1, 0, 0, 1]  # base rate 0.6
    probs = [0.6] * 5
    assert math.isclose(sv.brier_skill(probs, outcomes), 0.0, abs_tol=1e-9)


def test_brier_skill_negative_when_worse_than_constant():
    # anti-correlated predictions: worse than the base-rate constant => negative skill
    outcomes = [1, 1, 1, 0, 0]
    probs = [0.0, 0.0, 0.0, 1.0, 1.0]
    assert sv.brier_skill(probs, outcomes) < 0.0


def test_brier_skill_single_class_is_nan_not_zero():
    # single-class window => constant-benchmark variance is 0 => skill UNDEFINED.
    # Must be NaN (not 0.0) so block_bootstrap_ci drops the replicate.
    assert math.isnan(sv.brier_skill([0.3, 0.7, 0.5], [1, 1, 1]))


def test_block_bootstrap_ci_is_non_circular_and_handles_nan_replicates():
    # A near-degenerate stream (mostly one class) yields many all-one-class
    # resamples => NaN skill replicates; the CI must still return finite bounds
    # from the surviving replicates (or NaN if too few), never crash.
    outcomes = [1] * 40 + [0] * 2
    probs = [0.6] * 42
    lo, hi = sv.block_bootstrap_ci(
        probs, outcomes, block=5, n_boot=300, seed=3, stat=sv.brier_skill
    )
    # both finite-or-both-nan; never one-sided garbage
    assert (math.isnan(lo) and math.isnan(hi)) or (lo <= hi)


def test_block_bootstrap_ci_alpha_widens_the_band():
    outcomes = [1, 0] * 60
    probs = [0.8, 0.2] * 60
    lo95, hi95 = sv.block_bootstrap_ci(
        probs, outcomes, block=5, n_boot=400, seed=9, stat=sv.brier_skill, alpha=0.05
    )
    lo99, hi99 = sv.block_bootstrap_ci(
        probs, outcomes, block=5, n_boot=400, seed=9, stat=sv.brier_skill, alpha=0.01
    )
    # a smaller alpha (99% CI) is at least as wide as the 95% CI
    assert lo99 <= lo95 + 1e-9 and hi99 >= hi95 - 1e-9


def test_block_bootstrap_ci_brackets_point_estimate():
    outcomes = [1, 0] * 50
    probs = [0.9, 0.1] * 50  # strong skill
    lo, hi = sv.block_bootstrap_ci(
        probs, outcomes, block=5, n_boot=200, seed=7, stat=sv.brier_skill
    )
    point = sv.brier_skill(probs, outcomes)
    assert lo <= point <= hi
    assert lo > 0.0  # strong-skill CI excludes zero


def test_flip_test_detects_inverted_polarity():
    from sibyl.domains.crypto.diagnostics import signal_viability as sv

    outcomes = [1, 1, 1, 0, 0, 0]
    probs = [0.1, 0.2, 0.0, 0.9, 0.8, 1.0]  # confidently backwards
    res = sv.flip_test(probs, outcomes)
    assert res["brier_flipped"] < res["brier_raw"]
    assert res["polarity_inverted"] is True


def test_reliability_curve_monotone_for_calibrated():
    from sibyl.domains.crypto.diagnostics import signal_viability as sv

    probs = [0.05] * 20 + [0.95] * 20
    outcomes = [0] * 19 + [1] + [1] * 19 + [0]
    curve = sv.reliability_curve(probs, outcomes, bins=2)
    # low bin observed freq < high bin observed freq
    assert curve[0][1] < curve[-1][1]


def test_rank_ic_is_calibration_free():
    # perfectly RANKED but severely miscalibrated (all preds near 0): rank-IC is
    # strongly positive even though Brier-skill is negative. This is the whole
    # reason rank-IC exists — Brier alone would call this "no signal".
    outcomes = [0] * 20 + [1] * 20
    probs = [0.001 * i for i in range(40)]  # monotonic with outcomes, but ~0
    assert sv.rank_ic(probs, outcomes) > 0.8
    assert sv.brier_skill(probs, outcomes) < 0.0


def test_rank_ic_nan_on_constant_predictions():
    assert math.isnan(sv.rank_ic([0.5, 0.5, 0.5], [1, 0, 1]))
