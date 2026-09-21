"""Tests for Gu-Kelly-Xiu 94 firm characteristics calculator."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.firm_characteristics import (
    FirmCharacteristicsCalculator,
    FirmCharConfig,
    FirmCharResult,
    _is_nan,
    _safe_div,
    _safe_growth,
    _safe_sub,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_price_df(n: int = 300, seed: int = 42) -> pd.DataFrame:
    """Create a synthetic OHLCV price DataFrame."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n)
    close = 100.0 * np.cumprod(1 + rng.normal(0.0003, 0.015, n))
    volume = rng.integers(100_000, 10_000_000, size=n).astype(float)
    return pd.DataFrame(
        {
            "close": close,
            "volume": volume,
            "high": close * (1 + rng.uniform(0, 0.02, n)),
            "low": close * (1 - rng.uniform(0, 0.02, n)),
        },
        index=dates,
    )


def _make_fundamentals(**overrides: float) -> dict[str, float]:
    """Create a standard fundamental dict with sensible defaults."""
    base = {
        "market_cap": 5e10,
        "book_equity": 2e10,
        "net_income": 5e9,
        "operating_cash_flow": 6e9,
        "revenue": 8e10,
        "total_debt": 1e10,
        "total_assets": 6e10,
        "cash": 3e9,
        "ebitda": 1.2e10,
        "enterprise_value": 5.8e10,
        "shares_outstanding": 1e9,
        "gross_profit": 4e10,
        "operating_income": 1.5e10,
        "dividend_yield": 0.012,
        "capex": 3e9,
        "rd_expense": 2e9,
        "inventory": 5e9,
        "prev_inventory": 4.5e9,
        "ppe": 2e10,
        "prev_ppe": 1.8e10,
        "prev_total_assets": 5.5e10,
        "acquisitions": 1e9,
        "short_interest": 5e7,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# TestFirmCharConfig
# ---------------------------------------------------------------------------


class TestFirmCharConfig:
    def test_defaults(self):
        cfg = FirmCharConfig()
        assert cfg.lookback_months == 12
        assert cfg.min_price == 5.0
        assert cfg.min_market_cap == 1e8
        assert cfg.winsorize_pct == 0.01

    def test_custom(self):
        cfg = FirmCharConfig(
            lookback_months=6,
            min_price=10.0,
            min_market_cap=5e8,
            winsorize_pct=0.05,
        )
        assert cfg.lookback_months == 6
        assert cfg.min_price == 10.0
        assert cfg.min_market_cap == 5e8
        assert cfg.winsorize_pct == 0.05

    def test_frozen(self):
        cfg = FirmCharConfig()
        with pytest.raises(AttributeError):
            cfg.lookback_months = 24


# ---------------------------------------------------------------------------
# TestFirmCharResult
# ---------------------------------------------------------------------------


class TestFirmCharResult:
    def test_creation(self):
        r = FirmCharResult(ticker="AAPL", date="2025-06-15")
        assert r.ticker == "AAPL"
        assert r.date == "2025-06-15"
        assert r.characteristics == {}
        assert r.n_valid == 0
        assert r.category_counts == {}

    def test_mutable(self):
        r = FirmCharResult(ticker="X", date="2025-01-01")
        r.n_valid = 42
        r.characteristics = {"beta": 1.1}
        assert r.n_valid == 42
        assert r.characteristics["beta"] == 1.1


# ---------------------------------------------------------------------------
# TestHelpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_is_nan_true(self):
        assert _is_nan(np.nan) is True
        assert _is_nan(float("nan")) is True
        assert _is_nan(None) is True

    def test_is_nan_false(self):
        assert _is_nan(0.0) is False
        assert _is_nan(1.5) is False

    def test_safe_div_normal(self):
        assert _safe_div(10.0, 5.0) == pytest.approx(2.0)

    def test_safe_div_nan(self):
        assert _is_nan(_safe_div(np.nan, 5.0))
        assert _is_nan(_safe_div(5.0, np.nan))
        assert _is_nan(_safe_div(5.0, 0.0))

    def test_safe_sub(self):
        assert _safe_sub(10.0, 3.0) == pytest.approx(7.0)
        assert _is_nan(_safe_sub(np.nan, 3.0))

    def test_safe_growth(self):
        assert _safe_growth(110.0, 100.0) == pytest.approx(0.1)
        assert _is_nan(_safe_growth(np.nan, 100.0))
        assert _is_nan(_safe_growth(100.0, 0.0))


# ---------------------------------------------------------------------------
# TestMomentumFeatures
# ---------------------------------------------------------------------------


class TestMomentumFeatures:
    def test_sufficient_data(self):
        calc = FirmCharacteristicsCalculator()
        pdf = _make_price_df(n=300)
        mom = calc.momentum_features(pdf["close"])
        assert "ret_1m" in mom
        assert "ret_3m" in mom
        assert "ret_6m" in mom
        assert "ret_12m" in mom
        assert "ret_12_1m" in mom
        assert "high_52w_ratio" in mom
        assert "momentum_quality" in mom
        assert len(mom) == 12

    def test_insufficient_data(self):
        calc = FirmCharacteristicsCalculator()
        mom = calc.momentum_features(pd.Series(dtype=float))
        assert len(mom) == 12
        assert all(_is_nan(v) for v in mom.values())

    def test_single_point(self):
        calc = FirmCharacteristicsCalculator()
        mom = calc.momentum_features(pd.Series([100.0]))
        assert len(mom) == 12
        assert all(_is_nan(v) for v in mom.values())

    def test_short_series(self):
        calc = FirmCharacteristicsCalculator()
        prices = pd.Series([100.0, 105.0, 110.0, 108.0, 112.0, 115.0])
        mom = calc.momentum_features(prices)
        # Should not have enough for 1m return (needs 21+ bars)
        assert _is_nan(mom["ret_1m"])
        # But high_52w_ratio should work with short series
        assert not _is_nan(mom["high_52w_ratio"])

    def test_high_52w_ratio_bounds(self):
        """Price at 52-week high should give ratio ~1.0."""
        calc = FirmCharacteristicsCalculator()
        prices = pd.Series(np.linspace(80, 100, 252))  # Trending up to new high
        mom = calc.momentum_features(prices)
        assert mom["high_52w_ratio"] == pytest.approx(1.0, abs=0.01)

    def test_momentum_quality_all_up(self):
        """Steadily rising prices should give high momentum quality."""
        calc = FirmCharacteristicsCalculator()
        # 252 days of steady growth
        prices = pd.Series(100.0 * np.cumprod(1 + np.full(252, 0.002)))
        mom = calc.momentum_features(prices)
        assert mom["momentum_quality"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# TestValueFeatures
# ---------------------------------------------------------------------------


class TestValueFeatures:
    def test_all_present(self):
        calc = FirmCharacteristicsCalculator()
        fund = _make_fundamentals()
        val = calc.value_features(fund)
        assert len(val) == 8
        assert "book_to_market" in val
        assert "earnings_yield" in val
        assert "cash_flow_yield" in val
        assert "dividend_yield" in val
        assert "sales_to_price" in val
        assert "enterprise_value_multiple" in val
        assert "book_leverage" in val
        assert "net_debt_to_ebitda" in val

    def test_book_to_market_correctness(self):
        calc = FirmCharacteristicsCalculator()
        fund = _make_fundamentals(book_equity=2e10, market_cap=5e10)
        val = calc.value_features(fund)
        assert val["book_to_market"] == pytest.approx(0.4)

    def test_missing_fundamentals(self):
        calc = FirmCharacteristicsCalculator()
        val = calc.value_features({})
        assert len(val) == 8
        assert all(_is_nan(v) for v in val.values())


# ---------------------------------------------------------------------------
# TestSizeFeatures
# ---------------------------------------------------------------------------


class TestSizeFeatures:
    def test_basic(self):
        calc = FirmCharacteristicsCalculator()
        sz = calc.size_features(5e10, 1e9, _make_fundamentals())
        assert len(sz) == 4
        assert sz["log_market_cap"] == pytest.approx(np.log(5e10))

    def test_zero_market_cap(self):
        calc = FirmCharacteristicsCalculator()
        sz = calc.size_features(0.0, 0.0)
        assert _is_nan(sz["log_market_cap"])

    def test_market_cap_rank_placeholder(self):
        calc = FirmCharacteristicsCalculator()
        sz = calc.size_features(1e10, 1e8)
        assert _is_nan(sz["market_cap_rank"])


# ---------------------------------------------------------------------------
# TestVolatilityFeatures
# ---------------------------------------------------------------------------


class TestVolatilityFeatures:
    def test_sufficient_data(self):
        calc = FirmCharacteristicsCalculator()
        returns = _make_price_df(300)["close"].pct_change().dropna()
        vol = calc.volatility_features(returns)
        assert len(vol) == 8
        assert not _is_nan(vol["realized_vol_1m"])
        assert not _is_nan(vol["total_vol"])
        assert not _is_nan(vol["downside_vol"])
        assert not _is_nan(vol["skewness"])

    def test_empty_returns(self):
        calc = FirmCharacteristicsCalculator()
        vol = calc.volatility_features(pd.Series(dtype=float))
        assert len(vol) == 8
        assert all(_is_nan(v) for v in vol.values())

    def test_vol_annualization(self):
        """Realized vol should be annualized (multiply by sqrt(252))."""
        calc = FirmCharacteristicsCalculator()
        rng = np.random.default_rng(99)
        daily_vol = 0.02
        returns = pd.Series(rng.normal(0, daily_vol, 63))
        vol = calc.volatility_features(returns)
        ann_factor = np.sqrt(252)
        expected_approx = daily_vol * ann_factor
        assert vol["realized_vol_3m"] == pytest.approx(expected_approx, rel=0.3)

    def test_max_daily_return(self):
        calc = FirmCharacteristicsCalculator()
        returns = pd.Series([0.01, -0.02, 0.05, -0.01, 0.03])
        vol = calc.volatility_features(returns)
        assert vol["max_daily_return"] == pytest.approx(0.05)


# ---------------------------------------------------------------------------
# TestLiquidityFeatures
# ---------------------------------------------------------------------------


class TestLiquidityFeatures:
    def test_amihud_formula(self):
        """Amihud illiquidity = mean(|return| / dollar_volume)."""
        calc = FirmCharacteristicsCalculator()
        prices = pd.Series([100.0, 102.0, 101.0, 103.0, 105.0])
        volume = pd.Series([1e6, 1e6, 1e6, 1e6, 1e6])
        liq = calc.liquidity_features(prices, volume)
        assert not _is_nan(liq["amihud_illiquidity"])
        assert liq["amihud_illiquidity"] > 0

    def test_amihud_correctness(self):
        """Verify Amihud against manual computation."""
        calc = FirmCharacteristicsCalculator()
        prices = pd.Series([100.0, 110.0, 100.0])  # +10%, -9.09%
        volume = pd.Series([1e6, 1e6, 1e6])
        liq = calc.liquidity_features(prices, volume)
        # ret: [0.10, -0.0909], dollar_vol: [110*1e6, 100*1e6]
        # amihud: mean(0.10/110e6, 0.0909/100e6)
        expected = np.mean([0.10 / (110.0 * 1e6), abs(-10.0 / 110.0) / (100.0 * 1e6)])
        assert liq["amihud_illiquidity"] == pytest.approx(expected, rel=1e-4)

    def test_zero_volume(self):
        """Zero volume should produce NaN or zero for volume-dependent features."""
        calc = FirmCharacteristicsCalculator()
        prices = pd.Series([100.0, 101.0, 102.0])
        volume = pd.Series([0.0, 0.0, 0.0])
        liq = calc.liquidity_features(prices, volume)
        assert liq["zero_trading_days"] == pytest.approx(1.0)

    def test_roll_spread_positive(self):
        """Roll spread requires negative autocovariance of price changes."""
        calc = FirmCharacteristicsCalculator()
        # Alternating prices create negative autocovariance in price changes
        prices = pd.Series([100, 102, 100, 102, 100, 102, 100, 102, 100, 102])
        volume = pd.Series([1e6] * 10)
        liq = calc.liquidity_features(prices, volume)
        assert liq["roll_spread"] > 0

    def test_roll_spread_zero_trending(self):
        """Trending prices should give zero Roll spread (positive autocov)."""
        calc = FirmCharacteristicsCalculator()
        prices = pd.Series(np.linspace(100, 120, 20))
        volume = pd.Series([1e6] * 20)
        liq = calc.liquidity_features(prices, volume)
        assert liq["roll_spread"] == pytest.approx(0.0)

    def test_empty_series(self):
        calc = FirmCharacteristicsCalculator()
        liq = calc.liquidity_features(pd.Series(dtype=float), pd.Series(dtype=float))
        assert len(liq) == 6
        assert all(_is_nan(v) for v in liq.values())


# ---------------------------------------------------------------------------
# TestProfitabilityFeatures
# ---------------------------------------------------------------------------


class TestProfitabilityFeatures:
    def test_all_present(self):
        calc = FirmCharacteristicsCalculator()
        prof = calc.profitability_features(_make_fundamentals())
        assert len(prof) == 8
        for key in [
            "roe",
            "roa",
            "gross_profit_margin",
            "operating_margin",
            "asset_turnover",
            "cash_flow_to_assets",
            "accruals",
            "earnings_quality",
        ]:
            assert key in prof
            assert not _is_nan(prof[key])

    def test_roe_correctness(self):
        calc = FirmCharacteristicsCalculator()
        fund = _make_fundamentals(net_income=1e9, book_equity=1e10)
        prof = calc.profitability_features(fund)
        assert prof["roe"] == pytest.approx(0.1)

    def test_accruals_sloan(self):
        """Accruals = (NI - OCF) / TA per Sloan (1996)."""
        calc = FirmCharacteristicsCalculator()
        fund = _make_fundamentals(
            net_income=5e9,
            operating_cash_flow=6e9,
            total_assets=6e10,
        )
        prof = calc.profitability_features(fund)
        expected = (5e9 - 6e9) / 6e10
        assert prof["accruals"] == pytest.approx(expected)


# ---------------------------------------------------------------------------
# TestInvestmentFeatures
# ---------------------------------------------------------------------------


class TestInvestmentFeatures:
    def test_asset_growth(self):
        calc = FirmCharacteristicsCalculator()
        fund = _make_fundamentals(total_assets=6e10, prev_total_assets=5e10)
        inv = calc.investment_features(fund)
        assert inv["asset_growth"] == pytest.approx(0.2)  # (60-50)/50

    def test_missing_prev(self):
        calc = FirmCharacteristicsCalculator()
        inv = calc.investment_features({"total_assets": 1e10})
        assert _is_nan(inv["asset_growth"])
        assert len(inv) == 6


# ---------------------------------------------------------------------------
# TestFrictionFeatures
# ---------------------------------------------------------------------------


class TestFrictionFeatures:
    def test_all_keys(self):
        calc = FirmCharacteristicsCalculator()
        pdf = _make_price_df(50)
        fric = calc.friction_features(pdf["close"], pdf["volume"], _make_fundamentals())
        assert len(fric) == 5
        for key in [
            "bid_ask_est",
            "price_impact",
            "turnover_volatility",
            "short_interest_ratio",
            "days_to_cover",
        ]:
            assert key in fric

    def test_short_interest_ratio(self):
        calc = FirmCharacteristicsCalculator()
        fund = _make_fundamentals(short_interest=5e7, shares_outstanding=1e9)
        fric = calc.friction_features(pd.Series([100.0, 101.0]), pd.Series([1e6, 1e6]), fund)
        assert fric["short_interest_ratio"] == pytest.approx(0.05)


# ---------------------------------------------------------------------------
# TestRiskFeatures
# ---------------------------------------------------------------------------


class TestRiskFeatures:
    def test_beta_known(self):
        """Beta of the market against itself should be ~1.0."""
        calc = FirmCharacteristicsCalculator()
        rng = np.random.default_rng(42)
        # Date-indexed: `risk_features` aligns on session labels, and a
        # RangeIndex cannot express a session. Production always supplies one.
        _idx = pd.bdate_range("2024-01-02", periods=252, tz="UTC")
        market = pd.Series(rng.normal(0.0005, 0.01, 252), index=_idx)
        # Stock = market + small noise → beta ≈ 1
        stock = market + pd.Series(rng.normal(0, 0.002, 252), index=_idx)
        risk = calc.risk_features(stock, market)
        assert risk["beta"] == pytest.approx(1.0, abs=0.15)

    def test_beta_squared(self):
        calc = FirmCharacteristicsCalculator()
        rng = np.random.default_rng(42)
        _idx2 = pd.bdate_range("2024-01-02", periods=252, tz="UTC")
        market = pd.Series(rng.normal(0, 0.01, 252), index=_idx2)
        stock = 1.5 * market + pd.Series(rng.normal(0, 0.003, 252), index=_idx2)
        risk = calc.risk_features(stock, market)
        assert risk["beta_squared"] == pytest.approx(risk["beta"] ** 2)

    def test_no_market_returns(self):
        calc = FirmCharacteristicsCalculator()
        rng = np.random.default_rng(42)
        stock = pd.Series(rng.normal(0, 0.01, 100))
        risk = calc.risk_features(stock, pd.Series(dtype=float))
        assert _is_nan(risk["beta"])
        assert not _is_nan(risk["tail_risk"])
        assert not _is_nan(risk["max_drawdown"])

    def test_tail_risk(self):
        calc = FirmCharacteristicsCalculator()
        returns = pd.Series(np.linspace(-0.10, 0.10, 100))
        risk = calc.risk_features(returns, pd.Series(dtype=float))
        # 5th percentile of uniform -0.10 to 0.10
        assert risk["tail_risk"] == pytest.approx(-0.10 + 0.05 * 0.20, abs=0.01)

    def test_max_drawdown(self):
        calc = FirmCharacteristicsCalculator()
        # Up 10%, then down 20% from peak → drawdown = -20%
        returns = pd.Series([0.05, 0.05, -0.10, -0.10, 0.02])
        risk = calc.risk_features(returns, pd.Series(dtype=float))
        assert risk["max_drawdown"] < 0

    def test_few_returns(self):
        calc = FirmCharacteristicsCalculator()
        risk = calc.risk_features(pd.Series([0.01, 0.02]), pd.Series(dtype=float))
        assert all(_is_nan(v) for v in risk.values())


# ---------------------------------------------------------------------------
# TestWinsorize
# ---------------------------------------------------------------------------


class TestWinsorize:
    def test_clips_extremes(self):
        calc = FirmCharacteristicsCalculator(FirmCharConfig(winsorize_pct=0.1))
        values = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 100.0])
        result = calc._winsorize(values)
        # 100 should be clipped down to the 90th percentile
        assert result[-1] < 100.0
        assert result[-1] == pytest.approx(np.percentile(values, 90))

    def test_preserves_nan(self):
        calc = FirmCharacteristicsCalculator(FirmCharConfig(winsorize_pct=0.1))
        values = np.array([1.0, np.nan, 3.0, np.nan, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0])
        result = calc._winsorize(values)
        assert np.isnan(result[1])
        assert np.isnan(result[3])

    def test_empty(self):
        calc = FirmCharacteristicsCalculator()
        result = calc._winsorize(np.array([]))
        assert len(result) == 0

    def test_single_value(self):
        calc = FirmCharacteristicsCalculator()
        result = calc._winsorize(np.array([42.0]))
        assert result[0] == pytest.approx(42.0)


