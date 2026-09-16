"""
Economics domain plugin for Sibyl.

Handles Fed rate, CPI, GDP, and payrolls binary contracts on Kalshi.
Uses FRED macro data as the primary data source.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.economics.parser import EconomicsContractParser

logger = logging.getLogger(__name__)


class EconomicsDomainPlugin(DomainPlugin):
    """Economics domain plugin — macro indicator contracts."""

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
        macro_data: dict[str, Any] | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = EconomicsContractParser()
        self._model: PredictionModel | None = None
        self._macro_data = macro_data
        self._macro_provider: Any = None
        from sibyl.domains.economics.data.official_releases import OfficialReleaseProvider

        self._official_releases = OfficialReleaseProvider()
        # Data fetchers (lazily initialized)
        self._nowcast_fetcher: Any = None
        self._consensus_fetcher: Any = None
        self._fedwatch_fetcher: Any = None
        self._fed_analyzer: Any = None
        self._fed_statement_fetcher: Any = None
        self._fmp_macro_fetcher: Any = None
        self._init_data_fetchers()

    def _init_data_fetchers(self) -> None:
        """Initialize optional data fetchers (nowcast, consensus, FedWatch, LLM)."""
        try:
            from sibyl.domains.economics.data.nowcast_fetcher import NowcastFetcher

            self._nowcast_fetcher = NowcastFetcher()
        except Exception:
            logger.debug("NowcastFetcher not available", exc_info=True)

        try:
            from sibyl.domains.economics.data.consensus_fetcher import ConsensusFetcher

            self._consensus_fetcher = ConsensusFetcher()
        except Exception:
            logger.debug("ConsensusFetcher not available", exc_info=True)

        try:
            from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchFetcher

            self._fedwatch_fetcher = FedWatchFetcher()
        except Exception:
            logger.debug("FedWatchFetcher not available", exc_info=True)

        try:
            import os

            from sibyl.domains.economics.data.fed_statement_fetcher import (
                FedStatementFetcher,
            )
            from sibyl.domains.economics.llm.fed_statement_analyzer import (
                FedAnalyzerConfig,
                FedStatementAnalyzer,
            )
            from sibyl.llm_budget import LLMBudgetConfig, LLMBudgetTracker

            fomc_dir = self._config.get("fomc_texts_dir", "data/economics/fomc_texts")
            self._fed_statement_fetcher = FedStatementFetcher(local_dir=fomc_dir)

            api_key = os.environ.get("ANTHROPIC_API_KEY", "")
            budget = LLMBudgetTracker(LLMBudgetConfig())
            self._fed_analyzer = FedStatementAnalyzer(
                FedAnalyzerConfig(api_key=api_key),
                budget=budget,
            )
        except Exception:
            logger.debug("FedStatementAnalyzer not available", exc_info=True)

        try:
            from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

            self._fmp_macro_fetcher = FMPMacroFetcher()
        except Exception:
            logger.debug("FMPMacroFetcher not available", exc_info=True)

    @property
    def name(self) -> str:
        return "economics"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            from sibyl.domains.economics.model import EconomicsPredictionModel

            self._model = EconomicsPredictionModel(model_dir=self._model_dir)
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return macro data context for prediction.

        Assembles all data sources: macro FRED data, nowcasts, consensus,
        FedWatch, and LLM-analyzed Fed statement signals.
        """
        as_of = datetime.now(UTC)
        ctx: dict[str, Any] = {
            "as_of": as_of,
        }

        if self._macro_provider is not None:
            try:
                self._macro_data = self._macro_provider.load()
            except Exception:
                # The previous snapshot has expired; do not silently relabel it
                # as current context after an I/O failure.
                self._macro_data = None
                logger.warning("Economics macro refresh failed", exc_info=True)
        if self._macro_data is not None:
            ctx["macro"] = self._macro_data

        # Pass through any prior release info from config
        indicator = metadata.extra.get("indicator", "")
        if indicator == "CPI" and metadata.extra.get("target_contract"):
            year, month = metadata.extra["year"], metadata.extra["month"]
            previous = (year - 1, 12) if month == 1 else (year, month - 1)
            prior = self._official_releases.cpi(*previous)
            if prior is not None:
                ctx["cpi_prior_release"] = prior
        prior_key = f"prior_{indicator.lower()}"
        if prior_key in self._config:
            ctx["prior_value"] = self._config[prior_key]
        surprise_key = f"surprise_{indicator.lower()}"
        if surprise_key in self._config:
            ctx["prior_surprise"] = self._config[surprise_key]

        # Nowcast data (GDPNow + CPI Nowcast) with FRED fallback
        if self._nowcast_fetcher is not None:
            try:
                ctx["nowcast_data"] = self._nowcast_fetcher.get_all_with_fallback(
                    macro=self._macro_data,
                )
            except Exception:
                logger.debug("Nowcast fetch failed", exc_info=True)

        # Consensus estimates
        if indicator == "CPI":
            # An explicit monthly override must carry its period and observation
            # time. The legacy scalar consensus_cpi / broad FMP CPI name match
            # does not establish MoM, headline, seasonal adjustment or period.
            monthly = self._config.get("consensus_cpi_mom")
            if isinstance(monthly, dict):
                monthly = dict(monthly)
                observed = monthly.get("observed_at")
                if isinstance(observed, str):
                    try:
                        monthly["observed_at"] = datetime.fromisoformat(observed)
                    except ValueError:
                        monthly.pop("observed_at", None)
                ctx["consensus_data"] = monthly
        elif self._consensus_fetcher is not None and indicator:
            try:
                consensus = self._consensus_fetcher.get_consensus(
                    indicator,
                    config_estimate=self._config.get(f"consensus_{indicator.lower()}"),
                )
                if consensus is not None:
                    ctx["consensus_data"] = {
                        "estimate": consensus.estimate,
                        "surprise_z": self._consensus_fetcher.compute_surprise_z(
                            indicator,
                            consensus.prior_actual,
                            consensus.estimate,
                        ),
                        "revision_direction": self._consensus_fetcher.compute_revision_direction(
                            consensus.prior_actual,
                            None,
                        ),
                        "actual_vs_prior": consensus.prior_actual - consensus.estimate
                        if consensus.prior_actual
                        else 0.0,
                    }
            except Exception:
                logger.debug("Consensus fetch failed", exc_info=True)

        # FedWatch data (CME rate probabilities, Kalshi fallback)
        if self._fedwatch_fetcher is not None:
            try:
                fedwatch = self._fedwatch_fetcher.get_fedwatch()
                if fedwatch is not None:
                    ctx["fedwatch_data"] = fedwatch.features()
                    if indicator == "FED_DECISION":
                        categories = fedwatch.for_event(metadata.raw_id.upper().rsplit("-", 1)[0])
                        if categories is not None:
                            ctx["fedwatch_categories"] = categories
            except Exception:
                logger.debug("FedWatch CME fetch failed", exc_info=True)

            # Kalshi-derived fallback when CME endpoint fails
            if "fedwatch_data" not in ctx:
                scanner_prices = getattr(self, "_last_scanner_prices", None)
                if scanner_prices:
                    try:
                        from sibyl.domains.economics.data.fedwatch_fetcher import (
                            FedWatchFetcher,
                        )

                        kalshi_fw = FedWatchFetcher.from_kalshi_prices(scanner_prices)
                        if kalshi_fw is not None:
                            ctx["fedwatch_data"] = kalshi_fw.features()
                            logger.debug("Using Kalshi-derived FedWatch data")
                    except Exception:
                        logger.debug("Kalshi FedWatch derivation failed", exc_info=True)

        # LLM-analyzed Fed statement signals
        if self._fed_analyzer is not None and self._fed_statement_fetcher is not None:
            try:
                statement = self._fed_statement_fetcher.get_latest_statement(as_of=as_of)
                if statement is not None:
                    signals = self._fed_analyzer.analyze(statement.text)
                    ctx["fed_llm_data"] = signals.features()
            except Exception:
                logger.debug("Fed LLM analysis failed", exc_info=True)

        # Equity-market-derived signals (via cross-domain provider)
        registry = getattr(self, "_registry", None)
        try:
            from sibyl.domains.shared.cross_domain_signals import (
                CrossDomainSignalProvider,
            )

            xd = CrossDomainSignalProvider(registry)
            equity_signals: dict[str, Any] = {}
            if registry is not None:
                equity_signals = xd.get_equity_signals()

            # Add aggregate earnings surprise signals
            earnings = xd.get_aggregate_earnings_surprise()
            if earnings:
                for k, v in earnings.items():
                    if v is not None:
                        equity_signals[k] = v

            if equity_signals:
                ctx["equity_signals"] = equity_signals

            # Crypto vol spillover + Fear & Greed
            crypto_signals: dict[str, Any] = {}
            vol = xd.get_crypto_vol_spillover()
            if vol:
                crypto_signals.update(vol)
            fg = xd.get_crypto_fear_greed()
            if fg is not None:
                crypto_signals["fear_greed"] = fg
            if crypto_signals:
                ctx["crypto_signals"] = crypto_signals

            # Aggregate analyst estimates from equities universe
            analyst = xd.get_aggregate_analyst_sentiment()
            if analyst:
                ctx["analyst_aggregate"] = analyst
        except Exception:
            logger.debug("Cross-domain signal fetch failed", exc_info=True)

        # FMP macro data (treasury rates, sector performance, risk premium,
        # defensive rotation, sector dispersion)
        if self._fmp_macro_fetcher is not None:
            try:
                fmp_data: dict[str, Any] = {}

                treasury = (
                    self._consensus_fetcher.fetch_treasury_rates()
                    if self._consensus_fetcher
                    else None
                )
                if treasury:
                    fmp_data["treasury_rates"] = treasury

                sectors = self._fmp_macro_fetcher.fetch_sector_performance()
                if sectors:
                    score = self._fmp_macro_fetcher.compute_sector_rotation_score(sectors)
                    if score is not None:
                        fmp_data["sector_rotation_score"] = score

                    dr = self._fmp_macro_fetcher.compute_defensive_rotation(sectors)
                    if dr is not None:
                        fmp_data["defensive_rotation"] = dr

                    disp = self._fmp_macro_fetcher.compute_sector_dispersion(sectors)
                    if disp is not None:
                        fmp_data["sector_dispersion"] = disp

                mrp = self._fmp_macro_fetcher.fetch_market_risk_premium()
                if mrp is not None:
                    fmp_data["market_risk_premium"] = mrp

                if fmp_data:
                    ctx["fmp_macro_data"] = fmp_data
            except Exception:
                logger.debug("FMP macro fetch failed", exc_info=True)

        return ctx

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]
        self._model = None

    def get_feature_groups(self) -> dict[str, dict]:
        """Economics-specific feature groups for the FeatureHealthChecker."""
        return {
            "rates": {
                "prefixes": ["fed_funds_rate", "yield_"],
                "min_count": 3,
                "critical": True,
                "source": "FRED API (DFF, DGS10, DGS2)",
            },
            "volatility": {
                "prefixes": ["vix"],
                "min_count": 1,
                "critical": True,
                "source": "FRED API (VIXCLS)",
            },
            "calendar": {
                "prefixes": ["days_to_", "is_fomc_", "post_fomc_"],
                "min_count": 2,
                "critical": False,
                "source": "shared FOMC/CPI calendar",
            },
            "trend": {
                "prefixes": ["dxy", "rate_trend_"],
                "min_count": 1,
                "critical": False,
                "source": "FRED API (DTWEXBGS)",
            },
            "leading": {
                "prefixes": ["icsa_", "ccsa_", "ism_", "mfg_", "hy_"],
                "min_count": 2,
                "critical": False,
                "source": "FRED API (ICSA, CCSA, NAPM, MANEMP, BAMLH0A0HYM2)",
            },
            "inflation_expectations": {
                "prefixes": ["breakeven_", "real_rate"],
                "min_count": 1,
                "critical": False,
                "source": "FRED API (T10YIE, T5YIFR)",
            },
            "nowcast": {
                "prefixes": ["gdpnow_", "cpinow_"],
                "min_count": 1,
                "critical": False,
                "source": "Atlanta Fed GDPNow, Cleveland Fed CPI Nowcast",
            },
            "prior_actuals": {
                "prefixes": ["prior_cpi_", "prior_gdp_", "prior_payrolls_", "prior_unemployment"],
                "min_count": 1,
                "critical": False,
                "source": "FRED API (CPIAUCSL, GDPC1, PAYEMS, UNRATE)",
            },
            "fedwatch": {
                "prefixes": ["fedwatch_"],
                "min_count": 1,
                "critical": False,
                "source": "CME FedWatch Tool",
            },
            "fed_llm": {
                "prefixes": [
                    "fed_hawkish_",
                    "fed_confidence",
                    "fed_dissent_",
                    "fed_data_",
                    "fed_stance_",
                    "fed_risk_",
                ],
                "min_count": 1,
                "critical": False,
                "source": "Claude FOMC statement analyzer",
            },
        }

    def set_macro_data(self, macro: dict[str, Any]) -> None:
        """Update macro data (called by factory after FRED fetch)."""
        self._macro_data = macro
        self._macro_provider = None

    def set_macro_provider(self, provider: Any) -> None:
        """Use the shared TTL reader at every prediction context boundary."""
        self._macro_provider = provider

    def set_scanner_prices(self, prices: dict[str, int]) -> None:
        """Cache the latest scanner prices for FedWatch derivation.

        Called by the trader loop after each scanner poll. The prices
        are used as a FedWatch substitute when the CME endpoint is
        unavailable.
        """
        self._last_scanner_prices = prices
