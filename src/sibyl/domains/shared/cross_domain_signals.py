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
            return expert.get_regime_state()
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
