"""Shared CryptoDataStore loader for supplementary feature context.

Used by both ``CryptoDomainPlugin.get_prediction_context`` (production
paper trader) and ``CohortShadowDaemon._load_context`` (v17 cohort
shadow runner) so train + paper + shadow see the same supplementary
keys. Without sharing, the 2026-05-24 audit observed a
``feature_nan_ratio`` of 138/214 (~64 %) on the production paper trader
even though the cohort daemon — pulling the exact same store — saw
the full feature complement.

The single source of truth for the four metric inventories
(``_MACRO_SERIES``, ``_ONCHAIN_METRICS``, ``_COINMETRICS_METRICS``,
``_EXCHANGE_FLOW_METRICS``) lives here. Both callers import them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


MACRO_SERIES: tuple[str, ...] = ("VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF")
ONCHAIN_METRICS: tuple[str, ...] = ("hash-rate", "mempool-size", "n-transactions")
COINMETRICS_METRICS: tuple[str, ...] = (
    "AdrActCnt",
    "NVTAdj",
    "CapRealUSD",
    "CapMVRVCur",
    "SplyActPct",
)
EXCHANGE_FLOW_METRICS: tuple[str, ...] = (
    "exchange_reserve",
    "exchange_inflow",
    "exchange_outflow",
    "exchange_netflow",
    "miner_outflow",
)


def load_supplementary_context(
    store: Any,
    asset: str,
    as_of: datetime,
) -> dict[str, Any]:
    """Build the supplementary-data context dict (feature parity helper).

    Loads the 9 highest-impact optional feature inputs the production
    ``CryptoPredictionModel`` passes to ``extractor.extract(...)``.
    Each loader filters by ``end=as_of`` for point-in-time correctness
    and swallows its own failures (logged at DEBUG) so a missing
    parquet doesn't kill the whole cycle — the extractor NaN-fills
    missing slices, which is the existing tolerant behaviour.

    Returns an empty dict when ``store is None`` so callers can pass an
    optional store without conditionals at every call-site.

    Keys: ``funding_rates``, ``open_interest``, ``macro``,
    ``fear_greed``, ``coinmetrics_data``, ``exchange_flow_data``,
    ``onchain_data``, ``options_chain``, ``defi_data``.
    """
    if store is None:
        return {}

    ctx: dict[str, Any] = {}

    def _try(key: str, fn: Callable[[], Any]) -> None:
        try:
            ctx[key] = fn()
        except Exception:  # noqa: BLE001
            logger.debug("supplementary load failed for %s/%s", asset, key, exc_info=True)

    _try("funding_rates", lambda: store.load_funding_rates(asset, end=as_of))
    _try("open_interest", lambda: store.load_open_interest(asset, end=as_of))
    _try("fear_greed", lambda: store.load_fear_greed(end=as_of))
    _try("options_chain", lambda: store.load_options_chain(asset, end=as_of))

    def _load_dict(loader: Callable[[str, str], Any], metrics: tuple[str, ...]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for m in metrics:
            try:
                df = loader(asset, m)
            except Exception:  # noqa: BLE001
                logger.debug("dict-load failed %s/%s", m, asset, exc_info=True)
                continue
            if df is not None and not df.empty:
                out[m] = df
        return out

    def _load_macro() -> dict[str, Any]:
        out: dict[str, Any] = {}
        for sid in MACRO_SERIES:
            try:
                df = store.load_macro(sid, end=as_of)
            except Exception:  # noqa: BLE001
                logger.debug("macro load failed %s", sid, exc_info=True)
                continue
            if df is not None and not df.empty:
                out[sid] = df
        return out

    def _load_onchain() -> dict[str, Any]:
        out: dict[str, Any] = {}
        for m in ONCHAIN_METRICS:
            try:
                df = store.load_onchain(m, end=as_of)
            except Exception:  # noqa: BLE001
                logger.debug("onchain load failed %s", m, exc_info=True)
                continue
            if df is not None and not df.empty:
                out[m] = df
        return out

    def _load_defi() -> dict[str, Any]:
        # DeFi Llama slices are asset-independent (same keys as the
        # training-side ``generate_samples`` defi_data dict). Omitting
        # this loader was the gap that left the four v16b defi features
        # (eth_tvl_change_7d, stablecoin_supply_change_7d,
        # stablecoin_supply_zscore_30d, stablecoin_tvl_ratio) silently
        # NaN at serve time while tvl.parquet / stablecoin_supply.parquet
        # sat refreshed on disk (audit 2026-07-01).
        out: dict[str, Any] = {}
        for key, loader in (
            ("stablecoin_supply", lambda: store.load_stablecoin_supply(end=as_of)),
            ("tvl", lambda: store.load_tvl(end=as_of)),
        ):
            try:
                df = loader()
            except Exception:  # noqa: BLE001
                logger.debug("defi load failed %s", key, exc_info=True)
                continue
            if df is not None and not df.empty:
                out[key] = df
        return out

    _try("macro", _load_macro)
    _try("onchain_data", _load_onchain)
    _try("defi_data", _load_defi)
    _try(
        "coinmetrics_data",
        lambda: _load_dict(
            lambda a, mt: store.load_coinmetrics(a, mt, end=as_of), COINMETRICS_METRICS
        ),
    )
    _try(
        "exchange_flow_data",
        lambda: _load_dict(
            lambda a, mt: store.load_exchange_flow(a, mt, end=as_of), EXCHANGE_FLOW_METRICS
        ),
    )
    return ctx