# ---------------------------------------------------------------------------
# TestComputeAll
# ---------------------------------------------------------------------------


class TestComputeAll:
    def test_aggregates_all_categories(self):
        calc = FirmCharacteristicsCalculator()
        pdf = _make_price_df(300)
        fund = _make_fundamentals()
        rng = np.random.default_rng(42)
        # Date-indexed and aligned to the price frame's own sessions. Before
        # this, the market series carried a RangeIndex while `pdf` was
        # date-indexed, so their intersection was EMPTY and the whole beta
        # family came back NaN — and the test passed anyway, because it counts
        # features rather than checking them. That is the vacuity this file
        # exists to prevent.
        market = pd.Series(rng.normal(0, 0.01, len(pdf) - 1), index=pdf.index[1:])
        result = calc.compute_all(pdf, fund, "AAPL", "2025-06-15", market_returns=market)
        assert not np.isnan(result.characteristics["beta"]), (
            "the market-relative features must actually be COMPUTED, not silently NaN"
        )
        # Should have all 9 categories
        assert len(result.category_counts) == 9
        for cat in FirmCharacteristicsCalculator.CATEGORIES:
            assert cat in result.category_counts
            assert result.category_counts[cat] > 0
        # Total features
        total = sum(result.category_counts.values())
        assert total == len(result.characteristics)
        # n_valid should be <= total
        assert result.n_valid <= total
        assert result.n_valid > 0

    def test_category_counts_correct(self):
        calc = FirmCharacteristicsCalculator()
        pdf = _make_price_df(300)
        fund = _make_fundamentals()
        result = calc.compute_all(pdf, fund, "MSFT", "2025-06-15")
        assert result.category_counts["momentum"] == 12
        assert result.category_counts["value"] == 8
        assert result.category_counts["size"] == 4
        assert result.category_counts["volatility"] == 8
        assert result.category_counts["liquidity"] == 6
        assert result.category_counts["profitability"] == 8
        assert result.category_counts["investment"] == 6
        assert result.category_counts["friction"] == 5
        assert result.category_counts["risk"] == 6

    def test_penny_stock_filter(self):
        calc = FirmCharacteristicsCalculator(FirmCharConfig(min_price=10.0))
        # Price below threshold
        pdf = pd.DataFrame(
            {"close": [5.0, 5.1, 5.2], "volume": [1e6, 1e6, 1e6]},
            index=pd.bdate_range("2025-01-02", periods=3),
        )
        result = calc.compute_all(pdf, _make_fundamentals(), "PENNY", "2025-01-06")
        assert result.characteristics == {}
        assert result.n_valid == 0

    def test_market_cap_filter(self):
        calc = FirmCharacteristicsCalculator(FirmCharConfig(min_market_cap=1e10))
        pdf = _make_price_df(30)
        fund = _make_fundamentals(market_cap=1e8)  # Below threshold
        result = calc.compute_all(pdf, fund, "SMALL", "2025-06-15")
        assert result.characteristics == {}

    def test_empty_price_df(self):
        calc = FirmCharacteristicsCalculator()
        result = calc.compute_all(pd.DataFrame(), {}, "EMPTY", "2025-01-01")
        assert result.characteristics == {}
        assert result.n_valid == 0

    def test_none_price_df(self):
        calc = FirmCharacteristicsCalculator()
        result = calc.compute_all(None, {}, "NONE", "2025-01-01")
        assert result.characteristics == {}

    def test_n_valid_reflects_non_nan(self):
        calc = FirmCharacteristicsCalculator()
        pdf = _make_price_df(300)
        fund = _make_fundamentals()
        result = calc.compute_all(pdf, fund, "AAPL", "2025-06-15")
        manual_valid = sum(1 for v in result.characteristics.values() if not _is_nan(v))
        assert result.n_valid == manual_valid


