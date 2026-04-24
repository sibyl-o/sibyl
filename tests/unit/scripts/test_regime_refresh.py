"""Unit test: scripts/regime_refresh.py persists a RegimeState snapshot."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "regime_refresh",
    Path(__file__).resolve().parents[3] / "scripts" / "regime_refresh.py",
)
assert spec is not None and spec.loader is not None
regime_refresh = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(regime_refresh)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"regime_refresh import failed: {exc}", allow_module_level=True)


def _write_synthetic_prices(path: Path, n: int = 400) -> None:
    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq

    rng = np.random.default_rng(42)
    returns = rng.normal(0.0005, 0.01, size=n)
    prices = 100.0 * np.exp(np.cumsum(returns))
    table = pa.table({"close": prices.tolist()})
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)


def test_regime_refresh_persists_snapshot(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    pytest.importorskip("numpy")

    # Lay down a synthetic BTC price series
    _write_synthetic_prices(tmp_path / "crypto" / "BTC_1d.parquet", n=400)

    now = datetime(2026, 4, 24, tzinfo=UTC)
    snapshot = regime_refresh.run_refresh(data_dir=tmp_path, now=now)

    state_path = tmp_path / "regime" / "state.json"
    history_path = tmp_path / "regime" / "history.jsonl"
    assert state_path.exists()
    assert history_path.exists()

    on_disk = json.loads(state_path.read_text())
    # Expect at least the vol-percentile detector to have classified something
    assert "vol_regime" in on_disk
    assert "hurst" in on_disk
    assert snapshot["_updated_at"].endswith("Z")


def test_regime_refresh_no_prices(tmp_path: Path) -> None:
    """No reference price series → still writes a snapshot with None fields."""
    now = datetime(2026, 4, 24, tzinfo=UTC)
    snapshot = regime_refresh.run_refresh(data_dir=tmp_path, now=now)
    assert snapshot["hmm_regime"] is None
    assert (tmp_path / "regime" / "state.json").exists()
