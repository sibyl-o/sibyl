"""Sample generation helpers for crypto model training.

Extracted from CryptoModelTrainer to reduce trainer.py size.
These functions generate labeled training samples from historical
price data, handling both DuckDB fast path and pandas fallback.
"""

from __future__ import annotations

import logging
import math
from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def generate_samples(
    store: Any,
    extractor: Any,
    interval: str,
    assets: list[str],
    strike_pcts: list[float],
    expiry_days: list[int],
    progress_cb: Any = None,
    *,
    include_fear_greed: bool = False,
    mev_cache: Any = None,
    llm_signal_lookup: Any = None,
    max_bars: int | None = None,
) -> pd.DataFrame:
    """Generate labeled training samples from price data.

    For each day in the dataset, for each strike/expiry combination:
        - Extract features at that day
        - Look ahead to see if price exceeded strike at expiry

    When duckdb is available, uses SQL LEAD() window for label generation
    (faster than the O(N x S x E) Python loop).

    ``llm_signal_lookup`` (flywheel actuation close): an optional
    ``(asset, as_of) -> LLMSignalSnapshot | None`` backward as-of lookup over
    the WS2-A accrual log (``llm_signals.training_join.LlmSignalLookup``).
    When set, each row's extraction receives ``llm_signals=`` exactly as the
    serve path does — the 12 ``llm_*`` features flow through the SAME
    ``_llm_signal_features`` mapping at train and serve (the #1363 parity
    contract). ``None`` (the default) leaves them NaN, byte-identical to the
    pre-seam behavior.
    """
    all_rows: list[dict[str, Any]] = []

    # Macro data is asset-independent -- load once
    _MACRO_SERIES = ["VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF"]
    macro_data: dict[str, pd.DataFrame] = {}
    for sid in _MACRO_SERIES:
        mdf = store.load_macro(sid)
        if not mdf.empty:
            macro_data[sid] = mdf

    # Fear & Greed data -- asset-independent, load once (opt-in)
    fear_greed_df = store.load_fear_greed() if include_fear_greed else pd.DataFrame()

    # DeFi liquidity data -- asset-independent, load once
    defi_data: dict[str, pd.DataFrame] = {}
    stablecoin_df = store.load_stablecoin_supply()
    if not stablecoin_df.empty:
        defi_data["stablecoin_supply"] = stablecoin_df
    tvl_df = store.load_tvl()
    if not tvl_df.empty:
        defi_data["tvl"] = tvl_df

    # Pre-load all asset prices for cross-asset features
    all_prices: dict[str, pd.DataFrame] = {}
    for asset in assets:
        df = store.load(asset, interval)
        if not df.empty:
            all_prices[asset] = df.sort_values("timestamp").reset_index(drop=True)

    # Check if DuckDB fast path is available
    query_engine = store.query_engine

    for asset in assets:
        if asset not in all_prices:
            logger.warning("No data for %s, skipping", asset)
            continue

        # Re-load this asset's prices RIGHT BEFORE its DuckDB query.
        # `all_prices` was populated above (line 65-69) at the start of
        # `generate_samples`; in multi-asset training each asset's
        # processing can take HOURS (BTC sample-gen against 54K bars
        # was ~3h on gmk CPU). During that window, the
        # `sibyl-ingest-crypto-intraday.timer` (every 1h45m) appends
        # new bars to the asset's parquet. The DuckDB query below calls
        # `engine.generate_labels_batch` which does `read_parquet(path)`
        # again — seeing the FRESH parquet with more rows than the
        # cached `prices` df. Result: DuckDB emits idx values past
        # len(prices) and `prices.iloc[idx]` IndexErrors. Reproduced
        # 2026-05-18 11:54Z when ETH sample-gen crashed at 10:50Z
        # after BTC took 3h. Per plan
        # .serena/memories/plans/2026-05-18_v17-stack-comprehensive-fix-plan.md
        # Phase A1, the minimal fix is re-load + cache-refresh per
        # asset so prices and parquet agree.
        df = store.load(asset, interval)
        if df.empty:
            logger.warning("No data for %s on refresh, skipping", asset)
            continue
        prices = df.sort_values("timestamp").reset_index(drop=True)
        all_prices[asset] = prices  # keep cache fresh for cross-asset lookups
        n = len(prices)

        # Cross-asset reference data. Pre-ADR-004 this hard-coded
        # BTC<->ETH; with SOL/AVAX in-scope (2026-05-09), use BTC as
        # the universal numeraire for any non-BTC asset since BTC has
        # the longest history and is the de-facto crypto market beta.
        # If BTC happens to be missing, fall back to the next available
        # asset rather than crashing.
        if asset == "BTC":
            cross_asset = (
                "ETH" if "ETH" in all_prices else next((a for a in all_prices if a != "BTC"), None)
            )
        else:
            cross_asset = (
                "BTC" if "BTC" in all_prices else next((a for a in all_prices if a != asset), None)
            )
        cross_asset_df = all_prices.get(cross_asset) if cross_asset else None

        # Load supplementary data for this asset
        funding_df = store.load_funding_rates(asset)
        oi_df = store.load_open_interest(asset)
        iv_df = store.load_iv(asset)

        # On-chain data (BTC only -- Blockchain.com API is Bitcoin-specific)
        onchain_data: dict[str, pd.DataFrame] | None = None
        if asset == "BTC":
            onchain_data = {}
            for metric in ["hash-rate", "mempool-size", "n-transactions"]:
                odf = store.load_onchain(metric)
                if not odf.empty:
                    onchain_data[metric] = odf

        # OPS #2877: limit sample generation to the most-recent `max_bars`
        # labeled bars when set. The feature extractor needs a warmup window
        # (90 bars) before the first labeled point, so the effective range is
        # [max(90, n - max_bars), n).  Without this cap, processing grows O(N)
        # as the dataset accumulates: at the one measured rate this repo has
        # (~3h for BTC over 54K bars on gmk CPU, 2026-05-18 — see the per-asset
        # re-load comment above, which exists because of that same run), an
        # unbounded 2-asset warm extrapolates to ~6.4h and blows the weekly
        # service's 1h per-phase sample-gen timeout.
        #
        # NOTE this bounds each asset independently. It does NOT make the
        # returned frame time-ordered — rows still accumulate asset-major (see
        # `all_rows` below), which is #2154; the caller sorts by `as_of`.
        if max_bars is not None:
            start_idx = max(90, n - max_bars)
            if start_idx > 90:
                logger.info(
                    "%s: max_bars=%d; sample gen limited to bars [%d, %d) "
                    "(%d bars; full history=%d bars)",
                    asset,
                    max_bars,
                    start_idx,
                    n,
                    n - start_idx,
                    n,
                )
        else:
            start_idx = 90

        if query_engine is not None:
            # DuckDB fast path: pre-compute all labels via SQL LEAD()
            all_rows.extend(
                _generate_samples_duckdb(
                    extractor,
                    query_engine,
                    asset,
                    prices,
                    n,
                    strike_pcts,
                    expiry_days,
                    start_idx,
                    macro_data,
                    fear_greed_df,
                    cross_asset_df,
                    funding_df,
                    oi_df,
                    iv_df,
                    progress_cb,
                    include_fear_greed,
                    interval=interval,
                    defi_data=defi_data,
                    onchain_data=onchain_data,
                    mev_cache=mev_cache,
                    llm_signal_lookup=llm_signal_lookup,
                )
            )
        else:
            # Pandas fallback: nested Python loops
            all_rows.extend(
                _generate_samples_pandas(
                    extractor,
                    asset,
                    prices,
                    n,
                    strike_pcts,
                    expiry_days,
                    start_idx,
                    macro_data,
                    fear_greed_df,
                    cross_asset_df,
                    funding_df,
                    oi_df,
                    iv_df,
                    progress_cb,
                    include_fear_greed,
                    defi_data=defi_data,
                    onchain_data=onchain_data,
                    mev_cache=mev_cache,
                    llm_signal_lookup=llm_signal_lookup,
                )
            )

    if not all_rows:
        return pd.DataFrame()

    result = pd.DataFrame(all_rows)
    # Drop rows with NaN in core features (OHLCV-derived).
    # Supplementary features (derivatives, IV, macro) are expected
    # to be NaN when their data sources are not provided.
    core_cols = extractor.core_feature_names()
    result = result.dropna(subset=core_cols)

    logger.info("Generated %d valid training samples", len(result))
    return result


