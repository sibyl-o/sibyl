"""
Crypto domain plugin for Sibyl.

Handles BTC/ETH binary contracts on Kalshi prediction markets.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.crypto.correlation import EWMACorrelationTracker
from sibyl.domains.crypto.parser import CryptoContractParser

if TYPE_CHECKING:
    from sibyl.domains.crypto.data.price_service import CryptoPriceService

logger = logging.getLogger(__name__)


class CryptoDomainPlugin(DomainPlugin):
    """Crypto domain plugin -- BTC/ETH binary contracts."""

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
        price_service: CryptoPriceService | None = None,
        data_store: Any = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = CryptoContractParser()
        self._model: PredictionModel | None = None
        self._price_service = price_service
        # Supplementary data store (CryptoDataStore). Wired by the
        # factory for the production paper trader so the supplementary
        # feature slice (coinmetrics / exchange_flow / onchain / defi
        # / macro / fear_greed / options_chain) loads alongside the
        # price-service-resident inputs. When unset, get_prediction_context
        # silently omits these keys and the extractor NaN-fills them
        # — the legacy behaviour that drove the 64% NaN ratio in
        # production (audit 2026-05-24).
        self._data_store = data_store
        self._correlation_tracker = EWMACorrelationTracker()
        # WS2-A: LLM signal cache (news/narrative/social → the extractor's 12
        # llm_* features). None unless SIBYL_CRYPTO_LLM_SIGNALS=1 — the
        # extractor then NaN-fills exactly as before. Fail-soft: construction
        # errors disable the cache, never the plugin. Earn-through-the-gate:
        # production's frozen feature list excludes llm_* columns, so enabling
        # this changes NOTHING for the production model — only a tournament
        # challenger trained WITH the columns can consume them.
        self._llm_signal_cache = None
        try:
            from sibyl.domains.crypto.llm_signals.refresh import make_llm_signal_cache

            self._llm_signal_cache = make_llm_signal_cache(self._config)
            if self._llm_signal_cache is not None:
                self._llm_signal_cache.start_background_refresh()
        except Exception:
            logger.debug("LLM signal cache init failed — disabled", exc_info=True)

    @property
    def name(self) -> str:
        return "crypto"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            from sibyl.domains.crypto.model import CryptoPredictionModel

            interval = self._config.get("price_interval", "1d")
            self._model = CryptoPredictionModel(
                model_dir=self._model_dir,
                interval=interval,
            )
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def get_polymarket_parser(self) -> ContractParser:
        """Return a Polymarket token parser (requires registry for lookups)."""
        from sibyl.domains.crypto.polymarket_parser import PolymarketCryptoParser

        return PolymarketCryptoParser()

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return OHLCV prices + supplementary data for the contract's asset."""
        if self._price_service is None:
            return {}
        asset = metadata.extra.get("asset", "BTC")
        # Fetch enough history to populate long-horizon features (ret_90d, etc.).
        # The 100-bar default starves them to NaN and trips the feature_nan_ratio
        # quality gate, silently blocking every crypto prediction in production.
        lookback = self._price_service.feature_lookback_bars()
        prices = self._price_service.get_prices(asset, lookback_bars=lookback)
        if prices.empty:
            return {}
        spot = float(prices["close"].iloc[-1])
        ctx: dict[str, Any] = {
            "prices": prices,
            "as_of": datetime.now(UTC),
            "spot_price": spot,
        }

        # WS2-A: LLM signals (O(1) cache read; the background thread does the
        # slow work). Absent when the flag is off → extractor NaN-fills.
        # getattr: several tests construct the plugin without __init__.
        llm_cache = getattr(self, "_llm_signal_cache", None)
        if llm_cache is not None:
            try:
                ctx["llm_signals"] = llm_cache.get(asset)
            except Exception:
                logger.debug("LLM signal cache read failed", exc_info=True)

        # Cross-asset data (BTC↔ETH spread features)
        cross_asset = "ETH" if asset == "BTC" else "BTC"
        cross_prices = self._price_service.get_prices(cross_asset, lookback_bars=lookback)
        if not cross_prices.empty:
            ctx["cross_asset_prices"] = cross_prices

            # Update EWMA correlation tracker with latest log returns
            if len(prices) >= 2 and len(cross_prices) >= 2:
                asset_ret = math.log(
                    float(prices["close"].iloc[-1]) / float(prices["close"].iloc[-2])
                )
                cross_ret = math.log(
                    float(cross_prices["close"].iloc[-1]) / float(cross_prices["close"].iloc[-2])
                )
                # Canonical order: BTC first, ETH second
                if asset == "BTC":
                    self._correlation_tracker.update(asset_ret, cross_ret)
                else:
                    self._correlation_tracker.update(cross_ret, asset_ret)

                corr = self._correlation_tracker.correlation
                if corr is not None:
                    ctx["cross_asset_correlation"] = corr

        # Supplementary data (gracefully empty if not available)
        ctx["funding_rates"] = self._price_service.get_funding_rates(asset)
        ctx["open_interest"] = self._price_service.get_open_interest(asset)
        ctx["implied_vol"] = self._price_service.get_iv(asset)
        # Paired asset's IV — feeds btc_eth_iv_divergence. Never wired before
        # S5a, which left that feature structurally NaN at serve time.
        cross_iv = self._price_service.get_iv(cross_asset)
        if cross_iv is not None:
            ctx["cross_asset_iv"] = cross_iv
        ctx["macro"] = {
            sid: self._price_service.get_macro(sid)
            for sid in ["VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF"]
        }
        ctx["fear_greed"] = self._price_service.get_fear_greed()

        # Data freshness check — warn if any source is stale (> 1 hour)
        freshness = self._price_service.get_data_freshness()
        stale_sources = [src for src, age in freshness.items() if age is not None and age > 3600]
        if stale_sources:
            logger.warning(
                "Stale data sources for %s: %s",
                asset,
                {s: f"{freshness[s]:.0f}s" for s in stale_sources},
            )
        ctx["data_freshness"] = freshness

        # Build OHLCV return sequence for ChronosLite (64 timesteps, 5 channels)
        # and options_chain for option-implied features
        if len(prices) >= 65:
            try:
                import numpy as _np

                _ohlcv_cols = ["open", "high", "low", "close"]
                _avail = [c for c in _ohlcv_cols if c in prices.columns]
                if len(_avail) == 4:
                    tail = prices[_avail].iloc[-65:]
                    rets = tail.pct_change().iloc[1:].values  # (64, 4)
                    # Volume log-change (handle missing/zero volume gracefully)
                    if "volume" in prices.columns:
                        vol_tail = prices["volume"].iloc[-65:].values.astype(float)
                        vol_tail = _np.maximum(vol_tail, 1.0)
                        vol_log_change = _np.diff(_np.log(vol_tail))  # (64,)
                    else:
                        vol_log_change = _np.zeros(64)
                    seq = _np.column_stack([rets, vol_log_change])  # (64, 5)
                    seq = _np.clip(seq, -1.0, 1.0)
                    seq = _np.nan_to_num(seq, nan=0.0)
                    ctx["_ohlcv_sequence"] = seq
            except Exception:
                pass  # Graceful: ChronosLite will just be skipped

        # Pass options chain if available from price service.
        # First try per-strike chain (needed for SVI vol surface fitting),
        # then fall back to aggregate chain (OI, max pain, net gamma).
        try:
            per_strike = self._price_service.get_per_strike_chain(asset)
            if per_strike is not None and not per_strike.empty:
                ctx["options_chain"] = per_strike
            else:
                options_chain = self._price_service.get_options_chain(asset)  # type: ignore[attr-defined]
                if options_chain is not None and not options_chain.empty:
                    ctx["options_chain"] = options_chain
        except (AttributeError, Exception):
            pass  # options fetcher may not be configured

        # Pass per-strike option summaries for OptionsImpliedCalculator
        try:
            summaries = self._price_service.get_options_summaries(asset)
            if summaries:
                ctx["options_summaries"] = summaries
        except (AttributeError, Exception):
            pass  # options fetcher may not be configured

        # Supplementary store-backed context (coinmetrics / exchange_flow
        # / onchain / defi / macro / fear_greed / options_chain). When
        # data_store is None this is a no-op — the extractor NaN-fills
        # the keys.
        # Shared loader keeps production paper trader + cohort daemon
        # in lockstep (audit 2026-05-24: 138/214 NaN features traced
        # back to this slice not being wired).
        if self._data_store is not None:
            try:
                from sibyl.domains.crypto.data.store_loaders import (
                    load_supplementary_context,
                )

                supplementary = load_supplementary_context(self._data_store, asset, ctx["as_of"])
                # Existing ctx entries take precedence — the price service
                # is closer to live than the parquet store for the keys
                # they overlap on (funding_rates, open_interest,
                # options_chain).
                for key, value in supplementary.items():
                    ctx.setdefault(key, value)
            except Exception:
                logger.debug("supplementary context load failed", exc_info=True)

        # Fit the vol surface ONCE per asset per TTL window (S5a) and hand
        # the fitted object to the model → extractor, un-starving the SVI/
        # eSSVI surface features + enabling the implied-bracket-prior
        # features. Runs after the store fallback so any chain source is
        # attempted. Fail-soft: fit failure leaves the key absent (features
        # NaN) and get_fitted_surface emits a fingerprint-deduped WARNING
        # (#1188 NaN-observability pattern).
        chain = ctx.get("options_chain")
        if chain is not None:
            try:
                from sibyl.domains.crypto.implied_density import get_fitted_surface

                surface = get_fitted_surface(asset, chain, spot=spot, as_of=ctx["as_of"])
                if surface is not None:
                    ctx["fitted_vol_surface"] = surface
            except Exception:
                logger.debug("vol surface fit failed for %s", asset, exc_info=True)

        # CEX LOB slice (S5b) — capture-parquet reads ONLY, zero network
        # on the prediction path. lob_books carries the latest captured
        # orderbook snapshot for the asset, staleness-guarded (snapshot
        # older than lob_max_age_s → slice absent → lob_cex_* features
        # NaN — never trade on a stale book). dollar_bar_data is derived
        # from the captured public-trade stream: the live-path producer
        # the dollar_bar_* family never had (its input existed only in
        # training-sample generation). HONESTY: there is no historical
        # LOB corpus — both slices are NaN for anything predating the
        # sibyl-lob-capture daemon and accrue value forward only.
        try:
            from pathlib import Path

            from sibyl.domains.crypto.data.lob_store import load_lob_context

            lob_dir = self._config.get("lob_capture_dir")
            lob_ctx = load_lob_context(
                asset,
                as_of=ctx["as_of"],
                capture_dir=Path(lob_dir) if lob_dir else None,
                max_age_s=float(self._config.get("lob_max_age_s", 120.0)),
            )
            for key, value in lob_ctx.items():
                ctx.setdefault(key, value)
        except Exception:
            logger.debug("CEX LOB context load failed", exc_info=True)

        return ctx

    def get_feature_groups(self) -> dict[str, dict]:
        """Crypto-specific feature groups for the FeatureHealthChecker."""
        return {
            "momentum": {
                "prefixes": ["ret_"],
                "min_count": 5,
                "critical": True,
                "source": "OHLCV price data",
            },
            "volatility": {
                "prefixes": ["vol_"],
                "min_count": 3,
                "critical": True,
                "source": "OHLCV price data",
            },
            "contract_specific": {
                "prefixes": ["moneyness", "tte_days", "norm_distance", "iv_rv_gap"],
                "min_count": 2,
                "critical": True,
                "source": "contract metadata + IV",
            },
            "regime": {
                "prefixes": ["rsi_", "trend_strength", "drawdown_"],
                "min_count": 2,
                "critical": False,
                "source": "OHLCV derived",
            },
            "macro": {
                "prefixes": ["vix", "dxy", "yield_"],
                "min_count": 3,
                "critical": False,
                "source": "FRED API",
            },
            "derivatives": {
                "prefixes": ["funding_rate", "oi_change_"],
                "min_count": 1,
                "critical": False,
                "source": "exchange derivatives API",
            },
            "event_calendar": {
                "prefixes": ["days_to_", "is_fomc_", "post_fomc_"],
                "min_count": 2,
                "critical": False,
                "source": "shared FOMC/CPI calendar",
            },
        }

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]
        self._model = None
