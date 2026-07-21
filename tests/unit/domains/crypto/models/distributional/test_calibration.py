import numpy as np
from scipy.stats import t as st

from sibyl.domains.crypto.models.distributional.calibration import tail_calibration


def _draw(n, loc, c, nu, sig, rng):
    return loc + c * sig * st.rvs(nu, size=n, random_state=rng)


def test_tail_calibration_flags_miscalibration():
    rng = np.random.default_rng(0)
    n = 40_000
    sig = np.full(n, 0.03)
    loc, c, nu = 0.0, 1.0, 5.0
    y = _draw(n, loc, c, nu, sig[0], rng)  # data drawn from the model
    tm = (0.87, 0.90, 0.95, 1.05, 1.10, 1.13)
    good = tail_calibration(
        spot=np.ones(n), sigma_hat=sig, y=y, params=[(loc, c, nu)] * n, tail_moneyness=tm
    )
    # predicted p_above ≈ realized exceedance in every tail bin
    assert max(abs(b["pred"] - b["emp"]) for b in good.bins) < 0.02
    # a model that HALVES the scale badly underprices the tails
    bad = tail_calibration(
        spot=np.ones(n), sigma_hat=sig, y=y, params=[(loc, c * 0.5, nu)] * n, tail_moneyness=tm
    )
    assert max(abs(b["pred"] - b["emp"]) for b in bad.bins) > 0.05
    assert bad.tail_crps > good.tail_crps
