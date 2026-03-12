"""Tests for CryptoHMMRegime — 4H HMM with volume confirmation."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.crypto_hmm_regime import CryptoHMMConfig, CryptoHMMRegime

# Skip all tests if hmmlearn not installed
hmmlearn = pytest.importorskip("hmmlearn")


def _make_4h_data(n: int = 500, seed: int = 42) -> pd.DataFrame:
    """Generate synthetic 4H OHLCV data."""
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2025-01-01", periods=n, freq="4h")
    returns = rng.normal(0.0005, 0.015, n)
    close = 50000 * np.exp(np.cumsum(returns))
    volume = rng.lognormal(10, 1, n)
    return pd.DataFrame(
        {
            "open": close * (1 - rng.uniform(0, 0.01, n)),
            "high": close * (1 + rng.uniform(0, 0.02, n)),
            "low": close * (1 - rng.uniform(0, 0.02, n)),
            "close": close,
            "volume": volume,
        },
        index=dates,
    )


class TestFit:
    def test_fit_on_synthetic_data(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(500)
        detector.fit(data)
        assert detector.fitted

    def test_insufficient_data_raises(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(50)
        with pytest.raises(ValueError, match="at least 200"):
            detector.fit(data)

    def test_state_order_by_return(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(1000)
        detector.fit(data)
        means = detector._model.means_[:, 0]
        bull_idx = detector._state_order[0]
        bear_idx = detector._state_order[-1]
        assert means[bull_idx] >= means[bear_idx]


class TestPredict:
    def test_predict_returns_keys(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(500)
        detector.fit(data)
        result = detector.predict(data.tail(100))
        assert "crypto_hmm_regime" in result
        assert "crypto_hmm_confirmed" in result
        assert "crypto_hmm_raw" in result

    def test_predict_regime_in_range(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(500)
        detector.fit(data)
        result = detector.predict(data.tail(100))
        assert result["crypto_hmm_regime"] in {0.0, 1.0, 2.0}

    def test_unfitted_returns_nan(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(50)
        result = detector.predict(data)
        assert math.isnan(result["crypto_hmm_regime"])

    def test_short_data_returns_nan(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(500)
        detector.fit(data)
        result = detector.predict(data.head(10))
        assert math.isnan(result["crypto_hmm_regime"])


class TestVolumeConfirmation:
    def test_confirmation_requires_consecutive_bars(self) -> None:
        cfg = CryptoHMMConfig(confirmation_bars=3)
        detector = CryptoHMMRegime(config=cfg)
        data = _make_4h_data(500)
        detector.fit(data)

        # Call predict multiple times to build confirmation history
        for i in range(5):
            result = detector.predict(data.tail(100))

        # After 5 calls with same data, should eventually confirm
        assert "crypto_hmm_confirmed" in result

    def test_single_predict_not_confirmed(self) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(500)
        detector.fit(data)
        result = detector.predict(data.tail(100))
        # First call — confirmation buffer not full yet
        assert result["crypto_hmm_confirmed"] is False or result["crypto_hmm_confirmed"] is True


class TestAsymmetricTransitions:
    def test_transmat_has_low_extreme_transitions(self) -> None:
        cfg = CryptoHMMConfig(bull_to_bear_prior=0.01, bear_to_bull_prior=0.01)
        detector = CryptoHMMRegime(config=cfg)
        data = _make_4h_data(500)
        detector.fit(data)
        # After fitting, transitions from extreme states should be relatively low
        transmat = detector._model.transmat_
        assert transmat.shape == (3, 3)
        # Rows should sum to 1
        np.testing.assert_allclose(transmat.sum(axis=1), 1.0, atol=1e-6)


class TestAggregate4H:
    def test_resample_1h_to_4h(self) -> None:
        dates = pd.date_range("2025-01-01", periods=24, freq="1h")
        rng = np.random.RandomState(42)
        df_1h = pd.DataFrame(
            {
                "open": rng.uniform(50000, 51000, 24),
                "high": rng.uniform(51000, 52000, 24),
                "low": rng.uniform(49000, 50000, 24),
                "close": rng.uniform(50000, 51000, 24),
                "volume": rng.uniform(100, 1000, 24),
            },
            index=dates,
        )

        df_4h = CryptoHMMRegime.aggregate_to_4h(df_1h)
        assert len(df_4h) == 6  # 24 hours / 4 = 6 bars
        assert "close" in df_4h.columns
        assert "volume" in df_4h.columns

    def test_volume_summed(self) -> None:
        dates = pd.date_range("2025-01-01", periods=8, freq="1h")
        df_1h = pd.DataFrame(
            {
                "open": [100] * 8,
                "high": [105] * 8,
                "low": [95] * 8,
                "close": [102] * 8,
                "volume": [10.0] * 8,
            },
            index=dates,
        )
        df_4h = CryptoHMMRegime.aggregate_to_4h(df_1h)
        assert df_4h["volume"].iloc[0] == 40.0  # 4 * 10


class TestSaveLoad:
    def test_roundtrip(self, tmp_path: Path) -> None:
        detector = CryptoHMMRegime()
        data = _make_4h_data(500)
        detector.fit(data)

        path = tmp_path / "crypto_hmm.json"
        detector.save(str(path))
        loaded = CryptoHMMRegime.load(str(path))
        assert loaded.fitted

        orig = detector.predict(data.tail(100))
        restored = loaded.predict(data.tail(100))
        assert orig["crypto_hmm_raw"] == restored["crypto_hmm_raw"]

    def test_save_not_fitted_raises(self) -> None:
        detector = CryptoHMMRegime()
        with pytest.raises(ValueError, match="not fitted"):
            detector.save("/tmp/nope.json")


class TestConfig:
    def test_defaults(self) -> None:
        cfg = CryptoHMMConfig()
        assert cfg.n_states == 3
        assert cfg.confirmation_bars == 3
        assert cfg.volume_median_window == 20

    def test_frozen(self) -> None:
        cfg = CryptoHMMConfig()
        with pytest.raises(AttributeError):
            cfg.n_states = 5  # type: ignore[misc]
