"""Tests for ``/api/portal/training-status`` (registry + disk artifacts only).

Pins the panel constraints: ACTIVE statuses only (production /
shadow_production / candidate / experimental), gate evidence read from disk
artifacts where they exist (equities robustness-gate summary matched on
model_dir), honest nulls where no artifact exists (sports persists none), and
fail-soft on a broken registry (``{models: [], error}`` — never a 500).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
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
    # Force the JSON registry backend so tests never touch PG.
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import _reset_halt_rate_limit, reset_event_bus

    reset_event_bus()
    _reset_halt_rate_limit()
    return TestClient(create_app(project_root))


def _entry(
    model_id: str,
    domain: str,
    status: str,
    *,
    version: int = 1,
    path: str = "",
    trained_at: str = "2026-06-01T00:00:00Z",
) -> dict:
    return {
        "domain": domain,
        "version": version,
        "path": path or f"models/{model_id}",
        "status": status,
        "trained_at": trained_at,
        "registered_at": trained_at,
        "n_features": 10,
        "metrics": {},
    }


def _write_registry(project_root: Path, entries: dict[str, dict]) -> None:
    (project_root / "models" / "registry.json").write_text(json.dumps(entries))


def test_active_statuses_only_deprecated_excluded(client, project_root) -> None:
    _write_registry(
        project_root,
        {
            "equities_v7": _entry("equities_v7", "equities", "production", version=7),
            "equities_v8": _entry("equities_v8", "equities", "shadow_production", version=8),
            "nfl_v4_cand": _entry("nfl_v4_cand", "nfl", "candidate", version=4),
            "crypto_exp": _entry("crypto_exp", "crypto", "experimental", version=1),
            "old_v1": _entry("old_v1", "crypto", "deprecated", version=1),
            "bad_v0": _entry("bad_v0", "nfl", "failed", version=0),
        },
    )
    r = client.get("/api/portal/training-status")
    assert r.status_code == 200
    data = r.json()
    ids = {m["model_id"] for m in data["models"]}
    assert ids == {"equities_v7", "equities_v8", "nfl_v4_cand", "crypto_exp"}
    assert data["count"] == 4
    # Sorted production-first.
    assert data["models"][0]["model_id"] == "equities_v7"
    # Every row carries the registry fields.
    v7 = data["models"][0]
    assert v7["domain"] == "equities"
    assert v7["status"] == "production"
    assert v7["version"] == 7
    assert v7["trained_at"] == "2026-06-01T00:00:00Z"


def test_no_artifacts_yields_honest_nulls(client, project_root) -> None:
    """Sports (and any domain without a gate artifact on disk) → nulls, not fabricated."""
    _write_registry(
        project_root,
        {"nfl_v3": _entry("nfl_v3", "nfl", "production", version=3)},
    )
    r = client.get("/api/portal/training-status")
    m = r.json()["models"][0]
    assert m["gate_evidence"] is None
    assert m["gate_evidence_source"] is None


def test_equities_gate_evidence_from_latest_run_on_disk(client, project_root) -> None:
    _write_registry(
        project_root,
        {
            "equities_v7": _entry(
                "equities_v7", "equities", "production", version=7, path="models/equities_v7"
            ),
        },
    )
    # Two runs on disk — the NEWEST (name-sorted) run wins.
    old_run = project_root / "reports" / "equities_robustness_gate" / "run_20260301T000000Z"
    new_run = project_root / "reports" / "equities_robustness_gate" / "run_20260305T210918Z"
    for run, ic in ((old_run, 0.01), (new_run, 0.052)):
        run.mkdir(parents=True)
        (run / "summary.json").write_text(
            json.dumps(
                [
                    {
                        "model_dir": "models/equities_v7",
                        "status": "ok",
                        "windows": [{"window": 1, "overall": {"rank_ic": ic, "rank_ic_ir": 0.29}}],
                    },
                    {"model_dir": "models/equities_v99_other", "status": "ok", "windows": []},
                ]
            )
        )
    r = client.get("/api/portal/training-status")
    m = r.json()["models"][0]
    assert m["gate_evidence"] == {
        "status": "ok",
        "n_windows": 1,
        "rank_ic": 0.052,
        "rank_ic_ir": 0.29,
    }
    assert m["gate_evidence_source"] == "equities_robustness_gate/run_20260305T210918Z"


def test_corrupt_gate_summary_degrades_to_nulls(client, project_root) -> None:
    _write_registry(
        project_root,
        {"equities_v7": _entry("equities_v7", "equities", "production", version=7)},
    )
    run = project_root / "reports" / "equities_robustness_gate" / "run_20260305T000000Z"
    run.mkdir(parents=True)
    (run / "summary.json").write_text("{not json")
    r = client.get("/api/portal/training-status")
    assert r.status_code == 200
    m = r.json()["models"][0]
    assert m["gate_evidence"] is None
    assert m["gate_evidence_source"] is None


def test_registry_error_soft_fails(client, monkeypatch: pytest.MonkeyPatch) -> None:
    from sibyl.models.registry import ModelRegistry

    def _boom(self, domain=None, status=None):
        raise RuntimeError("registry backend down")

    monkeypatch.setattr(ModelRegistry, "list_all", _boom)
    r = client.get("/api/portal/training-status")
    assert r.status_code == 200
    data = r.json()
    assert data["models"] == []
    assert data["count"] == 0
    assert "error" in data


def test_missing_registry_file_renders_empty_not_500(client) -> None:
    """No models/registry.json at all → honest empty list, never a 500."""
    r = client.get("/api/portal/training-status")
    assert r.status_code == 200
    data = r.json()
    assert data["models"] == []
    assert data["count"] == 0
