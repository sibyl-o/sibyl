import numpy as np

from sibyl.domains.crypto.models.distributional.studentt import fit_vol_scaled_t, p_above


def test_p_above_is_monotone_survival():
    loc, c, nu, s = 0.0, 1.0, 5.0, 0.02
    # far ITM strike (deep negative log-moneyness) → ~1; far OTM (deep positive) → ~0
    assert p_above(loc, c, nu, s, -0.20) > 0.99
    assert p_above(loc, c, nu, s, 0.20) < 0.01
    # strictly decreasing in strike
    xs = [-0.1, -0.05, 0.0, 0.05, 0.1]
    ps = [p_above(loc, c, nu, s, x) for x in xs]
    assert all(ps[i] > ps[i + 1] for i in range(len(ps) - 1))
    assert all(0.0 <= p <= 1.0 for p in ps)
    # at loc, log-moneyness=0 → survival 0.5
    assert abs(p_above(0.0, 1.0, 5.0, 0.02, 0.0) - 0.5) < 1e-9


def test_fit_recovers_known_params():
    rng = np.random.default_rng(0)
    n = 20_000
    sigma_hat = rng.uniform(0.01, 0.04, n)  # varying vol
    true_loc, true_c, true_nu = 0.001, 1.3, 6.0
    r = true_loc + true_c * sigma_hat * _student_t_rvs(true_nu, n, rng)
    loc, c, nu = fit_vol_scaled_t(r, sigma_hat)
    assert abs(loc - true_loc) < 0.002
    assert abs(c - true_c) < 0.15
    assert abs(nu - true_nu) < 2.0


def _student_t_rvs(nu, n, rng):
    from scipy.stats import t as st

    return st.rvs(nu, size=n, random_state=rng)
