"""Drift guards for the two consolidated portal-route blocks.

A whole-branch review flagged two duplicated-logic blocks in
``portal_routes.py`` as silent-drift risks. Both were extracted into a single
shared helper with multiple callers; these tests FAIL if the callers ever
diverge again — that is the whole point of the consolidation.

1. FESTINA DETAILS — the standalone ``/api/portal/festina/details`` route and
   the ``/api/portal/festina`` composite's ``details`` section now both call
   ``_read_festina_details(reader, project_root)``. The standalone response
   must equal the composite's ``details`` section (modulo the single
   wall-clock-derived ``next_cadence_in_seconds`` field, which is recomputed
   from ``datetime.now`` at each call and may differ by a second between two
   HTTP requests).

2. ACTIVE HALTS — the standalone ``/api/portal/halts/active`` route now
   delegates to ``_collect_active_halts(reader)`` (the same helper the
   ``/api/portal/live`` composite uses). The route response must equal a direct
   call of the helper on the same reader.

Fixture mirrors test_w2t6_charts.py / test_portal_live.py (auth off, PG → None).
"""

from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Any

import pytest

from ._book_registry import seed_registry


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """#2583: the halt readers read a required book with no checkpoint as unread, so a
    healthy fleet's checkpoints are seeded, armed."""
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "recommendations").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    seed_registry(tmp_path)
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
    monkeypatch.setattr(
        "sibyl.monitoring.decision_support._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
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


def _canon(obj: Any) -> Any:
    """Round-trip through JSON exactly like the route serializer, so a helper's
    in-memory shape is compared on the same footing as the route response."""
    return _json.loads(_json.dumps(obj, default=str))


# ──────────────────────────────────────────────────────────────────────
# 1. Festina details — standalone route == composite ``details`` section
# ──────────────────────────────────────────────────────────────────────

# Recomputed from ``datetime.now(UTC)`` on every call, so two separate HTTP
# requests can legitimately differ by a second or two. Excluded from the
# equality assertion; every OTHER key is the shared helper's deterministic
# output and must match exactly.
_VOLATILE = ("next_cadence_in_seconds",)

# #2699: the details helper fills ``configured_weights`` / ``min_conviction`` from the
# ``sibyl festina weights`` subprocess (``_read_festina_weights_cached``, 5 s timeout).
# Under runner load one HTTP call could time out while the other succeeded, and the
# parity assert failed on subprocess timing, not on drift. The parity tests stub the
# reader with a fixed answer, once WITH a weights payload (the
# ``allocator_config_from_weights_cmd`` path) and once with None (the
# ``allocator_default`` fallback), so both routes are driven down both branches.
_WEIGHTS = {
    "weights": [{"source": "equities_v7", "prior": 0.16}, {"source": "accumulation", "prior": 0.5}],
    "min_sources": 3,
    "halflife_days": 13.0,
    "missing_source_policy": "zero",
    "min_conviction": 0.42,
}
_SOURCE = {True: "allocator_config_from_weights_cmd", False: "allocator_default"}


@pytest.fixture(params=[True, False], ids=["weights", "no-weights"])
def weights_stub(request, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the weights subprocess with a fixed answer and count its callers."""
    import sibyl.monitoring.portal_routes as _pr

    state: dict[str, Any] = {"has_weights": request.param, "calls": 0}

    async def _fixed(_project_root: Path) -> dict[str, Any] | None:
        state["calls"] += 1
        return _json.loads(_json.dumps(_WEIGHTS)) if request.param else None

    monkeypatch.setattr(_pr, "_read_festina_weights_cached", _fixed)
    _pr._FESTINA_WEIGHTS_CACHE.clear()
    return state


@pytest.mark.usefixtures("weights_stub")
class TestFestinaDetailsParity:
    def test_standalone_route_equals_composite_details_section(self, client, weights_stub):
        """The standalone ``/api/portal/festina/details`` payload must equal the
        ``/api/portal/festina`` composite's ``details`` section — they share the
        ``_read_festina_details`` helper, so any future drift in one without the
        other fails here."""
        standalone = client.get("/api/portal/festina/details")
        assert standalone.status_code == 200, standalone.text

        composite = client.get("/api/portal/festina")
        assert composite.status_code == 200, composite.text

        a = _json.loads(standalone.content)
        b = composite.json()["details"]

        for k in _VOLATILE:
            a.pop(k, None)
            b.pop(k, None)

        assert a == b, "standalone festina/details drifted from composite details section"
        # Both routes read the (stubbed) weights, and each took the branch the stub chose.
        assert weights_stub["calls"] == 2
        assert a["min_conviction_source"] == _SOURCE[weights_stub["has_weights"]]
        if weights_stub["has_weights"]:
            assert a["configured_weights"] == _WEIGHTS["weights"]
            assert a["min_conviction"] == pytest.approx(0.42)
        else:
            assert a["configured_weights"] == []

    def test_min_conviction_source_present_in_both(self, client):
        """The ``min_conviction_source`` tag (the field the review specifically
        called out as load-bearing) is emitted identically by both callers."""
        a = client.get("/api/portal/festina/details").json()
        b = client.get("/api/portal/festina").json()["details"]
        assert "min_conviction_source" in a
        assert a["min_conviction_source"] == b["min_conviction_source"]
        assert a["min_conviction"] == b["min_conviction"]

    async def test_route_equals_helper_directly(self, client, project_root):
        """Route output is byte-identical to a direct call of the extracted
        ``_read_festina_details`` helper on the same reader (excluding the
        wall-clock field). Mirrors ``test_api_trading_equals_factored_helper``."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
        from sibyl.monitoring.portal_routes import _read_festina_details

        route = _json.loads(client.get("/api/portal/festina/details").content)

        reader = DashboardDataReader(project_root)
        helper_out = _canon(await _read_festina_details(reader, project_root))

        for k in _VOLATILE:
            route.pop(k, None)
            helper_out.pop(k, None)

        assert route == helper_out


# ──────────────────────────────────────────────────────────────────────
# 2. Active halts — standalone route == shared ``_collect_active_halts`` helper
# ──────────────────────────────────────────────────────────────────────


class TestActiveHaltsParity:
    def test_standalone_route_equals_helper(self, client, project_root):
        """The standalone ``/api/portal/halts/active`` route delegates to the
        same ``_collect_active_halts`` helper the ``/api/portal/live`` composite
        uses; the route response must equal a direct helper call."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
        from sibyl.monitoring.portal_routes import _collect_active_halts

        route = client.get("/api/portal/halts/active")
        assert route.status_code == 200, route.text

        reader = DashboardDataReader(project_root)
        helper_out = _canon(_collect_active_halts(reader))

        assert _json.loads(route.content) == helper_out

    def test_standalone_route_equals_live_composite_section(self, client):
        """The standalone halts route and the ``/api/portal/live`` composite's
        ``halts_active`` section share the helper — assert they agree so an edit
        to one can't silently drift from the other."""
        standalone = client.get("/api/portal/halts/active")
        assert standalone.status_code == 200, standalone.text

        live = client.get("/api/portal/live")
        assert live.status_code == 200, live.text

        section = live.json()["halts_active"]
        # The composite degrades to an ``error`` key on failure; in the happy
        # path (no PG, no halt files) both produce the empty {halts, count} shape.
        section.pop("error", None)
        assert _json.loads(standalone.content) == section
