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

from ._book_registry import seed_registry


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
    # The units section runs systemctl, which this fixture has none of: a full, clean scan
    # here (an unread scope is that section's own error, pinned in test_failed_unit_scan).
    from sibyl.monitoring.decision_support import FailedUnitScan

    monkeypatch.setattr(
        "sibyl.monitoring.decision_support.scan_failed_units",
        lambda: FailedUnitScan(units=[], unread_scopes=()),
    )
    # The incidents section reads PG, which this fixture has none of: an empty table here
    # (an unreachable PG is that section's own error, pinned in test_portal_incidents_route).
    monkeypatch.setattr(
        "sibyl.monitoring.portal_routes_incidents.read_open_incidents_section",
        lambda: {
            "incidents": [],
            "n_open": 0,
            "by_severity": {"critical": 0, "warning": 0, "info": 0, "other": 0},
            "limit": 100,
        },
    )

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
    "incidents_open",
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


def _assert_only_failed(
    data: dict[str, Any], failed: str, *, also_degraded: tuple[str, ...] = ()
) -> None:
    """Pin the ISOLATION property: every sibling section is present, was
    actually POPULATED by its producer (not left at the pre-set ``None``
    sentinel), and did NOT inherit an ``error`` key from the failing section.

    The composite pre-keys every section to ``None`` before running any
    producer, so a bare ``key in data`` is vacuously true even if a sibling
    also failed or never ran. Asserting ``is not None`` + ``"error" not in``
    is what actually proves the failure stayed contained to ``failed``.

    ``also_degraded`` names siblings whose PRODUCER legitimately shares the
    patched dependency (e.g. ``read_risk_state`` itself calls
    ``read_ipc_status``), so they are expected to surface their own error and
    are exempted from the no-error check — the composite isolation still holds
    (each owns its try/except), the coupling lives in the producer.
    """
    assert data[failed].get("error"), f"{failed} should carry an error key"
    for k in _SECTIONS:
        assert k in data, f"missing section: {k}"
        if k == failed:
            continue
        val = data[k]
        # Producer actually ran (not the pre-set None sentinel). ``trading``
        # legitimately serializes to a list in this env; the rest are dicts.
        assert val is not None, f"sibling {k} left at None sentinel (producer never ran)"
        if k in also_degraded:
            continue
        if isinstance(val, dict):
            assert "error" not in val, f"sibling {k} inherited an error: {val.get('error')!r}"


class TestLiveCompositeSoftFail:
    """Patching ONE producer to raise leaves only THAT section with an
    ``error`` key while every sibling stays populated and error-free."""

    @pytest.fixture(autouse=True)
    def _fleet(self, project_root: Path) -> None:
        """A healthy fleet's checkpoints, armed (#2583: the halts_active sibling reads a
        required book with no checkpoint as unread, an ``error``). Only this class: the
        other tests compare two reads of ``data/``, and a seeded book's ``state_age_s``
        moves between them."""
        seed_registry(project_root)

    def test_trading_failure_isolated(self, client, monkeypatch):
        def _boom(_reader: Any) -> Any:
            raise RuntimeError("trading exploded")

        monkeypatch.setattr("sibyl.monitoring.ops_dashboard._read_trading_with_status", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        _assert_only_failed(data, "trading")

    def test_portfolio_greeks_failure_isolated(self, client, monkeypatch):
        def _boom(_reader: Any) -> Any:
            raise RuntimeError("greeks exploded")

        monkeypatch.setattr("sibyl.monitoring.ops_dashboard._read_portfolio_greeks", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["portfolio_greeks"]["status"] == "corrupt"
        _assert_only_failed(data, "portfolio_greeks")

    def test_risk_failure_isolated(self, client, monkeypatch):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        def _boom(_self: Any) -> Any:
            raise RuntimeError("risk exploded")

        monkeypatch.setattr(DashboardDataReader, "read_risk_state", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        _assert_only_failed(data, "risk")

    def test_ipc_failure_isolated(self, client, monkeypatch):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        def _boom(_self: Any) -> Any:
            raise RuntimeError("ipc exploded")

        monkeypatch.setattr(DashboardDataReader, "read_ipc_status", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        # read_risk_state() itself calls read_ipc_status() (ops_dashboard.py),
        # so the ``risk`` producer legitimately fails too — coupling is in the
        # producer, not the composite. Every OTHER sibling stays clean.
        _assert_only_failed(data, "ipc", also_degraded=("risk",))

    def test_data_freshness_failure_isolated(self, client, monkeypatch):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        def _boom(_self: Any) -> Any:
            raise RuntimeError("freshness exploded")

        monkeypatch.setattr(DashboardDataReader, "read_data_freshness", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        _assert_only_failed(data, "data_freshness")

    def test_ibkr_status_failure_isolated(self, client, monkeypatch):
        def _boom() -> Any:
            raise RuntimeError("ibkr exploded")

        monkeypatch.setattr("sibyl.monitoring.ops_dashboard._read_ibkr_status", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["ibkr_status"]["state"] == "unknown"
        _assert_only_failed(data, "ibkr_status")

    def test_nav_failure_isolated(self, client, monkeypatch):
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("nav exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_portfolio_nav", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        _assert_only_failed(data, "nav")

    def test_dx_live_failure_isolated(self, client, monkeypatch):
        def _boom() -> Any:
            raise RuntimeError("dx exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_dx_live", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        _assert_only_failed(data, "dx_live")

    def test_risk_gates_failure_isolated(self, client, monkeypatch):
        def _boom(_project_root: Any) -> Any:
            raise RuntimeError("risk-gates exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_risk_gates", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["risk_gates"]["layers"] == []
        _assert_only_failed(data, "risk_gates")

    def test_recommendations_failure_isolated(self, client, monkeypatch):
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("rec queue down")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_recommendations", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["recommendations"]["recommendations"] == []
        assert data["recommendations"]["count"] == 0
        _assert_only_failed(data, "recommendations")

    def test_halts_active_failure_isolated(self, client, monkeypatch):
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("halts exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._collect_active_halts", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["halts_active"]["halts"] == []
        # Fail closed (INC, #2582): no count, unavailable, never "0 halts".
        assert data["halts_active"]["count"] is None
        assert data["halts_active"]["available"] is False
        _assert_only_failed(data, "halts_active")

    def test_units_failed_failure_isolated(self, client, monkeypatch):
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("units exploded")

        monkeypatch.setattr("sibyl.monitoring.decision_support.scan_failed_units", _boom)

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["units_failed"]["units"] == []
        # Fail closed (INC-2): no count, unavailable, never "no failed units".
        assert data["units_failed"]["count"] is None
        assert data["units_failed"]["available"] is False
        _assert_only_failed(data, "units_failed")

    def test_incidents_open_failure_isolated(self, client, monkeypatch):
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("incidents exploded")

        monkeypatch.setattr(
            "sibyl.monitoring.portal_routes_incidents.read_open_incidents_section", _boom
        )

        r = client.get("/api/portal/live")
        assert r.status_code == 200
        data = r.json()
        assert data["incidents_open"]["error"].startswith("internal error")
        assert "n_open" not in data["incidents_open"]  # an error, never zero incidents
        _assert_only_failed(data, "incidents_open")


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