# ---------------------------------------------------------------------------
# TestWinsorizeCharacteristics
# ---------------------------------------------------------------------------


class TestWinsorizeCharacteristics:
    def test_cross_sectional(self):
        calc = FirmCharacteristicsCalculator(FirmCharConfig(winsorize_pct=0.1))
        results = [
            FirmCharResult(
                ticker="A",
                date="2025-01-01",
                characteristics={"beta": 0.5},
                n_valid=1,
                category_counts={},
            ),
            FirmCharResult(
                ticker="B",
                date="2025-01-01",
                characteristics={"beta": 1.0},
                n_valid=1,
                category_counts={},
            ),
            FirmCharResult(
                ticker="C",
                date="2025-01-01",
                characteristics={"beta": 1.5},
                n_valid=1,
                category_counts={},
            ),
            FirmCharResult(
                ticker="D",
                date="2025-01-01",
                characteristics={"beta": 2.0},
                n_valid=1,
                category_counts={},
            ),
            FirmCharResult(
                ticker="E",
                date="2025-01-01",
                characteristics={"beta": 100.0},
                n_valid=1,
                category_counts={},
            ),
        ]
        calc.winsorize_characteristics(results)
        # The extreme 100.0 should be clipped
        assert results[-1].characteristics["beta"] < 100.0

    def test_empty_list(self):
        calc = FirmCharacteristicsCalculator()
        result = calc.winsorize_characteristics([])
        assert result == []


