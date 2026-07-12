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
