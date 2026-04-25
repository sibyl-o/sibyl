"""Tests for ``sibyl.monitoring.portal_grafana_proxy`` (Phase F).

These verify the reverse proxy that the FastAPI ops portal uses to
expose Grafana under ``/grafana/`` so iframes can src
``https://sibyl.oldham.io/grafana/d-solo/…`` without a second tunnel.

We exercise the router with FastAPI's ``TestClient`` and intercept the
upstream HTTP traffic with ``httpx.MockTransport``. WebSocket proxying
is exercised separately (the upstream library is optional, so the
relevant test just verifies a graceful close when ``websockets``
isn't reachable).
"""

from __future__ import annotations

import pytest

httpx = pytest.importorskip("httpx")
fastapi = pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from sibyl.monitoring.portal_grafana_proxy import (  # noqa: E402
    DEFAULT_GRAFANA_URL,
    GrafanaProxyRouter,
    _filter_request_headers,
    _filter_response_headers,
)

# ---------------------------------------------------------------------------
# Helpers — install a MockTransport on the router's AsyncClient.
# ---------------------------------------------------------------------------


def _make_app_via_patch(monkeypatch: pytest.MonkeyPatch, handler) -> FastAPI:
    """Build a FastAPI app whose proxy points at ``handler`` upstream.

    The cleanest seam is to monkeypatch ``httpx.AsyncClient`` *inside
    the proxy module* so the AsyncClient created at router-construction
    time uses our MockTransport.
    """
    from sibyl.monitoring import portal_grafana_proxy as mod

    real_async_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(mod.httpx, "AsyncClient", factory, raising=True)

    router = GrafanaProxyRouter(upstream_url="http://grafana.test:3000")
    app = FastAPI()
    app.include_router(router, prefix="/grafana")
    return app


# ---------------------------------------------------------------------------
# Tests — request shape
# ---------------------------------------------------------------------------


class TestProxyRequest:
    def test_get_d_solo_panel_proxies_path(self, monkeypatch):
        """`GET /grafana/d-solo/foo` reaches upstream `/d-solo/foo`."""
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["method"] = request.method
            captured["path"] = request.url.path
            captured["query"] = request.url.query.decode("ascii")
            return httpx.Response(200, content=b"OK")

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/d-solo/foo?theme=dark&panelId=2")

        assert r.status_code == 200
        assert captured["method"] == "GET"
        assert captured["path"] == "/grafana/d-solo/foo"
        # Query may be re-encoded; just check both params survived.
        assert "theme=dark" in captured["query"]
        assert "panelId=2" in captured["query"]

    def test_root_path_proxies_to_slash(self, monkeypatch):
        """`/grafana/` (trailing slash) hits upstream `/grafana/` (prefix preserved)."""

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/grafana/"
            return httpx.Response(200, content=b"home")

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/")
        assert r.status_code == 200
        assert r.content == b"home"

    def test_request_headers_pass_through_cookie_and_auth(self, monkeypatch):
        """Cookie + Authorization survive the proxy hop."""
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["cookie"] = request.headers.get("cookie")
            captured["auth"] = request.headers.get("authorization")
            captured["custom"] = request.headers.get("x-custom")
            return httpx.Response(204)

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get(
                "/grafana/api/user",
                headers={
                    "Cookie": "grafana_session=abc123",
                    "Authorization": "Bearer xyz",
                    "X-Custom": "preserved",
                },
            )
        assert r.status_code == 204
        assert captured["cookie"] == "grafana_session=abc123"
        assert captured["auth"] == "Bearer xyz"
        assert captured["custom"] == "preserved"

    def test_host_header_dropped_so_grafana_uses_upstream_host(self, monkeypatch):
        """We must NOT forward the public Host header — Grafana would
        render absolute URLs incorrectly."""

        def handler(request: httpx.Request) -> httpx.Response:
            # httpx will set a Host that matches grafana.test, not
            # "testserver" (the FastAPI test client default).
            host = request.headers.get("host", "")
            assert "testserver" not in host
            assert "grafana.test" in host
            return httpx.Response(200, content=b"")

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/api/health")
        assert r.status_code == 200

    def test_post_body_streams_through(self, monkeypatch):
        """A JSON POST body reaches the upstream verbatim."""
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = request.content
            captured["ctype"] = request.headers.get("content-type")
            return httpx.Response(200, json={"ok": True})

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.post(
                "/grafana/api/dashboards/db",
                json={"dashboard": {"title": "Sibyl"}},
            )
        assert r.status_code == 200
        assert b'"title"' in captured["body"]
        assert captured["ctype"] == "application/json"