class TestRiskFeaturesAlignByDateNotPosition:
    """`risk_features` must pair a ticker return with the SAME SESSION's market
    return, matched by date — never by position from the tail.

    The positional version (`r[-overlap:]` / `m[-overlap:]`) is correct only while
    the two series have identical length. Any row-count mismatch silently lags one
    against the other, and daily equity returns have near-zero autocorrelation, so
    a one-session lag collapses beta toward zero — a live market exposure reads as
    absent, which is the silencing direction.

    That mismatch is not hypothetical. In production it was produced by
    `equity_feature_assembly.py:936` coarsening a tz-aware `as_of` to a date
    STRING: session stamps sit at 04:00:00+00:00 (ET midnight in UTC) and the
    string parses to 00:00:00+00:00, four hours earlier, so the market frame lost
    the as_of session while the ticker frame kept it. Measured on the checked-in
    AAPL/SPY parquet, beta went from 1.2474 to -0.0694.

    Both series carry a DatetimeIndex at every call site
    (`firm_characteristics.py:1010` sets one on the price frame; `:1012` builds the
    SPY series with `set_index("date")`), so a date join is available and is the
    only alignment that cannot lag.
    """

    @staticmethod
    def _series(n=300, seed=0, beta=1.5):
        rng = np.random.default_rng(seed)
        idx = pd.bdate_range("2024-01-02", periods=n, tz="UTC")
        mkt = pd.Series(rng.normal(0, 0.01, n), index=idx)
        # a genuinely high-beta name: mostly market, a little idiosyncratic noise
        tkr = pd.Series(beta * mkt.values + rng.normal(0, 0.002, n), index=idx)
        return tkr, mkt

    def test_a_market_series_missing_its_last_row_does_not_lag_the_pairing(self):
        calc = FirmCharacteristicsCalculator()
        tkr, mkt = self._series()
        # Exactly the production shape: the market frame lost the most recent
        # session, the ticker frame kept it.
        short_mkt = mkt.iloc[:-1]

        full = calc.risk_features(tkr, mkt)["beta"]
        clipped = calc.risk_features(tkr, short_mkt)["beta"]

        assert full == pytest.approx(1.5, abs=0.15), "sanity: the fixture is high-beta"
        assert clipped == pytest.approx(full, abs=0.15), (
            f"beta collapsed from {full:.4f} to {clipped:.4f} when the market series "
            "lost one row — the series were paired by POSITION, so every ticker "
            "return met the previous session's market return"
        )

    def test_a_leading_gap_is_also_handled(self):
        """A ticker that IPO'd mid-window has fewer OLD rows, not fewer new ones."""
        calc = FirmCharacteristicsCalculator()
        tkr, mkt = self._series()
        full = calc.risk_features(tkr, mkt)["beta"]
        late = calc.risk_features(tkr.iloc[50:], mkt)["beta"]
        assert late == pytest.approx(full, abs=0.2)

    def test_non_overlapping_dates_do_not_fabricate_a_beta(self):
        """Disjoint windows share no session, so there is nothing to estimate.

        Positional alignment happily pairs them and returns a number computed from
        two unrelated periods — a fabricated verdict, which is worse than NaN.
        """
        calc = FirmCharacteristicsCalculator()
        tkr, mkt = self._series()
        moved = pd.Series(mkt.values, index=mkt.index + pd.Timedelta(days=5000))
        out = calc.risk_features(tkr, moved)
        assert np.isnan(out["beta"]), (
            "two series sharing no date produced a beta — that is invented, not measured"
        )
