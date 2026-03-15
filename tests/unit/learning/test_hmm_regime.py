"""Tests for HMMRegimeDetector — existing HMM validation (Item 2.3).

No new production code — validates existing HMMRegimeDetector behavior
including Baum-Welch verification, state separation, stability checks,
save/load roundtrips, and edge cases.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.hmm_regime import HMMRegimeDetector

# Skip all tests if hmmlearn not installed
hmmlearn = pytest.importorskip("hmmlearn")


def _make_3regime_prices(n: int = 2000, seed: int = 42) -> np.ndarray:
    """Generate synthetic 3-regime price series.

    - First third: bull (positive drift, low vol)
    - Middle third: neutral (near-zero drift, moderate vol)
    - Last third: bear (negative drift, high vol)
    """
    rng = np.random.RandomState(seed)
    third = n // 3
    bull = rng.normal(0.002, 0.008, third)
    neutral = rng.normal(0.0, 0.015, third)
    bear = rng.normal(-0.002, 0.025, n - 2 * third)
    returns = np.concatenate([bull, neutral, bear])
    prices = 100 * np.exp(np.cumsum(returns))
    return prices


class TestBaumWelch:
    """Verify fitted model has expected HMM attributes."""

    def test_model_has_transmat(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        assert hasattr(detector._model, "transmat_")
        assert detector._model.transmat_.shape == (3, 3)

    def test_model_has_means(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        assert hasattr(detector._model, "means_")
        assert detector._model.means_.shape == (3, 2)  # 2 features

    def test_model_has_covars(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        assert hasattr(detector._model, "covars_")

    def test_transmat_rows_sum_to_one(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        row_sums = detector._model.transmat_.sum(axis=1)
        np.testing.assert_allclose(row_sums, 1.0, atol=1e-6)


class TestStateSeparation:
    def test_bull_mean_greater_than_bear(self) -> None:
        """State 0 (bull) should have higher mean return than state 2 (bear)."""
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)

        means = detector._model.means_[:, 0]
        # State order: ascending by mean return (0=bear, -1=bull)
        bear_idx = detector._state_order[0]
        bull_idx = detector._state_order[-1]
        assert means[bull_idx] > means[bear_idx]


class TestPredict:
    def test_predict_returns_dict_keys(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        result = detector.predict(prices[-100:])
        assert "hmm_regime" in result
        assert "hmm_bull_prob" in result
        assert "hmm_bear_prob" in result

    def test_predict_regime_in_range(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        result = detector.predict(prices[-100:])
        assert result["hmm_regime"] in {0.0, 1.0, 2.0}

    def test_predict_probabilities_valid(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        result = detector.predict(prices[-100:])
        assert 0.0 <= result["hmm_bull_prob"] <= 1.0
        assert 0.0 <= result["hmm_bear_prob"] <= 1.0

    def test_unfitted_returns_nan(self) -> None:
        detector = HMMRegimeDetector()
        result = detector.predict(np.array([100.0] * 50))
        assert math.isnan(result["hmm_regime"])

    def test_short_series_returns_nan(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        result = detector.predict(np.array([100.0] * 5))
        assert math.isnan(result["hmm_regime"])


class TestStabilityCheck:
    def test_well_separated_passes(self) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        assert detector.stability_check()

    def test_unfitted_fails(self) -> None:
        detector = HMMRegimeDetector()
        assert not detector.stability_check()


class TestSaveLoad:
    def test_roundtrip(self, tmp_path: Path) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)

        path = tmp_path / "hmm.json"
        detector.save(str(path))
        loaded = HMMRegimeDetector.load(str(path))

        assert loaded.fitted
        # Same prediction
        orig = detector.predict(prices[-100:])
        restored = loaded.predict(prices[-100:])
        assert orig["hmm_regime"] == restored["hmm_regime"]

    def test_save_creates_valid_json(self, tmp_path: Path) -> None:
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        path = tmp_path / "hmm.json"
        detector.save(str(path))
        data = json.loads(path.read_text())
        assert "means" in data
        assert "transmat" in data
        assert "state_order" in data


class TestEdgeCases:
    def test_insufficient_data_raises(self) -> None:
        detector = HMMRegimeDetector()
        with pytest.raises(ValueError, match="at least 60"):
            detector.fit(np.array([100.0] * 30))

    def test_nan_in_prices_handled(self) -> None:
        """NaN prices shouldn't crash predict (returns NaN defaults)."""
        detector = HMMRegimeDetector()
        prices = _make_3regime_prices()
        detector.fit(prices)
        bad_prices = np.array([100.0] * 20 + [float("nan")] * 5)
        result = detector.predict(bad_prices)
        # Should return without crashing (might be NaN or valid)
        assert "hmm_regime" in result

    def test_fitted_property(self) -> None:
        detector = HMMRegimeDetector()
        assert not detector.fitted
        detector.fit(_make_3regime_prices())
        assert detector.fitted
