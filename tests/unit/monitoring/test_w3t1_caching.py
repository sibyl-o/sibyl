"""W3-T1 tests: fingerprinted static assets, immutable Cache-Control, page ETags.

Covers:
  * Shell (``GET /``): Cache-Control contains 'no-cache'; body's /static URLs
    carry a ``?v=`` version query param.
  * Static asset (``GET /static/*.js``): Cache-Control contains 'immutable'
    and a long max-age.
  * Page fragment (``GET /pages/<name>``): response carries an ETag; a second
    request with ``If-None-Match: <etag>`` returns 304.
  * Two different static files receive different ``?v=`` fingerprints
    (content-derived, not time-derived).
"""

from __future__ import annotations

from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project tree to satisfy DashboardDataReader."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "audit").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "data" / "recommendations").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """TestClient with auth disabled and fingerprint cache cleared."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    # Suppress PG dependency in portal routes
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_fingerprint_cache,
        _reset_halt_rate_limit,
        reset_event_bus,
    )

    # Reset process-scoped caches so tests are hermetic
    _reset_fingerprint_cache()
    reset_event_bus()
    _reset_halt_rate_limit()

    app = create_app(project_root)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Shell (GET /)
# ---------------------------------------------------------------------------


class TestShellCacheControl:
    def test_shell_has_no_cache(self, client):
        """GET / must be no-cache so browsers always re-fetch the bust point."""
        resp = client.get("/")
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "")
        assert "no-cache" in cc, f"expected no-cache in Cache-Control, got: {cc!r}"

    def test_shell_static_urls_have_version_param(self, client):
        """The shell body's /static/ URLs must carry a ?v= fingerprint."""
        resp = client.get("/")
        assert resp.status_code == 200
        body = resp.text
        # portal.css must be referenced somewhere in the shell
        assert "/static/css/portal.css" in body or "/static/js/portal.js" in body, (
            "shell doesn't reference any /static/ asset — test precondition failed"
        )
        # Every real .js / .css /static/ href/src must carry a ?v= fingerprint.
        # Regex captures the full URL including any ?v= suffix; filters out
        # placeholder text in HTML comments like <!-- src="/static/…" --> by
        # requiring a real file extension (.js or .css) before the quote or ?.
        import re

        # Match: /static/path/to/file.js or /static/path/to/file.js?v=abc
        static_urls = re.findall(r'(?:href|src)="(/static/[^"]+\.(?:js|css)[^"]*)"', body)
        assert static_urls, "no /static/ .js or .css href/src found in shell body"
        unversioned = [u for u in static_urls if "?v=" not in u]
        assert not unversioned, (
            f"these /static/ URLs in the shell are missing ?v= fingerprint: {unversioned}"
        )


# ---------------------------------------------------------------------------
# Static assets (GET /static/...)
# ---------------------------------------------------------------------------


class TestStaticAssetCacheControl:
    def test_js_asset_is_immutable(self, client):
        """JS assets must get immutable Cache-Control."""
        resp = client.get("/static/js/portal.js")
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "")
        assert "immutable" in cc, f"expected immutable in Cache-Control, got: {cc!r}"
        assert "max-age=" in cc, f"expected max-age in Cache-Control, got: {cc!r}"
        # Extract max-age value; must be at least 1 year (31536000)
        import re

        m = re.search(r"max-age=(\d+)", cc)
        assert m is not None, f"no max-age= found in: {cc!r}"
        assert int(m.group(1)) >= 31536000, f"max-age too short: {cc!r}"

    def test_css_asset_is_immutable(self, client):
        """CSS assets must get immutable Cache-Control."""
        resp = client.get("/static/css/portal.css")
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "")
        assert "immutable" in cc, f"expected immutable in Cache-Control, got: {cc!r}"

    def test_static_asset_not_no_cache(self, client):
        """Static assets must NOT have no-cache (that defeats immutability)."""
        resp = client.get("/static/js/portal.js")
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "")
        assert "no-cache" not in cc, (
            f"static asset has no-cache which contradicts immutable: {cc!r}"
        )


# ---------------------------------------------------------------------------
# Static assets must not carry the CSRF Set-Cookie (Cloudflare edge-cache)
# ---------------------------------------------------------------------------


class TestStaticNoCsrfCookie:
    def test_static_asset_has_no_set_cookie(self, client):
        """A Set-Cookie on a static asset forces Cloudflare cf-cache-status:
        BYPASS on otherwise-immutable, fingerprinted assets — so static
        responses must carry NO Set-Cookie at all."""
        resp = client.get("/static/js/portal.js")
        assert resp.status_code == 200
        set_cookie_headers = [v for k, v in resp.headers.items() if k.lower() == "set-cookie"]
        assert not set_cookie_headers, (
            f"static asset carries Set-Cookie (blocks CF edge caching): {set_cookie_headers!r}"
        )

    def test_shell_still_sets_csrf_cookie(self, client):
        """Non-static GETs (the shell here) must still seed the CSRF cookie so
        the client can echo it as a header on mutating requests."""
        resp = client.get("/")
        assert resp.status_code == 200
        set_cookie = " ".join(v for k, v in resp.headers.items() if k.lower() == "set-cookie")
        assert "sibyl-csrf" in set_cookie, (
            f"shell must still set the CSRF cookie, got: {set_cookie!r}"
        )


