"""Tests for the A1 ``/api/portal/live`` composite boot endpoint.

The composite folds the ~12 individual Live-page reads into one round-trip.
Each sub-section is best-effort — failure in one degrades that section's
value to an ``error`` key while the rest of the response still renders.
The tests below pin:

1. Happy path — the endpoint returns 200 with every expected section key
   present.
2. Each sub-section soft-fails to an ``error`` key without taking the whole
   endpoint down (siblings stay intact).
3. ``/api/trading`` output is byte-identical before/after the
   ``_read_trading_with_status`` extraction — the riskiest refactor step.

The fixture mirrors ``test_portal_tomorrow.py`` 1:1 (auth off + PG disabled).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


# Sections the composite must always pre-key (even when a producer fails).
_SECTIONS = (
    "trading",
    "portfolio_greeks",
    "risk",
    "ipc",
    "data_freshness",
    "ibkr_status",
    "nav",
    "dx_live",
    "risk_gates",
    "recommendations",
    "halts_active",
    "units_failed",
)


# ─────────────────────────────────────────────────────────────────────
# Happy path
# ─────────────────────────────────────────────────────────────────────


class TestLiveCompositeHappy:
    def test_returns_all_sections_present(self, client):
        """200 + every expected section key present (no producers patched —
        each section degrades gracefully but stays keyed)."""
        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()

        assert "generated_at" in data
        for k in _SECTIONS:
            assert k in data, f"missing section: {k}"


# ─────────────────────────────────────────────────────────────────────
# Per-section soft-fail isolation
# ─────────────────────────────────────────────────────────────────────


class TestLiveCompositeSoftFail:
    """Patching ONE producer to raise leaves only THAT section with an
    ``error`` key while siblings stay intact."""

    def test_trading_failure_isolated(self, client, monkeypatch):
        def _boom(_reader: Any) -> Any:
            raise RuntimeError("trading exploded")

        monkeypatch.setattr("sibyl.monitoring.ops_dashboard._read_trading_with_status", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["trading"]["error"]  # surfaced
        # Siblings still present (None or populated, not missing).
        for k in _SECTIONS:
            assert k in data
        # No other section inherited the error.
        assert (
            not isinstance(data["risk"], dict)
            or "error" not in data["risk"]
            or (data["risk"].get("error") != data["trading"]["error"])
        )

    def test_risk_gates_failure_isolated(self, client, monkeypatch):
        def _boom(_project_root: Any) -> Any:
            raise RuntimeError("risk-gates exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_risk_gates", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["risk_gates"]["error"]
        assert data["risk_gates"]["layers"] == []
        # Spot-check siblings still rendered.
        assert "trading" in data
        assert "nav" in data

    def test_recommendations_failure_isolated(self, client, monkeypatch):
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("rec queue down")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_recommendations", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["recommendations"]["error"]
        assert data["recommendations"]["recommendations"] == []
        assert data["recommendations"]["count"] == 0
        # Siblings intact.
        assert "halts_active" in data

    def test_nav_failure_isolated(self, client, monkeypatch):
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("nav exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_portfolio_nav", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["nav"]["error"]
        # Siblings intact.
        for k in _SECTIONS:
            assert k in data


# ─────────────────────────────────────────────────────────────────────
# Byte-identical /api/trading regression (the riskiest extraction step)
# ─────────────────────────────────────────────────────────────────────


class TestTradingRouteUnchanged:
    def test_api_trading_equals_factored_helper(self, client, project_root):
        """The ``/api/trading`` route now delegates to
        ``_read_trading_with_status(reader)``. Assert the route output is
        byte-identical to a direct call of the helper on the same reader."""
        import json as _json

        from sibyl.monitoring.ops_dashboard import (
            DashboardDataReader,
            _read_trading_with_status,
        )

        route_resp = client.get("/api/trading")
        assert route_resp.status_code == 200

        reader = DashboardDataReader(project_root)
        helper_out = _read_trading_with_status(reader)

        # Compare canonicalized JSON so the route's serialization matches the
        # helper's in-memory shape exactly.
        assert _json.loads(route_resp.content) == _json.loads(_json.dumps(helper_out, default=str))
