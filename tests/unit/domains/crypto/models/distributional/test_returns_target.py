"""Tests for event-level return-target extraction."""

import numpy as np
import pandas as pd

from sibyl.domains.crypto.models.distributional.returns_target import (
    ewma_sigma,
    extract_return_targets,
)


def test_ewma_sigma_causal_and_positive():
    lr = np.array([0.0, 0.01, -0.01, 0.05, -0.05], float)  # a vol spike at the end
    s = ewma_sigma(lr, lam=0.94)
    assert s.shape == lr.shape
    assert np.all(s[1:] > 0)  # defined after the first bar
    assert s[-1] > s[1]  # spike raised the vol estimate
    # causal: sigma[k] must not depend on returns after k
    s_trunc = ewma_sigma(lr[:4], lam=0.94)
    assert np.allclose(s_trunc, s[:4], equal_nan=True)


def test_extract_targets_forward_log_return():
    close = np.exp(np.cumsum(np.concatenate([[np.log(100.0)], np.full(199, 0.001)])))  # +0.1%/bar
    df = pd.DataFrame(
        {"timestamp": pd.date_range("2026-01-01", periods=200, freq="h", tz="UTC"), "close": close}
    )
    s = extract_return_targets(df, lookback=30, horizon_bars=10)
    assert s.y.shape == s.anchors.shape == s.sigma_hat.shape == s.spot.shape
    # constant +0.1%/bar → 10-bar forward log-return ≈ 0.01 everywhere
    assert np.allclose(s.y, 0.01, atol=1e-6)
    # anchors leave room for lookback behind and horizon ahead
    assert s.anchors.min() >= 30 - 1 and s.anchors.max() + 10 < 200


def test_sigma_hat_scales_with_horizon():
    # sigma_hat must be the HORIZON vol (sqrt(h)*1-bar vol) so the Student-t fit stays
    # stable at h>1. Same series, two horizons → sigma_hat ratio ≈ sqrt(h2/h1)=2 for 4/1.
    rng = np.random.default_rng(0)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, 500)))
    df = pd.DataFrame(
        {"timestamp": pd.date_range("2026-01-01", periods=500, freq="h", tz="UTC"), "close": close}
    )
    s1 = extract_return_targets(df, lookback=30, horizon_bars=1)
    s4 = extract_return_targets(df, lookback=30, horizon_bars=4)
    common = np.intersect1d(s1.anchors, s4.anchors)
    i1 = np.searchsorted(s1.anchors, common)
    i4 = np.searchsorted(s4.anchors, common)
    assert np.allclose(s4.sigma_hat[i4] / s1.sigma_hat[i1], 2.0, atol=1e-9)