def _generate_samples_duckdb(
    extractor: Any,
    engine: Any,
    asset: str,
    prices: pd.DataFrame,
    n: int,
    strike_pcts: list[float],
    expiry_days: list[int],
    start_idx: int,
    macro_data: dict[str, pd.DataFrame],
    fear_greed_df: pd.DataFrame,
    cross_asset_df: pd.DataFrame | None,
    funding_df: pd.DataFrame,
    oi_df: pd.DataFrame,
    iv_df: pd.DataFrame,
    progress_cb: Any,
    include_fear_greed: bool,
    *,
    interval: str = "1d",
    defi_data: dict[str, pd.DataFrame] | None = None,
    onchain_data: dict[str, pd.DataFrame] | None = None,
    mev_cache: Any = None,
    llm_signal_lookup: Any = None,
) -> list[dict[str, Any]]:
    """Fast label generation via DuckDB LEAD(), then feature extraction."""
    from sibyl.domains.base import ContractMetadata

    logger.info("Using DuckDB fast path for %s label generation", asset)
    labels_df = engine.generate_labels_batch(
        asset,
        interval,
        strike_pcts,
        expiry_days,
        start_idx,
    )

    if labels_df.empty:
        return []

    total = len(labels_df)
    if progress_cb:
        progress_cb(0, total)

    rows: list[dict[str, Any]] = []
    count = 0

    # Group by idx to reuse supplementary data slicing per timestamp
    for idx, group in labels_df.groupby("idx"):
        idx_int = int(idx)
        as_of = prices.iloc[idx_int]["timestamp"].to_pydatetime()
        as_of_ts = pd.Timestamp(as_of)
        current_price = float(prices.iloc[idx_int]["close"])

        if current_price <= 0:
            continue

        # Time-filter supplementary data (once per timestamp)
        funding_slice = (
            funding_df[funding_df["timestamp"] <= as_of_ts] if not funding_df.empty else None
        )
        oi_slice = oi_df[oi_df["timestamp"] <= as_of_ts] if not oi_df.empty else None
        implied_vol = None
        if not iv_df.empty:
            iv_before = iv_df[iv_df["timestamp"] <= as_of_ts]
            if not iv_before.empty:
                implied_vol = float(iv_before.iloc[-1]["vol"])
        macro_slice = (
            {k: v[v["timestamp"] <= as_of_ts] for k, v in macro_data.items()}
            if macro_data
            else None
        )
        fear_greed_slice = (
            fear_greed_df[fear_greed_df["timestamp"] <= as_of_ts]
            if not fear_greed_df.empty and include_fear_greed
            else None
        )
        cross_slice = None
        if cross_asset_df is not None and not cross_asset_df.empty:
            cross_slice = cross_asset_df[cross_asset_df["timestamp"] <= as_of_ts]

        # PERF (2026-06-02): extract the ~205 strike/expiry-INVARIANT features
        # ONCE per timestamp, not once per (strike, expiry) grid cell. The full
        # feature extraction (CUSUM, SVI fit, realized-kernel, RSI, drawdown,
        # …) depends only on prices[:idx] + the per-timestamp slices above —
        # NOT on strike/expiry. Only ``_contract_features`` (moneyness, tte_days,
        # norm_distance, iv_rv_gap) varies per cell, and it is cheap closed-form.
        # The previous code re-ran the whole extractor per cell → 40× redundant
        # work on the default 10-strike × 4-expiry grid (>4h + 9GB cohort
        # retrains). Hoisting it makes extraction O(timestamps), ~40× faster;
        # output rows are byte-identical (the 3 varying features are still
        # recomputed per cell from the same _contract_features).
        mev_signals = mev_cache.latest_at(as_of) if mev_cache is not None else None
        # A representative meta for the shared extract — the contract-specific
        # block it produces is overwritten per cell below, so the strike/expiry
        # here are irrelevant to the retained features.
        first_row = group.iloc[0]
        repr_days = int(first_row["expiry_days"])
        repr_strike = int(current_price * float(first_row["strike_pct"])) or 1
        repr_expiry = as_of + timedelta(days=repr_days)
        repr_meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id=f"TRAIN-{asset}-{repr_strike}-{repr_days}d",
            extra={
                "asset": asset,
                "strike": repr_strike,
                "expiry_year": repr_expiry.year,
                "expiry_month": repr_expiry.month,
                "expiry_day": repr_expiry.day,
            },
        )
        shared_features = extractor.extract(
            prices.iloc[: idx_int + 1],
            repr_meta,
            as_of,
            funding_rates=funding_slice,
            open_interest=oi_slice,
            implied_vol=implied_vol,
            macro=macro_slice,
            cross_asset_prices=cross_slice,
            fear_greed=fear_greed_slice,
            defi_data=defi_data,
            onchain_data=onchain_data,
            mev_signals=mev_signals or None,
            # Backward as-of joined accrual snapshot (or None → NaN defaults),
            # through the SAME extractor path serving uses (train==serve).
            llm_signals=llm_signal_lookup(asset, as_of) if llm_signal_lookup else None,
        )
        # vol_features needed by _contract_features for iv_rv_gap (invariant, but
        # recomputed in the per-cell call for byte-identity with the old path).
        shared_vol = {"vol_30d": shared_features.get("vol_30d")}

        for _, label_row in group.iterrows():
            strike_pct = float(label_row["strike_pct"])
            days = int(label_row["expiry_days"])
            label = int(label_row["label"])
            strike = int(current_price * strike_pct)
            if strike <= 0:
                continue

            expiry_dt = as_of + timedelta(days=days)
            meta = ContractMetadata(
                domain="crypto",
                contract_type="price_above",
                raw_id=f"TRAIN-{asset}-{strike}-{days}d",
                extra={
                    "asset": asset,
                    "strike": strike,
                    "expiry_year": expiry_dt.year,
                    "expiry_month": expiry_dt.month,
                    "expiry_day": expiry_dt.day,
                },
            )

            # Per-cell: copy the shared invariant block, overwrite only the 4
            # contract-specific features (cheap closed form). Byte-identical to
            # the old per-cell full extract.
            row: dict[str, Any] = dict(shared_features)
            row.update(
                extractor._contract_features(current_price, meta, as_of, implied_vol, shared_vol)
            )

            # Compute BS baseline probability for edge residual target
            realized_vol = row.get("vol_30d", 0.65)
            if realized_vol is None or np.isnan(realized_vol):
                realized_vol = 0.65  # Default BTC vol
            tte_years = days / 365.0
            bs_prob = bs_digital_prob(
                current_price,
                strike,
                realized_vol,
                tte_years,
            )

            row["label"] = label
            row["bs_prob"] = bs_prob
            row["as_of"] = as_of
            row["asset"] = asset
            row["strike"] = strike
            row["spot"] = current_price
            row["expiry_days"] = days

            rows.append(row)
            count += 1

            if progress_cb and count % 500 == 0:
                progress_cb(count, total)

    logger.info("DuckDB path: generated %d samples for %s", len(rows), asset)
    return rows


