"""Tests for scripts/realized_variance_service.py (O3 / task #32)."""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "realized_variance_service.py"


@pytest.fixture(scope="module")
def rvs_module():
    """Load the script as a module so the tests can reach its functions
    without changing sys.path globally."""
    spec = importlib.util.spec_from_file_location("realized_variance_service", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── compute_realized_variance ───────────────────────────────────────────


def test_compute_returns_none_when_series_too_short(rvs_module) -> None:
    # 10 closes, window=30 → need 31 prices → None
    assert (
        rvs_module.compute_realized_variance([100.0 + i for i in range(10)], window_days=30) is None
    )


def test_compute_returns_none_on_nonpositive_price(rvs_module) -> None:
    closes = [100.0] * 31
    closes[5] = 0.0
    assert rvs_module.compute_realized_variance(closes, window_days=30) is None


def test_compute_flat_series_has_zero_variance(rvs_module) -> None:
    closes = [100.0] * 31
    rv = rvs_module.compute_realized_variance(closes, window_days=30)
    assert rv is not None
    assert rv["realized_variance_30d_ann"] == 0.0
    assert rv["realized_vol_30d_ann"] == 0.0
    assert rv["n_observations"] == 30


def test_compute_known_drift_series(rvs_module) -> None:
    """Geometric drift of constant log-return = sigma=0 / mean!=0 → variance 0."""
    closes = [100.0 * (1.001) ** i for i in range(31)]
    rv = rvs_module.compute_realized_variance(closes, window_days=30)
    assert rv is not None
    # Each log-return equals ln(1.001) exactly → zero variance
    assert math.isclose(rv["realized_variance_30d_ann"], 0.0, abs_tol=1e-15)
    assert rv["n_observations"] == 30


def test_compute_alternating_series_has_positive_variance(rvs_module) -> None:
    """Up-down-up-down pattern produces measurable variance."""
    closes = [100.0, 101.0] * 16  # 32 prices alternating
    rv = rvs_module.compute_realized_variance(closes, window_days=30)
    assert rv is not None
    # Annualized variance must be positive; vol = sqrt(var) consistent.
    assert rv["realized_variance_30d_ann"] > 0
    assert math.isclose(
        rv["realized_vol_30d_ann"] ** 2,
        rv["realized_variance_30d_ann"],
        rel_tol=1e-9,
    )


# ── build_payload / atomic_write end-to-end ─────────────────────────────


def test_build_payload_skips_missing_ticker(rvs_module, monkeypatch, tmp_path) -> None:
    """A ticker without a parquet file is silently skipped, not crashed on."""
    monkeypatch.setattr(rvs_module, "PRICES_DIR", tmp_path / "prices")
    payload = rvs_module.build_payload(["NONEXISTENT"], window_days=30)
    assert payload["scores"] == {}
    assert payload["source"] == "realized_variance"
    assert payload["window_days"] == 30
    assert "as_of" in payload


def test_build_payload_writes_score_when_parquet_present(rvs_module, monkeypatch, tmp_path) -> None:
    """End-to-end: parquet → score → payload schema matches OCaml expectation."""
    pd = pytest.importorskip("pandas")

    prices_dir = tmp_path / "prices"
    prices_dir.mkdir()
    # 60 days of slowly-drifting prices
    closes = [100.0 + 0.5 * i + ((-1) ** i) * 0.2 for i in range(60)]
    df = pd.DataFrame({"date": list(range(60)), "close": closes})
    df.to_parquet(prices_dir / "FAKE.parquet")
    monkeypatch.setattr(rvs_module, "PRICES_DIR", prices_dir)

    payload = rvs_module.build_payload(["FAKE"], window_days=30)
    assert "FAKE" in payload["scores"]
    score = payload["scores"]["FAKE"]
    assert score["n_observations"] == 30
    assert score["realized_variance_30d_ann"] >= 0
    assert score["realized_vol_30d_ann"] >= 0

    # Round-trip through atomic_write → readable JSON with the expected
    # top-level keys the OCaml side expects.
    out = tmp_path / "realized_variance.json"
    rvs_module._atomic_write(out, payload)
    loaded = json.loads(out.read_text())
    assert set(loaded.keys()) == {"as_of", "source", "window_days", "scores"}
    assert loaded["scores"]["FAKE"]["realized_vol_30d_ann"] == pytest.approx(
        score["realized_vol_30d_ann"]
    )
