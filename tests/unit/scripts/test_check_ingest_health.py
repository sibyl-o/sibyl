"""Tests for the ingest health audit (#68)."""

from __future__ import annotations

import importlib.util
import os
import sys
import time
from pathlib import Path

import pandas as pd
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_ingest_health.py"


@pytest.fixture(scope="module")
def ingest_health():
    spec = importlib.util.spec_from_file_location("check_ingest_health", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_ingest_health"] = module
    spec.loader.exec_module(module)
    return module


def _write_parquet(path: Path, df: pd.DataFrame, age_days: float = 0.0) -> None:
    """Write a parquet, optionally backdate its mtime to age it.

    Tests use this to simulate the stale-parquet scenario (a fetcher
    fix landed N days ago but the parquet predates the fix).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)
    if age_days > 0:
        backdate = time.time() - age_days * 86400.0
        os.utime(path, (backdate, backdate))


class TestEnumerateSources:
    def test_per_ticker_layout(self, ingest_health, tmp_path: Path):
        # equities pattern: data/<domain>/<source>/<ticker>.parquet
        dom = tmp_path / "data" / "equities"
        _write_parquet(dom / "fmp_value" / "AAPL.parquet", pd.DataFrame({"x": [1.0]}))
        _write_parquet(dom / "fmp_value" / "MSFT.parquet", pd.DataFrame({"x": [2.0]}))
        _write_parquet(dom / "prices" / "AAPL.parquet", pd.DataFrame({"close": [100.0]}))
        sources = ingest_health._enumerate_sources(dom)
        assert set(sources.keys()) == {"fmp_value", "prices"}
        assert len(sources["fmp_value"]) == 2
        assert len(sources["prices"]) == 1

    def test_flat_layout(self, ingest_health, tmp_path: Path):
        # Some sources write a single flat parquet (e.g. ff5_mom_daily).
        dom = tmp_path / "data" / "equities"
        _write_parquet(dom / "ff5_mom_daily.parquet", pd.DataFrame({"r": [0.01]}))
        sources = ingest_health._enumerate_sources(dom)
        assert "ff5_mom_daily" in sources
        assert len(sources["ff5_mom_daily"]) == 1

    def test_empty_dir_returns_empty(self, ingest_health, tmp_path: Path):
        assert ingest_health._enumerate_sources(tmp_path / "missing") == {}


class TestSampleNanRate:
    def test_reads_nan_rate_per_column(self, ingest_health, tmp_path: Path):
        # NaN in 2 of 4 rows = 0.5 rate
        df = pd.DataFrame({"col_a": [1.0, 2.0, 3.0, 4.0], "col_b": [1.0, None, 3.0, None]})
        path = tmp_path / "t.parquet"
        df.to_parquet(path)
        rates = ingest_health._sample_nan_rate(path)
        assert rates["col_a"] == 0.0
        assert rates["col_b"] == 0.5


class TestSummarize:
    def test_flags_stale_when_oldest_exceeds_threshold(self, ingest_health, tmp_path: Path):
        # Simulates the #304-class regression: one parquet is 30 days old
        # (predates a hypothetical fetcher fix), another is fresh today.
        # The summary's `stale` flag fires because oldest > threshold.
        dom = tmp_path / "data" / "equities"
        _write_parquet(
            dom / "fmp_value" / "OLD.parquet",
            pd.DataFrame({"fmp_roe_ttm": [None] * 5}),  # 100% NaN
            age_days=30.0,
        )
        _write_parquet(
            dom / "fmp_value" / "NEW.parquet",
            pd.DataFrame({"fmp_roe_ttm": [0.15] * 5}),
            age_days=0.5,
        )
        sources = ingest_health._enumerate_sources(dom)
        summary = ingest_health._summarize_source(
            "fmp_value",
            sources["fmp_value"],
            stale_days=14.0,
            now_ts=time.time(),
        )
        assert summary["n_files"] == 2
        assert summary["oldest_age_d"] >= 29.0
        assert summary["stale"] is True  # oldest 30d > 14d threshold
        assert 0.0 < summary["stale_fraction"] <= 1.0
        # Newest file used for NaN sampling → AAPL has clean values, so
        # nothing should land in high_nan_cols (NaN rate=0).
        assert summary["sample_high_nan"] == []

    def test_fresh_source_not_stale(self, ingest_health, tmp_path: Path):
        dom = tmp_path / "data" / "equities"
        _write_parquet(dom / "prices" / "AAPL.parquet", pd.DataFrame({"c": [100.0]}))
        sources = ingest_health._enumerate_sources(dom)
        summary = ingest_health._summarize_source(
            "prices",
            sources["prices"],
            stale_days=14.0,
            now_ts=time.time(),
        )
        assert summary["stale"] is False
        assert summary["oldest_age_d"] < 1.0

    def test_high_nan_columns_surfaced(self, ingest_health, tmp_path: Path):
        # The scenario this test guards is exactly the #304 outcome —
        # the SAMPLE file (newest) shows 100% NaN for fmp_roe_ttm. The
        # audit must surface this in sample_high_nan so the operator
        # can see "even your newest parquet has this column at NaN" and
        # know it's a fetcher bug, not just a stale-parquet issue.
        dom = tmp_path / "data" / "equities"
        df = pd.DataFrame(
            {
                "fmp_roe_ttm": [None] * 10,  # 100% NaN — the #304 symptom
                "fmp_dcf_score": [3.0] * 10,  # healthy
            }
        )
        _write_parquet(dom / "fmp_value" / "AAPL.parquet", df)
        sources = ingest_health._enumerate_sources(dom)
        summary = ingest_health._summarize_source(
            "fmp_value",
            sources["fmp_value"],
            stale_days=14.0,
            now_ts=time.time(),
        )
        high_nan = {h["col"]: h["nan_rate"] for h in summary["sample_high_nan"]}
        assert "fmp_roe_ttm" in high_nan
        assert high_nan["fmp_roe_ttm"] == 1.0
        assert "fmp_dcf_score" not in high_nan  # 0% NaN, under the 0.5 threshold


class TestAudit:
    def test_full_pipeline(self, ingest_health, tmp_path: Path):
        """End-to-end: tmp dir + two sources + audit() returns the
        expected nested dict shape. Locks the report schema so
        downstream consumers (CI gate, /tomorrow card) can rely on it.
        """
        dom = tmp_path / "data" / "equities"
        _write_parquet(dom / "prices" / "AAPL.parquet", pd.DataFrame({"c": [100.0]}))
        _write_parquet(
            dom / "fmp_value" / "AAPL.parquet",
            pd.DataFrame({"fmp_roe_ttm": [None]}),
            age_days=30.0,
        )

        report = ingest_health.audit(
            domains=["equities"],
            stale_days=14.0,
            project_root=tmp_path,
        )
        assert set(report.keys()) == {"generated_at", "stale_days_threshold", "domains"}
        assert report["stale_days_threshold"] == 14.0
        eq = report["domains"]["equities"]
        assert set(eq.keys()) == {"prices", "fmp_value"}
        assert eq["fmp_value"]["stale"] is True
        assert eq["prices"]["stale"] is False
