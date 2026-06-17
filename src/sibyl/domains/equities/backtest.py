"""Walk-forward equity backtest.

Simulates monthly rebalancing of a long-only equity portfolio
selected by the EquitiesPredictionModel. Tracks performance
against SPY benchmark.

Usage:
    from sibyl.domains.equities.backtest import EquityBacktester
    bt = EquityBacktester(model_dir="models/equities_v1", data_dir="data/equities")
    results = bt.run(start="2023-01-01", end="2025-12-31")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.base import ContractMetadata
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse
from sibyl.domains.equities.model import EquitiesPredictionModel

logger = logging.getLogger(__name__)


@dataclass
class BacktestConfig:
    """Configuration for the equity backtester."""

    top_n_stocks: int = 20
    rebalance_frequency_days: int = 30
    initial_capital_cents: int = 1_000_000  # $10,000
    equal_weight: bool = True
    benchmark_ticker: str = "SPY"
    transaction_cost_bps: int = 5
    use_regime: bool = False
    use_factor_timing: bool = False

    @classmethod
    def value_preset(cls, **overrides: Any) -> BacktestConfig:
        """Value investing backtest: quarterly rebalance, VTI benchmark."""
        defaults = {
            "top_n_stocks": 20,
            "rebalance_frequency_days": 63,
            "benchmark_ticker": "VTI",
            "equal_weight": True,
            "transaction_cost_bps": 5,
        }
        defaults.update(overrides)
        return cls(**defaults)  # type: ignore[arg-type]


@dataclass
class BacktestResult:
    """Results from a walk-forward equity backtest."""

    total_return: float = 0.0
    annualized_return: float = 0.0
    annualized_vol: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    benchmark_return: float = 0.0
    excess_return: float = 0.0
    tracking_error: float = 0.0
    information_ratio: float = 0.0
    hit_rate: float = 0.0
    turnover: float = 0.0
    n_periods: int = 0
    equity_curve: list[tuple[str, float]] = field(default_factory=list)
    holdings_history: list[dict] = field(default_factory=list)


class ValueScorer:
    """Score tickers using a trained cross-sectional rank model.

    Loads an XGBRegressor (or similar) from a model directory and
    extracts features per ticker at a point in time, returning raw
    scores suitable for ranking.
    """

    def __init__(
        self,
        model_dir: str,
        data_dir: str = "data/equities",
        *,
        derived_formulas: list[tuple[str, str]] | None = None,
    ) -> None:
        import json
        from pathlib import Path

        self._store = EquityDataStore(data_dir)
        self._model_dir = Path(model_dir)
        # Approach C-A: the challenger's pointwise formulas, computed at SCORE time
        # by the same build_feature_row that the trainer used → train==score column.
        self._derived_formulas = derived_formulas

        # Load model — detect type from metadata
        import json as _json

        model_type = "xgboost"
        meta_path = self._model_dir / "metadata.json"
        if meta_path.exists():
            model_type = _json.loads(meta_path.read_text()).get("model_type", "xgboost")

        try:
            import joblib

            self._model = joblib.load(self._model_dir / "model.joblib")
        except Exception:
            if model_type == "lambdarank":
                import lightgbm as lgb

                self._model = lgb.Booster(model_file=str(self._model_dir / "model.json"))
            else:
                import xgboost as xgb

                self._model = xgb.XGBRegressor()
                self._model.load_model(str(self._model_dir / "model.json"))

        # Load feature names
        with open(self._model_dir / "feature_names.json") as f:
            self._feature_names: list[str] = json.load(f)

        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        self._extractor = EquitiesFeatureExtractor()

        # E1-OP-4: full point-in-time feature assembly, shared with the trainer.
        # Built lazily on first score() (regime fit + batch-map loads are costly)
        # and cached, so a full universe sweep pays the shared-context cost once.
        # This subsumes the prior single-feature gkx_* wiring (#548): the shared
        # build_feature_row computes gkx_* (and the other ~37 source groups) via
        # the same code the trainer uses.
        self._efa_ctx: dict[str, Any] | None = None
        self._frames_cache: dict[str, dict[str, Any]] = {}

    def _ensure_ctx(self) -> dict[str, Any]:
        """Build (once) the shared feature-assembly context.

        Uses a minimal config matching the production value preset — only
        ``use_altdata_features`` is consulted by the assembly, and v7 trained
        with it False (altdata defaults to NaN, byte-identical to v7).
        """
        if self._efa_ctx is None:
            from sibyl.domains.equities import equity_feature_assembly as efa
            from sibyl.domains.equities.trainer import EquitiesTrainerConfig

            config = EquitiesTrainerConfig.value_preset()
            self._efa_ctx = efa.build_shared_context(self._store, config)
            # Peer context spans the full universe; build it once over the
            # tickers actually present in the store so peer momentum/PE features
            # populate exactly as in training.
            try:
                from sibyl.domains.equities.data.universe import EquityUniverse

                self._efa_ctx.update(
                    efa.build_peer_context(self._store, EquityUniverse().get_tickers())
                )
            except Exception:
                logger.debug("peer context unavailable for scorer", exc_info=True)
        return self._efa_ctx

    def build_features(
        self,
        ticker: str,
        as_of: pd.Timestamp,
        prices_pit: pd.DataFrame,
    ) -> dict[str, Any] | None:
        """Assemble the FULL ~38-source PIT feature dict for one ticker.

        Shared with the trainer via ``equity_feature_assembly`` (computes gkx_*
        and the other source groups). The cross-sectional ``sr_*`` (sector-relative)
        features are left absent here — they need the whole cohort's sector medians,
        which a single ticker can't form. A batch caller collects every ticker's
        base row, computes ``compute_sector_medians``, and injects ``sr_*`` via
        ``apply_sector_relative`` before :meth:`predict_features` (see
        ``score_round_for_challenger``). The single-ticker :meth:`score` path keeps
        them NaN, matching the live scanner's unchanged behaviour.
        """
        from sibyl.domains.equities import equity_feature_assembly as efa

        try:
            ctx = self._ensure_ctx()
            frames = self._frames_cache.get(ticker)
            if frames is None:
                frames = efa.load_ticker_frames(self._store, ticker)
                self._frames_cache[ticker] = frames
            return efa.build_feature_row(
                self._store,
                ctx,
                frames,
                ticker,
                as_of,
                extractor=self._extractor,
                prices=prices_pit,
                derived_formulas=self._derived_formulas,
            )
        except Exception:
            return None

    def predict_features(
        self,
        features: dict[str, Any],
        *,
        allowed_features: list[str] | set[str] | None = None,
    ) -> float | None:
        """Run the model on an already-assembled feature dict.

        When ``allowed_features`` is given, every model feature NOT in that set
        is fed as NaN — i.e. the model's missing-value branch. This is a
        score-time ablation: a tournament challenger that proposes a feature
        subset scores its OWN restricted view of the model rather than the
        identical full-feature prediction every challenger got before (the
        "byte-identical IC across all challengers" bug, flywheel audit #3).
        ``None``/empty = full feature set (legacy behaviour, unchanged).
        """
        try:
            allow = set(allowed_features) if allowed_features else None
            row: dict[str, Any] = {}
            for fn in self._feature_names:
                if allow is not None and fn not in allow:
                    row[fn] = float("nan")
                else:
                    row[fn] = features.get(fn, float("nan"))
            feature_vec = pd.DataFrame([row])
            return float(self._model.predict(feature_vec)[0])
        except Exception:
            return None

    @property
    def feature_names(self) -> list[str]:
        """The ordered feature list the loaded model expects (read-only)."""
        return list(self._feature_names)

    def score(
        self,
        ticker: str,
        as_of: pd.Timestamp,
        prices_pit: pd.DataFrame,
    ) -> float | None:
        """Score one ticker (single-ticker path; ``sr_*`` left NaN — no cohort).

        For cross-sectional fidelity (sr_* populated) score the whole cohort via
        the two-pass in ``score_round_for_challenger``.
        """
        features = self.build_features(ticker, as_of, prices_pit)
        if features is None:
            return None
        return self.predict_features(features)


class EquityBacktester:
    """Walk-forward backtester for equity outperformance model.

    At each rebalance date:
    1. Score all stocks in universe with model.predict()
    2. Select top_n by predicted outperformance probability
    3. Rebalance to equal (or Kelly-based) weights
    4. Track daily equity curve between rebalances
    5. Compare against benchmark (VTI or SPY)
    """

    def __init__(
        self,
        config: BacktestConfig | None = None,
        model_dir: str = "",
        data_dir: str = "data/equities",
        *,
        use_value_scorer: bool = False,
    ) -> None:
        self.config = config or BacktestConfig()
        self._store = EquityDataStore(data_dir)
        self._universe = EquityUniverse()
        self._value_scorer: ValueScorer | None = None

        if use_value_scorer and model_dir:
            self._value_scorer = ValueScorer(model_dir, data_dir)
        else:
            self._model = EquitiesPredictionModel(model_dir=model_dir)
            self._model.load()

    def run(self, start: str, end: str) -> BacktestResult:
        """Run walk-forward backtest over the specified date range.

        Args:
            start: Start date in YYYY-MM-DD format.
            end: End date in YYYY-MM-DD format.

        Returns:
            BacktestResult with performance metrics and equity curve.
        """
        cfg = self.config
        start_date = pd.Timestamp(start, tz="UTC")
        end_date = pd.Timestamp(end, tz="UTC")

        # Load all price data upfront for efficiency
        logger.info("Loading price data for %d tickers...", len(self._universe.get_tickers()))
        price_data = self._load_all_prices(start_date, end_date)

        if not price_data:
            raise ValueError("No price data available for any ticker in the universe")

        # Load benchmark
        benchmark_prices = self._store.load_prices(cfg.benchmark_ticker, start_date, end_date)
        if benchmark_prices.empty:
            logger.warning(
                "No benchmark data for %s, information ratio will be NaN",
                cfg.benchmark_ticker,
            )

        # Generate rebalance dates
        rebalance_dates = self._generate_rebalance_dates(
            start_date,
            end_date,
            cfg.rebalance_frequency_days,
        )

        if not rebalance_dates:
            raise ValueError(f"No rebalance dates between {start} and {end}")

        logger.info(
            "Backtest: %s to %s, %d rebalance periods, top %d stocks",
            start,
            end,
            len(rebalance_dates),
            cfg.top_n_stocks,
        )

        # Regime provider (optional)
        regime_provider = None
        spy_for_regime = pd.DataFrame()
        sector_etf_for_regime: dict[str, pd.DataFrame] = {}
        if cfg.use_regime:
            try:
                from sibyl.domains.equities.regime_features import (
                    SECTOR_ETFS,
                    EquitiesRegimeFeatureProvider,
                )

                spy_for_regime = self._store.load_prices("SPY")
                for etf in SECTOR_ETFS:
                    try:
                        etf_p = self._store.load_prices(etf)
                        if not etf_p.empty and len(etf_p) >= 60:
                            sector_etf_for_regime[etf] = etf_p
                    except Exception:
                        pass
                if not spy_for_regime.empty and len(sector_etf_for_regime) >= 4:
                    regime_provider = EquitiesRegimeFeatureProvider()
                    regime_provider.fit(spy_for_regime, sector_etf_for_regime)
                    logger.info("Regime provider fitted for backtest")
            except Exception:
                logger.debug("Regime features unavailable for backtest", exc_info=True)

        # Portfolio builder for conviction + regime weighting
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
        )

        portfolio_builder = ValuePortfolioBuilder(
            ValuePortfolioConfig(
                n_positions=cfg.top_n_stocks,
                equal_weight=cfg.equal_weight,
            )
        )

        # Run walk-forward simulation
        capital = float(cfg.initial_capital_cents)
        holdings: dict[str, float] = {}  # ticker -> weight
        equity_curve: list[tuple[str, float]] = []
        holdings_history: list[dict] = []
        daily_returns: list[float] = []
        total_turnover = 0.0

        for i, rebal_date in enumerate(rebalance_dates):
            # Score all tickers at this date
            scores = self._score_universe(rebal_date, price_data)

            if not scores:
                logger.debug("No scores at %s, skipping rebalance", rebal_date.date())
                continue

            # Detect regime at this date
            regime_state = None
            if regime_provider is not None:
                try:
                    regime_feats = regime_provider.compute_at_date(
                        spy_for_regime,
                        sector_etf_for_regime,
                        rebal_date,
                    )
                    regime_state = int(regime_feats.get("regime_state", 0))
                except Exception:
                    pass

            # Build portfolio with quality filter, sector cap, conviction, regime
            portfolio = portfolio_builder.build(
                scores=scores,
                sector_map=self._universe.sector_map,
                regime_state=regime_state,
            )
            target_weights = portfolio.holdings

            # Rebalance and compute turnover
            turnover = self._compute_turnover(holdings, target_weights)
            total_turnover += turnover

            # Apply transaction costs
            cost_fraction = turnover * cfg.transaction_cost_bps / 10_000.0
            capital *= 1.0 - cost_fraction

            holdings = dict(target_weights)
            top_score = max(portfolio.scores.values()) if portfolio.scores else 0.0
            holdings_history.append(
                {
                    "date": str(rebal_date.date()),
                    "holdings": dict(holdings),
                    "capital_cents": round(capital),
                    "turnover": round(turnover, 4),
                    "n_positions": len(holdings),
                    "top_score": round(top_score, 4),
                    "regime": regime_state,
                    "cash_pct": round(portfolio.cash_weight * 100, 1),
                }
            )

            # Track daily P&L until next rebalance (or end)
            next_date = rebalance_dates[i + 1] if i + 1 < len(rebalance_dates) else end_date
            period_return = self._compute_period_return(
                holdings,
                rebal_date,
                next_date,
                price_data,
            )
            capital *= 1.0 + period_return

            # Record daily equity curve points
            equity_curve.append((str(rebal_date.date()), round(capital, 2)))

            if period_return != 0.0:
                daily_returns.append(period_return)

        # Final equity curve point
        equity_curve.append((str(end_date.date()), round(capital, 2)))

        # Compute benchmark return
        benchmark_return = self._compute_benchmark_return(
            benchmark_prices,
            start_date,
            end_date,
        )

        # Compute result metrics
        result = self._compute_metrics(
            initial_capital=float(cfg.initial_capital_cents),
            final_capital=capital,
            daily_returns=daily_returns,
            benchmark_return=benchmark_return,
            total_turnover=total_turnover,
            n_periods=len(rebalance_dates),
            equity_curve=equity_curve,
            holdings_history=holdings_history,
            start_date=start_date,
            end_date=end_date,
            rebalance_frequency_days=cfg.rebalance_frequency_days,
        )

        logger.info(
            "Backtest complete: total_return=%.2f%%, annualized=%.2f%%, "
            "Sharpe=%.2f, max_dd=%.2f%%, benchmark=%.2f%%",
            result.total_return * 100,
            result.annualized_return * 100,
            result.sharpe_ratio,
            result.max_drawdown * 100,
            result.benchmark_return * 100,
        )

        return result

    def _load_all_prices(
        self,
        start: pd.Timestamp,
        end: pd.Timestamp,
    ) -> dict[str, pd.DataFrame]:
        """Load price DataFrames for all tickers in universe."""
        price_data: dict[str, pd.DataFrame] = {}
        for ticker in self._universe.get_tickers():
            # Load with buffer for lookback
            buffer_start = start - pd.Timedelta(days=90)
            prices = self._store.load_prices(ticker, buffer_start, end)
            if not prices.empty and len(prices) >= 20:
                price_data[ticker] = prices
        logger.info(
            "Loaded price data for %d/%d tickers",
            len(price_data),
            len(self._universe.get_tickers()),
        )
        return price_data

    def _generate_rebalance_dates(
        self,
        start: pd.Timestamp,
        end: pd.Timestamp,
        frequency_days: int,
    ) -> list[pd.Timestamp]:
        """Generate rebalance dates at fixed intervals."""
        dates: list[pd.Timestamp] = []
        current = start
        while current < end:
            dates.append(current)
            current += pd.Timedelta(days=frequency_days)
        return dates

    def _score_universe(
        self,
        as_of: pd.Timestamp,
        price_data: dict[str, pd.DataFrame],
    ) -> dict[str, float]:
        """Score all tickers with the model at a given date.

        Returns dict of ticker -> predicted score (higher = better).
        """
        scores: dict[str, float] = {}

        for ticker, prices in price_data.items():
            prices_pit = prices[prices["date"] <= as_of]
            if prices_pit.empty or len(prices_pit) < 20:
                continue

            if self._value_scorer is not None:
                score = self._value_scorer.score(ticker, as_of, prices_pit)
                if score is not None:
                    scores[ticker] = score
            else:
                fundamentals = self._store.load_fundamentals(ticker, end=as_of)
                meta_copy = ContractMetadata(
                    domain="equities",
                    contract_type="outperformance",
                    raw_id=ticker,
                    extra={"ticker": ticker},
                )
                try:
                    prob = self._model.predict(
                        ticker,
                        meta_copy,
                        prices=prices_pit,
                        fundamentals=fundamentals,
                    )
                    scores[ticker] = prob
                except Exception:
                    logger.debug(
                        "Scoring failed for %s at %s",
                        ticker,
                        as_of.date(),
                        exc_info=True,
                    )

        return scores

    def _compute_period_return(
        self,
        holdings: dict[str, float],
        start: pd.Timestamp,
        end: pd.Timestamp,
        price_data: dict[str, pd.DataFrame],
    ) -> float:
        """Compute weighted portfolio return over a period.

        Uses the closest available prices at start and end dates.
        """
        if not holdings:
            return 0.0

        portfolio_return = 0.0
        weight_sum = 0.0

        for ticker, weight in holdings.items():
            if ticker not in price_data:
                continue

            prices = price_data[ticker]
            prices_sorted = prices.sort_values("date")
            dates_norm = prices_sorted["date"].dt.normalize()

            # Find closest prices to start and end (normalize for IEX offsets)
            start_prices = prices_sorted[dates_norm <= start.normalize()]
            end_prices = prices_sorted[dates_norm <= end.normalize()]

            if start_prices.empty or end_prices.empty:
                continue

            start_close = float(start_prices.iloc[-1]["close"])
            end_close = float(end_prices.iloc[-1]["close"])

            if start_close > 0:
                stock_return = (end_close / start_close) - 1.0
                portfolio_return += weight * stock_return
                weight_sum += weight

        # Normalize if not all weights had data
        if weight_sum > 0 and weight_sum < 0.99:
            portfolio_return /= weight_sum

        return portfolio_return

    @staticmethod
    def _compute_turnover(
        old_holdings: dict[str, float],
        new_holdings: dict[str, float],
    ) -> float:
        """Compute one-way turnover between two portfolios.

        Turnover = sum of |new_weight - old_weight| / 2
        Ranges from 0 (no change) to 1 (complete replacement).
        """
        all_tickers = set(old_holdings) | set(new_holdings)
        if not all_tickers:
            return 0.0

        total_change = sum(
            abs(new_holdings.get(t, 0.0) - old_holdings.get(t, 0.0)) for t in all_tickers
        )
        return total_change / 2.0

    @staticmethod
    def _compute_benchmark_return(
        benchmark_prices: pd.DataFrame,
        start: pd.Timestamp,
        end: pd.Timestamp,
    ) -> float:
        """Compute benchmark total return over the period."""
        if benchmark_prices.empty:
            return 0.0

        sorted_prices = benchmark_prices.sort_values("date")
        # Normalize to date-only for comparison (IEX timestamps have
        # non-midnight time components that break <= comparisons)
        dates_normalized = sorted_prices["date"].dt.normalize()
        start_norm = start.normalize()
        end_norm = end.normalize()
        start_prices = sorted_prices[dates_normalized <= start_norm]
        end_prices = sorted_prices[dates_normalized <= end_norm]

        if start_prices.empty or end_prices.empty:
            return 0.0

        start_close = float(start_prices.iloc[-1]["close"])
        end_close = float(end_prices.iloc[-1]["close"])

        if start_close <= 0:
            return 0.0

        return (end_close / start_close) - 1.0

    @staticmethod
    def _compute_metrics(
        *,
        initial_capital: float,
        final_capital: float,
        daily_returns: list[float],
        benchmark_return: float,
        total_turnover: float,
        n_periods: int,
        equity_curve: list[tuple[str, float]],
        holdings_history: list[dict],
        start_date: pd.Timestamp,
        end_date: pd.Timestamp,
        rebalance_frequency_days: int = 30,
    ) -> BacktestResult:
        """Compute performance metrics from backtest results."""
        total_return = (final_capital / initial_capital) - 1.0 if initial_capital > 0 else 0.0

        # Annualize
        years = max(
            (end_date - start_date).days / 365.25,
            0.01,
        )
        annualized_return = (1.0 + total_return) ** (1.0 / years) - 1.0

        # Volatility and Sharpe (from period returns)
        if len(daily_returns) > 1:
            returns_arr = np.array(daily_returns)
            period_vol = float(np.std(returns_arr, ddof=1))
            periods_per_year = 365.25 / rebalance_frequency_days
            annualized_vol = period_vol * np.sqrt(periods_per_year)
            risk_free_rate = 0.04  # Approximate 2024-2026 T-bill rate
            excess_return = annualized_return - risk_free_rate
            sharpe = excess_return / annualized_vol if annualized_vol > 0 else 0.0
        else:
            annualized_vol = 0.0
            sharpe = 0.0

        # Max drawdown from equity curve
        max_drawdown = 0.0
        if equity_curve:
            peak = equity_curve[0][1]
            for _, value in equity_curve:
                peak = max(peak, value)
                if peak > 0:
                    dd = (peak - value) / peak
                    max_drawdown = max(max_drawdown, dd)

        # Excess return and tracking error vs benchmark
        excess_total = total_return - benchmark_return
        annualized_excess = annualized_return - ((1.0 + benchmark_return) ** (1.0 / years) - 1.0)

        # Tracking error from period excess returns (if benchmark period returns available)
        tracking_error = 0.0
        hit_rate = 0.0
        information_ratio = 0.0
        if len(daily_returns) > 1:
            returns_arr = np.array(daily_returns)
            # Approximate benchmark period return as total / n_periods
            bench_period_return = benchmark_return / max(len(daily_returns), 1)
            excess_returns = returns_arr - bench_period_return
            tracking_error = float(np.std(excess_returns, ddof=1)) * np.sqrt(
                365.25 / rebalance_frequency_days
            )
            hit_rate = float(np.mean(excess_returns > 0))
            if tracking_error > 0:
                information_ratio = annualized_excess / tracking_error

        avg_turnover = total_turnover / n_periods if n_periods > 0 else 0.0

        return BacktestResult(
            total_return=round(total_return, 6),
            annualized_return=round(annualized_return, 6),
            annualized_vol=round(annualized_vol, 6),
            sharpe_ratio=round(sharpe, 4),
            max_drawdown=round(max_drawdown, 6),
            benchmark_return=round(benchmark_return, 6),
            excess_return=round(excess_total, 6),
            tracking_error=round(tracking_error, 6),
            information_ratio=round(information_ratio, 4),
            hit_rate=round(hit_rate, 4),
            turnover=round(avg_turnover, 4),
            n_periods=n_periods,
            equity_curve=equity_curve,
            holdings_history=holdings_history,
        )
