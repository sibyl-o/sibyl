"""Tests for portal_routes_memory — lessons / playbooks / operator-model / trajectories.

These 6 routes were extracted from portal_routes.build_router into a sub-router
(D12). The tests confirm the extracted routes still register + behave correctly
through the real app. All PG-backed stores are mocked; no devdb01 required.

Mirrors the fixture pattern in test_portal_chatops.py.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data" / "audit").mkdir(parents=True)
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "recommendations").mkdir(parents=True)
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

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reset_event_bus()
    app = create_app(project_root)
    return TestClient(app)


class TestRouteRegistration:
    def test_all_six_memory_routes_registered(self, client):
        """The extracted routes must still be reachable on the app (D12)."""
        from sibyl.monitoring.portal_routes import build_router

        router = build_router(project_root=Path("."))
        paths = {route.path for route in router.routes}
        for p in (
            "/api/portal/lessons",
            "/api/portal/playbooks",
            "/api/portal/playbooks/status",
            "/api/portal/operator-model",
            "/api/portal/trajectories/search",
        ):
            assert p in paths, f"{p} not registered after extraction"


class TestLessonsRead:
    def test_returns_lessons_list(self, client):
        lesson = MagicMock()
        lesson.to_dict.return_value = {"lesson_id": 1, "kind": "bug_fix", "summary": "s"}
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            mock_cls.return_value.list_recent.return_value = [lesson]
            r = client.get("/api/portal/lessons")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == 1
        assert body["lessons"][0]["lesson_id"] == 1

    def test_invalid_kind_returns_400(self, client):
        with patch("sibyl.learning.lessons.VALID_KINDS", {"bug_fix", "hypothesis"}):
            r = client.get("/api/portal/lessons?kind=not_a_kind")
        assert r.status_code == 400

    def test_store_failure_returns_error_key(self, client):
        with patch("sibyl.learning.lessons.LessonsStore") as mock_cls:
            mock_cls.return_value.list_recent.side_effect = RuntimeError("db down")
            r = client.get("/api/portal/lessons")
        assert r.status_code == 200  # dashboard never error-pages
        assert "error" in r.json()


class TestLessonsWrite:
    def _body(self, **overrides):
        base = {"source": "mac:test", "kind": "bug_fix", "summary": "s", "detail": {}}
        base.update(overrides)
        return base

    def test_valid_write_returns_ok(self, client):
        with (
            patch("sibyl.learning.lessons.LessonsStore") as mock_cls,
            patch("sibyl.learning.lessons.VALID_KINDS", {"bug_fix"}),
        ):
            mock_cls.return_value.write.return_value = 42
            r = client.post("/api/portal/lessons", json=self._body())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["lesson_id"] == 42

    def test_missing_source_returns_400(self, client):
        r = client.post(
            "/api/portal/lessons",
            json={"kind": "bug_fix", "summary": "x", "detail": {}},
        )
        assert r.status_code == 400
        assert "source" in r.json()["detail"]

    def test_invalid_confidence_returns_400(self, client):
        with patch("sibyl.learning.lessons.VALID_KINDS", {"bug_fix"}):
            r = client.post("/api/portal/lessons", json=self._body(confidence="not-a-number"))
        assert r.status_code == 400


class TestPlaybooks:
    def test_returns_playbook_list(self, client):
        pb = MagicMock()
        pb.to_dict.return_value = {"signature": "sig1", "trigger_kind": "kill_switch"}
        with patch("sibyl.learning.playbook_store.PlaybookStore") as mock_cls:
            mock_cls.return_value.list_active.return_value = [pb]
            r = client.get("/api/portal/playbooks")
        assert r.status_code == 200, r.text
        assert r.json()["count"] == 1

    def test_invalid_trigger_kind_400(self, client):
        with patch("sibyl.learning.playbook_store.VALID_TRIGGER_KINDS", {"kill_switch"}):
            r = client.get("/api/portal/playbooks?trigger_kind=bogus")
        assert r.status_code == 400

    def test_status_summary(self, client):
        pb = MagicMock()
        pb.trigger_kind = "kill_switch"
        pb.success_score = 0.8
        pb.transferable = True
        with patch("sibyl.learning.playbook_store.PlaybookStore") as mock_cls:
            mock_cls.return_value.list_active.return_value = [pb]
            r = client.get("/api/portal/playbooks/status")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["active_count"] == 1
        assert body["by_trigger_kind"] == {"kill_switch": 1}


class TestOperatorModelAndTrajectories:
    def test_operator_model_summary(self, client):
        with patch("sibyl.learning.operator_model.OperatorModel") as mock_cls:
            mock_cls.return_value.summary.return_value = {"n_decisions": 5}
            r = client.get("/api/portal/operator-model")
        assert r.status_code == 200, r.text
        assert r.json()["n_decisions"] == 5

    def test_trajectories_search(self, client):
        with patch("sibyl.learning.trajectory_index.search") as mock_search:
            mock_search.return_value = [{"id": "t1", "score": 0.9}]
            r = client.get("/api/portal/trajectories/search?q=killswitch")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == 1
        assert body["query"] == "killswitch"

    def test_trajectories_search_requires_query(self, client):
        r = client.get("/api/portal/trajectories/search")  # missing q
        assert r.status_code == 422  # FastAPI validation