# ---------------------------------------------------------------------------
# Page fragment ETags (GET /pages/<name>)
# ---------------------------------------------------------------------------


class TestPageFragmentETags:
    def test_page_fragment_has_etag(self, client):
        """GET /pages/live must return an ETag header."""
        resp = client.get("/pages/live")
        assert resp.status_code == 200
        etag = resp.headers.get("etag", "")
        assert etag, "expected ETag header on /pages/live"
        # ETag must be a quoted string
        assert etag.startswith('"') and etag.endswith('"'), (
            f"ETag must be a quoted string, got: {etag!r}"
        )

    def test_if_none_match_returns_304(self, client):
        """Second request with the ETag from the first must return 304."""
        r1 = client.get("/pages/live")
        assert r1.status_code == 200
        etag = r1.headers.get("etag", "")
        assert etag, "first request had no ETag"

        r2 = client.get("/pages/live", headers={"If-None-Match": etag})
        assert r2.status_code == 304, f"expected 304 Not Modified, got {r2.status_code}"

    def test_wrong_etag_returns_200(self, client):
        """A mismatched If-None-Match must return a fresh 200."""
        resp = client.get("/pages/live", headers={"If-None-Match": '"stale-etag"'})
        assert resp.status_code == 200

    def test_multiple_pages_return_etags(self, client):
        """All valid pages should return an ETag."""
        for name in ("live", "risk", "models"):
            resp = client.get(f"/pages/{name}")
            assert resp.status_code == 200, f"/pages/{name} returned {resp.status_code}"
            assert resp.headers.get("etag"), f"/pages/{name} missing ETag"


# ---------------------------------------------------------------------------
# B3 stale-while-revalidate on read-only /api GETs
# ---------------------------------------------------------------------------


class TestApiStaleWhileRevalidate:
    def test_allowlisted_api_get_has_swr(self, client):
        """A heavy, non-safety read (measurement-health) carries private SWR so
        the browser serves a reload/poll from cache, not a cold tunnel trip."""
        resp = client.get("/api/portal/measurement-health")
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "")
        assert "stale-while-revalidate" in cc, f"expected SWR in Cache-Control, got: {cc!r}"
        assert "private" in cc, f"auth-gated API data must be private, got: {cc!r}"
        assert "max-age=" in cc, f"expected max-age in Cache-Control, got: {cc!r}"

    def test_allowlist_matches_query_variant(self, client):
        """The allowlist is exact-path, but request.url.path excludes the query
        string — so a NAV curve with ?window_h= still matches and gets SWR."""
        resp = client.get("/api/portal/portfolio/nav?window_h=168")
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "")
        assert "stale-while-revalidate" in cc, f"query-param variant must match, got: {cc!r}"

    def test_safety_composite_is_not_swr(self, client):
        """The live composite carries kill-switch / halt state (and is re-fetched
        by the WS handler) — it must NEVER be SWR-cached, only allowlisted
        heavy/non-safety reads are."""
        resp = client.get("/api/portal/live")
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "")
        assert "stale-while-revalidate" not in cc, (
            f"safety-critical composite must not carry SWR, got: {cc!r}"
        )

    def test_shell_is_not_swr(self, client):
        """The shell stays no-cache — the SWR branch must not leak onto it."""
        cc = client.get("/").headers.get("cache-control", "")
        assert "no-cache" in cc and "stale-while-revalidate" not in cc, f"got: {cc!r}"

    def test_static_is_not_swr(self, client):
        """Static assets stay immutable — the SWR branch must not leak onto them."""
        cc = client.get("/static/js/portal.js").headers.get("cache-control", "")
        assert "immutable" in cc and "stale-while-revalidate" not in cc, f"got: {cc!r}"


# ---------------------------------------------------------------------------
# Fingerprint content-derivation (different files → different hashes)
# ---------------------------------------------------------------------------


class TestFingerprintContentDerived:
    def test_different_files_different_fingerprints(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Two files with different content must produce different ?v= hashes."""
        from sibyl.monitoring.portal_routes import (
            _compute_static_fingerprint,
            _reset_fingerprint_cache,
        )

        _reset_fingerprint_cache()

        f1 = tmp_path / "a.js"
        f2 = tmp_path / "b.js"
        f1.write_bytes(b"console.log('A');")
        f2.write_bytes(b"console.log('B');")

        h1 = _compute_static_fingerprint(f1)
        h2 = _compute_static_fingerprint(f2)

        assert h1 != h2, f"different files got same fingerprint: {h1!r}"
        assert len(h1) == 8, f"fingerprint should be 8 hex chars, got {h1!r}"
        assert len(h2) == 8, f"fingerprint should be 8 hex chars, got {h2!r}"

    def test_same_content_same_fingerprint(self, tmp_path: Path):
        """Two files with identical content must produce the same hash."""
        from sibyl.monitoring.portal_routes import _compute_static_fingerprint

        f1 = tmp_path / "c.js"
        f2 = tmp_path / "d.js"
        content = b"// identical"
        f1.write_bytes(content)
        f2.write_bytes(content)

        assert _compute_static_fingerprint(f1) == _compute_static_fingerprint(f2)
