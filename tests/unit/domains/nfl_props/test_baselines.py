import numpy as np
import pytest

from sibyl.domains.nfl_props.baselines import empirical_count, empirical_player, sportsbook_anchor

T = np.array([199.5, 224.5, 249.5, 274.5, 299.5])


def test_empirical_player_monotone_and_shrinks_to_prior():
    hist = np.array([250, 260, 240, 255, 270, 245, 265, 250], dtype=float)
    m = empirical_player(hist, prior_mean=230.0, prior_sd=60.0)
    p = m.exceedance(T)
    assert (np.diff(p) <= 0).all() and 0.4 < p[2] < 0.75
    assert p[2] == pytest.approx(
        0.4326, abs=1e-3
    )  # pinned: shrunk lognormal at 249.5 for this fixture
    m0 = empirical_player(np.array([]), prior_mean=230.0, prior_sd=60.0)
    assert 0.3 < m0.exceedance(np.array([229.5]))[0] < 0.7


def test_sportsbook_anchor_hits_the_line():
    m = sportsbook_anchor(249.5, 0.5, scale=0.28)
    assert abs(m.exceedance(np.array([249.5]))[0] - 0.5) < 1e-6
    m2 = sportsbook_anchor(249.5, 0.55, scale=0.28)
    assert m2.exceedance(np.array([249.5]))[0] > 0.54


def test_empirical_count_poisson_like():
    m = empirical_count(np.array([5, 7, 6, 8, 4, 6]), prior_mean=5.0)
    p = m.exceedance(np.array([3.5, 5.5, 7.5, 9.5]))
    assert (np.diff(p) <= 0).all() and p[0] > 0.8 and p[3] < 0.3
    assert p[0] == pytest.approx(0.8094, abs=1e-3)  # pinned: Poisson sf at 3.5 for this fixture