def _generate_samples_pandas(
    extractor: Any,
    asset: str,
    prices: pd.DataFrame,
    n: int,
    strike_pcts: list[float],
    expiry_days: list[int],
    start_idx: int,
    macro_data: dict[str, pd.DataFrame],
    fear_greed_df: pd.DataFrame,
    cross_asset_df: pd.DataFrame | None,
    funding_df: pd.DataFrame,
    oi_df: pd.DataFrame,
    iv_df: pd.DataFrame,
    progress_cb: Any,
    include_fear_greed: bool,
    *,
    defi_data: dict[str, pd.DataFrame] | None = None,
    onchain_data: dict[str, pd.DataFrame] | None = None,
    mev_cache: Any = None,
    llm_signal_lookup: Any = None,
) -> list[dict[str, Any]]:
    """Original pandas-based label generation (fallback when no DuckDB)."""
    from sibyl.domains.base import ContractMetadata

    rows: list[dict[str, Any]] = []
    # Don't cap at n - max_expiry; let per-expiry check handle bounds
    # so shorter expiries generate valid labels at the tail.
    min_expiry = min(expiry_days)
    end_idx = n - min_expiry

    total = max(0, end_idx - start_idx)
    if progress_cb and total > 0:
        progress_cb(0, total * len(strike_pcts) * len(expiry_days))

    count = 0
    for i in range(start_idx, end_idx):
        as_of = prices.iloc[i]["timestamp"].to_pydatetime()
        as_of_ts = pd.Timestamp(as_of)
        current_price = float(prices.iloc[i]["close"])

        if current_price <= 0:
            continue

        # Time-filter supplementary data to avoid lookahead bias
        funding_slice = (
            funding_df[funding_df["timestamp"] <= as_of_ts] if not funding_df.empty else None
        )
        oi_slice = oi_df[oi_df["timestamp"] <= as_of_ts] if not oi_df.empty else None
        implied_vol = None
        if not iv_df.empty:
            iv_before = iv_df[iv_df["timestamp"] <= as_of_ts]
            if not iv_before.empty:
                implied_vol = float(iv_before.iloc[-1]["vol"])
        macro_slice = (
            {k: v[v["timestamp"] <= as_of_ts] for k, v in macro_data.items()}
            if macro_data
            else None
        )
        fear_greed_slice = (
            fear_greed_df[fear_greed_df["timestamp"] <= as_of_ts]
            if not fear_greed_df.empty and include_fear_greed
            else None
        )

        # PERF (2026-06-02): hoist the strike/expiry-INVARIANT extract out of
        # the pct×days grid — once per timestamp, not per cell (mirror of the
        # DuckDB-path fix). cross_slice/mev are also invariant within the
        # timestamp. Only _contract_features varies per cell. Byte-identical
        # output; ~(strikes×expiries)× fewer extractions.
        cross_slice = None
        if cross_asset_df is not None and not cross_asset_df.empty:
            cross_slice = cross_asset_df[cross_asset_df["timestamp"] <= as_of_ts]
        mev_signals = mev_cache.latest_at(as_of) if mev_cache is not None else None
        repr_strike = int(current_price * strike_pcts[0]) or 1
        repr_days = expiry_days[0]
        repr_expiry = as_of + timedelta(days=repr_days)
        repr_meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id=f"TRAIN-{asset}-{repr_strike}-{repr_days}d",
            extra={
                "asset": asset,
                "strike": repr_strike,
                "expiry_year": repr_expiry.year,
                "expiry_month": repr_expiry.month,
                "expiry_day": repr_expiry.day,
            },
        )
        shared_features = extractor.extract(
            prices.iloc[: i + 1],
            repr_meta,
            as_of,
            funding_rates=funding_slice,
            open_interest=oi_slice,
            implied_vol=implied_vol,
            macro=macro_slice,
            cross_asset_prices=cross_slice,
            fear_greed=fear_greed_slice,
            defi_data=defi_data,
            onchain_data=onchain_data,
            mev_signals=mev_signals or None,
            # Backward as-of joined accrual snapshot (or None → NaN defaults),
            # through the SAME extractor path serving uses (train==serve).
            llm_signals=llm_signal_lookup(asset, as_of) if llm_signal_lookup else None,
        )
        shared_vol = {"vol_30d": shared_features.get("vol_30d")}

        for pct in strike_pcts:
            strike = int(current_price * pct)
            if strike <= 0:
                continue

            for days in expiry_days:
                future_idx = i + days
                if future_idx >= n:
                    continue

                future_price = float(prices.iloc[future_idx]["close"])
                label = 1 if future_price > strike else 0

                # Build metadata for the per-cell contract features.
                expiry_dt = as_of + timedelta(days=days)
                meta = ContractMetadata(
                    domain="crypto",
                    contract_type="price_above",
                    raw_id=f"TRAIN-{asset}-{strike}-{days}d",
                    extra={
                        "asset": asset,
                        "strike": strike,
                        "expiry_year": expiry_dt.year,
                        "expiry_month": expiry_dt.month,
                        "expiry_day": expiry_dt.day,
                    },
                )

                row: dict[str, Any] = dict(shared_features)
                row.update(
                    extractor._contract_features(
                        current_price, meta, as_of, implied_vol, shared_vol
                    )
                )

                # Compute BS baseline probability for edge residual target
                realized_vol = row.get("vol_30d", 0.65)
                if realized_vol is None or np.isnan(realized_vol):
                    realized_vol = 0.65  # Default BTC vol
                tte_years = days / 365.0
                bs_prob_val = bs_digital_prob(
                    current_price,
                    strike,
                    realized_vol,
                    tte_years,
                )

                row["label"] = label
                row["bs_prob"] = bs_prob_val
                row["as_of"] = as_of
                row["asset"] = asset
                row["strike"] = strike
                row["spot"] = current_price
                row["expiry_days"] = days

                rows.append(row)
                count += 1

                if progress_cb and count % 500 == 0:
                    progress_cb(count, total * len(strike_pcts) * len(expiry_days))

    return rows


