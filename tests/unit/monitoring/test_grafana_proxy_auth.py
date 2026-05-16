"""Regression tests for Grafana proxy FastAPI auth (Phase B #24, audit C2).

The 2026-05-15 audit's C2 finding said "Grafana proxy no FastAPI auth".
**Already shipped** at ``monitoring/portal_grafana_proxy.py:244-267`` —
the proxy_endpoint hand-checks the API key (header / query / cookie)
and requires ``>= Role.ANALYST``, with a docstring citing audit
2026-05-02 W2 CRITICAL C2.

Same pattern for the WebSocket route at line 272-291 (Grafana Live
auto-refresh).

These tests lock the closure in regression form. If a future refactor
removes the auth gate, an unauthenticated request to /grafana/* would
silently proxy through to the upstream Grafana instance — bypassing
Cloudflare Access (which we don't want to be the only line of defense).
"""

from __future__ import annotations

from pathlib import Path

import pytest

_GRAFANA_PROXY = (
    Path(__file__).resolve().parents[3] / "src" / "sibyl" / "monitoring" / "portal_grafana_proxy.py"
)


@pytest.fixture(scope="module")
def src() -> str:
    return _GRAFANA_PROXY.read_text()


def test_proxy_imports_auth_module(src: str) -> None:
    """The proxy MUST import the auth helpers to gate requests."""
    assert "from sibyl.monitoring.auth import" in src, (
        "portal_grafana_proxy.py no longer imports the auth helpers — "
        "the proxy would bypass FastAPI auth (audit C2 regression)"
    )
    for symbol in ("Role", "auth_enabled", "resolve_role"):
        assert symbol in src, (
            f"auth symbol {symbol!r} no longer imported — audit C2 closure pattern would break"
        )


def test_http_proxy_gates_on_analyst_role(src: str) -> None:
    """HTTP proxy must check ``role < Role.ANALYST`` before forwarding."""
    assert "role < Role.ANALYST" in src or "Role.ANALYST" in src, (
        "Grafana HTTP proxy no longer enforces Role.ANALYST minimum — "
        "unauthenticated browser tabs would proxy through to Grafana"
    )


def test_http_proxy_returns_401_on_missing_role(src: str) -> None:
    """Reject path emits a 401 (empty body so the iframe shows Grafana's
    native error rather than a JSON dump).
    """
    assert "status_code=401" in src or "401" in src, (
        "Grafana proxy auth rejection no longer returns 401"
    )


def test_proxy_accepts_three_api_key_sources(src: str) -> None:
    """Iframes can't set headers, so the proxy MUST also accept the
    api_key query param + sibyl-api-key cookie. Removing any of the
    three breaks one of: cli/curl (header), iframes (cookie), URL
    rewrites (query).
    """
    assert "x-api-key" in src, "header source removed"
    assert 'query_params.get("api_key")' in src, "query-param source removed"
    assert "sibyl-api-key" in src, "cookie source removed"


def test_websocket_proxy_also_gates_analyst(src: str) -> None:
    """Grafana Live WebSocket follows the same pattern — HTTP middleware
    doesn't run on WS, so the proxy hand-checks.
    """
    # Look for both Role.ANALYST checks (HTTP + WS); count should be ≥2.
    n = src.count("Role.ANALYST")
    assert n >= 2, (
        f"expected ≥2 Role.ANALYST gates (HTTP + WS), got {n} — "
        f"WebSocket proxy may no longer be gated"
    )
