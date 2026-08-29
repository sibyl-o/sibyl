import numpy as np
import pytest

from sibyl.domains.nfl_props.ladder import (
    Ladder,
    eligible,
    ladder_crps,
    market_ladder_from_quotes,
    mean_threshold_brier,
    to_masses,
)

RUNGS = [
    (199.5, 70, 76),
    (224.5, 55, 60),
    (249.5, 40, 44),
    (274.5, 26, 30),
    (299.5, 15, 19),
    (349.5, 6, 9),
]


def test_market_ladder_is_monotone_and_ascending():
    ladder = market_ladder_from_quotes(RUNGS)
    assert ladder is not None
    assert list(ladder.thresholds) == sorted(ladder.thresholds)
    assert all(np.diff(ladder.exceedance) <= 1e-12)
    assert abs(ladder.exceedance[0] - 0.73) < 1e-9


def test_pava_fixes_a_violating_rung():
    ladder = market_ladder_from_quotes([(199.5, 60, 64), (224.5, 70, 74), (249.5, 40, 44)])
    assert ladder.exceedance[0] >= ladder.exceedance[1] >= ladder.exceedance[2]
    assert abs(ladder.exceedance[0] - ladder.exceedance[1]) < 1e-9  # pooled


def test_ladder_from_probs_dedupes_and_pava():
    from sibyl.domains.nfl_props.ladder import ladder_from_probs

    ladder = ladder_from_probs(
        [(249.5, 0.50), (224.5, 0.62), (249.5, 0.54), (274.5, 0.70), (299.5, 0.20)]
    )
    assert ladder is not None and list(ladder.thresholds) == [224.5, 249.5, 274.5, 299.5]
    # deduped mean at 249.5 is 0.52 before PAVA; the raw sequence [0.62, 0.52, 0.70, 0.20]
    # violates monotonicity at 274.5, so PAVA pools 0.52 and 0.70 -> both become 0.61.
    assert abs(ladder.exceedance[0] - 0.62) < 1e-9
    assert abs(ladder.exceedance[1] - 0.61) < 1e-9 and abs(ladder.exceedance[2] - 0.61) < 1e-9
    assert all(np.diff(ladder.exceedance) <= 1e-12)
    assert ladder_from_probs([(249.5, 0.5)]) is None
    assert (
        ladder_from_probs([(249.5, 1.5), (274.5, 0.4)]) is None
    )  # out-of-range prob dropped → <2 left


def test_masses_sum_to_one():
    ladder = market_ladder_from_quotes(RUNGS)
    m = to_masses(ladder)
    assert m.shape == (len(RUNGS) + 1,) and abs(m.sum() - 1) < 1e-12 and (m >= -1e-12).all()


def test_mean_threshold_brier_perfect_and_worst():
    ladder = Ladder(np.array([199.5, 249.5]), np.array([1.0, 0.0]))
    assert mean_threshold_brier(ladder, 230.0) == 0.0
    assert mean_threshold_brier(ladder, 300.0) == pytest.approx(0.5)  # second rung wrong


def test_eligibility_rules():
    assert eligible(RUNGS)
    assert not eligible(RUNGS[:3])  # <4 rungs
    wide = [(t, b, b + 30) for t, b, _ in RUNGS]
    assert not eligible(wide)
    one_sided = [(t, 0, a) for t, _, a in RUNGS]
    assert not eligible(one_sided)


def test_crps_lower_when_mass_near_realized():
    near = Ladder(np.array([199.5, 249.5, 299.5]), np.array([0.9, 0.5, 0.1]))
    far = Ladder(np.array([199.5, 249.5, 299.5]), np.array([0.99, 0.95, 0.9]))
    assert ladder_crps(near, 250.0) < ladder_crps(far, 250.0)
