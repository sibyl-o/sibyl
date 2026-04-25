"""Tests for the Phase F-UX-B portal-workspaces endpoints + helpers.

Covers:
  * CRUD round-trip via the JSON-fallback path (no PG dependency).
  * RBAC: ANALYST can list/get, ADMIN required for PUT/DELETE.
  * Bad-name validation rejects path traversal / oversized names.
  * Unknown workspace returns 404.
  * Detached pop-out widget shell route returns wrapped HTML.
  * Latency-stats endpoint accepts single + batch observations and
    rejects empty payloads.

These tests deliberately disable Postgres by stubbing the helper used
by ``portal_routes._try_pg`` so the JSON fallback path is exercised —
that's what the dev box, CI, and tests actually use.
"""

from __future__ import annotations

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
def admin_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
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
    return TestClient(app)


@pytest.fixture()
def rbac_clients(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """Yield (analyst_client, admin_client) with strict RBAC keys."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_DASHBOARD_ANALYST_KEY", "an-key")
    monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "ad-key")
    monkeypatch.delenv("SIBYL_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reset_event_bus()
    app = create_app(project_root)
    analyst = TestClient(app)
    analyst.headers["X-API-Key"] = "an-key"
    admin = TestClient(app)
    admin.headers["X-API-Key"] = "ad-key"
    return analyst, admin


# ─────────────────────────────────────────────────────────────────────
# CRUD round-trip
# ─────────────────────────────────────────────────────────────────────


class TestWorkspaceCRUD:
    def test_empty_list_initially(self, admin_client):
        r = admin_client.get("/api/portal/workspaces")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 0
        assert body["workspaces"] == []

    def test_put_then_get(self, admin_client):
        state = {
            "active_page": "live",
            "sidebar_collapsed": False,
            "filters": {"strategy": "crypto_bs"},
            "time_ranges": {"emb-stacked-pnl": "now-24h"},
            "detached_widgets": [],
        }
        r = admin_client.put("/api/portal/workspaces/morning", json={"state": state})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["workspace"]["name"] == "morning"
        assert body["workspace"]["state"]["active_page"] == "live"

        # Fetch back
        g = admin_client.get("/api/portal/workspaces/morning")
        assert g.status_code == 200
        assert g.json()["state"]["filters"]["strategy"] == "crypto_bs"

    def test_list_after_put(self, admin_client):
        admin_client.put(
            "/api/portal/workspaces/postclose",
            json={"state": {"active_page": "risk"}},
        )
        admin_client.put(
            "/api/portal/workspaces/incident",
            json={"state": {"active_page": "audit"}},
        )
        r = admin_client.get("/api/portal/workspaces")
        body = r.json()
        names = {w["name"] for w in body["workspaces"]}
        assert names >= {"postclose", "incident"}
        assert body["count"] == len(body["workspaces"])

    def test_update_overwrites_state(self, admin_client):
        admin_client.put(
            "/api/portal/workspaces/morning",
            json={"state": {"active_page": "live"}},
        )
        admin_client.put(
            "/api/portal/workspaces/morning",
            json={"state": {"active_page": "risk"}},
        )
        g = admin_client.get("/api/portal/workspaces/morning")
        assert g.json()["state"]["active_page"] == "risk"

    def test_delete(self, admin_client):
        admin_client.put(
            "/api/portal/workspaces/tmp",
            json={"state": {"active_page": "live"}},
        )
        d = admin_client.delete("/api/portal/workspaces/tmp")
        assert d.status_code == 200
        assert d.json()["deleted"] is True
        # Now 404
        g = admin_client.get("/api/portal/workspaces/tmp")
        assert g.status_code == 404

    def test_delete_missing_is_idempotent(self, admin_client):
        r = admin_client.delete("/api/portal/workspaces/never-existed")
        assert r.status_code == 200
        assert r.json()["deleted"] is False

    def test_unknown_workspace_404(self, admin_client):
        r = admin_client.get("/api/portal/workspaces/does-not-exist")
        assert r.status_code == 404

    def test_persists_to_fallback_file(self, admin_client, project_root):
        admin_client.put(
            "/api/portal/workspaces/persist-check",
            json={"state": {"k": "v"}},
        )
        path = project_root / "data" / "portal" / "workspaces.json"
        assert path.is_file()
        raw = json.loads(path.read_text())
        assert "persist-check" in raw


# ─────────────────────────────────────────────────────────────────────
# Validation
# ─────────────────────────────────────────────────────────────────────


class TestWorkspaceValidation:
    def test_bad_name_with_slash_rejected(self, admin_client):
        r = admin_client.put(
            "/api/portal/workspaces/foo/bar",
            json={"state": {}},
        )
        # FastAPI may reject as 404 (no route) or our handler as 400.
        assert r.status_code in (400, 404)

    def test_oversized_name_rejected(self, admin_client):
        # 200-char name; route accepts the path but handler rejects via len check
        big = "a" * 200
        r = admin_client.put(f"/api/portal/workspaces/{big}", json={"state": {}})
        assert r.status_code == 400

    def test_get_with_oversized_name_rejected(self, admin_client):
        big = "a" * 200
        r = admin_client.get(f"/api/portal/workspaces/{big}")
        assert r.status_code == 400


# ─────────────────────────────────────────────────────────────────────
# RBAC: ANALYST read-only, ADMIN required for PUT/DELETE
# ─────────────────────────────────────────────────────────────────────


class TestWorkspaceRBAC:
    def test_analyst_can_list(self, rbac_clients):
        analyst, _admin = rbac_clients
        r = analyst.get("/api/portal/workspaces")
        assert r.status_code == 200

    def test_analyst_cannot_put(self, rbac_clients):
        analyst, _admin = rbac_clients
        r = analyst.put(
            "/api/portal/workspaces/x",
            json={"state": {"k": "v"}},
        )
        assert r.status_code == 403

    def test_analyst_cannot_delete(self, rbac_clients):
        analyst, admin = rbac_clients
        admin.put("/api/portal/workspaces/x", json={"state": {}})
        r = analyst.delete("/api/portal/workspaces/x")
        assert r.status_code == 403

    def test_admin_can_put_and_delete(self, rbac_clients):
        _analyst, admin = rbac_clients
        p = admin.put("/api/portal/workspaces/y", json={"state": {"a": 1}})
        assert p.status_code == 200
        d = admin.delete("/api/portal/workspaces/y")
        assert d.status_code == 200


# ─────────────────────────────────────────────────────────────────────
# Detached pop-out widget shell
# ─────────────────────────────────────────────────────────────────────


class TestDetachedWidgetShell:
    def test_returns_html_shell(self, admin_client):
        r = admin_client.get("/portal/widget/live-recs")
        assert r.status_code == 200
        assert "html" in r.headers["content-type"].lower()
        body = r.text
        # The minimal shell embeds the widget id and the standard scripts
        assert "live-recs" in body
        assert "/static/js/portal.js" in body
        assert "[detached]" in body

    def test_widget_id_sanitized(self, admin_client):
        # Punctuation other than the safe set is stripped from the title.
        r = admin_client.get("/portal/widget/abc-123_x.42")
        assert r.status_code == 200
        assert "abc-123_x.42" in r.text

    def test_oversized_widget_id_rejected(self, admin_client):
        r = admin_client.get("/portal/widget/" + "a" * 100)
        assert r.status_code == 400


# ─────────────────────────────────────────────────────────────────────
# Latency-stats endpoint
# ─────────────────────────────────────────────────────────────────────


class TestLatencyStats:
    def test_single_observation(self, admin_client, project_root):
        r = admin_client.post(
            "/api/portal/latency-stats",
            json={"widget_id": "live-recs", "render_ms": 42.7},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["accepted"] == 1
        # Log file should exist.
        log_dir = project_root / "data" / "llm_reports"
        files = list(log_dir.glob("latency_*.jsonl"))
        assert files, "expected latency JSONL log to be written"
        rows = [json.loads(line) for line in files[0].read_text().splitlines() if line.strip()]
        assert any(row["widget_id"] == "live-recs" for row in rows)

    def test_batch_observations(self, admin_client):
        payload = {
            "observations": [
                {"widget_id": "live-recs", "render_ms": 12.0, "p50_render_ms": 14.0},
                {"widget_id": "live-tape", "render_ms": 220.0, "p50_render_ms": 130.0},
            ],
        }
        r = admin_client.post("/api/portal/latency-stats", json=payload)
        assert r.status_code == 200
        body = r.json()
        assert body["accepted"] == 2

    def test_empty_payload_rejected(self, admin_client):
        r = admin_client.post("/api/portal/latency-stats", json={})
        assert r.status_code == 400

    def test_bad_observation_dropped(self, admin_client):
        payload = {
            "observations": [
                {"widget_id": "ok", "render_ms": 5.0},
                {"widget_id": "", "render_ms": 5.0},  # dropped: empty id
                {"widget_id": "neg", "render_ms": -1.0},  # dropped: negative
                {"widget_id": "huge", "render_ms": 1_000_000.0},  # dropped: > 10min cap
                {"widget_id": "bad-num", "render_ms": "fast"},  # dropped: non-numeric
            ],
        }
        r = admin_client.post("/api/portal/latency-stats", json=payload)
        assert r.status_code == 200
        body = r.json()
        assert body["accepted"] == 1
        assert body["received"] == 5


# ─────────────────────────────────────────────────────────────────────
# Helper-level smoke tests (exercise list/get/put/delete directly).
# ─────────────────────────────────────────────────────────────────────


class TestWorkspaceHelpers:
    def test_helpers_round_trip(self, project_root):
        from sibyl.monitoring.portal_routes import (
            delete_workspace,
            get_workspace,
            list_workspaces,
            put_workspace,
        )

        assert list_workspaces(project_root) == []
        put_workspace(project_root, "alpha", {"k": 1})
        put_workspace(project_root, "beta", {"k": 2})
        items = list_workspaces(project_root)
        assert {w["name"] for w in items} == {"alpha", "beta"}

        got = get_workspace(project_root, "alpha")
        assert got is not None
        assert got["state"] == {"k": 1}

        assert delete_workspace(project_root, "alpha") is True
        assert delete_workspace(project_root, "alpha") is False
        names_after = {w["name"] for w in list_workspaces(project_root)}
        assert names_after == {"beta"}

    def test_append_latency_log_writes_jsonl(self, project_root):
        from sibyl.monitoring.portal_routes import append_latency_log

        append_latency_log(
            project_root,
            widget_id="x",
            render_ms=37.5,
            extra={"page": "live"},
        )
        files = list((project_root / "data" / "llm_reports").glob("latency_*.jsonl"))
        assert files
        rows = [json.loads(ln) for ln in files[0].read_text().splitlines() if ln.strip()]
        assert any(r["widget_id"] == "x" and r["render_ms"] == 37.5 for r in rows)
