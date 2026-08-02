"""Equities domain plugin for Sibyl.

Registers the equities domain (parser + model + scanner) with the
DomainRegistry. Uses Claude-powered analysis for stock selection
and XGBoost for outperformance prediction.

Usage:
    from sibyl.domains.equities.plugin import EquitiesDomainPlugin

    plugin = EquitiesDomainPlugin(model_dir="models/equities_v1")
    plugin.configure({"model_dir": "models/equities_v1", "data_dir": "data/equities"})
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from sibyl.domains.base import ContractMetadata, DomainPlugin, PredictionModel
from sibyl.domains.equities.parser import EquitiesContractParser

logger = logging.getLogger(__name__)


class EquitiesDomainPlugin(DomainPlugin):
    """Equities domain plugin — stock outperformance prediction.

    Args:
        model_dir: Path to trained model artifacts.
        config: Optional configuration dict.
    """

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = EquitiesContractParser()
        self._model: PredictionModel | None = None

    @property
    def name(self) -> str:
        return "equities"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            from sibyl.domains.equities.model import EquitiesPredictionModel

            self._model = EquitiesPredictionModel(model_dir=self._model_dir)
            self._model.load()
        return self._model

    def get_parser(self) -> EquitiesContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return data context for equity prediction.

        Provides prices, fundamentals, LLM analysis, insider data,
        and alternative data (news, institutional, short interest,
        estimates, options flow, congressional) for the ticker.
        """
        ctx: dict[str, Any] = {}
        ticker = metadata.extra.get("ticker", "")
        if not ticker:
            return ctx

        # Inject as_of from metadata for backtesting point-in-time semantics
        if "as_of" in metadata.extra:
            ctx["as_of"] = metadata.extra["as_of"]

        data_dir = self._config.get("data_dir", "data/equities")

        try:
            from sibyl.domains.equities.data.store import EquityDataStore

            store = EquityDataStore(data_dir=data_dir)

            # Tier 1: Core
            prices = store.load_prices(ticker)
            if not prices.empty:
                ctx["prices"] = prices

            # SPY market series for gkx_* risk features (beta/coskewness/
            # downside_beta). Without this the model's gkx_* block is NaN at
            # predict time — these are ~28% of v7 importance. Cheap single
            # parquet via the already-open store; the model filters to
            # <= as_of and tolerates an empty/missing frame.
            try:
                spy = store.load_prices("SPY")
                if not spy.empty:
                    ctx["spy_prices"] = spy
            except Exception:
                logger.debug("SPY load for gkx features failed", exc_info=True)

            # Serve-time fundamentals row. Selected on the AVAILABILITY axis —
            # the same column the training assembly slices on. Picking the last
            # row by fiscal period-end here (what this used to do) would leave
            # training honest and serving leaky: a train/serve skew rather than
            # a fixed leak. Falls back to period-end order on legacy panels that
            # predate the axis.
            from sibyl.domains.equities.data.pit_availability import latest_available

            fundamentals_row = latest_available(store.load_fundamentals(ticker))
            if fundamentals_row is not None:
                ctx["fundamentals"] = fundamentals_row.to_dict()

            analyses = store.load_analyses(ticker)
            if not analyses.empty:
                ctx["llm_analysis"] = analyses.iloc[-1].to_dict()

            insider_df = store.load_insider_txns(ticker)
            if not insider_df.empty:
                from sibyl.domains.equities.data.insider_fetcher import InsiderFetcher

                ctx["insider_signals"] = InsiderFetcher.compute_insider_signals(
                    insider_df.to_dict("records")
                )

            earnings_df = store.load_earnings(ticker)
            if not earnings_df.empty:
                ctx["earnings"] = earnings_df

            # Tier 2: Alternative data
            news_df = store.load_news(ticker)
            if not news_df.empty:
                from sibyl.domains.equities.data.news_fetcher import EquityNewsFetcher

                ctx["news_signals"] = EquityNewsFetcher.compute_news_signals(
                    news_df.to_dict("records")
                )

            institutional_df = store.load_institutional(ticker)
            if not institutional_df.empty:
                from sibyl.domains.equities.data.institutional_fetcher import (
                    InstitutionalFetcher,
                )

                ctx["institutional_signals"] = InstitutionalFetcher.compute_institutional_signals(
                    institutional_df.to_dict("records")
                )

            short_df = store.load_short_interest(ticker)
            if not short_df.empty:
                from sibyl.domains.equities.data.short_interest_fetcher import (
                    ShortInterestFetcher,
                )

                ctx["short_interest_signals"] = ShortInterestFetcher.compute_short_signals(
                    short_df.to_dict("records")
                )

            estimates_df = store.load_estimates(ticker)
            if not estimates_df.empty:
                sorted_est = estimates_df.sort_values("date")
                latest = sorted_est.iloc[-1].to_dict()

                # Compute revision trend from last 4 quarters
                recent = sorted_est.tail(4)
                eps_vals = recent["estimated_eps_avg"].dropna()
                if len(eps_vals) >= 2:
                    diffs = eps_vals.diff().dropna()
                    up = (diffs > 0).sum()
                    down = (diffs < 0).sum()
                    latest["eps_revision_trend"] = float(up - down)
                else:
                    latest["eps_revision_trend"] = 0.0

                ctx["estimates_data"] = latest

            # Grades signals (analyst upgrades/downgrades)
            grades_df = store.load_grades(ticker)
            if not grades_df.empty:
                from sibyl.domains.equities.data.grades_fetcher import GradesFetcher

                ctx["grades_signals"] = GradesFetcher.compute_grades_signals(
                    grades_df.to_dict("records")
                )

            # Growth signals (revenue/EPS/FCF trajectory)
            growth_df = store.load_growth(ticker)
            if not growth_df.empty:
                from sibyl.domains.equities.data.growth_fetcher import GrowthFetcher

                ctx["growth_signals"] = GrowthFetcher.compute_growth_signals(
                    growth_df.to_dict("records")
                )

            # Filing metadata (10-K/10-Q dates for filing frequency features)
            filings_df = store.load_filing_meta(ticker)
            if not filings_df.empty:
                ctx["filings_data"] = filings_df

            # Tier 3: Supplementary
            options_df = store.load_options_flow(ticker)
            if not options_df.empty:
                from sibyl.domains.equities.data.options_flow_fetcher import (
                    OptionsFlowFetcher,
                )

                ctx["options_flow"] = OptionsFlowFetcher.compute_options_signals(
                    options_df.sort_values("date").iloc[-1].to_dict()
                )

            congressional_df = store.load_congressional(ticker)
            if not congressional_df.empty:
                from sibyl.domains.equities.data.congressional_fetcher import (
                    CongressionalFetcher,
                )

                ctx["congressional_signals"] = CongressionalFetcher.compute_congressional_signals(
                    congressional_df.to_dict("records")
                )

            # Tier 4: Unusual Whales enhanced data
            # Dark pool: use DarkPoolSignalGenerator which handles
            # the recent/history window split for z-score computation.
            avg_vol = 0.0
            if not prices.empty and "volume" in prices.columns:
                vol_tail = prices["volume"].tail(20)
                if len(vol_tail) > 0:
                    mean_val = vol_tail.mean()
                    avg_vol = float(mean_val) if not pd.isna(mean_val) else 0.0

            if store.has_data(ticker, "dark_pool"):
                from sibyl.domains.equities.dark_pool_signals import DarkPoolSignalGenerator

                dp_gen = DarkPoolSignalGenerator(store=store)
                ctx["dark_pool_signals"] = dp_gen.compute(ticker, avg_daily_volume=avg_vol)

            # UW flow: split into recent (7d) and history for z-scores.
            uw_flow_df = store.load_uw_flow(ticker)
            if not uw_flow_df.empty:
                from datetime import UTC, timedelta
                from datetime import datetime as _dt

                from sibyl.domains.equities.data.uw_flow_fetcher import UWFlowFetcher

                _now = _dt.now(UTC)
                _recent_cutoff = _now - timedelta(days=7)
                _flow_sorted = uw_flow_df.sort_values("date")
                _recent_flow = _flow_sorted[_flow_sorted["date"] >= _recent_cutoff]
                _history_flow = _flow_sorted[_flow_sorted["date"] < _recent_cutoff]

                ctx["uw_flow_signals"] = UWFlowFetcher.compute_flow_signals(
                    _recent_flow.to_dict("records"),
                    history=_history_flow.to_dict("records") if not _history_flow.empty else None,
                )

            # UW congressional (no z-scores, lookback_days handles filtering)
            uw_cong_df = store.load_uw_congressional(ticker)
            if not uw_cong_df.empty:
                from sibyl.domains.equities.data.uw_congressional_fetcher import (
                    UWCongressionalFetcher,
                )

                ctx["uw_congressional_signals"] = (
                    UWCongressionalFetcher.compute_congressional_signals(
                        uw_cong_df.to_dict("records")
                    )
                )

            # Market-wide tide: pass history for z-score computation.
            tide_df = store.load_uw_market_tide()
            if not tide_df.empty:
                from sibyl.domains.equities.data.uw_flow_fetcher import UWFlowFetcher

                _tide_sorted = tide_df.sort_values("date")
                latest_tide = _tide_sorted.iloc[-1].to_dict()
                _tide_history = _tide_sorted.iloc[:-1].to_dict("records")

                ctx["uw_market_tide_signals"] = UWFlowFetcher.compute_market_tide_signals(
                    latest_tide,
                    history=_tide_history if len(_tide_history) >= 20 else None,
                )

            price_targets_df = store.load_price_targets(ticker)
            if not price_targets_df.empty:
                ctx["price_target_data"] = price_targets_df.sort_values("date").iloc[-1].to_dict()

            financial_scores_df = store.load_financial_scores(ticker)
            if not financial_scores_df.empty:
                latest = financial_scores_df.sort_values("date").iloc[-1]
                ctx["financial_scores"] = {
                    "altman_z": latest.get("altman_z"),
                    "piotroski_f": latest.get("piotroski_f"),
                    "interest_coverage": latest.get("interest_coverage"),
                }

            # Always seed as_of BEFORE attempting FRED load — so if FRED
            # fails, downstream PIT filter still has a valid as_of to work with.
            # For live trading now() is correct; for backtesting the
            # caller must override via metadata.extra["as_of"].
            from datetime import UTC
            from datetime import datetime as _dt

            ctx.setdefault("as_of", _dt.now(UTC))

            # FRED DataFrames for XGBoost extractor (dict[str, pd.DataFrame])
            try:
                from sibyl.domains.shared.macro_provider import MacroDataProvider

                provider = MacroDataProvider(data_dir="data/equities")  # Fix C3: was data/crypto
                fred = provider.load()
                if fred:
                    ctx["macro"] = fred
            except Exception:
                logger.debug("Failed to load FRED DataFrames", exc_info=True)

            # Flat macro dict for Bayesian expert (separate key)
            macro_bayesian = self._load_macro_features()
            if macro_bayesian:
                ctx["macro_bayesian"] = macro_bayesian

            # Cross-domain signals (economics regime → equities features)
            try:
                from sibyl.domains.shared.cross_domain_signals import (
                    CrossDomainSignalProvider,
                )

                xd_provider = CrossDomainSignalProvider(getattr(self, "_registry", None))
                xd: dict[str, Any] = {}
                regime = xd_provider.get_economics_regime()
                if regime:
                    xd["regime"] = regime
                consensus = xd_provider.get_economics_consensus()
                if consensus:
                    xd["consensus"] = consensus
                fed_sent = xd_provider.get_fed_sentiment()
                if fed_sent is not None:
                    xd["fed_sentiment"] = fed_sent

                # Crypto vol spillover signals
                crypto_vol = xd_provider.get_crypto_vol_spillover()
                if crypto_vol:
                    xd["crypto_vol"] = crypto_vol
                crypto_fg = xd_provider.get_crypto_fear_greed()
                if crypto_fg is not None:
                    xd["crypto_fear_greed"] = crypto_fg

                if xd:
                    ctx["cross_domain_signals"] = xd
            except Exception:
                logger.debug("Cross-domain signals unavailable", exc_info=True)

        except Exception:
            # C20: Log but don't kill ALL context — earlier tiers may have loaded
            logger.warning("Failed to load some context for %s", ticker, exc_info=True)

        # Slice E2: assemble feature_sequence for the v8h DL stacker.
        # Reads the panel parquet that EquitiesModelTrainer dumped during
        # the latest v7 retrain (Slice E1) and slices the last `lookback`
        # rows for this ticker.  When the panel is missing, the ticker
        # has insufficient history, or feature columns don't match v7's
        # canonical ordering, returns silently — predict_full's stacker
        # block will then no-op and the v7 baseline path runs unchanged.
        seq = self._load_feature_sequence(ticker)
        if seq is not None:
            ctx["feature_sequence"] = seq

        return ctx

    def _load_feature_sequence(
        self,
        ticker: str,
        lookback: int = 60,
    ) -> Any | None:
        """Slice the last ``lookback`` rows of the training panel for ``ticker``.

        Returns a ``(lookback, n_features)`` numpy array shaped to match the
        v7 model's exact feature ordering (read from
        ``<model_dir>/feature_names.json``), or ``None`` when the panel is
        missing, the ticker has < ``lookback`` rows, or any feature column
        is absent.  Failures log at debug — the v7 baseline path is the
        natural fallback when the DL stacker can't engage.
        """
        from pathlib import Path

        import numpy as np

        try:
            panel_path = Path(
                self._config.get("panel_parquet", "data/equities/training_panel.parquet"),
            )
            if not panel_path.exists():
                return None

            panel = pd.read_parquet(panel_path)
            tdf = panel[panel["ticker"] == ticker].sort_values("as_of")
            if len(tdf) < lookback:
                return None

            # Use v7's canonical feature ordering — guarantees the DL
            # experts see input shaped exactly like training.
            import json

            feature_names_path = Path(self._model_dir) / "feature_names.json"
            if not feature_names_path.exists():
                return None
            feature_names = json.loads(feature_names_path.read_text())

            missing = [c for c in feature_names if c not in tdf.columns]
            if missing:
                logger.debug(
                    "feature_sequence skipped for %s: %d v7 features missing from panel "
                    "(panel may pre-date some feature additions)",
                    ticker,
                    len(missing),
                )
                return None

            window = tdf.iloc[-lookback:][feature_names].to_numpy(dtype=np.float32)
            # Replace NaN with 0 — torch nan_to_num inside the DL trainers
            # also handles this, but doing it here keeps the contract explicit
            # (the array we hand off to predict_full has no NaNs).
            window = np.nan_to_num(window, nan=0.0)
            return window
        except Exception:
            logger.debug(
                "feature_sequence assembly failed for %s",
                ticker,
                exc_info=True,
            )
            return None

    def _load_macro_features(self) -> dict[str, float]:
        """Load macro features from FRED parquet files for Bayesian expert.

        Returns dict mapping Bayesian feature names to values.
        Missing series yield empty dict (graceful degradation).
        Uses the shared MacroDataProvider for TTL-cached parquet loading.
        """
        from datetime import UTC, datetime

        from sibyl.domains.shared.macro_provider import MacroDataProvider

        macro: dict[str, float] = {}

        # FRED series → Bayesian feature name mapping
        series_map = {
            "VIXCLS": "vix",
            "DGS10": "yield_10y",
            "DGS2": "yield_2y",
            "DTWEXBGS": "dollar_index",
            "BAMLH0A0HYM2": "credit_spread",
        }

        try:
            # L7: Fixed — was data/crypto, should be data/equities for equities domain
            provider = MacroDataProvider(data_dir="data/equities")
            fred = provider.load()
            as_of = datetime.now(UTC)

            for series_id, feat_name in series_map.items():
                val = MacroDataProvider.latest_value(fred, series_id, as_of)
                if val is not None:
                    macro[feat_name] = val

            # Derived features
            if "yield_10y" in macro and "yield_2y" in macro:
                macro["yield_curve"] = macro["yield_10y"] - macro["yield_2y"]

            # Momentum features (20d changes matching R training script)
            vix_chg = MacroDataProvider.change_value(fred, "VIXCLS", as_of, 20)
            if vix_chg is not None:
                macro["vix_momentum"] = vix_chg

            baa_chg = MacroDataProvider.change_value(fred, "DBAA", as_of, 20)
            aaa_chg = MacroDataProvider.change_value(fred, "DAAA", as_of, 20)
            if baa_chg is not None and aaa_chg is not None:
                macro["credit_momentum"] = baa_chg - aaa_chg

            y10_chg = MacroDataProvider.change_value(fred, "DGS10", as_of, 20)
            y2_chg = MacroDataProvider.change_value(fred, "DGS2", as_of, 20)
            if y10_chg is not None and y2_chg is not None:
                macro["yield_curve_momentum"] = y10_chg - y2_chg

            # Sector proxies (match R fallback: train_equities_bayesian.R:254-256)
            # H8 NOTE: These are crude VIX/credit-derived proxies, NOT actual
            # sector breadth/momentum data. They serve as fallback features when
            # sector ETF data is unavailable. VIX→momentum is inverse-linear,
            # VIX→breadth is a step function. Replace with real sector data
            # (e.g., % of S&P 500 stocks above 200-DMA) when available.
            if "vix" in macro:
                macro.setdefault("sector_momentum", -macro["vix"] / 10.0)
                macro.setdefault("market_breadth", 0.7 if macro["vix"] < 20 else 0.3)
            if "credit_spread" in macro:
                macro.setdefault("sector_dispersion", macro["credit_spread"] / 2.0)

        except Exception:
            logger.debug("Failed to load macro features for Bayesian expert", exc_info=True)

        return macro

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]
        self._model = None  # Force re-create with new config

    # ------------------------------------------------------------------ #
    #  Pillar 2: Sector Rotation Signals                                  #
    # ------------------------------------------------------------------ #

    def get_sector_rotation_signals(self) -> dict[str, float]:
        """Get sector ETF weight deltas from Kalshi FOMC/CPI probabilities.

        Returns dict of ETF ticker -> weight_delta in [-1, 1].
        Empty dict if economics plugin or FedWatch data unavailable.
        """
        try:
            from sibyl.domains.equities.sector_rotation import (
                KalshiSectorSignalGenerator,
            )

            # Get FedWatch data from economics plugin
            registry = getattr(self, "_registry", None)
            if registry is None:
                return {}

            econ_plugin = registry.get_plugin_by_name("economics")
            if econ_plugin is None:
                return {}

            # Try to get fedwatch data
            fedwatch = None
            if hasattr(econ_plugin, "_fedwatch_fetcher"):
                fedwatch = econ_plugin._fedwatch_fetcher.get_fedwatch()

            if fedwatch is None:
                return {}

            generator = KalshiSectorSignalGenerator()
            return generator.generate_signals(fedwatch)

        except Exception:
            logger.debug("Sector rotation signals unavailable", exc_info=True)
            return {}

    # ------------------------------------------------------------------ #
    #  Pillar 3: Insider Cluster Detection                                #
    # ------------------------------------------------------------------ #

    def get_insider_clusters(
        self,
        ticker: str,
        *,
        window_days: int = 30,
        min_insiders: int = 3,
    ) -> list:
        """Detect insider purchase clusters for a ticker.

        Returns list of ClusterEvent objects. Empty if no clusters found
        or insider data unavailable.
        """
        try:
            from sibyl.domains.equities.data.store import EquityDataStore
            from sibyl.domains.equities.insider_cluster import (
                InsiderClusterDetector,
            )

            data_dir = self._config.get("data_dir", "data/equities")
            store = EquityDataStore(data_dir=data_dir)
            insider_df = store.load_insider_txns(ticker)

            if insider_df.empty:
                return []

            detector = InsiderClusterDetector(
                window_days=window_days,
                min_insiders=min_insiders,
            )
            return detector.detect_clusters(
                insider_df.to_dict("records"),
                ticker=ticker,
            )

        except Exception:
            logger.debug("Insider cluster detection failed for %s", ticker, exc_info=True)
            return []

    # ------------------------------------------------------------------ #
    #  Pillar 3: Quality Screen                                           #
    # ------------------------------------------------------------------ #

    def screen_quality(
        self,
        ticker: str,
        *,
        sector_median_pe: float | None = None,
    ) -> dict[str, Any]:
        """Screen a ticker against quality criteria (ROIC, Piotroski, etc.).

        Returns QualityResult as dict, or empty dict if data unavailable.
        """
        try:
            from sibyl.domains.equities.data.pit_availability import latest_available
            from sibyl.domains.equities.data.store import EquityDataStore
            from sibyl.domains.equities.quality_screen import QualityScreen

            data_dir = self._config.get("data_dir", "data/equities")
            store = EquityDataStore(data_dir=data_dir)
            # Availability axis, as everywhere else — screening on numbers that
            # were not public yet is the same defect in a different surface.
            fund_row = latest_available(store.load_fundamentals(ticker))

            if fund_row is None:
                return {}

            fund_dict = fund_row.to_dict()
            screen = QualityScreen()
            result = screen.screen(fund_dict, sector_median_pe=sector_median_pe)
            return {
                "passed": result.passed,
                "score": result.score,
                "criteria": result.criteria,
                "details": result.details,
            }

        except Exception:
            logger.debug("Quality screen failed for %s", ticker, exc_info=True)
            return {}

    def get_feature_groups(self) -> dict[str, dict]:
        """Equities-specific feature groups for FeatureHealthChecker."""
        return {
            "technical": {
                "prefixes": ["sma_", "rsi_", "macd_", "bb_", "atr_", "vol_"],
                "min_count": 15,
                "critical": True,
                "source": "OHLCV price data (Polygon)",
            },
            "cross_sectional_alpha": {
                "prefixes": [
                    "ret_1w",
                    "ret_1m",
                    "ret_3m",
                    "ret_6m",
                    "ret_12m",
                    "idio_vol",
                    "illiquidity",
                    "turnover",
                    "max_ret",
                    "dollar_volume",
                    "high_52w_ratio",
                    "buyback",
                    "total_shareholder",
                ],
                "min_count": 5,
                "critical": False,
                "source": "Momentum/liquidity/vol from OHLCV (Gu, Kelly & Xiu 2020)",
            },
            "fundamental": {
                "prefixes": [
                    "pe_",
                    "pb_",
                    "ps_",
                    "ev_",
                    "roe",
                    "roa",
                    "roic",
                    "margin",
                    "revenue_",
                    "earnings_",
                    "debt_",
                    "fcf_",
                ],
                "min_count": 10,
                "critical": True,
                "source": "FMP fundamental data",
            },
            "llm_signals": {
                "prefixes": ["llm_"],
                "min_count": 5,
                "critical": False,
                "source": "Claude equity analyst",
            },
            "insider": {
                "prefixes": ["insider_"],
                "min_count": 3,
                "critical": False,
                "source": "SEC EDGAR Form 4",
            },
            "macro": {
                "prefixes": ["macro_", "sector_"],
                "min_count": 3,
                "critical": False,
                "source": "FRED API + sector ETFs",
            },
            "alternative": {
                "prefixes": [
                    "news_",
                    "institutional_",
                    "short_",
                    "days_to_cover",
                    "eps_revision",
                ],
                "min_count": 3,
                "critical": False,
                "source": "Polygon news, FMP institutional/short interest",
            },
            "options_flow": {
                "prefixes": ["options_"],
                "min_count": 2,
                "critical": False,
                "source": "Alpaca options chain",
            },
            "congressional": {
                "prefixes": ["congress_"],
                "min_count": 1,
                "critical": False,
                "source": "STOCK Act financial disclosures",
            },
        }
