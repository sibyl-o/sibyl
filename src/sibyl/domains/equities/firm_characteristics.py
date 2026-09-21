"""Gu-Kelly-Xiu 94-characteristic firm feature zoo for equities.

Implements the canonical cross-sectional return prediction features from
academic literature, primarily following:

    Gu, Kelly & Xiu (2020) "Empirical Asset Pricing via Machine Learning" (RFS)
    Green, Hand & Zhang (2017) "The Characteristics that Provide Independent
        Information about Average U.S. Monthly Stock Returns" (RFS)
    Jensen, Kelly & Pedersen (2023) "Is There a Replication Crisis in Finance?" (JF)

Nine feature categories:
    - Momentum (12): return horizons, skip-month, industry-relative, seasonality
    - Value (8): book-to-market, earnings/cash-flow/dividend yield, leverage
    - Size (4): log market cap, total assets, book equity, rank
    - Volatility (8): realized vol, idiosyncratic vol, downside vol, skewness
    - Liquidity (6): Amihud illiquidity, turnover, dollar volume, Roll spread
    - Profitability (8): ROE, ROA, margins, asset turnover, accruals
    - Investment (6): asset/inventory/PPE growth, capex, R&D, acquisitions
    - Trading Friction (5): bid-ask estimate, price impact, turnover vol
    - Risk (6): beta, coskewness, downside beta, tail risk, max drawdown

Usage::

    calc = FirmCharacteristicsCalculator()
    result = calc.compute_all(
        price_df=price_df,        # DatetimeIndex, columns: close, volume, high, low
        fundamental_df=fund_dict, # dict of accounting ratios
        ticker="AAPL",
        as_of_date="2025-06-15",
    )
    print(result.characteristics)  # dict of up to 63 named features
    print(result.category_counts)  # {momentum: 12, value: 8, ...}
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_EPSILON = 1e-10
_TRADING_DAYS_PER_MONTH = 21


@dataclass(frozen=True)
class FirmCharConfig:
    """Configuration for firm characteristic feature computation.

    Attributes:
        lookback_months: Maximum lookback in months for momentum/vol features.
        min_price: Penny stock filter threshold (USD).
        min_market_cap: Minimum market capitalization filter (USD).
        winsorize_pct: Winsorization percentile (each tail).
    """

    lookback_months: int = 12
    min_price: float = 5.0
    min_market_cap: float = 1e8
    winsorize_pct: float = 0.01


@dataclass
class FirmCharResult:
    """Point-in-time firm characteristics for a single ticker/date.

    Attributes:
        ticker: Equity ticker symbol.
        date: Date string (YYYY-MM-DD).
        characteristics: Mapping of feature names to values (up to 63).
        n_valid: Count of non-NaN features produced.
        category_counts: Feature count per category.
    """

    ticker: str
    date: str
    characteristics: dict[str, float] = field(default_factory=dict)
    n_valid: int = 0
    category_counts: dict[str, int] = field(default_factory=dict)


class FirmCharacteristicsCalculator:
    """Compute Gu-Kelly-Xiu style firm characteristics for cross-sectional models."""

    CATEGORIES = (
        "momentum",
        "value",
        "size",
        "volatility",
        "liquidity",
        "profitability",
        "investment",
        "friction",
        "risk",
    )

    def __init__(self, config: FirmCharConfig | None = None) -> None:
        self._config = config or FirmCharConfig()

    @property
    def config(self) -> FirmCharConfig:
        return self._config

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def compute_all(
        self,
        price_df: pd.DataFrame,
        fundamental_df: dict[str, float],
        ticker: str,
        as_of_date: str,
        market_returns: pd.Series | None = None,
    ) -> FirmCharResult:
        """Compute all firm characteristics for a single ticker at a point in time.

        Args:
            price_df: OHLCV DataFrame with DatetimeIndex and columns
                ``close``, ``volume``, and optionally ``high``, ``low``.
            fundamental_df: Dict of fundamental accounting ratios.
            ticker: Ticker symbol.
            as_of_date: Evaluation date (YYYY-MM-DD).
            market_returns: Optional market (SPY) daily return series for
                beta/coskewness computation.

        Returns:
            FirmCharResult with all computed characteristics.
        """
        result = FirmCharResult(ticker=ticker, date=as_of_date)

        if price_df is None or price_df.empty:
            return result

        # Filters
        last_price = float(price_df["close"].iloc[-1])
        if last_price < self._config.min_price:
            return result

        market_cap = fundamental_df.get("market_cap", 0.0)
        if market_cap is not None and market_cap < self._config.min_market_cap:
            # Only filter if market_cap is explicitly provided and below threshold
            if "market_cap" in fundamental_df:
                return result

        # Extract price-derived series
        prices = price_df["close"].astype(float)
        volume = (
            price_df["volume"].astype(float)
            if "volume" in price_df.columns
            else pd.Series(dtype=float)
        )
        returns = prices.pct_change().dropna()

        # Compute each category
        all_chars: dict[str, float] = {}
        category_counts: dict[str, int] = {}

        # Momentum
        mom = self.momentum_features(prices)
        all_chars.update(mom)
        category_counts["momentum"] = len(mom)

        # Value
        val = self.value_features(fundamental_df)
        all_chars.update(val)
        category_counts["value"] = len(val)

        # Size
        shares = fundamental_df.get("shares_outstanding", 0.0)
        sz = self.size_features(
            market_cap if market_cap else 0.0,
            shares if shares else 0.0,
            fundamental_df,
        )
        all_chars.update(sz)
        category_counts["size"] = len(sz)

        # Volatility
        vol = self.volatility_features(returns)
        all_chars.update(vol)
        category_counts["volatility"] = len(vol)

        # Liquidity
        liq = self.liquidity_features(prices, volume)
        all_chars.update(liq)
        category_counts["liquidity"] = len(liq)

        # Profitability
        prof = self.profitability_features(fundamental_df)
        all_chars.update(prof)
        category_counts["profitability"] = len(prof)

        # Investment
        inv = self.investment_features(fundamental_df)
        all_chars.update(inv)
        category_counts["investment"] = len(inv)

        # Trading Friction
        fric = self.friction_features(prices, volume, fundamental_df)
        all_chars.update(fric)
        category_counts["friction"] = len(fric)

        # Risk
        if market_returns is not None and len(market_returns) > 0:
            rsk = self.risk_features(returns, market_returns)
        else:
            rsk = self.risk_features(returns, pd.Series(dtype=float))
        all_chars.update(rsk)
        category_counts["risk"] = len(rsk)

        result.characteristics = all_chars
        result.category_counts = category_counts
        result.n_valid = sum(1 for v in all_chars.values() if not _is_nan(v))
        return result

    # ------------------------------------------------------------------
    # Momentum (12 features)
    # ------------------------------------------------------------------

    def momentum_features(self, prices: pd.Series) -> dict[str, float]:
        """Momentum characteristics at multiple horizons.

        Features:
            ret_1m, ret_3m, ret_6m, ret_12m: Cumulative returns over N months.
            ret_12_1m: Skip-month momentum (Jegadeesh & Titman, 1993).
            industry_rel_momentum: Placeholder (requires cross-sectional data).
            momentum_reversal: 1-week return (short-term reversal signal).
            seasonality_11m: Same-calendar-month return from 11 months ago.
            high_52w_ratio: Price / 52-week high (George & Hwang, 2004).
            ret_volatility_ratio: Return / volatility (risk-adjusted momentum).
            acceleration: Change in 3-month momentum.
            momentum_quality: Fraction of positive monthly returns.
        """
        feats: dict[str, float] = {}
        n = len(prices)

        if n < 2:
            keys = [
                "ret_1m",
                "ret_3m",
                "ret_6m",
                "ret_12m",
                "ret_12_1m",
                "industry_rel_momentum",
                "momentum_reversal",
                "seasonality_11m",
                "high_52w_ratio",
                "ret_volatility_ratio",
                "acceleration",
                "momentum_quality",
            ]
            return {k: np.nan for k in keys}

        # Cumulative returns
        def _ret(days: int) -> float:
            if n <= days:
                return float("nan")
            return float(prices.iloc[-1] / prices.iloc[-1 - days] - 1.0)

        feats["ret_1m"] = _ret(_TRADING_DAYS_PER_MONTH)
        feats["ret_3m"] = _ret(3 * _TRADING_DAYS_PER_MONTH)
        feats["ret_6m"] = _ret(6 * _TRADING_DAYS_PER_MONTH)
        feats["ret_12m"] = _ret(12 * _TRADING_DAYS_PER_MONTH)

        # Skip-month: 12-month return excluding the most recent month
        if n > 12 * _TRADING_DAYS_PER_MONTH:
            p_end = prices.iloc[-1 - _TRADING_DAYS_PER_MONTH]
            p_start = prices.iloc[-1 - 12 * _TRADING_DAYS_PER_MONTH]
            feats["ret_12_1m"] = float(p_end / p_start - 1.0) if p_start != 0 else np.nan
        else:
            feats["ret_12_1m"] = np.nan

        # Industry-relative momentum (placeholder — needs cross-sectional data)
        feats["industry_rel_momentum"] = np.nan

        # Short-term reversal (1-week return)
        feats["momentum_reversal"] = _ret(5)

        # Seasonality: return from same calendar month 11 months ago
        if n > 11 * _TRADING_DAYS_PER_MONTH + _TRADING_DAYS_PER_MONTH:
            start_idx = -12 * _TRADING_DAYS_PER_MONTH
            end_idx = -11 * _TRADING_DAYS_PER_MONTH
            p_s = prices.iloc[start_idx]
            p_e = prices.iloc[end_idx]
            feats["seasonality_11m"] = float(p_e / p_s - 1.0) if p_s != 0 else np.nan
        else:
            feats["seasonality_11m"] = np.nan

        # 52-week high ratio
        if n >= 252:
            high_52w = float(prices.iloc[-252:].max())
            feats["high_52w_ratio"] = float(prices.iloc[-1] / high_52w) if high_52w != 0 else np.nan
        else:
            high_52w = float(prices.max())
            feats["high_52w_ratio"] = float(prices.iloc[-1] / high_52w) if high_52w != 0 else np.nan

        # Risk-adjusted momentum: ret_3m / vol_3m
        if n > 3 * _TRADING_DAYS_PER_MONTH:
            ret_3m = prices.pct_change().iloc[-3 * _TRADING_DAYS_PER_MONTH :]
            vol_3m = float(ret_3m.std())
            r3 = feats.get("ret_3m", np.nan)
            feats["ret_volatility_ratio"] = float(r3 / vol_3m) if vol_3m > _EPSILON else np.nan
        else:
            feats["ret_volatility_ratio"] = np.nan

        # Acceleration: ret_3m(now) - ret_3m(3 months ago)
        if n > 6 * _TRADING_DAYS_PER_MONTH:
            p_now = prices.iloc[-1]
            p_3m = prices.iloc[-3 * _TRADING_DAYS_PER_MONTH]
            p_6m = prices.iloc[-6 * _TRADING_DAYS_PER_MONTH]
            ret_recent = p_now / p_3m - 1.0 if p_3m != 0 else np.nan
            ret_prior = p_3m / p_6m - 1.0 if p_6m != 0 else np.nan
            if not _is_nan(ret_recent) and not _is_nan(ret_prior):
                feats["acceleration"] = float(ret_recent - ret_prior)
            else:
                feats["acceleration"] = np.nan
        else:
            feats["acceleration"] = np.nan

        # Momentum quality: fraction of positive monthly returns over past 12m
        monthly_rets = []
        for i in range(min(12, n // _TRADING_DAYS_PER_MONTH)):
            end_i = -(i * _TRADING_DAYS_PER_MONTH) if i > 0 else len(prices)
            start_i = -((i + 1) * _TRADING_DAYS_PER_MONTH)
            if abs(start_i) <= n:
                p_e = prices.iloc[end_i] if i > 0 else prices.iloc[-1]  # was end_i-1 (off-by-one)
                p_s = prices.iloc[start_i]
                if p_s != 0:
                    monthly_rets.append(p_e / p_s - 1.0)

        if monthly_rets:
            pos = sum(1 for r in monthly_rets if r > 0)
            feats["momentum_quality"] = float(pos / len(monthly_rets))
        else:
            feats["momentum_quality"] = np.nan

        return feats

    # ------------------------------------------------------------------
    # Value (8 features)
    # ------------------------------------------------------------------

    def value_features(self, fundamentals: dict[str, float]) -> dict[str, float]:
        """Value characteristics from accounting data.

        Features:
            book_to_market: Book equity / market cap.
            earnings_yield: Net income / market cap (inverse P/E).
            cash_flow_yield: Operating cash flow / market cap.
            dividend_yield: Dividends / price.
            sales_to_price: Revenue / market cap.
            enterprise_value_multiple: EV / EBITDA.
            book_leverage: Total debt / total assets.
            net_debt_to_ebitda: (Total debt - cash) / EBITDA.
        """
        feats: dict[str, float] = {}

        mcap = fundamentals.get("market_cap", np.nan)
        book_eq = fundamentals.get("book_equity", np.nan)
        net_income = fundamentals.get("net_income", np.nan)
        ocf = fundamentals.get("operating_cash_flow", np.nan)
        revenue = fundamentals.get("revenue", np.nan)
        total_debt = fundamentals.get("total_debt", np.nan)
        total_assets = fundamentals.get("total_assets", np.nan)
        cash = fundamentals.get("cash", np.nan)
        ebitda = fundamentals.get("ebitda", np.nan)
        ev = fundamentals.get("enterprise_value", np.nan)

        feats["book_to_market"] = _safe_div(book_eq, mcap)
        feats["earnings_yield"] = _safe_div(net_income, mcap)
        feats["cash_flow_yield"] = _safe_div(ocf, mcap)
        feats["dividend_yield"] = fundamentals.get("dividend_yield", np.nan)
        feats["sales_to_price"] = _safe_div(revenue, mcap)
        feats["enterprise_value_multiple"] = _safe_div(ev, ebitda)
        feats["book_leverage"] = _safe_div(total_debt, total_assets)
        feats["net_debt_to_ebitda"] = _safe_div(_safe_sub(total_debt, cash), ebitda)

        return feats

    # ------------------------------------------------------------------
    # Size (4 features)
    # ------------------------------------------------------------------

    def size_features(
        self,
        market_cap: float,
        shares: float,
        fundamentals: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """Size characteristics.

        Features:
            log_market_cap: Natural log of market capitalization.
            log_total_assets: Natural log of total assets.
            log_book_equity: Natural log of book equity.
            market_cap_rank: Placeholder for cross-sectional rank.
        """
        feats: dict[str, float] = {}
        fundamentals = fundamentals or {}

        feats["log_market_cap"] = float(np.log(market_cap)) if market_cap > 0 else np.nan
        total_assets = fundamentals.get("total_assets", np.nan)
        feats["log_total_assets"] = (
            float(np.log(total_assets)) if _is_positive(total_assets) else np.nan
        )
        book_eq = fundamentals.get("book_equity", np.nan)
        feats["log_book_equity"] = float(np.log(book_eq)) if _is_positive(book_eq) else np.nan
        # Cross-sectional rank placeholder (needs universe-level data)
        feats["market_cap_rank"] = np.nan

        return feats

    # ------------------------------------------------------------------
    # Volatility (8 features)
    # ------------------------------------------------------------------

    def volatility_features(self, returns: pd.Series) -> dict[str, float]:
        """Volatility characteristics from daily returns.

        Features:
            realized_vol_1m: Annualized 21-day realized volatility.
            realized_vol_3m: Annualized 63-day realized volatility.
            idiosyncratic_vol: Full-sample realized vol (proxy without factor model).
            total_vol: Standard deviation of all available returns.
            downside_vol: Volatility of negative returns only.
            vol_of_vol: Rolling 21-day vol, then std of that series.
            max_daily_return: Maximum single-day return in lookback.
            skewness: Return distribution skewness.
        """
        feats: dict[str, float] = {}
        n = len(returns)
        ann = np.sqrt(252)

        if n < 2:
            keys = [
                "realized_vol_1m",
                "realized_vol_3m",
                "idiosyncratic_vol",
                "total_vol",
                "downside_vol",
                "vol_of_vol",
                "max_daily_return",
                "skewness",
            ]
            return {k: np.nan for k in keys}

        vals = returns.values.astype(float)

        # Realized vol at horizons
        if n >= _TRADING_DAYS_PER_MONTH:
            feats["realized_vol_1m"] = float(np.nanstd(vals[-_TRADING_DAYS_PER_MONTH:]) * ann)
        else:
            feats["realized_vol_1m"] = float(np.nanstd(vals) * ann)

        if n >= 3 * _TRADING_DAYS_PER_MONTH:
            feats["realized_vol_3m"] = float(np.nanstd(vals[-3 * _TRADING_DAYS_PER_MONTH :]) * ann)
        else:
            feats["realized_vol_3m"] = float(np.nanstd(vals) * ann)

        # Idiosyncratic vol (full sample proxy)
        feats["idiosyncratic_vol"] = float(np.nanstd(vals) * ann)

        # Total vol (annualized to match other vol features)
        feats["total_vol"] = float(np.nanstd(vals) * ann)

        # Downside vol (semi-deviation)
        neg = vals[vals < 0]
        feats["downside_vol"] = float(np.nanstd(neg) * ann) if len(neg) > 1 else np.nan

        # Vol of vol
        if n >= 2 * _TRADING_DAYS_PER_MONTH:
            rolling_vol = pd.Series(vals).rolling(_TRADING_DAYS_PER_MONTH).std().dropna().values
            feats["vol_of_vol"] = float(np.nanstd(rolling_vol)) if len(rolling_vol) > 1 else np.nan
        else:
            feats["vol_of_vol"] = np.nan

        # Max daily return
        feats["max_daily_return"] = float(np.nanmax(vals))

        # Skewness
        if n >= 3:
            mean_r = np.nanmean(vals)
            std_r = np.nanstd(vals)
            if std_r > _EPSILON:
                feats["skewness"] = float(np.nanmean(((vals - mean_r) / std_r) ** 3))
            else:
                feats["skewness"] = 0.0
        else:
            feats["skewness"] = np.nan

        return feats

    # ------------------------------------------------------------------
    # Liquidity (6 features)
    # ------------------------------------------------------------------

    def liquidity_features(
        self,
        prices: pd.Series,
        volume: pd.Series,
    ) -> dict[str, float]:
        """Liquidity/trading activity characteristics.

        Features:
            amihud_illiquidity: Amihud (2002) |return| / dollar_volume.
            turnover: Average daily volume / last price (proxy).
            dollar_volume: Average daily dollar volume.
            bid_ask_spread: Placeholder (needs quote data).
            zero_trading_days: Fraction of days with zero volume.
            roll_spread: Roll (1984) effective spread estimator.
        """
        feats: dict[str, float] = {}
        n = len(prices)

        if n < 2:
            keys = [
                "amihud_illiquidity",
                "turnover",
                "dollar_volume",
                "bid_ask_spread",
                "zero_trading_days",
                "roll_spread",
            ]
            return {k: np.nan for k in keys}

        p = prices.values.astype(float)
        returns = np.diff(p) / p[:-1]

        has_volume = len(volume) > 0 and not volume.isna().all()
        v = volume.values.astype(float) if has_volume else np.zeros(n)

        # Amihud illiquidity: mean(|ret| / dollar_volume)
        if has_volume:
            dollar_vol = np.abs(p[1:]) * v[1:]
            mask = dollar_vol > _EPSILON
            if mask.any():
                amihud_vals = np.abs(returns[mask]) / dollar_vol[mask]
                feats["amihud_illiquidity"] = float(np.nanmean(amihud_vals))
            else:
                feats["amihud_illiquidity"] = np.nan
        else:
            feats["amihud_illiquidity"] = np.nan

        # Turnover
        if has_volume:
            feats["turnover"] = float(np.nanmean(v) / p[-1]) if p[-1] > _EPSILON else np.nan
        else:
            feats["turnover"] = np.nan

        # Dollar volume
        if has_volume:
            feats["dollar_volume"] = float(np.nanmean(p * v))
        else:
            feats["dollar_volume"] = np.nan

        # Bid-ask spread (placeholder)
        feats["bid_ask_spread"] = np.nan

        # Zero trading days
        if has_volume:
            feats["zero_trading_days"] = float(np.sum(v == 0) / len(v))
        else:
            feats["zero_trading_days"] = np.nan

        # Roll (1984) effective spread: 2 * sqrt(-cov(delta_p_t, delta_p_{t-1}))
        if n >= 4:
            dp = np.diff(p)
            if len(dp) >= 3:
                autocovariance = np.cov(dp[1:], dp[:-1])[0, 1]
                if autocovariance < 0:
                    feats["roll_spread"] = float(2.0 * np.sqrt(-autocovariance))
                else:
                    feats["roll_spread"] = 0.0
            else:
                feats["roll_spread"] = np.nan
        else:
            feats["roll_spread"] = np.nan

        return feats

    # ------------------------------------------------------------------
    # Profitability (8 features)
    # ------------------------------------------------------------------

    def profitability_features(self, fundamentals: dict[str, float]) -> dict[str, float]:
        """Profitability characteristics.

        Features:
            roe: Return on equity.
            roa: Return on assets.
            gross_profit_margin: Gross profit / revenue.
            operating_margin: Operating income / revenue.
            asset_turnover: Revenue / total assets.
            cash_flow_to_assets: Operating cash flow / total assets.
            accruals: (Net income - OCF) / total assets (Sloan 1996).
            earnings_quality: OCF / net income.
        """
        feats: dict[str, float] = {}

        net_income = fundamentals.get("net_income", np.nan)
        book_eq = fundamentals.get("book_equity", np.nan)
        total_assets = fundamentals.get("total_assets", np.nan)
        gross_profit = fundamentals.get("gross_profit", np.nan)
        revenue = fundamentals.get("revenue", np.nan)
        op_income = fundamentals.get("operating_income", np.nan)
        ocf = fundamentals.get("operating_cash_flow", np.nan)

        feats["roe"] = _safe_div(net_income, book_eq)
        feats["roa"] = _safe_div(net_income, total_assets)
        feats["gross_profit_margin"] = _safe_div(gross_profit, revenue)
        feats["operating_margin"] = _safe_div(op_income, revenue)
        feats["asset_turnover"] = _safe_div(revenue, total_assets)
        feats["cash_flow_to_assets"] = _safe_div(ocf, total_assets)
        feats["accruals"] = _safe_div(_safe_sub(net_income, ocf), total_assets)
        feats["earnings_quality"] = _safe_div(ocf, net_income)

        return feats

    # ------------------------------------------------------------------
    # Investment (6 features)
    # ------------------------------------------------------------------

    def investment_features(self, fundamentals: dict[str, float]) -> dict[str, float]:
        """Investment/growth characteristics.

        Features:
            asset_growth: YoY total asset growth (Cooper et al. 2008).
            capex_to_assets: Capital expenditure / total assets.
            rd_to_sales: R&D expense / revenue.
            inventory_growth: YoY inventory growth.
            ppe_growth: YoY PP&E growth.
            acquisition_activity: Acquisitions / total assets.
        """
        feats: dict[str, float] = {}

        total_assets = fundamentals.get("total_assets", np.nan)
        prev_assets = fundamentals.get("prev_total_assets", np.nan)
        capex = fundamentals.get("capex", np.nan)
        rd = fundamentals.get("rd_expense", np.nan)
        revenue = fundamentals.get("revenue", np.nan)
        inventory = fundamentals.get("inventory", np.nan)
        prev_inventory = fundamentals.get("prev_inventory", np.nan)
        ppe = fundamentals.get("ppe", np.nan)
        prev_ppe = fundamentals.get("prev_ppe", np.nan)
        acquisitions = fundamentals.get("acquisitions", np.nan)

        feats["asset_growth"] = _safe_growth(total_assets, prev_assets)
        feats["capex_to_assets"] = _safe_div(capex, total_assets)
        feats["rd_to_sales"] = _safe_div(rd, revenue)
        feats["inventory_growth"] = _safe_growth(inventory, prev_inventory)
        feats["ppe_growth"] = _safe_growth(ppe, prev_ppe)
        feats["acquisition_activity"] = _safe_div(acquisitions, total_assets)

        return feats

    # ------------------------------------------------------------------
    # Trading Friction (5 features)
    # ------------------------------------------------------------------

    def friction_features(
        self,
        prices: pd.Series,
        volume: pd.Series,
        fundamentals: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """Trading friction characteristics.

        Features:
            bid_ask_est: Corwin-Schultz (2012) high-low spread estimator.
            price_impact: Kyle lambda proxy (|return| / sqrt(dollar_volume)).
            turnover_volatility: Std of daily turnover.
            short_interest_ratio: Short interest / shares outstanding.
            days_to_cover: Short interest / average daily volume.
        """
        feats: dict[str, float] = {}
        fundamentals = fundamentals or {}
        n = len(prices)

        has_volume = len(volume) > 0 and not volume.isna().all()
        p = prices.values.astype(float) if n > 0 else np.array([])
        v = volume.values.astype(float) if has_volume else np.zeros(max(n, 0))

        # Bid-ask estimate (simplified Corwin-Schultz using log price changes)
        if n >= 2:
            log_p = np.log(p[p > 0]) if np.all(p > 0) else np.array([])
            if len(log_p) >= 2:
                dp = np.abs(np.diff(log_p))
                feats["bid_ask_est"] = float(np.nanmean(dp) * np.sqrt(2))
            else:
                feats["bid_ask_est"] = np.nan
        else:
            feats["bid_ask_est"] = np.nan

        # Price impact (Kyle lambda proxy)
        if n >= 2 and has_volume:
            returns = np.abs(np.diff(p) / p[:-1])
            dv = p[1:] * v[1:]
            sqrt_dv = np.sqrt(np.maximum(dv, _EPSILON))
            mask = sqrt_dv > _EPSILON
            if mask.any():
                feats["price_impact"] = float(np.nanmean(returns[mask] / sqrt_dv[mask]))
            else:
                feats["price_impact"] = np.nan
        else:
            feats["price_impact"] = np.nan

        # Turnover volatility
        if has_volume and n >= _TRADING_DAYS_PER_MONTH and p[-1] > _EPSILON:
            daily_turnover = v / p[-1]
            feats["turnover_volatility"] = float(np.nanstd(daily_turnover))
        else:
            feats["turnover_volatility"] = np.nan

        # Short interest ratio
        short_interest = fundamentals.get("short_interest", np.nan)
        shares_out = fundamentals.get("shares_outstanding", np.nan)
        feats["short_interest_ratio"] = _safe_div(short_interest, shares_out)

        # Days to cover
        avg_vol = float(np.nanmean(v)) if has_volume and len(v) > 0 else np.nan
        feats["days_to_cover"] = _safe_div(short_interest, avg_vol)

        return feats

    # ------------------------------------------------------------------
    # Risk (6 features)
    # ------------------------------------------------------------------

    def risk_features(
        self,
        returns: pd.Series,
        market_returns: pd.Series,
    ) -> dict[str, float]:
        """Risk characteristics relative to the market.

        Features:
            beta: CAPM beta (OLS slope against market returns).
            beta_squared: Nonlinear beta (Fama & MacBeth, 1973).
            coskewness: Third co-moment with market.
            downside_beta: Beta conditional on negative market returns.
            tail_risk: 5th percentile of return distribution.
            max_drawdown: Maximum peak-to-trough decline.
        """
        feats: dict[str, float] = {}
        n_ret = len(returns)

        if n_ret < 5:
            keys = [
                "beta",
                "beta_squared",
                "coskewness",
                "downside_beta",
                "tail_risk",
                "max_drawdown",
            ]
            return {k: np.nan for k in keys}

        r = returns.values.astype(float)

        # Beta (requires aligned market returns)
        has_market = len(market_returns) > 0
        if has_market:
            # Align on the INDEX, never by position.
            #
            # The previous version took the last `min(len(r), len(m))` observations
            # of each series. That is correct only while the two are the same
            # length: one extra or missing row shifts every pair by a session, and
            # daily equity returns have near-zero autocorrelation, so beta
            # collapses toward zero. A live market exposure then reads as absent —
            # the silencing direction, and invisible to drift monitors because
            # training and serving share this same function.
            #
            # It was reachable. `equity_feature_assembly.py` coarsened a tz-aware
            # `as_of` to a date STRING; session stamps sit at 04:00:00+00:00 (ET
            # midnight in UTC) and the string parses to 00:00:00+00:00, so the
            # market frame silently lost the as_of session that the ticker frame
            # kept. On the checked-in AAPL/SPY parquet that moved beta from 1.2474
            # to -0.0694 — AAPL reported as a slightly NEGATIVE-beta name.
            #
            # Both series carry a DatetimeIndex at every production call site, so
            # the join is available. An empty intersection yields NaN below rather
            # than a number computed from two unrelated periods: a fabricated
            # verdict is worse than an absent one.
            # The join is only an alignment if the labels ARE dates. On a
            # RangeIndex it intersects integer positions and quietly takes the
            # HEAD of the longer series where the old code took the tail — a
            # different wrong answer, not a fix. Duplicate labels are worse:
            # pandas joins many-to-many, so one double-sent bar silently
            # double-weights that session instead of raising.
            #
            # Verified DatetimeIndex/unique/UTC on both sides through the real
            # producer, so this guard is a contract, not a workaround.
            #
            # But it is a contract for TESTS AND NEW CALLERS — not a production
            # alarm. Do not read the raise as "this cannot hide". Every existing
            # path into `compute_gkx_features` wraps it in a blanket
            # `except Exception`, with no intermediate handler, so in production
            # these raises are swallowed exactly like any other failure:
            #
            #   model.py:819                    logger.debug(..., exc_info=True)
            #   serving_features.py:84          logger.debug(...)
            #   scripts/paper_equities.py:339   logger.debug(...)
            #   equity_feature_assembly.py:946  logger.warning(..., exc_info=True)
            #
            # Only the last of those is above DEBUG, and only because this review
            # promoted it — it was a bare `pass`. So the raise buys a loud
            # failure in the test suite and for any future caller that does not
            # blanket-catch; on the four live paths it buys a log line, and on
            # three of them a quiet one.
            #
            # Same swallow, one more way in: `.align(join="inner")` raises
            # TypeError ("Cannot join tz-naive with tz-aware DatetimeIndex") on a
            # tz mismatch. Inside `compute_gkx_features` both indexes come from
            # the same store so they agree, but `model.py` takes `prices` and
            # `spy_prices` from two independent context keys, so a mismatch is
            # representable and would land in the same DEBUG line.
            for _name, _s in (("returns", returns), ("market_returns", market_returns)):
                if not isinstance(_s.index, pd.DatetimeIndex):
                    raise TypeError(
                        f"risk_features requires a DatetimeIndex on {_name}; got "
                        f"{type(_s.index).__name__}. Positional labels cannot align sessions."
                    )
                if not _s.index.is_unique:
                    raise ValueError(
                        f"risk_features cannot align {_name}: duplicate session labels "
                        "would be joined many-to-many and silently re-weighted."
                    )
            r_s, m_s = returns.align(market_returns, join="inner")
            r_aligned = r_s.values.astype(float)
            m_aligned = m_s.values.astype(float)

            # Remove NaN pairs
            valid = ~(np.isnan(r_aligned) | np.isnan(m_aligned))
            r_a = r_aligned[valid]
            m_a = m_aligned[valid]

            if len(r_a) >= 5:
                cov_matrix = np.cov(r_a, m_a)
                var_m = cov_matrix[1, 1]
                if var_m > _EPSILON:
                    beta = float(cov_matrix[0, 1] / var_m)
                    feats["beta"] = beta
                    feats["beta_squared"] = beta**2

                    # Coskewness: E[r_i * r_m^2] / (std_i * std_m^2)
                    r_dm = r_a - np.mean(r_a)
                    m_dm = m_a - np.mean(m_a)
                    std_i = np.std(r_a)
                    std_m = np.std(m_a)
                    if std_i > _EPSILON and std_m > _EPSILON:
                        feats["coskewness"] = float(np.mean(r_dm * m_dm**2) / (std_i * std_m**2))
                    else:
                        feats["coskewness"] = np.nan

                    # Downside beta (market < 0)
                    down_mask = m_a < 0
                    if down_mask.sum() >= 5:
                        cov_down = np.cov(r_a[down_mask], m_a[down_mask])
                        var_m_down = cov_down[1, 1]
                        feats["downside_beta"] = (
                            float(cov_down[0, 1] / var_m_down) if var_m_down > _EPSILON else np.nan
                        )
                    else:
                        feats["downside_beta"] = np.nan
                else:
                    feats["beta"] = np.nan
                    feats["beta_squared"] = np.nan
                    feats["coskewness"] = np.nan
                    feats["downside_beta"] = np.nan
            else:
                feats["beta"] = np.nan
                feats["beta_squared"] = np.nan
                feats["coskewness"] = np.nan
                feats["downside_beta"] = np.nan
        else:
            feats["beta"] = np.nan
            feats["beta_squared"] = np.nan
            feats["coskewness"] = np.nan
            feats["downside_beta"] = np.nan

        # Tail risk: 5th percentile
        feats["tail_risk"] = float(np.nanpercentile(r, 5))

        # Max drawdown
        cum = np.cumprod(1.0 + r)
        running_max = np.maximum.accumulate(cum)
        drawdowns = cum / running_max - 1.0
        feats["max_drawdown"] = float(np.nanmin(drawdowns))

        return feats

    # ------------------------------------------------------------------
    # Winsorization
    # ------------------------------------------------------------------

    def _winsorize(self, values: np.ndarray) -> np.ndarray:
        """Clip values at configured percentile on each tail.

        Args:
            values: Array of feature values. NaN values are preserved.

        Returns:
            Winsorized array with the same shape.
        """
        values = np.asarray(values, dtype=float)
        if len(values) == 0:
            return values

        valid = values[~np.isnan(values)]
        if len(valid) < 2:
            return values

        pct = self._config.winsorize_pct
        lo = float(np.percentile(valid, pct * 100))
        hi = float(np.percentile(valid, (1.0 - pct) * 100))

        result = values.copy()
        mask = ~np.isnan(result)
        result[mask] = np.clip(result[mask], lo, hi)
        return result

    def winsorize_characteristics(
        self,
        results: list[FirmCharResult],
    ) -> list[FirmCharResult]:
        """Cross-sectionally winsorize all characteristics.

        Collects each feature across all tickers, clips at the configured
        percentile, and writes back to each result.

        Args:
            results: List of FirmCharResult from compute_all.

        Returns:
            Same list with winsorized values (mutated in place).
        """
        if not results:
            return results

        # Collect all feature names
        all_keys: set[str] = set()
        for r in results:
            all_keys.update(r.characteristics.keys())

        # Winsorize each feature cross-sectionally
        for key in all_keys:
            raw = np.array([r.characteristics.get(key, np.nan) for r in results])
            clipped = self._winsorize(raw)
            for i, r in enumerate(results):
                if key in r.characteristics:
                    r.characteristics[key] = float(clipped[i])

        # Update n_valid counts
        for r in results:
            r.n_valid = sum(1 for v in r.characteristics.values() if not _is_nan(v))

        return results


# ------------------------------------------------------------------
# Helper functions
# ------------------------------------------------------------------


def _is_nan(x: float) -> bool:
    """Check if a value is NaN, handling None."""
    if x is None:
        return True
    try:
        return bool(np.isnan(x))
    except (TypeError, ValueError):
        return False


def _is_positive(x: float) -> bool:
    """Check if a value is a positive finite number."""
    if x is None or _is_nan(x):
        return False
    return float(x) > 0


def _safe_div(numerator: float, denominator: float) -> float:
    """Safe division returning NaN on missing/zero denominator."""
    if _is_nan(numerator) or _is_nan(denominator):
        return float("nan")
    if abs(denominator) < _EPSILON:
        return float("nan")
    return float(numerator / denominator)


def _safe_sub(a: float, b: float) -> float:
    """Safe subtraction returning NaN if either operand is NaN."""
    if _is_nan(a) or _is_nan(b):
        return float("nan")
    return float(a - b)


def _safe_growth(current: float, previous: float) -> float:
    """YoY growth rate: (current - previous) / |previous|."""
    if _is_nan(current) or _is_nan(previous):
        return float("nan")
    if abs(previous) < _EPSILON:
        return float("nan")
    return float((current - previous) / abs(previous))


def compute_gkx_features(
    price_df_pit: pd.DataFrame | None,
    fund_dict: dict[str, float] | None,
    ticker: str,
    as_of: str,
    spy_prices: pd.DataFrame | None = None,
    *,
    calc: FirmCharacteristicsCalculator | None = None,
) -> dict[str, float]:
    """Compute the ``gkx_*`` firm-characteristic features for one ticker.

    This is the **single source of truth** for the Gu-Kelly-Xiu feature
    block, shared by the trainer's panel-assembly and every score-time
    path (live ``model._extract_features``, offline ``ValueScorer.score``,
    and the production ``score_equities_v7_impl`` Festina scorer).

    Before this existed the block lived inline only in the trainer
    (``EquitiesModelTrainer._build_feature_panel``), so the score-time
    paths produced **zero** ``gkx_*`` features — they were NaN on every
    live prediction despite carrying ~28% of v7's trained importance. This
    is the classic present-at-train / NaN-at-serve skew; the model already
    learned splits on these names, so feeding their real values needs no
    retrain. See ``docs/`` / the gkx-parity work for the full diagnosis.

    The body reproduces the trainer's inline block exactly so a
    golden-value parity test can pin behaviour-identity.

    Args:
        price_df_pit: Point-in-time OHLCV for the ticker (rows with
            ``date <= as_of``). Must have a ``date`` column; it is copied
            and given a ``DatetimeIndex`` here (callers need not pre-index).
        fund_dict: Most-recent-as-of fundamentals dict (or ``None``).
        ticker: Ticker symbol.
        as_of: Evaluation date (``YYYY-MM-DD`` or anything ``compute_all``
            accepts as ``as_of_date``). Used to cut ``spy_prices``: a date-only
            value means "through the END of that session"; a value carrying a
            time (tz-aware, or naive and then read in the price column's own
            tz) cuts at that exact instant; anything that parses to ``NaT``
            (``""``, ``None``, ``NaN``) means "no usable SPY history".
        spy_prices: Optional SPY OHLCV frame. Filtered to ``date <= as_of``
            and converted to a daily-return series for the beta /
            coskewness / downside-beta risk features. When ``None`` or too
            short (≤20 rows), the 4 market-relative risk features (beta,
            beta_squared, coskewness, downside_beta) come back NaN — exactly
            as the trainer behaves when SPY history is thin. The other two
            risk features (tail_risk, max_drawdown) need only the ticker's
            own returns and are still computed.
        calc: Optional pre-built calculator (lets a batch caller reuse one
            instance across tickers). Defaults to a fresh
            ``FirmCharacteristicsCalculator()``.

    Returns:
        ``{"gkx_<name>": value, ...}`` — empty dict if ``price_df_pit`` is
        empty/None (caller's ``features.update`` then no-ops).
    """
    if price_df_pit is None or len(price_df_pit) == 0:
        return {}

    calc = calc or FirmCharacteristicsCalculator()

    # Mirror trainer.py: GKX needs a DatetimeIndex on the price frame.
    gkx_prices = price_df_pit.copy()
    gkx_prices = gkx_prices.set_index(pd.DatetimeIndex(gkx_prices["date"]))

    # Mirror trainer.py: SPY → daily returns, filtered to <= as_of, only
    # when there is enough history (>20 rows) for a stable beta estimate.
    spy_rets: pd.Series | None = None
    if spy_prices is not None and not spy_prices.empty:
        # A date-only `as_of` means "through the END of that session", not
        # "before its stamp". Session stamps sit at 04:00:00+00:00 (ET midnight
        # in UTC) while the string 'YYYY-MM-DD' parses to 00:00:00+00:00, so a
        # naive `<=` silently excluded the as_of session from the MARKET frame
        # while the ticker frame — filtered upstream with the tz-aware value —
        # kept it. The date join in `risk_features` now prevents that mismatch
        # from LAGGING the pairing; this stops it losing the observation at all.
        _cut = pd.Timestamp(as_of)
        _d = spy_prices["date"]
        _col_tz = getattr(_d.dt, "tz", None)
        if _cut is pd.NaT:
            # `model.py` passes `str(as_of) if as_of is not None else ""` on the
            # LIVE predict path, and `pd.Timestamp("")` is NaT (so are None and
            # NaN). NaT.tzinfo is None, so a guard reading
            # `_cut.tzinfo is None and _cut != _cut.normalize()` evaluates its
            # right operand and NaT.normalize() raises AttributeError. The
            # date-only/with-a-time split below asks `_cut != _cut.normalize()`
            # for every naive cut, so testing NaT inside that chain is not enough
            # — the guard has to precede the whole block.
            #
            # A raise here would not surface. Every caller wraps this in a blanket
            # `except Exception`, so it silently trades "the 4 market-relative
            # risk features are NaN" for "all 63 gkx features are absent" — ~28%
            # of v7's trained importance, lost toward silence.
            #
            # An unusable cut means no usable SPY history, which is exactly what
            # the plain `<= as_of` mask produced before this branch existed:
            # all-False. Keep that. `len(spy_pit) > 20` is then False and
            # `spy_rets` stays None, so the 4 market-relative risk features come
            # back NaN and every other gkx feature is still computed.
            spy_pit = spy_prices.iloc[0:0]
        else:
            # Four cases, in the order they must be tested. Only the third is new;
            # the other three reproduce what this code already did.
            if _cut.tzinfo is not None:
                # TZ-AWARE — an unambiguous instant. Compare at it.
                _mask = _d <= _cut
            elif _cut != _cut.normalize():
                # NAIVE, CARRYING A TIME. Localize to the price column's OWN tz
                # and compare at that instant — which is exactly what pandas was
                # already doing implicitly, made explicit. Measured on the pinned
                # pandas 2.3.3, against a datetime64[ns, UTC] column whose session
                # stamps sit at 04:00:00+00:00:
                #
                #   <= "2024-03-08"        -> kept 7, last 03-07 04:00 UTC
                #                             (the real bug the next branch fixes)
                #   <= "2024-03-08 13:45"  -> kept 8, last 03-08 04:00 UTC
                #   <= "2024-03-08 02:00"  -> kept 7 (session stamp is later)
                #
                # Do NOT .normalize() this: widening a 02:00 cut to the whole
                # 03-08 session admits the 04:00 bar, which is lookahead on a
                # shared train/serve path. The exact instant is the strictly
                # earlier cut, so there is nothing to look ahead at.
                #
                # An earlier round REFUSED this input with ValueError. That was
                # wrong in the silencing direction: all four production callers
                # wrap this function in a blanket `except Exception`, so the raise
                # would not have surfaced — it would have traded "the 4 market-
                # relative risk features are NaN" for "all 63 gkx features are
                # absent", ~28% of v7's trained importance, at DEBUG. And the
                # input is REACHABLE: `plugin.get_prediction_context` copies
                # caller-supplied `metadata.extra["as_of"]` into the context
                # verbatim, and `model._extract_features` then passes
                # `str(as_of)` — a backtest handing it a naive `datetime` yields
                # exactly "2024-03-08 13:45:00". (The plugin's OWN default is
                # `datetime.now(UTC)`, tz-aware, and takes the first branch.)
                _mask = _d <= (_cut.tz_localize(_col_tz) if _col_tz is not None else _cut)
            elif _col_tz is not None:
                # DATE-ONLY against a tz-aware column — "through the END of that
                # session". This is the branch that fixes the lost as_of session.
                _mask = _d.dt.tz_convert("UTC").dt.normalize() <= _cut.normalize().tz_localize(
                    "UTC"
                )
            else:
                # DATE-ONLY against a naive column. Unchanged, and unexercised in
                # production (the price store emits tz-aware stamps on both sides).
                _mask = _d <= _cut
            spy_pit = spy_prices[_mask].sort_values("date")
        if len(spy_pit) > 20:
            spy_rets = spy_pit.set_index("date")["close"].pct_change().dropna()

    result = calc.compute_all(
        gkx_prices,
        fund_dict or {},
        ticker,
        as_of,
        market_returns=spy_rets,
    )
    return {f"gkx_{k}": v for k, v in result.characteristics.items()}


# Sector-relative (sr_*) bases — kept in sync with
# EquitiesModelTrainer.SECTOR_RELATIVE_BASES. Duplicated here (not imported)
# so the score-time helper has no dependency on the heavy trainer module.
SECTOR_RELATIVE_BASES: tuple[str, ...] = (
    "pe_ratio",
    "pb_ratio",
    "ev_ebitda",
    "roic",
    "roe",
    "gross_margin",
    "operating_margin",
    "debt_to_equity",
    "revenue_growth_yoy",
    "ret_3m",
)

# Minimum cohort size per sector for a sector median to be computed. Mirrors
# the trainer's group-size floor (trainer.py _add_sector_relative_features).
_SECTOR_MIN_COUNT = 5


def compute_sector_medians(
    rows: dict[str, dict[str, float]],
    sector_map: dict[str, str],
) -> dict[str, dict[str, float]]:
    """Cohort sector medians for the sr_* features, per sector.

    Reproduces the trainer's single-date sr_* recipe at score time: median
    of each base feature within each (sector) group, computed over the
    *scored cohort* — only groups with >= ``_SECTOR_MIN_COUNT`` tickers get a
    median (smaller groups → no median → sr_* NaN, exactly as training).

    The batch scorers (paper_equities.score_universe, score_equities_v7_impl,
    the backtester universe loop) all have the full cohort in hand for a
    single as-of date, so a per-sector median over that cohort matches the
    train-time per-(date, sector) median. The single-ticker live path has no
    cohort and so leaves sr_* NaN (unchanged behaviour).

    Args:
        rows: ``{ticker: feature_dict}`` for the scored cohort. Each
            feature_dict should carry the SECTOR_RELATIVE_BASES values the
            extractor produced.
        sector_map: ``{ticker: GICS sector}``.

    Returns:
        ``{sector: {base: median}}`` — only sectors/bases that cleared the
        min-count floor. Consumers look up ``medians[sector][base]`` and skip
        (leave sr_* NaN) on a miss.
    """
    # Collect base values per sector.
    by_sector: dict[str, dict[str, list[float]]] = {}
    for ticker, feats in rows.items():
        sector = sector_map.get(ticker)
        if not sector:
            continue
        bucket = by_sector.setdefault(sector, {})
        for base in SECTOR_RELATIVE_BASES:
            v = feats.get(base)
            if v is None:
                continue
            fv = float(v)
            if fv != fv:  # NaN
                continue
            bucket.setdefault(base, []).append(fv)

    medians: dict[str, dict[str, float]] = {}
    for sector, bases in by_sector.items():
        sec_med: dict[str, float] = {}
        for base, vals in bases.items():
            if len(vals) >= _SECTOR_MIN_COUNT:
                sec_med[base] = float(np.median(vals))
        if sec_med:
            medians[sector] = sec_med
    return medians


def apply_sector_relative(
    features: dict[str, float],
    ticker: str,
    sector_map: dict[str, str],
    sector_medians: dict[str, dict[str, float]],
) -> dict[str, float]:
    """Return the ``sr_*`` features for one ticker given cohort medians.

    ``sr_{base} = base - sector_median[sector][base]`` when both the ticker's
    base value and the sector median exist; otherwise the sr_* key is omitted
    (caller's feature vector then fills NaN), matching the trainer.
    """
    sector = sector_map.get(ticker)
    out: dict[str, float] = {}
    if not sector:
        return out
    sec_med = sector_medians.get(sector)
    if not sec_med:
        return out
    for base in SECTOR_RELATIVE_BASES:
        val = features.get(base)
        med = sec_med.get(base)
        if val is None or med is None:
            continue
        fv = float(val)
        if fv != fv:  # NaN
            continue
        out[f"sr_{base}"] = fv - med
    return out
