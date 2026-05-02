"""Point-in-time loader for Pillar-5 crypto MEV/DEX signals.

Closes the wedge-5 Potemkin gap: ``MEVDexFetcher`` runs daily via the
``sibyl-ingest-crypto-mev`` timer and writes ``data/crypto/mev_dex.parquet``
in long format, but no consumer ever read it. The crypto trainer hydrates
these signals when ``CryptoModelTrainer.config.use_mev_features=True``.

Mirrors the equities Pillar-4 altdata pattern at
:mod:`sibyl.domains.equities.altdata_loader` — single date→dict cache
shared across all (asset, contract) extractions, since MEV/DEX is
crypto-wide rather than asset-specific.

Output keys exactly match the additions in
:mod:`sibyl.domains.crypto.features.extractor` (5 features):

* ``mev_sandwich_share_7d`` — 7d sandwich USD / 7d total MEV USD.
* ``mev_liquidation_share_7d`` — 7d liquidation USD / 7d total MEV USD.
* ``mev_total_usd_zscore_30d`` — daily total MEV vs trailing-30d baseline.
* ``dex_aggregate_volume_zscore_30d`` — 24h DEX volume vs 30d baseline.
* ``dex_aggregate_tvl_pct_change_7d`` — 7d aggregate TVL pct change.

PIT correctness: ``signals_for(date)`` returns the most-recent observation
strictly on or before ``date``. Soft-fails on missing parquet, empty
dataframe, or schema drift — empty cache → extractor's NaN defaults.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class MEVCache:
    """Date-indexed cache of derived MEV/DEX features.

    Frozen once built. Lookup is a backward-fill against ``dates`` —
    the most-recent observation strictly on or before the query date.
    """

    series: dict[str, list[tuple[datetime, float]]] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return all(not v for v in self.series.values()) or not self.series

    def latest_at(self, date: datetime) -> dict[str, float]:
        out: dict[str, float] = {}
        for feature, ts_values in self.series.items():
            if not ts_values:
                continue
            picked: float | None = None
            for ts, value in ts_values:
                if ts <= date:
                    picked = value
                else:
                    break
            if picked is not None:
                out[feature] = picked
        return out


def load_mev_cache(parquet_path: Path) -> MEVCache:
    """Load MEV/DEX long-format parquet → 5 derived feature series.

    Long-format columns (from MEVDexFetcher.fetch):
    ``date, source, metric, value``

    Sources observed:

    * ``flashbots_mev_inspect`` — metrics ``mev_{sandwich,arbitrage,
      liquidation,total}_usd``.
    * ``uniswap_v3:<pool_label>`` — metrics ``dex_pool_volume_usd_24h``,
      ``dex_pool_tvl_usd``, etc.

    The trader gets one snapshot per day (the fetcher runs once per day),
    so transforms operate on the resulting time series.
    """
    cache = MEVCache()
    if not parquet_path.is_file():
        return cache
    try:
        df = pd.read_parquet(parquet_path)
    except Exception:  # noqa: BLE001 — soft-fail
        logger.warning("MEV parquet load failed at %s", parquet_path, exc_info=True)
        return cache
    if df.empty:
        return cache

    df["date"] = pd.to_datetime(df["date"], utc=True)

    # Pivot long → wide for MEV (one row per date with 4 metric columns).
    mev_rows = df[df["source"] == "flashbots_mev_inspect"]
    if not mev_rows.empty:
        mev_wide = mev_rows.pivot_table(
            index="date", columns="metric", values="value", aggfunc="last"
        ).sort_index()

        if {"mev_sandwich_usd", "mev_total_usd"}.issubset(mev_wide.columns):
            sandwich_7 = mev_wide["mev_sandwich_usd"].rolling(7, min_periods=3).mean()
            total_7 = mev_wide["mev_total_usd"].rolling(7, min_periods=3).mean()
            ratio = (sandwich_7 / total_7.replace(0, float("nan"))).dropna()
            cache.series["mev_sandwich_share_7d"] = [
                (idx.to_pydatetime(), float(v)) for idx, v in ratio.items()
            ]

        if {"mev_liquidation_usd", "mev_total_usd"}.issubset(mev_wide.columns):
            liq_7 = mev_wide["mev_liquidation_usd"].rolling(7, min_periods=3).mean()
            total_7 = mev_wide["mev_total_usd"].rolling(7, min_periods=3).mean()
            ratio = (liq_7 / total_7.replace(0, float("nan"))).dropna()
            cache.series["mev_liquidation_share_7d"] = [
                (idx.to_pydatetime(), float(v)) for idx, v in ratio.items()
            ]

        if "mev_total_usd" in mev_wide.columns:
            total = mev_wide["mev_total_usd"].dropna()
            if len(total) >= 11:
                rolling_mean = total.rolling(30, min_periods=10).mean()
                rolling_std = total.rolling(30, min_periods=10).std()
                z = ((total - rolling_mean) / rolling_std.replace(0, float("nan"))).dropna()
                cache.series["mev_total_usd_zscore_30d"] = [
                    (idx.to_pydatetime(), float(v)) for idx, v in z.items()
                ]

    # DEX aggregate: sum across pools per date for volume + TVL.
    dex_rows = df[df["source"].str.startswith("uniswap_v3:", na=False)]
    if not dex_rows.empty:
        # Aggregate across pools then index by date.
        agg = (dex_rows.groupby(["date", "metric"])["value"].sum().unstack("metric")).sort_index()

        if "dex_pool_volume_usd_24h" in agg.columns:
            v = agg["dex_pool_volume_usd_24h"].dropna()
            if len(v) >= 11:
                rm = v.rolling(30, min_periods=10).mean()
                rs = v.rolling(30, min_periods=10).std()
                z = ((v - rm) / rs.replace(0, float("nan"))).dropna()
                cache.series["dex_aggregate_volume_zscore_30d"] = [
                    (idx.to_pydatetime(), float(val)) for idx, val in z.items()
                ]

        if "dex_pool_tvl_usd" in agg.columns:
            t = agg["dex_pool_tvl_usd"].dropna()
            if len(t) >= 8:
                pct7 = (t.pct_change(periods=7) * 100.0).dropna()
                cache.series["dex_aggregate_tvl_pct_change_7d"] = [
                    (idx.to_pydatetime(), float(val)) for idx, val in pct7.items()
                ]

    return cache


def signals_for(cache: MEVCache, date: datetime) -> dict[str, float] | None:
    """Convenience wrapper: return PIT signal dict or None if empty."""
    return cache.latest_at(date) or None
