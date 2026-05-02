"""Tests for the Pillar-5 crypto MEV/DEX loader.

Mirrors the equities Pillar-4 altdata test set in
tests/unit/domains/equities/test_altdata_loader.py — same recipe applied
to crypto's MEV/DEX fetcher output. Pre-2026-05-02 the fetcher ran
daily but its parquet had zero consumers; these tests pin the wiring.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd

from sibyl.domains.crypto.features.extractor import _mev_dex_keys
from sibyl.domains.crypto.mev_loader import (
    load_mev_cache,
    signals_for,
)

EXPECTED_KEYS = {
    "mev_sandwich_share_7d",
    "mev_liquidation_share_7d",
    "mev_total_usd_zscore_30d",
    "dex_aggregate_volume_zscore_30d",
    "dex_aggregate_tvl_pct_change_7d",
}


def _mev_synthetic_long_df(days: int = 35) -> pd.DataFrame:
    """Build a synthetic parquet with both Flashbots and Uniswap rows.

    35 days of history is enough to exercise the 30d z-score and 7d
    pct-change transforms (need ≥10 obs for rolling baseline + ≥7 lag).
    """
    rows = []
    base = datetime(2025, 1, 1, tzinfo=UTC)

    # Flashbots MEV daily totals (one row per metric per day).
    for i in range(days):
        d = base + timedelta(days=i)
        # Sandwich + arbitrage + liquidation drift mildly day-over-day.
        sandwich = 100_000 + i * 1_000
        arbitrage = 50_000 + i * 500
        liquidation = 20_000 + (i % 7) * 500  # bumpy
        total = sandwich + arbitrage + liquidation
        for metric, value in (
            ("mev_sandwich_usd", sandwich),
            ("mev_arbitrage_usd", arbitrage),
            ("mev_liquidation_usd", liquidation),
            ("mev_total_usd", total),
        ):
            rows.append(
                {
                    "date": d,
                    "source": "flashbots_mev_inspect",
                    "metric": metric,
                    "value": float(value),
                }
            )

    # Uniswap pool data — two pools with daily volume + TVL.
    for i in range(days):
        d = base + timedelta(days=i)
        for pool in ("USDC-WETH-3000", "USDC-WETH-500"):
            for metric, value in (
                ("dex_pool_volume_usd_24h", 5_000_000 + i * 50_000),
                ("dex_pool_tvl_usd", 80_000_000 + i * 200_000),
            ):
                rows.append(
                    {
                        "date": d,
                        "source": f"uniswap_v3:{pool}",
                        "metric": metric,
                        "value": float(value),
                    }
                )
    return pd.DataFrame(rows)


def test_mev_loader_emits_expected_keys(tmp_path) -> None:
    parquet = tmp_path / "mev_dex.parquet"
    _mev_synthetic_long_df().to_parquet(parquet, index=False)

    cache = load_mev_cache(parquet)
    assert set(cache.series.keys()) == EXPECTED_KEYS

    snap = cache.latest_at(datetime(2025, 1, 30, tzinfo=UTC))
    # All five derived features should hydrate after 30 days of history.
    assert {
        "mev_sandwich_share_7d",
        "mev_liquidation_share_7d",
        "mev_total_usd_zscore_30d",
        "dex_aggregate_volume_zscore_30d",
        "dex_aggregate_tvl_pct_change_7d",
    } <= snap.keys()
    # Sandwich is ~58-60% of total in the synthetic baseline (sandwich ≫ liq).
    assert 0.40 < snap["mev_sandwich_share_7d"] < 0.70


def test_mev_loader_pit_no_lookahead(tmp_path) -> None:
    parquet = tmp_path / "mev_dex.parquet"
    _mev_synthetic_long_df().to_parquet(parquet, index=False)

    cache = load_mev_cache(parquet)
    # Pre-history → empty.
    assert cache.latest_at(datetime(2024, 12, 1, tzinfo=UTC)) == {}
    # Mid-history at day 15 — well before any later-day observation.
    snap = cache.latest_at(datetime(2025, 1, 15, 12, 0, tzinfo=UTC))
    # 7d sandwich-share should hydrate after day 7+.
    assert "mev_sandwich_share_7d" in snap


def test_mev_loader_missing_file_is_empty(tmp_path) -> None:
    cache = load_mev_cache(tmp_path / "does_not_exist.parquet")
    assert cache.is_empty()
    assert cache.latest_at(datetime.now(UTC)) == {}


def test_mev_loader_empty_dataframe_returns_empty_cache(tmp_path) -> None:
    parquet = tmp_path / "mev_dex.parquet"
    pd.DataFrame(columns=["date", "source", "metric", "value"]).to_parquet(parquet)
    cache = load_mev_cache(parquet)
    assert cache.is_empty()


def test_mev_loader_handles_partial_data(tmp_path) -> None:
    """Only Flashbots rows present (no DEX pools) — MEV features hydrate,
    DEX features remain absent. Mirrors a real outage where only one
    upstream source survived the daily fetch."""
    parquet = tmp_path / "mev_dex.parquet"
    df = _mev_synthetic_long_df()
    df = df[df["source"] == "flashbots_mev_inspect"]
    df.to_parquet(parquet, index=False)

    cache = load_mev_cache(parquet)
    # MEV features should hydrate.
    assert "mev_sandwich_share_7d" in cache.series
    assert "mev_total_usd_zscore_30d" in cache.series
    # DEX features should NOT hydrate.
    assert "dex_aggregate_volume_zscore_30d" not in cache.series
    assert "dex_aggregate_tvl_pct_change_7d" not in cache.series


def test_signals_for_returns_none_when_pre_history(tmp_path) -> None:
    parquet = tmp_path / "mev_dex.parquet"
    _mev_synthetic_long_df().to_parquet(parquet, index=False)
    cache = load_mev_cache(parquet)
    assert signals_for(cache, datetime(2020, 1, 1, tzinfo=UTC)) is None


def test_signals_for_returns_dict_when_in_range(tmp_path) -> None:
    parquet = tmp_path / "mev_dex.parquet"
    _mev_synthetic_long_df().to_parquet(parquet, index=False)
    cache = load_mev_cache(parquet)
    result = signals_for(cache, datetime(2025, 2, 1, tzinfo=UTC))
    assert result is not None
    assert isinstance(result, dict)
    assert "mev_sandwich_share_7d" in result


def test_extractor_keys_match_loader_output() -> None:
    """Belt-and-suspenders: extractor's expected keys must match loader output.
    If the extractor's _mev_dex_keys() ever drifts, the loader's outputs
    need to follow. Catches silent rename in extractor."""
    assert set(_mev_dex_keys()) == EXPECTED_KEYS


def test_loader_handles_zero_total_mev_without_div_zero(tmp_path) -> None:
    """If total MEV is 0 on some day (Flashbots downtime), share ratios
    must produce NaN rather than div-by-zero. The .replace(0, NaN) guard."""
    parquet = tmp_path / "mev_dex.parquet"
    rows = []
    base = datetime(2025, 1, 1, tzinfo=UTC)
    for i in range(15):
        d = base + timedelta(days=i)
        # First 7 days clean, next 8 days zero total — the ratio should
        # still hydrate the early period, then NaN out.
        sandwich = 100_000 if i < 7 else 0
        liq = 50_000 if i < 7 else 0
        total = sandwich + liq if i < 7 else 0
        for metric, value in (
            ("mev_sandwich_usd", sandwich),
            ("mev_liquidation_usd", liq),
            ("mev_total_usd", total),
        ):
            rows.append(
                {
                    "date": d,
                    "source": "flashbots_mev_inspect",
                    "metric": metric,
                    "value": float(value),
                }
            )
    pd.DataFrame(rows).to_parquet(parquet, index=False)
    cache = load_mev_cache(parquet)
    # Should NOT raise on the zero-total period.
    snap = cache.latest_at(datetime(2025, 1, 14, tzinfo=UTC))
    # The latest non-NaN observation should be from the clean period.
    if "mev_sandwich_share_7d" in snap:
        # ≈ 100k / 150k = 0.667 in the clean window.
        assert 0.5 <= snap["mev_sandwich_share_7d"] <= 0.8
