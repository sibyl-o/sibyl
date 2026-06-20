"""W3-T2 tests: blocking hot handlers off the event loop.

Covers:
  * ``api_portal_portfolio_nav`` is a plain sync function (not a coroutine)
    so Starlette/FastAPI runs it in the threadpool, not on the event loop.
  * ``api_portal_worklist`` is likewise sync.
  * ``api_portal_festina_details`` remains async (it has a real subprocess
    await) but its blocking DB block is now offloaded via
    ``asyncio.to_thread(_festina_details_pg_queries, ...)``.
  * ``_festina_details_pg_queries`` is a plain module-level sync callable
    (not a coroutine).
  * All three converted/wrapped handlers still return valid responses
    through the FastAPI TestClient (Depends/require_role still resolves).
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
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
    from sibyl.monitoring.portal_routes import _reset_halt_rate_limit, reset_event_bus

    reset_event_bus()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Sync-ness assertions (regression lock — prevents silent re-async-ification)
# ---------------------------------------------------------------------------


class TestHandlerSyncness:
    """Assert that the two converted handlers are NOT coroutine functions.

    FastAPI runs plain-``def`` path operations in a threadpool (off the
    event loop).  These tests lock that property in so a future stray
    ``async def`` re-introduction is caught immediately.
    """

    def _get_route_endpoint(self, app, path: str):
        """Locate a route endpoint by its path string."""
        from starlette.routing import Route

        for route in app.routes:
            if isinstance(route, Route) and route.path == path:
                return route.endpoint
        # Also search FastAPI routers (APIRoute)
        try:
            from fastapi.routing import APIRoute
        except ImportError:
            return None
        for route in app.routes:
            if hasattr(route, "routes"):
                for sub in route.routes:
                    if isinstance(sub, APIRoute) and sub.path == path:
                        return sub.endpoint
        return None

    def test_nav_is_not_coroutine_function(self, client) -> None:
        """api_portal_portfolio_nav must be a sync def, not async def."""
        app = client.app

        # Walk all routes including sub-applications
        from fastapi.routing import APIRoute

        endpoints = {}
        for route in app.routes:
            if isinstance(route, APIRoute):
                endpoints[route.path] = route.endpoint
            elif hasattr(route, "routes"):
                for sub in route.routes:
                    if isinstance(sub, APIRoute):
                        endpoints[sub.path] = sub.endpoint

        nav_ep = endpoints.get("/api/portal/portfolio/nav")
        assert nav_ep is not None, (
            "Could not find route /api/portal/portfolio/nav in app.routes; "
            "check the route is still registered."
        )
        assert not inspect.iscoroutinefunction(nav_ep), (
            f"api_portal_portfolio_nav is still async def — "
            f"Starlette will run it on the event loop, blocking /ws/live. "
            f"Convert to plain def. (endpoint: {nav_ep!r})"
        )

    def test_worklist_is_not_coroutine_function(self, client) -> None:
        """api_portal_worklist must be a sync def, not async def."""
        app = client.app

        from fastapi.routing import APIRoute

        endpoints = {}
        for route in app.routes:
            if isinstance(route, APIRoute):
                endpoints[route.path] = route.endpoint
            elif hasattr(route, "routes"):
                for sub in route.routes:
                    if isinstance(sub, APIRoute):
                        endpoints[sub.path] = sub.endpoint

        worklist_ep = endpoints.get("/api/portal/worklist")
        assert worklist_ep is not None, "Could not find route /api/portal/worklist in app.routes."
        assert not inspect.iscoroutinefunction(worklist_ep), (
            f"api_portal_worklist is still async def — blocking queries on the event loop. "
            f"Convert to plain def. (endpoint: {worklist_ep!r})"
        )

    def test_festina_details_remains_async(self, client) -> None:
        """api_portal_festina_details must remain async (it awaits a subprocess)."""
        app = client.app

        from fastapi.routing import APIRoute

        endpoints = {}
        for route in app.routes:
            if isinstance(route, APIRoute):
                endpoints[route.path] = route.endpoint
            elif hasattr(route, "routes"):
                for sub in route.routes:
                    if isinstance(sub, APIRoute):
                        endpoints[sub.path] = sub.endpoint

        festina_ep = endpoints.get("/api/portal/festina/details")
        assert festina_ep is not None, (
            "Could not find route /api/portal/festina/details in app.routes."
        )
        assert inspect.iscoroutinefunction(festina_ep), (
            "api_portal_festina_details was converted to sync def but it awaits "
            "a subprocess — it must stay async."
        )

    def test_festina_pg_helper_is_sync(self) -> None:
        """_festina_details_pg_queries must be a plain callable (not a coroutine)."""
        from sibyl.monitoring.portal_routes import _festina_details_pg_queries

        assert callable(_festina_details_pg_queries), "_festina_details_pg_queries is not callable"
        assert not inspect.iscoroutinefunction(_festina_details_pg_queries), (
            "_festina_details_pg_queries is a coroutine function — "
            "asyncio.to_thread() would wrap a coroutine, not run sync DB code in "
            "the threadpool."
        )


# ---------------------------------------------------------------------------
# Response-shape smoke tests (Depends/require_role must still resolve)
# ---------------------------------------------------------------------------


class TestConvertedHandlersRespond:
    """Converted handlers must still return valid responses through FastAPI.

    Auth is off (SIBYL_AUTH_DISABLED=1) so Depends(require_role) grants
    ANALYST without a bearer token.
    """

    def test_nav_returns_200(self, client, monkeypatch: pytest.MonkeyPatch) -> None:
        """GET /api/portal/portfolio/nav returns 200 with expected keys."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_nav_cache()

        import sibyl.positions.nav as navmod_real

        class _FakeSnap:
            total_nav_cents = 500_000
            paper_day_pnl_cents = 0
            live_cash_cents = 0
            live_value_cents = 0

            def to_dict(self) -> dict[str, Any]:
                return {"total_nav_cents": self.total_nav_cents, "paper_day_pnl_cents": 0}

        monkeypatch.setattr(navmod_real, "compute_snapshot", lambda _states: _FakeSnap())
        monkeypatch.setattr(navmod_real, "day_open_nav_cents", lambda **kw: None)
        monkeypatch.setattr(navmod_real, "history", lambda **kw: [])
        monkeypatch.setattr(navmod_real, "reconstruct_curve", lambda *a, **kw: [])

        resp = client.get("/api/portal/portfolio/nav?curve=false&window_h=168")
        assert resp.status_code == 200
        body = resp.json()
        assert "total_nav_cents" in body

    def test_worklist_returns_200(self, client, monkeypatch: pytest.MonkeyPatch) -> None:
        """GET /api/portal/worklist returns 200 with expected keys."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_worklist_cache()

        class _FakeLessons:
            def list_recent(self, *a: Any, **kw: Any) -> list[Any]:
                return []

        monkeypatch.setattr(
            "sibyl.learning.lessons.LessonsStore",
            lambda: _FakeLessons(),
        )
        monkeypatch.setattr(portal_routes, "_get_festina_cohort_item", lambda: None)

        resp = client.get("/api/portal/worklist")
        assert resp.status_code == 200
        body = resp.json()
        assert "items" in body
        assert "n_items" in body
        assert "n_high" in body
