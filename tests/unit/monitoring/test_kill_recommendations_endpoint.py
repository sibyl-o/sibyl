"""Endpoint test for ``/api/portal/kill-recommendations`` (read-only, fail-soft)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


def _make_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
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

    return TestClient(create_app(project_root))


def test_no_artifact_is_no_data_not_500(project_root, monkeypatch):
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/kill-recommendations")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "no_data"
    assert body["verdicts"] == []


def test_artifact_is_served_verbatim(project_root, monkeypatch):
    (project_root / "data" / "research").mkdir(parents=True)
    payload = {
        "generated_at": "2026-07-08T22:20:00+00:00",
        "as_of": "2026-07-08",
        "verdicts": [
            {
                "strategy": "dispersion",
                "kill_recommended": True,
                "reasons": ["drawdown 2200000c (22.0% of the $10k base) > 20.0% floor"],
                "psr": 0.11,
                "n_obs": 61,
                "drawdown_cents": 2_200_000,
                "drawdown_pct_of_base": 22.0,
            }
        ],
    }
    (project_root / "data" / "research" / "kill_recommendations.json").write_text(
        json.dumps(payload)
    )
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/kill-recommendations")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["verdicts"][0]["strategy"] == "dispersion"
    assert body["verdicts"][0]["kill_recommended"] is True


def test_corrupt_artifact_is_error_not_500(project_root, monkeypatch):
    (project_root / "data" / "research").mkdir(parents=True)
    (project_root / "data" / "research" / "kill_recommendations.json").write_text("{not json")
    client = _make_client(project_root, monkeypatch)
    r = client.get("/api/portal/kill-recommendations")
    assert r.status_code == 200
    assert r.json()["status"] == "error"
