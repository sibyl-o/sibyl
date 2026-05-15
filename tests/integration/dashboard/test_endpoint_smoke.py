"""Every dashboard `/api/*` endpoint returns 200 + valid JSON with dual auth.

Catches the 2026-05-13 outage class: dashboard panels silently 5xx-ing
because a downstream reader raised, soft-fail `except` blocks log a
warning and return `{}`, the panel shows "No data" with no obvious
trace. We want every endpoint to:

  * return HTTP 200 under valid auth
  * return a parseable JSON body
  * return either a known schema or an empty container (`{}`, `[]`)
    — NEVER a raw error string in production paths

Runs against the FastAPI app started in-process via httpx.ASGITransport,
so no live gmk dependency. Auth headers use the same dual Bearer+X-API-Key
pattern as production (MEMORY.md:102).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.integration

# Endpoints to smoke-test. One per dashboard panel. New endpoints
# should be added here AND to ops_dashboard.py — the symmetry is the
# point: if a panel exists, this test must cover it.
_ENDPOINTS_NO_BODY = [
    "/api/risk",
    "/api/trading",
    "/api/data-freshness",
    "/api/ipc",
    "/api/broker/ibkr/status",
    "/api/options/status",
    "/api/portal/halts/active",
    "/api/portal/risk-gates",
    "/api/portal/worklist",
    "/api/portal/domain-health",
    "/api/portal/alpha-funnel",
]


@pytest.fixture(scope="module")
def app(auth_headers: dict[str, str]) -> Any:
    """Build the dashboard FastAPI app via the same factory production uses.

    Depends on ``auth_headers`` so the test's ``SIBYL_DASHBOARD_TOKEN`` is
    in the environment *before* ``_bg_app_factory`` runs — the auth
    middleware captures the token from env at factory time (closure
    capture, not per-request lookup), so setting the env var after the
    factory yields the 503 "Dashboard auth not configured" path that
    used to make every endpoint smoke fail.

    Skip the module if the dashboard's import surface fails — that means
    a downstream dependency (e.g. fastapi extra) isn't installed, which
    is a separate concern from this test's purpose.
    """
    _ = auth_headers  # establish fixture-order dependency
    try:
        from sibyl.monitoring.ops_dashboard import _bg_app_factory
    except ImportError as e:
        pytest.skip(f"dashboard imports failed: {e}")
    return _bg_app_factory()


@pytest.fixture(scope="module")
def auth_headers(monkeypatch_session: Any) -> dict[str, str]:
    """Use a known token via the dashboard's env-var-based auth.

    ops_dashboard.py reads SIBYL_DASHBOARD_TOKEN at request time. (Was
    SIBYL_API_KEY in an earlier revision; renamed when the auth layer
    consolidated on the dashboard-token name.) We can't use monkeypatch
    (function-scope) directly with module-scoped fixtures, so the
    session-scoped monkeypatch shim from conftest is needed.
    """
    token = "test-token-for-smoke-tests-only"
    monkeypatch_session.setenv("SIBYL_DASHBOARD_TOKEN", token)
    return {
        "Authorization": f"Bearer {token}",
        "X-API-Key": token,
    }


@pytest.fixture(scope="module")
def monkeypatch_session(request: pytest.FixtureRequest) -> Any:
    """Module-scoped monkeypatch (pytest's `monkeypatch` is function-scope)."""
    from _pytest.monkeypatch import MonkeyPatch

    mp = MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
async def client(app: Any, auth_headers: dict[str, str]) -> Any:
    """Async HTTPX client wired to the in-process ASGI app."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.parametrize("path", _ENDPOINTS_NO_BODY)
@pytest.mark.asyncio
async def test_endpoint_returns_200_json(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    path: str,
) -> None:
    """Each endpoint returns 200 + valid JSON under dual-auth headers.

    A 5xx here means a soft-fail `except` block in the route swallowed an
    exception or a downstream reader is raising. Either is a real bug.
    """
    response = await client.get(path, headers=auth_headers)
    assert response.status_code == 200, (
        f"{path} returned {response.status_code}: {response.text[:200]}"
    )
    # Must parse as JSON — even an empty body is wrong (return {} or [])
    try:
        body = response.json()
    except json.JSONDecodeError as e:
        pytest.fail(f"{path} returned non-JSON body: {response.text[:200]!r} ({e})")
    # Body must be JSON object or list (not None, not raw string)
    assert isinstance(body, (dict, list)), (
        f"{path} returned JSON of type {type(body).__name__}, expected dict or list"
    )


@pytest.mark.asyncio
async def test_endpoint_auth_required(client: httpx.AsyncClient) -> None:
    """Without auth headers, endpoints return 401 (not 500, not 200).

    Catches "the auth check was disabled" regressions. The dashboard
    serves /healthz unauthenticated but everything else under /api/
    must require the dual-auth pair.
    """
    response = await client.get("/api/risk")
    assert response.status_code in (401, 403), (
        f"unauthenticated GET /api/risk returned {response.status_code}; "
        "expected 401 or 403 — auth check appears bypassed"
    )
