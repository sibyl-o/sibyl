"""Tests for alpha orthogonalizer."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.alpha_orthogonalizer import AlphaOrthogonalizer


class TestAlphaOrthogonalizer:
    def _make_betas(self) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "Mkt-RF": [1.2, 0.8, 1.0, 1.5, 0.6],
                "SMB": [0.3, -0.1, 0.0, 0.5, -0.2],
                "HML": [-0.5, 0.3, 0.1, -0.8, 0.4],
            },
            index=["AAPL", "MSFT", "GOOG", "TSLA", "JNJ"],
        )

    def test_no_factor_betas_returns_raw(self) -> None:
        orth = AlphaOrthogonalizer()
        raw = {"AAPL": 0.7, "MSFT": 0.6}
        result = orth.orthogonalize(raw, factor_betas=None)
        assert result.scores == raw
        assert result.r_squared == 0.0

    def test_orthogonalize_with_regression(self) -> None:
        orth = AlphaOrthogonalizer()
        raw = {"AAPL": 0.72, "MSFT": 0.65, "GOOG": 0.58, "TSLA": 0.80, "JNJ": 0.52}
        betas = self._make_betas()

        result = orth.orthogonalize(raw, factor_betas=betas)

        assert len(result.scores) == 5
        assert result.r_squared >= 0.0
        assert len(result.factor_exposure_removed) > 0
        # Pure alphas should have less cross-sectional variance from factors
        raw_vals = np.array([raw[t] for t in sorted(raw)])
        pure_vals = np.array([result.scores[t] for t in sorted(result.scores)])
        assert pure_vals.std() <= raw_vals.std() + 0.1  # Shouldn't increase much

    def test_orthogonalize_with_factor_returns(self) -> None:
        orth = AlphaOrthogonalizer()
        raw = {"AAPL": 0.72, "MSFT": 0.65, "GOOG": 0.58, "TSLA": 0.80, "JNJ": 0.52}
        betas = self._make_betas()
        factor_rets = pd.Series(
            {"Mkt-RF": 0.05, "SMB": 0.01, "HML": -0.02},
        )

        result = orth.orthogonalize(raw, factor_betas=betas, factor_returns=factor_rets)

        assert len(result.scores) == 5
        # Subtracting factor exposure should change scores
        for t in raw:
            assert result.scores[t] != pytest.approx(raw[t], abs=0.001)

    def test_too_few_tickers_returns_raw(self) -> None:
        orth = AlphaOrthogonalizer()
        raw = {"AAPL": 0.7, "MSFT": 0.6}
        betas = self._make_betas()

        result = orth.orthogonalize(raw, factor_betas=betas)
        # Only 2 tickers overlap, too few for regression
        assert result.scores == raw

    def test_tickers_not_in_betas_kept(self) -> None:
        orth = AlphaOrthogonalizer()
        raw = {
            "AAPL": 0.72,
            "MSFT": 0.65,
            "GOOG": 0.58,
            "TSLA": 0.80,
            "JNJ": 0.52,
            "UNKNOWN": 0.50,
        }
        betas = self._make_betas()

        result = orth.orthogonalize(raw, factor_betas=betas)
        assert "UNKNOWN" in result.scores
        assert result.scores["UNKNOWN"] == 0.50  # Unchanged


class TestCombineOrthogonalized:
    def test_single_alpha_set(self) -> None:
        alphas = [{"AAPL": 0.1, "MSFT": -0.05}]
        combined = AlphaOrthogonalizer.combine_orthogonalized(alphas)
        assert combined["AAPL"] == pytest.approx(0.1)

    def test_equal_weight_combination(self) -> None:
        alpha1 = {"AAPL": 0.10, "MSFT": 0.05}
        alpha2 = {"AAPL": 0.20, "MSFT": -0.05}
        combined = AlphaOrthogonalizer.combine_orthogonalized(
            [alpha1, alpha2],
            weights=[1.0, 1.0],
        )
        assert combined["AAPL"] == pytest.approx(0.15)
        assert combined["MSFT"] == pytest.approx(0.0)

    def test_empty_returns_empty(self) -> None:
        assert AlphaOrthogonalizer.combine_orthogonalized([]) == {}


class TestEarningsSeasonIntensity:
    def test_peak_january(self) -> None:
        from sibyl.domains.equities.regime_features import (
            compute_earnings_season_intensity,
        )

        from datetime import datetime

        intensity = compute_earnings_season_intensity(datetime(2024, 1, 25))
        assert intensity > 0.4  # Peak Q4 earnings season

    def test_peak_april(self) -> None:
        from sibyl.domains.equities.regime_features import (
            compute_earnings_season_intensity,
        )

        from datetime import datetime

        intensity = compute_earnings_season_intensity(datetime(2024, 4, 22))
        assert intensity > 0.4

    def test_off_season(self) -> None:
        from sibyl.domains.equities.regime_features import (
            compute_earnings_season_intensity,
        )

        from datetime import datetime

        intensity = compute_earnings_season_intensity(datetime(2024, 3, 15))
        assert intensity == 0.0  # March is off-season

    def test_ramp_period(self) -> None:
        from sibyl.domains.equities.regime_features import (
            compute_earnings_season_intensity,
        )

        from datetime import datetime

        intensity = compute_earnings_season_intensity(datetime(2024, 1, 10))
        assert intensity == pytest.approx(0.2)  # Ramp-up before peak
