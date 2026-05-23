"""Tests for scripts/realized_tail_service.py (O4 / Bates stress_headroom)."""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "realized_tail_service.py"


@pytest.fixture(scope="module")
def rts_module():
    """Load the script as a module so the tests can reach its functions
    without changing sys.path globally."""
    spec = importlib.util.spec_from_file_location("realized_tail_service", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── _quantile (numpy-linear semantics) ──────────────────────────────────


def test_quantile_matches_numpy_linear(rts_module) -> None:
    """Quantile must agree with numpy's default linear interpolation so
    OCaml-side comparisons against numpy-derived baselines line up."""
    np = pytest.importorskip("numpy")
    xs = sorted([0.1, -0.3, 0.0, 0.5, -1.2, 0.8, -0.05, 0.2, -0.4, 0.0])
    for q in (0.025, 0.05, 0.1, 0.5, 0.95):
        assert rts_module._quantile(xs, q) == pytest.approx(np.quantile(xs, q), rel=1e-9)


def test_quantile_single_element(rts_module) -> None:
    assert rts_module._quantile([0.5], 0.025) == 0.5


def test_quantile_empty_is_nan(rts_module) -> None:
    assert math.isnan(rts_module._quantile([], 0.025))


# ── compute_realized_tail ───────────────────────────────────────────────


def test_compute_returns_none_when_series_too_short(rts_module) -> None:
    # 50 closes, window=252 → need 253 prices → None
    closes = [100.0 + i for i in range(50)]
    assert rts_module.compute_realized_tail(closes, window_days=252) is None


def test_compute_returns_none_on_nonpositive_price(rts_module) -> None:
    """Zero price inside the tail window must abort (avoid log(0))."""
    closes = [100.0] * 100
    closes[-10] = 0.0  # inside the last 51 prices (window_days=50)
    assert rts_module.compute_realized_tail(closes, window_days=50) is None


def test_compute_returns_none_when_too_few_returns(rts_module) -> None:
    """Even with enough closes for the window, refuse to estimate a 2.5%
    quantile from fewer than 40 returns — below that the empirical
    quantile is just the minimum and noise-dominated."""
    closes = [100.0 + i for i in range(30)]
    # window=29 → 29 returns < 40 floor
    assert rts_module.compute_realized_tail(closes, window_days=29) is None


def test_compute_flat_series_has_zero_tails(rts_module) -> None:
    closes = [100.0] * 60
    rt = rts_module.compute_realized_tail(closes, window_days=50)
    assert rt is not None
    assert rt["realized_tail_q025_1d"] == 0.0
    assert rt["realized_tail_q050_1d"] == 0.0
    assert rt["n_observations"] == 50


def test_compute_left_tail_is_negative_for_volatile_series(rts_module) -> None:
    """A series with realistic up/down volatility must have a negative
    2.5th-percentile log return."""
    import random

    rng = random.Random(42)
    closes = [100.0]
    for _ in range(80):
        closes.append(closes[-1] * math.exp(rng.gauss(0.0, 0.02)))
    rt = rts_module.compute_realized_tail(closes, window_days=80)
    assert rt is not None
    # 2.5th percentile of N(0, 0.02) is ≈ -0.0392; with n=80 the sample
    # estimate sits in [-0.06, -0.015] across seeds. Use a generous bound
    # for stability.
    assert -0.10 < rt["realized_tail_q025_1d"] < 0.0
    # 5th percentile must be greater than 2.5th (i.e. less negative).
    assert rt["realized_tail_q050_1d"] >= rt["realized_tail_q025_1d"]


def test_compute_n_observations_matches_window(rts_module) -> None:
    closes = [100.0 + ((-1) ** i) * 0.1 for i in range(101)]
    rt = rts_module.compute_realized_tail(closes, window_days=100)
    assert rt is not None
    assert rt["n_observations"] == 100


# ── build_payload / atomic_write end-to-end ─────────────────────────────


def test_build_payload_skips_missing_ticker(rts_module, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(rts_module, "PRICES_DIR", tmp_path / "prices")
    payload = rts_module.build_payload(["NONEXISTENT"], window_days=50)
    assert payload["scores"] == {}
    assert payload["source"] == "realized_tail"
    assert payload["window_days"] == 50
    assert payload["horizon_days"] == 1
    assert "as_of" in payload


def test_build_payload_writes_score_when_parquet_present(rts_module, monkeypatch, tmp_path) -> None:
    """End-to-end: parquet → score → payload schema matches OCaml expectation."""
    pd = pytest.importorskip("pandas")

    prices_dir = tmp_path / "prices"
    prices_dir.mkdir()
    # 100 days of mildly volatile prices
    import random

    rng = random.Random(7)
    closes = [100.0]
    for _ in range(99):
        closes.append(closes[-1] * math.exp(rng.gauss(0.0, 0.015)))
    df = pd.DataFrame({"date": list(range(100)), "close": closes})
    df.to_parquet(prices_dir / "FAKE.parquet")
    monkeypatch.setattr(rts_module, "PRICES_DIR", prices_dir)

    payload = rts_module.build_payload(["FAKE"], window_days=80)
    assert "FAKE" in payload["scores"]
    score = payload["scores"]["FAKE"]
    assert score["n_observations"] == 80
    assert score["realized_tail_q025_1d"] < 0
    assert score["realized_tail_q050_1d"] < 0
    assert score["realized_tail_q050_1d"] >= score["realized_tail_q025_1d"]

    # Round-trip through atomic_write → readable JSON with the expected
    # top-level keys the OCaml side expects.
    out = tmp_path / "realized_tail.json"
    rts_module._atomic_write(out, payload)
    loaded = json.loads(out.read_text())
    assert set(loaded.keys()) == {"as_of", "source", "window_days", "horizon_days", "scores"}
    assert loaded["scores"]["FAKE"]["realized_tail_q025_1d"] == pytest.approx(
        score["realized_tail_q025_1d"]
    )