# ---------------------------------------------------------------------------
# Tests — response shape
# ---------------------------------------------------------------------------


class TestProxyResponse:
    def test_response_headers_preserved(self, monkeypatch):
        """Content-Type and Set-Cookie come back unchanged."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"<html></html>",
                headers={
                    "Content-Type": "text/html; charset=utf-8",
                    "Set-Cookie": "grafana_session=fresh; HttpOnly",
                    "X-Frame-Options-Test": "kept",
                },
            )

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/login")
        assert r.status_code == 200
        assert r.headers["content-type"] == "text/html; charset=utf-8"
        # Starlette may rename to lowercase; either is fine.
        sc = r.headers.get("set-cookie", "")
        assert "grafana_session=fresh" in sc
        assert r.headers.get("x-frame-options-test") == "kept"

    def test_status_code_passed_through(self, monkeypatch):
        """4xx/3xx must round-trip without the proxy turning them into 200."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/missing"):
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(302, headers={"Location": "/login"})

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/missing")
            assert r.status_code == 404
            r2 = client.get("/grafana/api/user", follow_redirects=False)
            assert r2.status_code == 302
            assert r2.headers["location"] == "/login"

    def test_upstream_502_returned_to_client(self, monkeypatch):
        """A genuine upstream 502 (e.g. Grafana itself unhappy) is preserved."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, content=b"upstream rendering crashed")

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/render/d-solo/abc")
        assert r.status_code == 502
        assert r.content == b"upstream rendering crashed"

    def test_connection_refused_becomes_502(self, monkeypatch):
        """A *transport* failure must surface as 502, not 500."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/api/health")
        assert r.status_code == 502
        assert r.json() == {"detail": "grafana upstream unreachable"}

    def test_timeout_becomes_502(self, monkeypatch):
        """A read timeout must also map to 502, not 500."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow grafana")

        app = _make_app_via_patch(monkeypatch, handler)
        with TestClient(app) as client:
            r = client.get("/grafana/api/health")
        assert r.status_code == 502
        assert r.json() == {"detail": "grafana upstream error"}


# ---------------------------------------------------------------------------
# Tests — header filtering helpers (pure functions)
# ---------------------------------------------------------------------------


class TestHeaderFilters:
    def test_request_filter_drops_hop_by_hop_and_host(self):
        out = _filter_request_headers(
            {
                "Host": "sibyl.oldham.io",
                "Connection": "keep-alive",
                "Transfer-Encoding": "chunked",
                "Cookie": "grafana_session=abc",
                "Authorization": "Bearer t",
                "X-User": "ops",
            }
        )
        assert "Host" not in out
        assert "Connection" not in out
        assert "Transfer-Encoding" not in out
        assert out["Cookie"] == "grafana_session=abc"
        assert out["Authorization"] == "Bearer t"
        assert out["X-User"] == "ops"

    def test_response_filter_drops_content_length_and_hop_by_hop(self):
        raw = [
            (b"Content-Length", b"123"),
            (b"Content-Type", b"text/html"),
            (b"Connection", b"close"),
            (b"Set-Cookie", b"x=1"),
        ]
        out = _filter_response_headers(raw)
        keys = {k.decode("latin-1").lower() for k, _ in out}
        assert "content-length" not in keys
        assert "connection" not in keys
        assert "content-type" in keys
        assert "set-cookie" in keys


# ---------------------------------------------------------------------------
# Tests — module surface
# ---------------------------------------------------------------------------


def test_default_upstream_url_is_localhost_grafana():
    """The default base URL should match the docker-compose port mapping."""
    assert DEFAULT_GRAFANA_URL.endswith(":3000")
    # Strip scheme.
    assert "127.0.0.1" in DEFAULT_GRAFANA_URL or "localhost" in DEFAULT_GRAFANA_URL


def test_router_factory_returns_apirouter():
    """Smoke — the factory returns something FastAPI can include."""
    from fastapi import APIRouter

    router = GrafanaProxyRouter(upstream_url="http://example.invalid")
    assert isinstance(router, APIRouter)
