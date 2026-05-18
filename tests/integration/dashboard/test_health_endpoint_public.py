"""GET /health is reachable without auth (A2 v1.0 GA).

Cloudflare Healthcheck pings ``https://sibyl.oldham.io/health`` every
60s and pages the operator on 3 consecutive failures. The check has no
credential — it relies on ``/health`` being in
``ops_dashboard._AUTH_EXEMPT_PATHS``. This test enforces that promise
so a future tightening of the auth middleware can't silently break
external observability.

See also:
    - docs/runbooks/external-uptime-monitoring.md (operator setup)
    - src/sibyl/monitoring/ops_dashboard.py:1972 (_AUTH_EXEMPT_PATHS)
    - src/sibyl/monitoring/ops_dashboard.py:2166 (the route itself)
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def app() -> Any:
    """Build the dashboard FastAPI app via the same factory production uses.

    Deliberately does NOT depend on the auth_headers fixture from
    test_endpoint_smoke — this test asserts public access, so we
    want the env to NOT carry a dashboard token.
    """
    try:
        from sibyl.monitoring.ops_dashboard import _bg_app_factory
    except ImportError as e:
        pytest.skip(f"dashboard imports failed: {e}")
    return _bg_app_factory()


@pytest.fixture(scope="module")
async def client(app: Any) -> Any:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_health_returns_200_without_auth(client: httpx.AsyncClient) -> None:
    """``/health`` returns 200 + ``{"status": "ok"}`` with no Authorization header."""
    response = await client.get("/health")
    assert response.status_code == 200, (
        f"/health returned {response.status_code}: {response.text[:200]!r}. "
        "If this fails the Cloudflare uptime probe will report Sibyl as down "
        "even when the dashboard is responsive. See "
        "ops_dashboard.py:_AUTH_EXEMPT_PATHS."
    )
    body = response.json()
    assert body == {"status": "ok"}, f"unexpected body: {body!r}"


@pytest.mark.asyncio
async def test_health_does_not_set_csrf_or_security_headers_in_a_blocking_way(
    client: httpx.AsyncClient,
) -> None:
    """Cloudflare doesn't send CSRF tokens; /health must not 4xx on their absence."""
    response = await client.get("/health")
    # The CSRF middleware in ops_dashboard adds /health to _CSRF_EXEMPT_PATHS.
    # If a future refactor drops that exemption, requests without
    # X-CSRF-Token would 403 — which Cloudflare would treat as DOWN.
    assert response.status_code == 200
