"""Tests for Fama-French factor return fetcher and ETF fallback."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest


class TestFactorReturnFetcher:
    """Tests for FactorReturnFetcher (offline — no network calls)."""

    def test_parse_french_csv_daily(self) -> None:
        """Parse a minimal Kenneth French-format CSV."""
        from sibyl.domains.equities.data.factor_fetcher import FactorReturnFetcher

        csv_text = """
Some header text, ignore this

20200102,  0.84,  0.12, -0.33,  0.15,  0.02,  0.01
20200103, -0.45,  0.05,  0.10, -0.20,  0.08,  0.02
20200106,  1.20, -0.30,  0.25,  0.10, -0.05,  0.01

This is footer text
"""
        df = FactorReturnFetcher._parse_french_csv(csv_text, expected_cols=7)
        assert len(df) == 3
        assert "date_str" in df.columns
        assert "Mkt-RF" in df.columns
        assert df.iloc[0]["Mkt-RF"] == pytest.approx(0.84)

    def test_parse_french_csv_empty(self) -> None:
        """Parse empty or header-only CSV."""
        from sibyl.domains.equities.data.factor_fetcher import FactorReturnFetcher

        df = FactorReturnFetcher._parse_french_csv("Just text\nno data", expected_cols=7)
        assert df.empty


class TestConstructFactorsFromETFs:
    """Tests for the ETF-based factor construction fallback."""

    def _make_prices(self, n: int = 300, start: str = "2023-01-01") -> pd.DataFrame:
        dates = pd.bdate_range(start, periods=n)
        close = 100 + np.cumsum(np.random.default_rng(42).normal(0, 1, n))
        return pd.DataFrame({"date": dates, "close": close})

    def test_basic_construction(self) -> None:
        from sibyl.domains.equities.data.factor_fetcher import (
            construct_factors_from_etfs,
        )

        spy = self._make_prices()
        etfs = {
            "XLK": self._make_prices(),
            "XLF": self._make_prices(),
            "XLE": self._make_prices(),
            "XLV": self._make_prices(),
            "XLI": self._make_prices(),
        }
        factors = construct_factors_from_etfs(spy, etfs)

        assert "Mkt-RF" in factors.columns
        assert "SMB" in factors.columns
        assert "HML" in factors.columns
        assert "Mom" in factors.columns
        assert "RF" in factors.columns
        assert len(factors) > 0

    def test_too_few_etfs_returns_zero_factors(self) -> None:
        from sibyl.domains.equities.data.factor_fetcher import (
            construct_factors_from_etfs,
        )

        spy = self._make_prices()
        etfs = {"XLK": self._make_prices()}
        factors = construct_factors_from_etfs(spy, etfs)

        assert "Mkt-RF" in factors.columns
        assert "SMB" in factors.columns
        assert factors["SMB"].abs().sum() == 0.0  # All zero


class TestLabelingResidual:
    """Tests for multi-factor residualization in labeling.py."""

    def _make_factor_returns(self, n: int = 500) -> pd.DataFrame:
        rng = np.random.default_rng(42)
        dates = pd.bdate_range("2022-01-01", periods=n)
        return pd.DataFrame(
            {
                "Mkt-RF": rng.normal(0.0004, 0.01, n),
                "SMB": rng.normal(0.0001, 0.005, n),
                "HML": rng.normal(0.0001, 0.005, n),
                "RMW": rng.normal(0.0001, 0.003, n),
                "CMA": rng.normal(0.0001, 0.003, n),
                "Mom": rng.normal(0.0002, 0.007, n),
                "RF": np.full(n, 0.0002),
            },
            index=dates,
        )

    def _make_prices(self, ticker: str, n: int = 500) -> pd.DataFrame:
        rng = np.random.default_rng(hash(ticker) % 2**31)
        dates = pd.bdate_range("2022-01-01", periods=n)
        close = 100 + np.cumsum(rng.normal(0.0005, 0.015, n))
        return pd.DataFrame({"date": dates, "close": close.clip(1)})

    def test_residualize_with_betas_basic(self) -> None:
        from sibyl.domains.equities.labeling import TargetGenerator

        tg = TargetGenerator()
        factors = self._make_factor_returns()

        # Build forward returns for a few tickers
        fwd_df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2023-06-01", "2023-06-01", "2023-09-01"]),
                "ticker": ["AAPL", "MSFT", "AAPL"],
                "fwd_return": [0.15, 0.10, -0.05],
            }
        )

        daily_prices = {
            "AAPL": self._make_prices("AAPL"),
            "MSFT": self._make_prices("MSFT"),
        }

        result = tg.residualize_with_betas(
            fwd_df,
            daily_prices,
            factors,
            horizon=126,
            window=252,
        )

        assert len(result) == 3
        # Residualized returns should differ from raw
        assert not np.allclose(result["fwd_return"].values, fwd_df["fwd_return"].values)

    def test_residualize_insufficient_history(self) -> None:
        """Returns unchanged when not enough factor history."""
        from sibyl.domains.equities.labeling import TargetGenerator

        tg = TargetGenerator()
        # Only 10 factor rows — insufficient
        factors = self._make_factor_returns(n=10)

        fwd_df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2022-01-15"]),
                "ticker": ["AAPL"],
                "fwd_return": [0.10],
            }
        )
        daily_prices = {"AAPL": self._make_prices("AAPL", n=10)}

        result = tg.residualize_with_betas(fwd_df, daily_prices, factors)
        # Not enough history -> fwd_return unchanged
        assert result["fwd_return"].iloc[0] == pytest.approx(0.10)


class TestTrainerV8Config:
    """Tests for v8 config flags."""

    def test_v8_preset_has_all_flags(self) -> None:
        from sibyl.domains.equities.trainer import EquitiesTrainerConfig

        cfg = EquitiesTrainerConfig.v8_alpha_preset()
        assert cfg.residualize_target is True
        # rank_normalize and use_meta_features off by default per v8 ablation
        # (rank norm hurts IC, meta-features neutral — enable individually)
        assert cfg.rank_normalize is False
        assert cfg.use_meta_features is False
        assert cfg.compute_pbo is True
        assert cfg.quality_gate_pct == 0.0  # off by default per preset
        assert cfg.options_nan_threshold == 0.70
        assert cfg.model_type == "lambdarank"

    def test_v8_preset_overrides(self) -> None:
        from sibyl.domains.equities.trainer import EquitiesTrainerConfig

        cfg = EquitiesTrainerConfig.v8_alpha_preset(
            residualize_target=False,
            output_dir="models/test_v8",
        )
        assert cfg.residualize_target is False
        assert cfg.output_dir == "models/test_v8"

    def test_value_preset_unchanged(self) -> None:
        from sibyl.domains.equities.trainer import EquitiesTrainerConfig

        cfg = EquitiesTrainerConfig.value_preset()
        assert cfg.target_horizon_days == 126
        assert cfg.residualize_target is False  # default off
        assert cfg.rank_normalize is False