def bs_digital_prob(
    spot: float,
    strike: float,
    vol: float,
    tte_years: float,
    r: float = 0.045,
) -> float:
    """Black-Scholes digital option probability P(S > K at T).

    Uses N(d2) where d2 = [ln(S/K) + (r - sigma^2/2)T] / (sigma*sqrt(T)).
    Returns 0.5 for degenerate inputs (vol=0, tte=0).
    """
    if vol <= 0 or tte_years <= 0 or spot <= 0 or strike <= 0:
        return 0.5
    sqrt_t = math.sqrt(tte_years)
    d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte_years) / (vol * sqrt_t)
    return 0.5 * math.erfc(-d2 / math.sqrt(2.0))


def compute_weights(
    timestamps: pd.Series,
    *,
    halflife: float = 90.0,
) -> np.ndarray:
    """Exponential decay weights: recent samples weighted more heavily.

    Args:
        timestamps: Series of sample timestamps.
        halflife: Decay halflife in days.
    """
    most_recent = timestamps.max()
    days_ago = (most_recent - timestamps).dt.total_seconds() / 86400.0
    decay = math.log(2) / halflife
    weights = np.exp(-decay * days_ago.values)
    result: np.ndarray = weights / weights.mean()  # Normalize to mean=1
    return result


def feature_availability_report(
    df: pd.DataFrame,
    feature_cols: list[str],
) -> dict[str, dict[str, Any]]:
    """Compute per-feature NaN availability and classify into tiers.

    Tiers:
        "always" -- >95% populated
        "usually" -- 50-95% populated
        "sometimes" -- 5-50% populated
        "rare" -- <5% populated (ghost features)

    Returns:
        Dict mapping feature name -> {available_pct, tier, non_null_count, total}.
    """
    if df.empty or not feature_cols:
        return {}

    total = len(df)
    report: dict[str, dict[str, Any]] = {}

    for col in feature_cols:
        if col not in df.columns:
            report[col] = {
                "available_pct": 0.0,
                "tier": "rare",
                "non_null_count": 0,
                "total": total,
            }
            continue

        non_null = int(df[col].notna().sum())
        pct = 100.0 * non_null / total if total > 0 else 0.0

        if pct > 95.0:
            tier = "always"
        elif pct > 50.0:
            tier = "usually"
        elif pct > 5.0:
            tier = "sometimes"
        else:
            tier = "rare"

        report[col] = {
            "available_pct": round(pct, 2),
            "tier": tier,
            "non_null_count": non_null,
            "total": total,
        }

    return report


