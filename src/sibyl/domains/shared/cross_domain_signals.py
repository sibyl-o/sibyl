"""Cross-domain signal provider for inter-domain feature sharing.

Enables domains to consume signals produced by other domains without
direct coupling.  Currently supports:

- Economics → Equities: regime state (hawkish_prob, dovish_prob),
  consensus surprises (CPI/NFP/GDP z-scores), FOMC sentiment.

Designed for future expansion (e.g., crypto vol regime → economics,
equity breadth → economics).

Usage:
    provider = CrossDomainSignalProvider(registry)
    regime = provider.get_economics_regime()
    consensus = provider.get_economics_consensus()
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class CrossDomainSignalProvider:
    """Fetch cross-domain signals from loaded domain plugins.

    Parameters
    ----------
    registry:
        DomainRegistry (or any object with `get_plugin(name)` method).
        If *None*, all signal methods gracefully return empty dicts.
    """

    def __init__(self, registry: Any = None) -> None:
        self._registry = registry

    # ------------------------------------------------------------------ #
    #  Economics → Equities                                                #
    # ------------------------------------------------------------------ #

    def get_economics_regime(self) -> dict[str, Any]:
        """Get HMM regime state from economics Bayesian expert.

        Returns
        -------
        dict with keys: hawkish_prob, dovish_prob, regime, observation_count.
        Empty dict if economics plugin/expert unavailable.
        """
        if self._registry is None:
            return {}
        try:
            plugin = self._registry.get_plugin("economics")
            if plugin is None:
                return {}
            model = plugin.get_model()
            expert = getattr(model, "_bayesian_expert", None)
            if expert is None:
                return {}
            return expert.get_regime_state()  # type: ignore[no-any-return]
        except Exception:
            logger.debug("Failed to get economics regime state", exc_info=True)
            return {}

    def get_economics_consensus(self) -> dict[str, float | None]:
        """Get latest consensus surprise z-scores from economics.

        Returns
        -------
        dict with keys: cpi_surprise_z, nfp_surprise_z, gdp_surprise_z.
        Values are None when unavailable.
        """
        if self._registry is None:
            return {}
        try:
            plugin = self._registry.get_plugin("economics")
            if plugin is None:
                return {}
            fetcher = getattr(plugin, "_consensus_fetcher", None)
            if fetcher is None:
                return {}

            result: dict[str, float | None] = {}
            for indicator, key in [
                ("CPI", "cpi_surprise_z"),
                ("PAYROLLS", "nfp_surprise_z"),
                ("GDP", "gdp_surprise_z"),
            ]:
                try:
                    consensus = fetcher.get_consensus(indicator)
                    if consensus is not None and consensus.prior_actual is not None:
                        z = fetcher.compute_surprise_z(
                            indicator, consensus.prior_actual, consensus.estimate,
                        )
                        result[key] = z
                    else:
                        result[key] = None
                except Exception:
                    result[key] = None

            return result
        except Exception:
            logger.debug("Failed to get economics consensus", exc_info=True)
            return {}

    def get_fed_sentiment(self) -> float | None:
        """Get FOMC statement sentiment score from economics plugin.

        Returns hawkish_score from the LLM analyzer (0-1 scale),
        or None if unavailable.
        """
        if self._registry is None:
            return None
        try:
            plugin = self._registry.get_plugin("economics")
            if plugin is None:
                return None
            analyzer = getattr(plugin, "_fed_analyzer", None)
            fetcher = getattr(plugin, "_fed_statement_fetcher", None)
            if analyzer is None or fetcher is None:
                return None

            from datetime import UTC, datetime

            statement = fetcher.get_latest_statement(as_of=datetime.now(UTC))
            if statement is None:
                return None
            signals = analyzer.analyze(statement.text)
            return getattr(signals, "hawkish_score", None)
        except Exception:
            logger.debug("Failed to get Fed sentiment", exc_info=True)
            return None

    # ------------------------------------------------------------------ #
    #  Equities → Economics                                                #
    # ------------------------------------------------------------------ #

    def get_equity_signals(self) -> dict[str, float | None]:
        """Get equity-market-derived signals for economics domain.

        Returns
        -------
        dict with keys: sector_rotation_score, credit_spread_proxy,
        market_breadth, vix_term_structure.  Values are None when unavailable.
        """
        if self._registry is None:
            return {}
        result: dict[str, float | None] = {}

        # Sector rotation score (via FMP macro fetcher — shared module)
        try:
            from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

            fetcher = FMPMacroFetcher()
            sectors = fetcher.fetch_sector_performance()
            score = fetcher.compute_sector_rotation_score(sectors)
            result["sector_rotation_score"] = score
        except Exception:
            logger.debug("Sector rotation signal failed", exc_info=True)
            result["sector_rotation_score"] = None

        # Credit spread proxy: HYG/LQD ETF price ratio
        # (would require price data; use FRED BAA-AAA as proxy)
        try:
            from sibyl.domains.shared.macro_provider import MacroDataProvider

            provider = MacroDataProvider(data_dir="data/crypto")
            macro = provider.load()

            from datetime import UTC, datetime

            as_of = datetime.now(UTC)
            baa = MacroDataProvider.latest_value(macro, "DBAA", as_of)
            aaa = MacroDataProvider.latest_value(macro, "DAAA", as_of)
            if baa is not None and aaa is not None:
                result["credit_spread_proxy"] = baa - aaa
            else:
                result["credit_spread_proxy"] = None
        except Exception:
            logger.debug("Credit spread proxy signal failed", exc_info=True)
            result["credit_spread_proxy"] = None

        # VIX term structure proxy: current VIX level relative to 63d mean
        try:
            vix = MacroDataProvider.latest_value(macro, "VIXCLS", as_of)
            vix_arr = MacroDataProvider.series_array(macro, "VIXCLS", as_of, 63)
            if vix is not None and vix_arr is not None and len(vix_arr) >= 20:
                import numpy as np

                vix_mean = float(np.nanmean(vix_arr))
                if vix_mean > 0:
                    result["vix_term_structure"] = vix / vix_mean
                else:
                    result["vix_term_structure"] = None
            else:
                result["vix_term_structure"] = None
        except Exception:
            logger.debug("VIX term structure signal failed", exc_info=True)
            result["vix_term_structure"] = None

        # Market breadth: not available without individual stock data
        # Would require S&P 500 member prices — set to None (future expansion)
        result["market_breadth"] = None

        return result
