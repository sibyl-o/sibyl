"""Unit tests for the risk-lens dashboard panel (plan increment 4).

Each section soft-fails to a status dict; here we exercise both the populated
path (via fakes) and the absent-source path (real readers against empty dirs).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from sibyl.monitoring.risk_lens_panel import (
    RiskLensPanelReader,
    _portfolio_tail,
    _reference_feature_count,
)


def _reader(tmp_path: Path) -> RiskLensPanelReader:
    return RiskLensPanelReader(tmp_path, ipc_dir=str(tmp_path / "ipc"))


# ── D4 P&L attribution ────────────────────────────────────────────


def _fake_attr() -> SimpleNamespace:
    return SimpleNamespace(
        date="2026-06-01",
        updated_at="2026-06-01T00:00:00Z",
        n_days=20,
        total_pnl_cents=12345,
        theta_pnl_cents=8000,
        delta_pnl_cents=3000,
        gamma_pnl_cents=1000,
        vega_pnl_cents=500,
        residual_cents=-155,
        cumulative_theta_cents=80000,
        cumulative_delta_cents=30000,
        cumulative_gamma_cents=10000,
        cumulative_vega_cents=5000,
    )


def test_pnl_attribution_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bridge = SimpleNamespace(read_pnl_attribution=lambda: _fake_attr())
    monkeypatch.setattr("sibyl.ipc.bridge.DXBridge", lambda *a, **k: fake_bridge)
    out = _reader(tmp_path).read_pnl_attribution()
    assert out["status"] == "ok"
    assert out["total_pnl_cents"] == 12345
    assert out["components"]["theta"] == 8000
    assert out["cumulative"]["delta"] == 30000


def test_pnl_attribution_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bridge = SimpleNamespace(read_pnl_attribution=lambda: None)
    monkeypatch.setattr("sibyl.ipc.bridge.DXBridge", lambda *a, **k: fake_bridge)
    out = _reader(tmp_path).read_pnl_attribution()
    assert out["status"] == "no_attribution"
    assert "pnl_attribution.json" in out["detail"]


# ── B2 drift de-lever armed status ────────────────────────────────


def test_drift_scale_armed_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [
        SimpleNamespace(
            domain="equities", model_id="equities_v7", path="models/equities_v7", n_features=97
        ),
        SimpleNamespace(
            domain="weather", model_id="weather_v2", path="models/weather_v2", n_features=42
        ),
    ]
    fake_registry = SimpleNamespace(list_all=lambda status=None: entries)
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **k: fake_registry)

    def fake_load(model_dir: Path):  # equities armed, weather not
        if "equities" in str(model_dir):
            # has_reference is a @property (bool); _feature_names is the count source.
            return SimpleNamespace(has_reference=True, _feature_names=[f"f{i}" for i in range(50)])
        return None

    monkeypatch.setattr("sibyl.monitoring.psi_monitor.load_psi_monitor", fake_load)
    out = _reader(tmp_path).read_drift_scale()
    assert out["status"] == "ok"
    assert out["armed_count"] == 1
    assert out["total_count"] == 2
    assert out["envelope"]["cap"] == 2.0
    eq = next(m for m in out["models"] if m["domain"] == "equities")
    assert eq["armed"] is True
    assert eq["n_reference_features"] == 50
    wx = next(m for m in out["models"] if m["domain"] == "weather")
    assert wx["armed"] is False


def test_drift_scale_registry_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("pg down")

    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", boom)
    out = _reader(tmp_path).read_drift_scale()
    assert out["status"] == "error"
    assert out["models"] == []


# ── copula tail stress ────────────────────────────────────────────


def test_copula_data_unavailable(tmp_path: Path) -> None:
    # Real EquityDataStore against an empty data dir → no basket history.
    out = _reader(tmp_path).read_copula_stress()
    assert out["status"] in ("data_unavailable", "error")
    if out["status"] == "data_unavailable":
        assert "basket" in out


def test_portfolio_tail_helper() -> None:
    # Fat losses in the tail → CVaR more negative than a mild worst-case.
    rng = np.random.default_rng(3)
    scen = [SimpleNamespace(returns=rng.normal(-0.001, 0.02, size=4)) for _ in range(1000)]
    worst, cvar = _portfolio_tail(np, scen)
    assert worst is not None and cvar is not None
    assert worst <= cvar  # worst case is at least as negative as the 5% CVaR
    assert _portfolio_tail(np, []) == (None, None)


def test_reference_feature_count() -> None:
    assert _reference_feature_count(SimpleNamespace(_reference={"a": 1, "b": 2})) == 2
    assert _reference_feature_count(SimpleNamespace(nothing=1)) is None


# ── composer ──────────────────────────────────────────────────────


def test_assemble_soft_fails_to_status(tmp_path: Path) -> None:
    # No IPC, no registry data, no price store → every section is a status dict,
    # nothing raises, and generated_at is stamped.
    payload = _reader(tmp_path).assemble().to_dict()
    assert set(payload) == {"pnl_attribution", "drift_scale", "copula_stress", "generated_at"}
    assert payload["generated_at"]
    for key in ("pnl_attribution", "drift_scale", "copula_stress"):
        assert "status" in payload[key]