def merge_dollar_bar_features(
    store: Any,
    samples: pd.DataFrame,
    assets: list[str],
) -> pd.DataFrame:
    """Merge dollar bar features into training samples (training-time only).

    For each asset, loads pre-aggregated dollar bars from the store and
    computes 4 summary features. These features are constant per asset
    (they describe the overall trade flow structure, not per-sample).

    If no dollar bar data exists for any asset, the columns are not added.
    """
    try:
        from sibyl.domains.crypto.data.bar_aggregators import (
            compute_dollar_bar_features,
        )
    except ImportError:
        return samples

    # Collect per-asset dollar bar features
    asset_features: dict[str, dict[str, float]] = {}
    for asset in assets:
        bars = store.load_dollar_bars(asset)
        if bars is not None and len(bars) > 0:
            asset_features[asset] = compute_dollar_bar_features(bars)

    if not asset_features:
        return samples

    # Build a DataFrame mapping asset -> features, then merge
    feature_rows = []
    for _, row in samples.iterrows():
        asset = row.get("asset", "BTC")
        if asset in asset_features:
            feature_rows.append(asset_features[asset])
        else:
            # NaN for assets without dollar bar data
            feature_rows.append(
                {
                    "dollar_bar_duration_var": float("nan"),
                    "dollar_bar_volume_clock": float("nan"),
                    "dollar_bar_return_autocorr": float("nan"),
                    "dollar_bar_buy_imbalance": float("nan"),
                }
            )

    bar_df = pd.DataFrame(feature_rows, index=samples.index)
    result = pd.concat([samples, bar_df], axis=1)
    logger.info(
        "Merged dollar bar features for %d/%d assets",
        len(asset_features),
        len(assets),
    )
    return result
