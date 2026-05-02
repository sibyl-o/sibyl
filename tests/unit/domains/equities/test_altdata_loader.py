"""Tests for the Pillar-4 altdata loader.

Pre-2026-05-02 wiring: BLS/AIS/USPTO fetchers wrote daily parquets that
the trainer never consumed (`use_altdata_features=False` default,
no loader implementation). These tests pin three things:

1. The loader produces the exact feature keys the extractor expects.
2. PIT lookup is strictly backward — no look-ahead leakage.
3. Soft-fail: missing parquet returns an empty cache, not an exception.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from sibyl.domains.equities.altdata_loader import (
    AltdataBundle,
    load_ais_cache,
    load_bls_cache,
    load_uspto_cache,
)

# Feature keys the extractor expects — must match
# extractor._bls_employment_keys / _ais_shipping_keys / _uspto_patents_keys.
EXPECTED_BLS_KEYS = {
    "bls_jolts_quits_rate",
    "bls_jolts_openings_yoy_pct",
    "bls_ces_manufacturing_yoy_pct",
    "bls_ces_total_nonfarm_mom_pct",
    "bls_unrate_prime_age_delta",
}
EXPECTED_AIS_KEYS = {
    "ais_total_vessel_count",
    "ais_median_dwell_hours",
    "ais_avg_container_backlog_pct",
}
EXPECTED_USPTO_KEYS = {
    "uspto_total_grants_90d",
    "uspto_mean_citations",
    "uspto_median_grant_age_days",
}


# ---------- BLS ----------


def _bls_synthetic_long_df() -> pd.DataFrame:
    """24 monthly rows for each of the 5 series — enough for YoY transforms."""
    rows = []
    for series_name, base in (
        ("jolts_quits_rate_total", 2.5),
        ("jolts_openings_total", 8_000_000),
        ("ces_manufacturing_employees", 12_500),
        ("ces_total_nonfarm_employees", 158_000),
        ("lns_unemployment_rate_prime_age", 3.5),
    ):
        for i in range(24):
            month = (i % 12) + 1
            year = 2024 + (i // 12)
            rows.append(
                {
                    "date": datetime(year, month, 1, tzinfo=UTC),
                    "series_id": series_name.upper(),
                    "series_name": series_name,
                    "value": base * (1 + 0.005 * i),
                    "period": f"M{month:02d}",
                }
            )
    return pd.DataFrame(rows)


def test_bls_loader_emits_expected_keys(tmp_path) -> None:
    parquet = tmp_path / "bls_employment.parquet"
    _bls_synthetic_long_df().to_parquet(parquet, index=False)

    cache = load_bls_cache(parquet)

    # Quits-rate is raw level (always present after one month).
    # YoY/MoM/delta require multi-month history — synthetic gives 24 months.
    assert set(cache.series.keys()) == EXPECTED_BLS_KEYS
    snap = cache.latest_at(datetime(2025, 12, 1, tzinfo=UTC))
    assert "bls_jolts_quits_rate" in snap
    # YoY pct should be small but non-trivial given 0.5% monthly drift × 12.
    assert snap["bls_jolts_openings_yoy_pct"] > 0


def test_bls_loader_pit_no_lookahead(tmp_path) -> None:
    parquet = tmp_path / "bls_employment.parquet"
    _bls_synthetic_long_df().to_parquet(parquet, index=False)

    cache = load_bls_cache(parquet)

    # PIT = 2024-06-01 must NOT see 2025 rows. Quits rate at month 6 is
    # base * (1 + 0.005 * 5) = 2.5 * 1.025 = 2.5625.
    snap = cache.latest_at(datetime(2024, 6, 15, tzinfo=UTC))
    assert "bls_jolts_quits_rate" in snap
    quits = snap["bls_jolts_quits_rate"]
    # The base-and-drift model puts 2024-06 at row index 5 (June = 6th month);
    # tolerate either 5 or 6 depending on how monthly indices align.
    assert 2.55 <= quits <= 2.59


def test_bls_loader_missing_file_is_empty(tmp_path) -> None:
    cache = load_bls_cache(tmp_path / "does_not_exist.parquet")
    assert cache.is_empty()
    assert cache.latest_at(datetime.now(UTC)) == {}


# ---------- AIS ----------


def _ais_synthetic_long_df() -> pd.DataFrame:
    rows = []
    for day in range(10):
        date = datetime(2025, 1, 1 + day, tzinfo=UTC)
        for port in ("USLAX", "USLGB", "USNYC"):
            for metric, value in (
                ("vessel_count", 25 + day),
                ("dwell_hours", 18.0 + 0.1 * day),
                ("container_backlog_pct", 12.0 + 0.5 * day),
            ):
                rows.append(
                    {
                        "date": date,
                        "port": port,
                        "metric": metric,
                        "value": value,
                        "source": "datalastic",
                    }
                )
    return pd.DataFrame(rows)


def test_ais_loader_aggregates_across_ports(tmp_path) -> None:
    parquet = tmp_path / "ais_shipping.parquet"
    _ais_synthetic_long_df().to_parquet(parquet, index=False)

    cache = load_ais_cache(parquet)
    assert set(cache.series.keys()) == EXPECTED_AIS_KEYS

    snap = cache.latest_at(datetime(2025, 1, 5, tzinfo=UTC))
    # Day 5 → vessel_count = 29 per port × 3 ports = 87.
    assert snap["ais_total_vessel_count"] == pytest.approx(87.0)


def test_ais_loader_pit_strictly_backward(tmp_path) -> None:
    parquet = tmp_path / "ais_shipping.parquet"
    _ais_synthetic_long_df().to_parquet(parquet, index=False)

    cache = load_ais_cache(parquet)
    # On 2025-01-05 we should see the day-5 snapshot, NOT day 9 (which exists).
    snap = cache.latest_at(datetime(2025, 1, 5, 12, 0, tzinfo=UTC))
    assert snap["ais_total_vessel_count"] == pytest.approx(87.0)
    # Pre-history → empty.
    assert cache.latest_at(datetime(2024, 12, 31, tzinfo=UTC)) == {}


# ---------- USPTO ----------


def _uspto_synthetic_df() -> pd.DataFrame:
    rows = []
    for day in range(8):
        rows.append(
            {
                "date": datetime(2025, 2, 1 + day, tzinfo=UTC),
                "total_grants_90d": 1500 + 10 * day,
                "mean_citations": 4.2 + 0.05 * day,
                "median_grant_age_days": 730 + day,
            }
        )
    return pd.DataFrame(rows)


def test_uspto_loader_keys_match_extractor(tmp_path) -> None:
    parquet = tmp_path / "uspto_patents.parquet"
    _uspto_synthetic_df().to_parquet(parquet, index=False)

    cache = load_uspto_cache(parquet)
    assert set(cache.series.keys()) == EXPECTED_USPTO_KEYS
    snap = cache.latest_at(datetime(2025, 2, 5, tzinfo=UTC))
    # Day 5 (index 4): 1500 + 40 = 1540
    assert snap["uspto_total_grants_90d"] == pytest.approx(1540.0)


# ---------- Bundle ----------


def test_bundle_signals_for_returns_three_dicts(tmp_path) -> None:
    _bls_synthetic_long_df().to_parquet(tmp_path / "bls_employment.parquet", index=False)
    _ais_synthetic_long_df().to_parquet(tmp_path / "ais_shipping.parquet", index=False)
    _uspto_synthetic_df().to_parquet(tmp_path / "uspto_patents.parquet", index=False)

    bundle = AltdataBundle.from_root(tmp_path)
    assert not bundle.is_empty()

    bls, ais, uspto = bundle.signals_for(datetime(2025, 2, 5, tzinfo=UTC))
    assert bls is not None and "bls_jolts_quits_rate" in bls
    assert ais is not None and "ais_total_vessel_count" in ais
    assert uspto is not None and "uspto_total_grants_90d" in uspto


def test_bundle_pre_history_returns_none(tmp_path) -> None:
    _bls_synthetic_long_df().to_parquet(tmp_path / "bls_employment.parquet", index=False)
    _ais_synthetic_long_df().to_parquet(tmp_path / "ais_shipping.parquet", index=False)
    _uspto_synthetic_df().to_parquet(tmp_path / "uspto_patents.parquet", index=False)

    bundle = AltdataBundle.from_root(tmp_path)
    bls, ais, uspto = bundle.signals_for(datetime(2020, 1, 1, tzinfo=UTC))
    assert bls is None and ais is None and uspto is None


def test_empty_bundle_when_no_files(tmp_path) -> None:
    bundle = AltdataBundle.from_root(tmp_path)
    assert bundle.is_empty()
    bls, ais, uspto = bundle.signals_for(datetime.now(UTC))
    assert bls is None and ais is None and uspto is None


def test_extractor_keys_match_loader_output() -> None:
    """Belt-and-suspenders: if the extractor's expected keys ever drift,
    the loader's outputs need to follow. This test catches silent
    rename-in-extractor that would leave loader values orphaned."""
    from sibyl.domains.equities.extractor import (
        _ais_shipping_keys,
        _bls_employment_keys,
        _uspto_patents_keys,
    )

    assert set(_bls_employment_keys()) == EXPECTED_BLS_KEYS
    assert set(_ais_shipping_keys()) == EXPECTED_AIS_KEYS
    assert set(_uspto_patents_keys()) == EXPECTED_USPTO_KEYS
