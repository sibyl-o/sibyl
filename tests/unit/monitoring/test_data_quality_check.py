"""Tests for the data-quality scan (scripts/data_quality_check.py)."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))

import data_quality_check as Q  # noqa: E402


def _write_pq(path: Path, *, n: int, nan_frac: float = 0.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=n, freq="D"),
            "close": np.arange(n, dtype=float),
            "volume": np.arange(n, dtype=float),
        }
    )
    if nan_frac > 0:
        k = int(n * nan_frac)
        df.loc[: k - 1, "close"] = np.nan
        df.loc[: k - 1, "volume"] = np.nan
    df.to_parquet(path)


def _store(tmp_path: Path, *, healthy: int, near_empty: int = 0, nan_heavy: int = 0) -> Path:
    d = tmp_path / "data" / "equities" / "prices"
    for i in range(healthy):
        _write_pq(d / f"OK{i}.parquet", n=200)
    for i in range(near_empty):
        _write_pq(d / f"EMPTY{i}.parquet", n=10)  # < min_rows(60) → unhealthy
    for i in range(nan_heavy):
        _write_pq(d / f"NAN{i}.parquet", n=200, nan_frac=0.8)  # > nan_ratio(0.30) → unhealthy
    return d


def test_single_bad_ticker_is_not_systemic(tmp_path: Path) -> None:
    _store(tmp_path, healthy=19, near_empty=1)  # 1/20 = 5%, NOT > 5%
    reports = Q.scan_stores([("data/equities/prices", "1d")], root=tmp_path)
    assert len(reports) == 20
    v = Q.systemic_verdict(reports, max_unhealthy_frac=0.05)
    assert v.unhealthy == 1
    assert not v.is_systemic  # one sparse/delisted ticker never trips the alarm


def test_broken_fetcher_is_systemic(tmp_path: Path) -> None:
    _store(tmp_path, healthy=17, near_empty=3)  # 3/20 = 15% > 5%
    reports = Q.scan_stores([("data/equities/prices", "1d")], root=tmp_path)
    v = Q.systemic_verdict(reports, max_unhealthy_frac=0.05)
    assert v.unhealthy == 3 and v.is_systemic
    assert any("EMPTY" in w for w in v.worst)


def test_nan_heavy_columns_flagged(tmp_path: Path) -> None:
    _store(tmp_path, healthy=10, nan_heavy=5)  # 5/15 = 33% > 5%
    reports = Q.scan_stores([("data/equities/prices", "1d")], root=tmp_path)
    v = Q.systemic_verdict(reports, max_unhealthy_frac=0.05)
    assert v.is_systemic and v.unhealthy == 5


def test_missing_store_skipped(tmp_path: Path) -> None:
    assert Q.scan_stores([("data/nope", "1d")], root=tmp_path) == []


def test_empty_scan_not_systemic() -> None:
    v = Q.systemic_verdict([], max_unhealthy_frac=0.05)
    assert v.total == 0 and not v.is_systemic  # a dead feed is freshness's job, not this


def test_run_once_returns_exit_code(tmp_path: Path) -> None:
    _store(tmp_path, healthy=17, near_empty=3)
    # patch DEFAULT root by passing stores rooted in tmp via scan; run_once uses PROJECT_ROOT,
    # so assert the verdict logic directly drives the exit semantics instead.
    reports = Q.scan_stores([("data/equities/prices", "1d")], root=tmp_path)
    v = Q.systemic_verdict(reports, max_unhealthy_frac=0.05)
    assert v.is_systemic  # → run_once would return 1


def test_run_once_halts_on_systemic_degradation() -> None:
    bad = Q.QualityReport(
        source="x.parquet",
        checked_at=0.0,
        staleness_hours=0.0,
        completeness=1.0,
        nan_ratio=0.8,
        anomaly_count=0,
        row_count=200,
        is_healthy=False,
        issues=("nan_ratio",),
    )
    with (
        patch.object(Q, "scan_stores", return_value=[bad]),
        patch("sibyl.monitoring.strategy_kill_switch.halt_file") as halt_file,
        patch("sibyl.monitoring.strategy_kill_switch.clear_halt") as clear_halt,
    ):
        rc = Q.run_once(stores=[("data/equities/prices", "1d")], max_unhealthy_frac=0.05)
    assert rc == 1
    halt_file.assert_called_once()
    clear_halt.assert_not_called()


def test_run_once_clears_halt_when_recovered() -> None:
    good = Q.QualityReport(
        source="x.parquet",
        checked_at=0.0,
        staleness_hours=0.0,
        completeness=1.0,
        nan_ratio=0.0,
        anomaly_count=0,
        row_count=200,
        is_healthy=True,
        issues=(),
    )
    with (
        patch.object(Q, "scan_stores", return_value=[good]),
        patch("sibyl.monitoring.strategy_kill_switch.halt_file") as halt_file,
        patch("sibyl.monitoring.strategy_kill_switch.clear_halt") as clear_halt,
    ):
        rc = Q.run_once(stores=[("data/equities/prices", "1d")], max_unhealthy_frac=0.05)
    assert rc == 0
    clear_halt.assert_called_once()
    halt_file.assert_not_called()
