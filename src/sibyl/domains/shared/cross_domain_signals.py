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
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Sector ETF tickers for breadth computation
_SECTOR_ETFS = [
    "XLK",
    "XLF",
    "XLE",
    "XLV",
    "XLI",
    "XLY",
    "XLP",
    "XLU",
    "XLRE",
    "XLC",
    "XLB",
]

_BREADTH_CACHE_TTL = 4 * 3600  # 4 hours


class CrossDomainSignalProvider:
    """Fetch cross-domain signals from loaded domain plugins.

    Parameters
    ----------
    registry:
        DomainRegistry (or any object with `get_plugin(name)` method).
        If *None*, all signal methods gracefully return empty dicts.
    """

    def __init__(
        self,
        registry: Any = None,
        prices_dir: str = "data/equities/prices",
        earnings_dir: str = "data/equities/earnings",
    ) -> None:
        self._registry = registry
        self._prices_dir = Path(prices_dir)
        self._earnings_dir = Path(earnings_dir)
        self._breadth_cache: tuple[float, float] | None = None
        self._earnings_cache: tuple[float, dict[str, float | None]] | None = None
        # Reuse a single FMPMacroFetcher so its TTL cache persists
        self._fmp_fetcher: Any = None
        # Cache MacroDataProvider to avoid re-instantiation on every call
        self._macro_provider: Any = None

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
            plugin = self._registry.get_plugin_by_name("economics")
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
            plugin = self._registry.get_plugin_by_name("economics")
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
                            indicator,
                            consensus.prior_actual,
                            consensus.estimate,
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
            plugin = self._registry.get_plugin_by_name("economics")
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
        result: dict[str, float | None] = {}

        # Sector rotation score (via FMP macro fetcher — requires registry/API)
        if self._registry is not None:
            try:
                if self._fmp_fetcher is None:
                    from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

                    self._fmp_fetcher = FMPMacroFetcher()

                sectors = self._fmp_fetcher.fetch_sector_performance()
                score = self._fmp_fetcher.compute_sector_rotation_score(sectors)
                result["sector_rotation_score"] = score
            except Exception:
                logger.debug("Sector rotation signal failed", exc_info=True)
                result["sector_rotation_score"] = None
        else:
            result["sector_rotation_score"] = None

        # Credit spread proxy: HYG/LQD ETF price ratio
        # (would require price data; use FRED BAA-AAA as proxy)
        macro = None
        as_of = None
        try:
            from sibyl.domains.shared.macro_provider import MacroDataProvider

            if self._macro_provider is None:
                self._macro_provider = MacroDataProvider(data_dir="data/crypto")
            macro = self._macro_provider.load()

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
            if macro is None or as_of is None:
                raise ValueError("macro data not loaded")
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

        # Market breadth from sector ETF parquets
        try:
            result["market_breadth"] = self._compute_sector_breadth()
        except Exception:
            logger.debug("Market breadth computation failed", exc_info=True)
            result["market_breadth"] = None

        return result

    def _compute_sector_breadth(self, lookback: int = 20) -> float | None:
        """Fraction of 11 GICS sector ETFs with positive N-day return.

        Uses sector ETF parquets from data/equities/prices/. Cached for 4h.
        Returns float in [0, 1] or None if parquets unavailable.
        """
        if self._breadth_cache is not None:
            ts, val = self._breadth_cache
            if time.monotonic() - ts < _BREADTH_CACHE_TTL:
                return val

        if not self._prices_dir.is_dir():
            return None

        positive_count = 0
        total_count = 0

        for etf in _SECTOR_ETFS:
            path = self._prices_dir / f"{etf}.parquet"
            if not path.exists():
                continue
            try:
                df = pd.read_parquet(path, columns=["date", "close"])
                df = df.sort_values("date")
                if len(df) <= lookback:
                    continue
                close_now = float(df["close"].iloc[-1])
                close_prior = float(df["close"].iloc[-lookback - 1])
                if close_prior > 0:
                    ret = close_now / close_prior - 1.0
                    total_count += 1
                    if ret > 0:
                        positive_count += 1
            except Exception:
                continue

        if total_count < 4:
            return None

        breadth = positive_count / total_count
        self._breadth_cache = (time.monotonic(), breadth)
        return breadth

    # ------------------------------------------------------------------ #
    #  Equities → Economics: Aggregate Earnings                           #
    # ------------------------------------------------------------------ #

    def get_aggregate_earnings_surprise(self) -> dict[str, float | None]:
        """Aggregate S&P 500 earnings surprise signal.

        Returns
        -------
        dict with keys: earnings_beat_ratio, earnings_avg_surprise_pct.
        Computed from earnings parquets in data/equities/earnings/.
        """
        if self._earnings_cache is not None:
            ts, val = self._earnings_cache
            if time.monotonic() - ts < _BREADTH_CACHE_TTL:
                return val

        result: dict[str, float | None] = {
            "earnings_beat_ratio": None,
            "earnings_avg_surprise_pct": None,
        }

        if not self._earnings_dir.is_dir():
            return result

        try:
            beats = 0
            total = 0
            surprise_pcts: list[float] = []

            for path in self._earnings_dir.glob("*.parquet"):
                try:
                    df = pd.read_parquet(
                        path,
                        columns=["date", "eps_estimated", "eps_actual"],
                    )
                    if df.empty:
                        continue
                    df = df.sort_values("date")
                    # Most recent row with actual data
                    valid = df.dropna(subset=["eps_actual", "eps_estimated"])
                    if valid.empty:
                        continue
                    latest = valid.iloc[-1]
                    actual = float(latest["eps_actual"])
                    estimated = float(latest["eps_estimated"])
                    total += 1
                    if actual > estimated:
                        beats += 1
                    if abs(estimated) > 1e-6:
                        surprise_pcts.append((actual - estimated) / abs(estimated) * 100.0)
                except Exception:
                    continue

            if total >= 10:
                result["earnings_beat_ratio"] = beats / total
            if surprise_pcts:
                result["earnings_avg_surprise_pct"] = float(np.mean(surprise_pcts))

            self._earnings_cache = (time.monotonic(), result)
        except Exception:
            logger.debug("Earnings aggregate computation failed", exc_info=True)

        return result

    # ------------------------------------------------------------------ #
    #  Crypto → Equities/Economics: Vol Spillover                         #
    # ------------------------------------------------------------------ #

    def get_crypto_vol_spillover(self) -> dict[str, float]:
        """Get BTC volatility spillover signals.

        Returns dict with 7 vol signals (btc_vol_zscore_30d, etc.).
        Empty NaN dict if crypto data unavailable.
        """
        try:
            from sibyl.domains.shared.crypto_vol_bridge import (
                CryptoVolatilityBridge,
            )

            bridge = CryptoVolatilityBridge()
            return bridge.compute_signals()
        except Exception:
            logger.debug("Crypto vol spillover unavailable", exc_info=True)
            return {}

    def get_crypto_fear_greed(self) -> float | None:
        """Get latest Crypto Fear & Greed (0-1 scale).

        Returns float or None if unavailable.
        """
        try:
            from sibyl.domains.shared.crypto_vol_bridge import (
                CryptoVolatilityBridge,
            )

            bridge = CryptoVolatilityBridge()
            return bridge.get_fear_greed()
        except Exception:
            logger.debug("Crypto Fear & Greed unavailable", exc_info=True)
            return None

    # ------------------------------------------------------------------ #
    #  Equities → Economics: Aggregate Analyst Sentiment                   #
    # ------------------------------------------------------------------ #

    def get_aggregate_analyst_sentiment(self) -> dict[str, float | None]:
        """Aggregate analyst estimates across S&P 500 for macro signal.

        Returns dict with keys:
            equity_eps_revision_aggregate: Mean EPS revision direction.
            equity_analyst_dispersion: Mean estimate spread.
        """
        result: dict[str, float | None] = {
            "equity_eps_revision_aggregate": None,
            "equity_analyst_dispersion": None,
        }

        estimates_dir = Path(self._prices_dir).parent / "estimates"
        if not estimates_dir.is_dir():
            return result

        try:
            revisions: list[float] = []
            dispersions: list[float] = []

            for path in estimates_dir.glob("*.parquet"):
                try:
                    df = pd.read_parquet(
                        path,
                        columns=["date", "estimated_eps_avg", "eps_revision_pct"],
                    )
                    if df.empty:
                        continue
                    df = df.sort_values("date")
                    latest = df.iloc[-1]

                    rev = latest.get("eps_revision_pct")
                    if rev is not None and not pd.isna(rev):
                        # Sign of revision: +1 up, -1 down
                        revisions.append(1.0 if float(rev) > 0 else -1.0)

                    # Dispersion proxy: abs revision magnitude
                    if rev is not None and not pd.isna(rev):
                        dispersions.append(abs(float(rev)))
                except Exception:
                    continue

            if len(revisions) >= 10:
                result["equity_eps_revision_aggregate"] = float(np.mean(revisions))
            if len(dispersions) >= 10:
                result["equity_analyst_dispersion"] = float(np.mean(dispersions))
        except Exception:
            logger.debug("Analyst aggregate computation failed", exc_info=True)

        return result

    # ------------------------------------------------------------------ #
    #  Housing + Energy Stress (KOL-thesis)                               #
    # ------------------------------------------------------------------ #

    def get_housing_energy_stress(self) -> dict[str, float | None]:
        """Composite housing + energy stress signals for cross-domain use.

        Returns
        -------
        dict with keys: housing_stress_composite, energy_risk_composite.
        Values are None when FRED data unavailable.
        """
        result: dict[str, float | None] = {
            "housing_stress_composite": None,
            "energy_risk_composite": None,
        }
        try:
            from sibyl.domains.shared.macro_provider import MacroDataProvider

            if self._macro_provider is None:
                self._macro_provider = MacroDataProvider(data_dir="data/crypto")
            macro = self._macro_provider.load()

            # Housing stress: mortgage rate normalised + months supply normalised
            mort = macro.get("MORTGAGE30US")
            msacsr = macro.get("MSACSR")
            if (
                mort is not None
                and len(mort) > 0
                and msacsr is not None
                and len(msacsr) > 0
            ):
                rate = float(mort["value"].iloc[-1])
                supply = float(msacsr["value"].iloc[-1])
                result["housing_stress_composite"] = (
                    rate / 7.0 - 1.0 + supply / 6.0 - 1.0
                ) / 2.0

            # Energy risk: WTI level normalised around $80
            wti = macro.get("DCOILWTICO")
            if wti is not None and len(wti) > 0:
                result["energy_risk_composite"] = float(wti["value"].iloc[-1]) / 80.0 - 1.0
        except Exception:
            logger.debug("Housing/energy stress signal failed", exc_info=True)

        return result
