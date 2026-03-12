"""Tests for vol arb scanner."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.vol_arb_scanner import VolArbScanner


@pytest.fixture()
def iv_cache(tmp_path: Path) -> Path:
    """Create mock IV cache with several tickers."""
    cache_dir = tmp_path / "options_iv"
    cache_dir.mkdir()

    # Ticker A: high VRP
    pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-03-05", tz="UTC"),
                "iv_atm_30d": 0.35,
                "iv_skew_25d": 0.10,
                "iv_term_slope": 0.05,
                "iv_percentile_252d": 0.85,
                "iv_realized_spread": 0.15,  # High VRP
                "pc_ratio_volume": 0.8,
                "pc_ratio_oi": 0.9,
            }
        ]
    ).to_parquet(cache_dir / "HIGH_VRP.parquet", index=False)

    # Ticker B: extreme skew
    pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-03-05", tz="UTC"),
                "iv_atm_30d": 0.25,
                "iv_skew_25d": 0.50,  # Extreme put skew
                "iv_term_slope": 0.02,
                "iv_percentile_252d": 0.50,
                "iv_realized_spread": 0.05,
                "pc_ratio_volume": 1.5,
                "pc_ratio_oi": 1.2,
            }
        ]
    ).to_parquet(cache_dir / "SKEW.parquet", index=False)

    # Ticker C: inverted term structure
    pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-03-05", tz="UTC"),
                "iv_atm_30d": 0.30,
                "iv_skew_25d": 0.08,
                "iv_term_slope": -0.20,  # Inverted
                "iv_percentile_252d": 0.70,
                "iv_realized_spread": 0.08,
                "pc_ratio_volume": 1.0,
                "pc_ratio_oi": 1.0,
            }
        ]
    ).to_parquet(cache_dir / "INVERTED.parquet", index=False)

    # Tickers D-H: normal (for z-score baseline)
    for i, name in enumerate(["NORM1", "NORM2", "NORM3", "NORM4", "NORM5"]):
        pd.DataFrame(
            [
                {
                    "date": pd.Timestamp("2026-03-05", tz="UTC"),
                    "iv_atm_30d": 0.22 + i * 0.01,
                    "iv_skew_25d": 0.05 + i * 0.01,
                    "iv_term_slope": 0.03,
                    "iv_percentile_252d": 0.40 + i * 0.05,
                    "iv_realized_spread": 0.03,
                    "pc_ratio_volume": 0.9,
                    "pc_ratio_oi": 0.95,
                }
            ]
        ).to_parquet(cache_dir / f"{name}.parquet", index=False)

    return cache_dir


class TestVolArbScanner:
    def test_empty_cache(self, tmp_path: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(tmp_path / "empty"))
        assert scanner.scan() == []

    def test_discovers_cached_tickers(self, iv_cache: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(iv_cache))
        tickers = scanner._discover_cached_tickers()
        assert len(tickers) == 8  # 3 special + 5 normal

    def test_finds_high_vrp(self, iv_cache: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(iv_cache))
        opps = scanner.scan(min_vrp=0.10)
        vrp_opps = [o for o in opps if o["signal"] == "high_vrp"]
        assert len(vrp_opps) >= 1
        tickers = [o["ticker"] for o in vrp_opps]
        assert "HIGH_VRP" in tickers

    def test_finds_skew_dislocation(self, iv_cache: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(iv_cache))
        opps = scanner.scan(min_skew_zscore=1.5)
        skew_opps = [o for o in opps if o["signal"] == "skew_dislocation"]
        assert len(skew_opps) >= 1
        tickers = [o["ticker"] for o in skew_opps]
        assert "SKEW" in tickers

    def test_finds_inverted_term(self, iv_cache: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(iv_cache))
        opps = scanner.scan()
        term_opps = [o for o in opps if o["signal"] == "inverted_term"]
        assert len(term_opps) >= 1
        tickers = [o["ticker"] for o in term_opps]
        assert "INVERTED" in tickers

    def test_sorted_by_zscore(self, iv_cache: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(iv_cache))
        opps = scanner.scan()
        if len(opps) >= 2:
            zscores = [abs(o.get("zscore", 0)) for o in opps]
            assert zscores == sorted(zscores, reverse=True)

    def test_scan_specific_tickers(self, iv_cache: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(iv_cache))
        opps = scanner.scan(tickers=["NORM1", "NORM2"])
        # Normal tickers shouldn't trigger signals with default thresholds
        vrp_opps = [o for o in opps if o["signal"] == "high_vrp"]
        assert len(vrp_opps) == 0

    def test_opportunity_dict_shape(self, iv_cache: Path) -> None:
        scanner = VolArbScanner(iv_cache_dir=str(iv_cache))
        opps = scanner.scan()
        for opp in opps:
            assert "ticker" in opp
            assert "signal" in opp
            assert "value" in opp
            assert "zscore" in opp
            assert "description" in opp
