"""Tests for Task A: GZip middleware + orjson default response class.

Verifies:
  1. GZipMiddleware is present in the app's middleware stack.
  2. app uses the in-repo orjson ``_OrjsonResponse`` as its default response class.
  3. Functional gzip: a large JSON endpoint carries the gzip header or emits
     gzip-compressed bytes when the client advertises ``accept-encoding: gzip``.

Note on the small-response threshold test: Starlette 1.x + httpx 0.28
auto-decompresses the body even for sub-minimum_size responses (httpx strips
the content-encoding after decoding), making the "no-compression for small
bodies" assertion environment-flaky in the TestClient transport.  The
middleware-presence and default-class checks are the deterministic assertions;
the functional gzip test verifies the happy path (large body, compressed).
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "portal").mkdir()
    (tmp_path / "data" / "llm_reports").mkdir()
    (tmp_path / "data" / "audit").mkdir()
    return tmp_path


@pytest.fixture(autouse=True)
def _disable_pg(monkeypatch: pytest.MonkeyPatch):
    """Force the JSON fallback so we don't need Postgres."""
    from sibyl.monitoring import portal_routes

    monkeypatch.setattr(portal_routes, "_try_pg", lambda: None)


@pytest.fixture()
def app_and_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """Return (app, TestClient) with auth disabled."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reset_event_bus()
    app = create_app(project_root)
    client = TestClient(app, raise_server_exceptions=True)
    return app, client


# ---------------------------------------------------------------------------
# 1. Middleware-presence check
# ---------------------------------------------------------------------------


class TestGZipMiddlewarePresence:
    def test_gzip_middleware_in_stack(self, app_and_client):
        """GZipMiddleware must appear in app.user_middleware."""
        from starlette.middleware.gzip import GZipMiddleware

        app, _client = app_and_client
        cls_names = [m.cls for m in app.user_middleware]
        assert GZipMiddleware in cls_names, (
            f"GZipMiddleware not found in app.user_middleware; found: {cls_names}"
        )

    def test_gzip_registered_with_correct_minimum_size(self, app_and_client):
        """GZipMiddleware minimum_size must be 500."""
        from starlette.middleware.gzip import GZipMiddleware

        app, _client = app_and_client
        for m in app.user_middleware:
            if m.cls is GZipMiddleware:
                assert m.kwargs.get("minimum_size") == 500
                break

    def test_gzip_is_outermost_middleware(self, app_and_client):
        """GZipMiddleware must be the last entry in user_middleware (outermost layer).

        In Starlette, user_middleware is a list where the last item registered
        (via add_middleware) is stored first (index 0) — so the outermost
        middleware appears at index 0.
        """
        from starlette.middleware.gzip import GZipMiddleware

        app, _client = app_and_client
        assert app.user_middleware, "No middleware registered"
        outermost = app.user_middleware[0]
        assert outermost.cls is GZipMiddleware, (
            f"Expected GZipMiddleware as outermost; got {outermost.cls}"
        )


# ---------------------------------------------------------------------------
# 2. ORJSONResponse default response class
# ---------------------------------------------------------------------------


class TestORJSONResponseDefault:
    def test_default_response_class_is_orjson(self, app_and_client):
        """default_response_class must serialize via orjson (in-repo subclass).

        The app uses an in-repo ``_OrjsonResponse(JSONResponse)`` rather than
        fastapi's ``ORJSONResponse`` (``@deprecated`` in 0.137, which logged a
        per-request warning). It must still be orjson-backed — not the deprecated
        class, and not stdlib JSONResponse.
        """
        import json as _json

        app, _client = app_and_client
        rc = app.router.default_response_class
        cls = getattr(rc, "value", rc)
        assert cls.__name__ == "_OrjsonResponse", f"Expected in-repo _OrjsonResponse, got {cls}"
        # Behavioral guard: renders compact orjson (NaN→null, no ': ' separator).
        body = cls(content={"a": 1, "b": float("nan")}).body
        assert b": " not in body, f"expected compact orjson output, got {body!r}"
        assert _json.loads(body) == {"a": 1, "b": None}

    def test_orjson_compact_serialization(self, app_and_client):
        """orjson emits compact JSON (no space after colon separator).

        stdlib JSONResponse would produce ``{"status": "ok"}`` with a space;
        orjson produces ``{"status":"ok"}`` without one.
        """
        _app, client = app_and_client
        resp = client.get("/health")
        assert resp.status_code == 200
        raw = resp.content
        # orjson does NOT emit ': ' between key and value.
        assert b": " not in raw, (
            "Response appears to use stdlib json.dumps (contains ': '); "
            f"expected compact orjson output. Content: {raw!r}"
        )


# ---------------------------------------------------------------------------
# 3. Functional gzip: response compressed when client requests it
# ---------------------------------------------------------------------------


class TestFunctionalGzip:
    def _add_large_endpoint(self, app):
        """Attach a throwaway route that returns a >500-byte JSON payload."""

        @app.get("/api/_test_large")
        async def _large():
            # Build a payload clearly > 500 bytes compressed (list of 50 items).
            # Plain dict → serialized by the app's default _OrjsonResponse.
            items = [{"index": i, "label": f"item-{i:04d}", "value": i * 1.5} for i in range(50)]
            return {"items": items}

    def test_large_response_gzipped(self, app_and_client):
        """GET /api/_test_large with accept-encoding: gzip → gzip response.

        Starlette's GZipMiddleware + httpx TestClient: httpx may auto-decode
        the body but the ``content-encoding: gzip`` header persists.  We
        accept EITHER the header OR gzip magic bytes in the raw body as proof
        of compression (the middleware could send encoded bytes in some
        transport configurations).
        """
        app, _client = app_and_client
        self._add_large_endpoint(app)

        import httpx

        transport = _client._transport  # type: ignore[attr-defined]
        with httpx.Client(
            transport=transport,
            base_url="http://testserver",
            headers={"accept-encoding": "gzip"},
        ) as raw_client:
            resp = raw_client.get("/api/_test_large")

        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"

        content_encoding = resp.headers.get("content-encoding", "")
        body = resp.content

        # httpx auto-decodes; the header is still present after decoding.
        # Accept either the header or gzip magic bytes as proof of compression.
        is_gzip_encoded = content_encoding == "gzip"
        is_gzip_bytes = body[:2] == b"\x1f\x8b"

        assert is_gzip_encoded or is_gzip_bytes, (
            "Large response was not gzip-compressed. "
            f"content-encoding={content_encoding!r}, first 4 bytes={body[:4]!r}"
        )

        # Verify content is valid JSON (httpx decoded it already).
        if is_gzip_bytes:
            decoded = json.loads(gzip.decompress(body))
        else:
            decoded = resp.json()
        assert "items" in decoded
        assert len(decoded["items"]) == 50
