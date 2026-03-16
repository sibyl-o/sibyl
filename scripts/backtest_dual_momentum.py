#!/usr/bin/env python3
"""Sector ETF Rotation Backtest — 4-Variant Comparison.

Strategies:
  A: Pure Momentum (Antonacci 2014) — 12m lookback, GLD defensive
  B: Composite Momentum — multi-window (0.5×12m + 0.3×6m + 0.2×3m),
     adaptive defensive (GLD vs TLT based on rate momentum)
  C: ML Hybrid (α=0.3) — blended ML + momentum score, adaptive defensive
  D: ML Hybrid (α=0.5) — heavier ML weight

All strategies:
  - Rank 11 GICS sector ETFs
  - Pick top 3 sectors (equal weight) when SPY momentum > 0
  - Rotate to defensive when SPY momentum < 0
  - Rebalance monthly (~21 trading days)

Usage:
    uv run python scripts/backtest_dual_momentum.py
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

DATA_DIR = Path("data/equities/prices")
REPORT_DIR = Path("reports")

# 11 GICS sector ETFs
SECTOR_ETFS = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLRE", "XLC", "XLB"]
BENCHMARK = "SPY"
DEFENSIVE_GLD = "GLD"
DEFENSIVE_TLT = "TLT"

# Strategy parameters
REBALANCE_DAYS = 21
TOP_N = 3
TRANSACTION_COST_BPS = 5
INITIAL_CAPITAL = 10_000.0


@dataclass
class StrategyResult:
    """Metrics from a sector rotation backtest."""

    name: str
    total_return: float
    annualized_return: float
    annualized_vol: float
    sharpe_ratio: float
    max_drawdown: float
    n_rebalances: int
    avg_turnover: float
    trades_per_year: float
    equity_curve: pd.Series  # date-indexed


def load_prices(ticker: str) -> pd.Series:
    """Load close prices as date-indexed Series."""
    path = DATA_DIR / f"{ticker}.parquet"
    if not path.exists():
        logger.warning("Missing price data: %s", path)
        return pd.Series(dtype=float)

    df = pd.read_parquet(path)
    df["date"] = pd.to_datetime(df["date"], utc=True)
    return df.set_index("date")["close"].sort_index()


def load_ohlcv(ticker: str) -> pd.DataFrame:
    """Load OHLCV DataFrame for a ticker."""
    path = DATA_DIR / f"{ticker}.parquet"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_parquet(path)
    df["date"] = pd.to_datetime(df["date"], utc=True)
    return df.sort_values("date")


def _compute_strategy_metrics(
    name: str,
    equity_values: list[tuple[pd.Timestamp, float]],
    capital: float,
    n_rebalances: int,
    total_turnover: float,
    total_trades: int,
    bt_dates: pd.DatetimeIndex,
) -> StrategyResult:
    """Compute standard metrics from equity curve."""
    eq_series = pd.Series(
        {d: v for d, v in equity_values},
        dtype=float,
    )

    years = max((bt_dates[-1] - bt_dates[0]).days / 365.25, 0.01)
    total_return = capital / INITIAL_CAPITAL - 1.0
    ann_return = (1.0 + total_return) ** (1.0 / years) - 1.0

    daily_rets = eq_series.pct_change().dropna()
    ann_vol = float(daily_rets.std() * np.sqrt(252)) if len(daily_rets) > 1 else 0.0
    sharpe = (ann_return - 0.04) / ann_vol if ann_vol > 0 else 0.0

    cummax = eq_series.cummax()
    drawdowns = (cummax - eq_series) / cummax
    max_dd = float(drawdowns.max()) if len(drawdowns) > 0 else 0.0

    return StrategyResult(
        name=name,
        total_return=total_return,
        annualized_return=ann_return,
        annualized_vol=ann_vol,
        sharpe_ratio=sharpe,
        max_drawdown=max_dd,
        n_rebalances=n_rebalances,
        avg_turnover=total_turnover / n_rebalances if n_rebalances > 0 else 0.0,
        trades_per_year=total_trades / years,
        equity_curve=eq_series,
    )


def _run_generic_strategy(
    *,
    name: str,
    prices: dict[str, pd.Series],
    price_df: pd.DataFrame,
    rebalance_dates: pd.DatetimeIndex,
    bt_dates: pd.DatetimeIndex,
    score_fn: Any,
    defensive_fn: Any,
    abs_momentum_fn: Any,
) -> StrategyResult:
    """Generic monthly-rebalancing sector rotation engine.

    Parameters
    ----------
    score_fn:
        (rebal_date, prices) -> dict[etf, score]. Higher = better.
    defensive_fn:
        (rebal_date, prices, macro_data) -> str. Returns defensive ticker.
    abs_momentum_fn:
        (rebal_date, prices) -> bool. True = risk-on.
    """
    capital = INITIAL_CAPITAL
    holdings: dict[str, float] = {}
    equity_values: list[tuple[pd.Timestamp, float]] = []
    total_turnover = 0.0
    n_rebalances = 0
    total_trades = 0

    for i, rebal_date in enumerate(rebalance_dates):
        # Score all sector ETFs
        scores = score_fn(rebal_date, prices)

        # Rank by score, pick top N
        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        top_sectors = [t for t, _ in ranked[:TOP_N]]

        # Absolute momentum gate
        risk_on = abs_momentum_fn(rebal_date, prices)

        if risk_on and top_sectors:
            weight = 1.0 / len(top_sectors)
            new_holdings = {t: weight for t in top_sectors}
        else:
            defensive = defensive_fn(rebal_date, prices, None)
            new_holdings = {defensive: 1.0}

        # Turnover
        all_t = set(holdings) | set(new_holdings)
        turnover = sum(abs(new_holdings.get(t, 0.0) - holdings.get(t, 0.0)) for t in all_t) / 2.0
        total_turnover += turnover

        for t in all_t:
            if abs(new_holdings.get(t, 0.0) - holdings.get(t, 0.0)) > 0.001:
                total_trades += 1

        # Transaction costs
        cost = turnover * TRANSACTION_COST_BPS / 10_000.0
        capital *= 1.0 - cost

        # Daily P&L tracking
        if i + 1 < len(rebalance_dates):
            next_date = rebalance_dates[i + 1]
        else:
            next_date = bt_dates[-1]

        period_dates = price_df.loc[rebal_date:next_date].index
        if len(period_dates) >= 2:
            for d_idx in range(len(period_dates) - 1):
                d0 = period_dates[d_idx]
                d1 = period_dates[d_idx + 1]
                daily_ret = 0.0
                for t, w in new_holdings.items():
                    if t in price_df.columns:
                        p0 = price_df.loc[d0, t]
                        p1 = price_df.loc[d1, t]
                        if p0 > 0:
                            daily_ret += w * (p1 / p0 - 1.0)
                capital *= 1.0 + daily_ret
                equity_values.append((d1, capital))

        holdings = new_holdings
        n_rebalances += 1

    return _compute_strategy_metrics(
        name,
        equity_values,
        capital,
        n_rebalances,
        total_turnover,
        total_trades,
        bt_dates,
    )


def run_all_variants(
    start: str = "2021-07-01",
    end: str = "2026-03-01",
) -> tuple[list[StrategyResult], StrategyResult]:
    """Run 4 strategy variants + SPY benchmark.

    Returns (list of StrategyResults, SPY benchmark).
    """
    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC")

    # Load all price data
    all_tickers = SECTOR_ETFS + [BENCHMARK, DEFENSIVE_GLD, DEFENSIVE_TLT]
    prices: dict[str, pd.Series] = {}
    for t in all_tickers:
        s = load_prices(t)
        if s.empty:
            logger.error("Cannot run backtest: missing %s", t)
            sys.exit(1)
        prices[t] = s

    # Aligned price matrix
    price_df = pd.DataFrame(prices)
    price_df = price_df.ffill()
    buffer_start = start_ts - pd.Timedelta(days=300)
    price_df = price_df.loc[buffer_start:end_ts]

    bt_dates = price_df.loc[start_ts:end_ts].index
    rebalance_dates = bt_dates[::REBALANCE_DAYS]

    logger.info(
        "Backtest: %s to %s, %d rebalance dates, %d trading days",
        start,
        end,
        len(rebalance_dates),
        len(bt_dates),
    )

    # Load macro data for adaptive defensive + ML features
    fred_macro = _load_macro()

    # Load ML model if available
    ml_model = _load_ml_model()

    # Load actual OHLCV for ML scoring (not synthetic from close-only)
    ohlcv_cache: dict[str, pd.DataFrame] = {}
    for t in SECTOR_ETFS + [BENCHMARK]:
        ohlcv_cache[t] = load_ohlcv(t)

    # ──────────────────────────────────────────────────────────
    # Variant A: Pure Momentum (Antonacci 2014 baseline)
    # ──────────────────────────────────────────────────────────

    def score_pure_momentum(rebal_date: pd.Timestamp, p: dict) -> dict[str, float]:
        lookback_start = rebal_date - pd.Timedelta(days=252)
        scores: dict[str, float] = {}
        for etf in SECTOR_ETFS:
            hist = p[etf].loc[lookback_start:rebal_date]
            if len(hist) >= 2:
                scores[etf] = float(hist.iloc[-1] / hist.iloc[0] - 1.0)
        return scores

    def abs_momentum_252(rebal_date: pd.Timestamp, p: dict) -> bool:
        lookback_start = rebal_date - pd.Timedelta(days=252)
        hist = p[BENCHMARK].loc[lookback_start:rebal_date]
        return float(hist.iloc[-1] / hist.iloc[0] - 1.0) > 0 if len(hist) >= 2 else True

    def defensive_gld_only(_rd: Any, _p: Any, _m: Any) -> str:
        return DEFENSIVE_GLD

    variant_a = _run_generic_strategy(
        name="A: Pure Momentum",
        prices=prices,
        price_df=price_df,
        rebalance_dates=rebalance_dates,
        bt_dates=bt_dates,
        score_fn=score_pure_momentum,
        defensive_fn=defensive_gld_only,
        abs_momentum_fn=abs_momentum_252,
    )

    # ──────────────────────────────────────────────────────────
    # Variant B: Composite Momentum + Adaptive Defensive
    # ──────────────────────────────────────────────────────────

    def score_composite_momentum(
        rebal_date: pd.Timestamp,
        p: dict,
    ) -> dict[str, float]:
        scores: dict[str, float] = {}
        for etf in SECTOR_ETFS:
            rets: dict[str, float] = {}
            for days, key in [(63, "3m"), (126, "6m"), (252, "12m")]:
                lb = rebal_date - pd.Timedelta(days=days)
                hist = p[etf].loc[lb:rebal_date]
                if len(hist) >= 2:
                    rets[key] = float(hist.iloc[-1] / hist.iloc[0] - 1.0)

            if "12m" in rets and "6m" in rets and "3m" in rets:
                scores[etf] = 0.5 * rets["12m"] + 0.3 * rets["6m"] + 0.2 * rets["3m"]
            elif "6m" in rets and "3m" in rets:
                scores[etf] = 0.6 * rets["6m"] + 0.4 * rets["3m"]
            elif "3m" in rets:
                scores[etf] = rets["3m"]
        return scores

    def defensive_adaptive(
        rebal_date: pd.Timestamp,
        _p: Any,
        _m: Any,
    ) -> str:
        """Adaptive defensive: GLD if rates rising, TLT if rates falling."""
        if fred_macro is None:
            return DEFENSIVE_GLD

        from sibyl.domains.shared.macro_provider import MacroDataProvider

        rate_mom = MacroDataProvider.change_value(
            fred_macro,
            "DGS10",
            rebal_date,
            63,
        )
        if rate_mom is not None and rate_mom <= 0:
            return DEFENSIVE_TLT  # Rates falling → bonds rally
        return DEFENSIVE_GLD  # Rates rising/neutral → gold

    variant_b = _run_generic_strategy(
        name="B: Composite Momentum",
        prices=prices,
        price_df=price_df,
        rebalance_dates=rebalance_dates,
        bt_dates=bt_dates,
        score_fn=score_composite_momentum,
        defensive_fn=defensive_adaptive,
        abs_momentum_fn=abs_momentum_252,
    )

    # ──────────────────────────────────────────────────────────
    # Variant C: ML Hybrid (α=0.3)
    # ──────────────────────────────────────────────────────────

    def _make_ml_hybrid_score(alpha: float):
        """Create ML-blended scoring function."""

        def score_fn(rebal_date: pd.Timestamp, p: dict) -> dict[str, float]:
            # Momentum component (composite)
            mom_scores = score_composite_momentum(rebal_date, p)

            if ml_model is None or alpha == 0:
                return mom_scores

            # Normalize momentum scores to [0, 1] rank
            if mom_scores:
                sorted_etfs = sorted(mom_scores, key=lambda k: mom_scores[k])
                n = len(sorted_etfs)
                mom_ranks = {
                    etf: i / (n - 1) if n > 1 else 0.5 for i, etf in enumerate(sorted_etfs)
                }
            else:
                return mom_scores

            # ML component
            ml_scores = _get_ml_scores(
                ml_model,
                rebal_date,
                p,
                fred_macro,
                ohlcv_cache,
            )

            # Blend: α × ML_prob + (1-α) × momentum_rank
            blended: dict[str, float] = {}
            for etf in SECTOR_ETFS:
                mom_r = mom_ranks.get(etf)
                ml_s = ml_scores.get(etf)
                if mom_r is not None:
                    if ml_s is not None:
                        blended[etf] = alpha * ml_s + (1 - alpha) * mom_r
                    else:
                        blended[etf] = mom_r
            return blended

        return score_fn

    variant_c = _run_generic_strategy(
        name="C: ML Hybrid (a=0.3)",
        prices=prices,
        price_df=price_df,
        rebalance_dates=rebalance_dates,
        bt_dates=bt_dates,
        score_fn=_make_ml_hybrid_score(0.3),
        defensive_fn=defensive_adaptive,
        abs_momentum_fn=abs_momentum_252,
    )

    # ──────────────────────────────────────────────────────────
    # Variant D: ML Hybrid (α=0.5)
    # ──────────────────────────────────────────────────────────

    variant_d = _run_generic_strategy(
        name="D: ML Hybrid (a=0.5)",
        prices=prices,
        price_df=price_df,
        rebalance_dates=rebalance_dates,
        bt_dates=bt_dates,
        score_fn=_make_ml_hybrid_score(0.5),
        defensive_fn=defensive_adaptive,
        abs_momentum_fn=abs_momentum_252,
    )

    # ──────────────────────────────────────────────────────────
    # SPY Benchmark
    # ──────────────────────────────────────────────────────────

    spy_prices_series = prices[BENCHMARK].loc[start_ts:end_ts]
    years = max((bt_dates[-1] - bt_dates[0]).days / 365.25, 0.01)
    spy_total = (
        float(spy_prices_series.iloc[-1] / spy_prices_series.iloc[0] - 1.0)
        if len(spy_prices_series) >= 2
        else 0.0
    )
    spy_ann = (1.0 + spy_total) ** (1.0 / years) - 1.0
    spy_daily = spy_prices_series.pct_change().dropna()
    spy_vol = float(spy_daily.std() * np.sqrt(252)) if len(spy_daily) > 1 else 0.0
    spy_sharpe = (spy_ann - 0.04) / spy_vol if spy_vol > 0 else 0.0
    spy_cummax = spy_prices_series.cummax()
    spy_dd = float(((spy_cummax - spy_prices_series) / spy_cummax).max())

    spy_result = StrategyResult(
        name="SPY (Benchmark)",
        total_return=spy_total,
        annualized_return=spy_ann,
        annualized_vol=spy_vol,
        sharpe_ratio=spy_sharpe,
        max_drawdown=spy_dd,
        n_rebalances=0,
        avg_turnover=0.0,
        trades_per_year=0.0,
        equity_curve=spy_prices_series / spy_prices_series.iloc[0] * INITIAL_CAPITAL,
    )

    results = [variant_a, variant_b, variant_c, variant_d]
    return results, spy_result


def _load_macro() -> dict[str, pd.DataFrame] | None:
    """Load FRED macro data for adaptive defensive + ML features."""
    try:
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        provider = MacroDataProvider(data_dir="data/crypto")
        return provider.load()
    except Exception:
        logger.warning("FRED macro data unavailable", exc_info=True)
        return None


def _load_ml_model() -> Any | None:
    """Load trained sector ETF model if available."""
    model_dir = Path("models/sector_etf_v1")
    model_path = model_dir / "model.json"
    features_path = model_dir / "feature_names.json"

    if not model_path.exists() or not features_path.exists():
        logger.info(
            "No sector ETF model found at %s — ML variants will use pure momentum", model_dir
        )
        return None

    try:
        import xgboost as xgb

        model = xgb.XGBClassifier()
        model.load_model(str(model_path))

        with open(features_path) as f:
            feature_names = json.load(f)

        logger.info("Loaded sector ETF model: %d features", len(feature_names))
        return {"model": model, "feature_names": feature_names}
    except Exception:
        logger.warning("Failed to load sector ETF model", exc_info=True)
        return None


def _get_ml_scores(
    ml_model: dict[str, Any],
    rebal_date: pd.Timestamp,
    prices: dict[str, pd.Series],
    macro: dict[str, pd.DataFrame] | None,
    ohlcv_cache: dict[str, pd.DataFrame] | None = None,
) -> dict[str, float]:
    """Get ML probability scores for each sector ETF."""
    try:
        from sibyl.domains.equities.sector_extractor import SectorETFFeatureExtractor

        extractor = SectorETFFeatureExtractor()
        model = ml_model["model"]
        feature_names = ml_model["feature_names"]

        # Use actual OHLCV data if available, otherwise build from close
        if ohlcv_cache is not None:
            etf_dfs = {etf: ohlcv_cache[etf] for etf in SECTOR_ETFS if etf in ohlcv_cache}
            spy_df = ohlcv_cache.get(BENCHMARK, pd.DataFrame())
        else:
            etf_dfs = {}
            for etf in SECTOR_ETFS:
                if etf in prices:
                    close = prices[etf]
                    etf_dfs[etf] = pd.DataFrame(
                        {
                            "date": close.index,
                            "open": close.values,
                            "high": close.values,
                            "low": close.values,
                            "close": close.values,
                            "volume": np.ones(len(close)) * 1e6,
                        }
                    )
            spy_close = prices.get(BENCHMARK, pd.Series(dtype=float))
            spy_df = (
                pd.DataFrame(
                    {
                        "date": spy_close.index,
                        "open": spy_close.values,
                        "high": spy_close.values,
                        "low": spy_close.values,
                        "close": spy_close.values,
                        "volume": np.ones(len(spy_close)) * 1e6,
                    }
                )
                if not spy_close.empty
                else pd.DataFrame()
            )

        scores: dict[str, float] = {}
        for etf in SECTOR_ETFS:
            if etf not in etf_dfs:
                continue

            features = extractor.extract(
                etf_prices=etf_dfs,
                spy_prices=spy_df,
                target_etf=etf,
                macro=macro,
                as_of=rebal_date,
            )

            # Build feature vector in correct order
            feature_vector = [features.get(f, float("nan")) for f in feature_names]
            X = pd.DataFrame([feature_vector], columns=feature_names)

            prob = model.predict_proba(X)[0, 1]
            scores[etf] = float(prob)

        return scores
    except Exception:
        logger.debug("ML scoring failed, returning empty", exc_info=True)
        return {}


def print_comparison(
    results: list[StrategyResult],
    spy: StrategyResult,
) -> str:
    """Print side-by-side comparison table."""
    all_strats = results + [spy]
    col_width = 20

    header = f"{'Metric':<24}"
    for s in all_strats:
        header += f"{s.name:>{col_width}}"
    sep = "-" * len(header)

    lines = [
        "",
        "=" * len(header),
        "  SECTOR ETF ROTATION — STRATEGY COMPARISON",
        "=" * len(header),
        "",
        header,
        sep,
    ]

    def row(label: str, vals: list[str]) -> str:
        r = f"{label:<24}"
        for v in vals:
            r += f"{v:>{col_width}}"
        return r

    def fmt_pct(v: float) -> str:
        return f"{v * 100:+.2f}%"

    def fmt_f(v: float) -> str:
        return f"{v:.2f}"

    lines.append(row("Total Return", [fmt_pct(s.total_return) for s in all_strats]))
    lines.append(row("Annualized Return", [fmt_pct(s.annualized_return) for s in all_strats]))
    lines.append(row("Annualized Vol", [fmt_pct(s.annualized_vol) for s in all_strats]))
    lines.append(row("Sharpe Ratio", [fmt_f(s.sharpe_ratio) for s in all_strats]))
    lines.append(row("Max Drawdown", [fmt_pct(-s.max_drawdown) for s in all_strats]))
    lines.append(
        row(
            "Avg Turnover/Rebal",
            [fmt_pct(s.avg_turnover) if s.n_rebalances > 0 else "-" for s in all_strats],
        )
    )
    lines.append(
        row(
            "Trades/Year",
            [fmt_f(s.trades_per_year) if s.n_rebalances > 0 else "-" for s in all_strats],
        )
    )
    lines.append(
        row("Rebalances", [str(s.n_rebalances) if s.n_rebalances > 0 else "-" for s in all_strats])
    )
    lines.append(sep)

    # Winner summary
    best = max(results, key=lambda s: s.sharpe_ratio)
    lines.append("")
    lines.append(f"  Best Sharpe: {best.name} ({best.sharpe_ratio:.2f})")
    if best.sharpe_ratio > spy.sharpe_ratio:
        lines.append(
            f"  Beats SPY ({spy.sharpe_ratio:.2f}) by {best.sharpe_ratio - spy.sharpe_ratio:+.2f}"
        )
    else:
        lines.append(f"  SPY wins ({spy.sharpe_ratio:.2f})")
    lines.append("")

    return "\n".join(lines)


def main() -> None:
    # Check data exists
    required = SECTOR_ETFS + [BENCHMARK, DEFENSIVE_GLD, DEFENSIVE_TLT]
    missing = [t for t in required if not (DATA_DIR / f"{t}.parquet").exists()]
    if missing:
        logger.error(
            "Missing ETF data: %s. Run: uv run python scripts/ingest_alpaca_etfs.py",
            ", ".join(missing),
        )
        sys.exit(1)

    # Run all 4 variants
    results, spy = run_all_variants(start="2021-07-01", end="2026-03-01")

    # Print results
    report = print_comparison(results, spy)
    print(report)

    # Save report
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORT_DIR / "sector_etf_comparison.txt"
    with open(report_path, "w") as f:
        f.write(report)
    logger.info("Report saved to %s", report_path)


if __name__ == "__main__":
    main()
