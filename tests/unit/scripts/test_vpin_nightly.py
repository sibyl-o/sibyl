"""Unit test: scripts/vpin_nightly.py produces rolling.jsonl rows."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

# Skip if pyarrow unavailable (runner requires it for parquet reads)
pytest.importorskip("pyarrow")

spec = importlib.util.spec_from_file_location(
    "vpin_nightly",
    Path(__file__).resolve().parents[3] / "scripts" / "vpin_nightly.py",
)
assert spec is not None and spec.loader is not None
vpin_nightly = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(vpin_nightly)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"vpin_nightly import failed: {exc}", allow_module_level=True)


def _write_synthetic_parquet(path: Path, n_ticks: int = 2000) -> None:
    """Write a minimal parquet that vpin_nightly can classify as ticks."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    prices = [50 + (i % 5) for i in range(n_ticks)]
    volumes = [5 for _ in range(n_ticks)]
    sides = ["buy" if i % 3 else "sell" for i in range(n_ticks)]
    table = pa.table({"price": prices, "volume": volumes, "side": sides})
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)


def test_vpin_nightly_writes_rolling_jsonl(tmp_path: Path) -> None:
    venue_dir = tmp_path / "lob" / "kalshi"
    _write_synthetic_parquet(venue_dir / "2026-04-24.parquet", n_ticks=5000)

    summaries = vpin_nightly.run_nightly(data_dir=tmp_path, now=datetime.now(UTC))
    assert len(summaries) == 1
    s = summaries[0]
    assert s["venue"] == "kalshi"
    assert "mean_vpin" in s
    assert "max_vpin" in s
    assert "toxic_windows_count" in s
    assert s["n_ticks"] > 0

    rolling = tmp_path / "vpin_nightly" / "rolling.jsonl"
    assert rolling.exists()
    lines = rolling.read_text().strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["venue"] == "kalshi"
    assert "date" in row


def test_vpin_nightly_no_venues(tmp_path: Path) -> None:
    """No LOB dir → no rows written, no error."""
    summaries = vpin_nightly.run_nightly(data_dir=tmp_path, now=datetime.now(UTC))
    assert summaries == []
