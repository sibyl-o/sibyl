"""Tests for the parquet-backed continuous-series fetcher (ADR-003 Phase 1)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from sibyl.markets.continuous_series import ContinuousPoint
from sibyl.trading.futures.parquet_series_fetcher import build_parquet_series_fetcher


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


def test_missing_parquet_returns_none(tmp_path: Path) -> None:
    fetcher = build_parquet_series_fetcher(tmp_path)
    assert fetcher("ES") is None


def test_reads_continuous_points(tmp_path: Path) -> None:
    _write(
        tmp_path / "ES_continuous.parquet",
        [
            {
                "observation_date": date(2026, 1, 5),
                "adjusted_settle_cents": 480000,
                "raw_settle_cents": 480500,
                "front_month": "H26",
            },
            {
                "observation_date": date(2026, 1, 6),
                "adjusted_settle_cents": 481200,
                "raw_settle_cents": 481700,
                "front_month": "H26",
            },
        ],
    )

    fetcher = build_parquet_series_fetcher(tmp_path)
    points = fetcher("ES")

    assert points is not None
    assert len(points) == 2
    assert all(isinstance(p, ContinuousPoint) for p in points)
    assert points[0].observation_date == date(2026, 1, 5)
    assert points[0].adjusted_settle_cents == 480000
    assert points[1].front_month == "H26"


def test_sorts_by_date_ascending(tmp_path: Path) -> None:
    """TSMOM expects date-ascending order; fetcher normalises regardless of
    on-disk ordering."""
    _write(
        tmp_path / "ZN_continuous.parquet",
        [
            {
                "observation_date": date(2026, 2, 1),
                "adjusted_settle_cents": 110000,
                "raw_settle_cents": 110000,
                "front_month": "H26",
            },
            {
                "observation_date": date(2026, 1, 15),
                "adjusted_settle_cents": 109500,
                "raw_settle_cents": 109500,
                "front_month": "H26",
            },
        ],
    )

    points = build_parquet_series_fetcher(tmp_path)("ZN")
    assert points is not None
    assert [p.observation_date for p in points] == [date(2026, 1, 15), date(2026, 2, 1)]


def test_raw_settle_defaults_to_adjusted_when_missing(tmp_path: Path) -> None:
    _write(
        tmp_path / "VX_continuous.parquet",
        [
            {
                "observation_date": date(2026, 1, 1),
                "adjusted_settle_cents": 1800,
                "front_month": "G26",
            },
        ],
    )
    points = build_parquet_series_fetcher(tmp_path)("VX")
    assert points is not None
    assert points[0].raw_settle_cents == 1800
