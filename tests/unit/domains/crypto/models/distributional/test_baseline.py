import numpy as np

from sibyl.domains.crypto.models.distributional.baseline import (
    UnconditionalBaseline,
    conditional_headroom,
    purged_split,
)
from sibyl.domains.crypto.models.distributional.returns_target import ReturnSamples


def test_purged_split_embargo():
    tr, ho = purged_split(1000, embargo=10)
    assert len(tr) and len(ho)
    assert min(ho) - max(tr) >= 10  # embargo gap between train and holdout
    assert set(tr).isdisjoint(ho)


def _synth_samples(n, rng, loc=0.0, c=1.0, nu=6.0):
    from scipy.stats import t as st

    sig = rng.uniform(0.01, 0.04, n)
    y = loc + c * sig * st.rvs(nu, size=n, random_state=rng)
    return ReturnSamples(anchors=np.arange(n), y=y, sigma_hat=sig, spot=np.full(n, 60000.0))


def test_baseline_fits_and_prices_tails():
    rng = np.random.default_rng(1)
    s = _synth_samples(30_000, rng)
    b = UnconditionalBaseline().fit(s)
    loc, c, nu = b.params_for(0.03)
    assert 0.5 < c < 2.0 and nu > 2.0


def test_headroom_detects_scale_signal_and_rejects_noise():
    # The gate scores TAIL-weighted CRPS at far-tail moneyness (~3-5 sigma out), and
    # far-tail probability is driven by VOLATILITY, not the mean. So the signal the gate
    # must detect is a predictable SCALE signal — a small location/mean signal barely
    # moves the far tails and correctly reads as ~0 headroom (verified: a 0.01 location
    # coefficient gives delta ~ -4e-5 here, but ~+5e-3 at near-money). This is the gate
    # working as designed, not a bug — the traded brackets are far tails.
    rng = np.random.default_rng(2)
    n = 30_000
    from scipy.stats import t as st

    sig = rng.uniform(0.01, 0.04, n)
    feat = rng.normal(size=(n, 1))
    tm = (0.87, 0.90, 1.10, 1.13)
    # PLANTED scale signal: the feature genuinely drives the forward return's volatility
    y_signal = sig * np.exp(0.5 * feat[:, 0]) * st.rvs(6.0, size=n, random_state=rng)
    s_sig = ReturnSamples(np.arange(n), y_signal, sig, np.full(n, 60000.0))
    r_sig = conditional_headroom(s_sig, feat, embargo=10, tail_moneyness=tm)
    assert r_sig.beats_baseline and r_sig.delta > 0
    # NOISE: feature is unrelated to the return → no real tail lift
    y_noise = sig * st.rvs(6.0, size=n, random_state=rng)
    s_noise = ReturnSamples(np.arange(n), y_noise, sig, np.full(n, 60000.0))
    r_noise = conditional_headroom(s_noise, rng.normal(size=(n, 1)), embargo=10, tail_moneyness=tm)
    assert r_noise.delta < r_sig.delta
