"""Tests for ``/api/portal/promotion-gates`` (two-stage-gate panel).

Pins that the route returns the per-trial payload assembled by
``autopilot.promotion_candidates.promotion_gates`` and that an assembler
failure soft-fails to ``{trials: [], error}`` rather than 500-ing.
"""

from __future__ import annotations

import importlib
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
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import _reset_halt_rate_limit, reset_event_bus

    reset_event_bus()
    _reset_halt_rate_limit()
    return TestClient(create_app(project_root))


_CANNED = {
    "trials": [
        {
            "trial_id": 1,
            "model_id": "equities_v8",
            "model_version": 8,
            "domain": "equities",
            "metric_kind": "composite_rank_ic",
            "incumbent_id": "equities_v7",
            "incumbent_version": 7,
            "registered_at": "2026-06-28T00:00:00+00:00",
            "frozen_thresholds": {
                "min_n": 12,
                "superiority_n": 26,
                "epsilon_degradation": 0.01,
                "margin": 0.005,
                "max_mismatch_frac": 0.5,
            },
            "live": {
                "decision": "pass_non_inferiority",
                "stage": "non_inferiority",
                "passed": True,
                "n_matched": 15,
                "delta": 0.011,
                "ci": [0.002, 0.02],
            },
        },
        {
            "trial_id": 2,
            "model_id": "crypto_v17",
            "model_version": 17,
            "domain": "crypto",
            "metric_kind": "brier",
            "incumbent_id": "crypto_v16b",
            "incumbent_version": 16,
            "registered_at": "2026-06-29T00:00:00+00:00",
            "frozen_thresholds": {
                "min_n": 100,
                "superiority_n": 400,
                "epsilon_degradation": 0.02,
                "margin": 0.01,
                "max_mismatch_frac": 0.5,
            },
            # Per-trial fail-soft: a broken verdict is an {error} block, not a 500.
            "live": {"error": "validator outcomes unreadable"},
        },
    ],
    "count": 2,
    "generated_at": "2026-07-02T00:00:00+00:00",
}


def test_returns_per_trial_rows_with_live_verdicts(client, monkeypatch: pytest.MonkeyPatch) -> None:
    # Other tests can leave the child cached without its parent-package
    # attribute; patch the actual module, not pytest's dotted attribute walk.
    monkeypatch.setattr(
        importlib.import_module("sibyl.autopilot.promotion_candidates"),
        "promotion_gates",
        lambda *a, **k: _CANNED,
    )
    r = client.get("/api/portal/promotion-gates")
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 2
    by_id = {t["model_id"]: t for t in data["trials"]}
    assert by_id["equities_v8"]["live"]["decision"] == "pass_non_inferiority"
    assert by_id["equities_v8"]["live"]["ci"] == [0.002, 0.02]
    assert by_id["equities_v8"]["frozen_thresholds"]["superiority_n"] == 26
    # The broken trial survives as an {error} live block.
    assert by_id["crypto_v17"]["live"] == {"error": "validator outcomes unreadable"}


def test_soft_fails_to_structured_empty(client, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*a, **k):
        raise RuntimeError("PG down")

    monkeypatch.setattr(
        importlib.import_module("sibyl.autopilot.promotion_candidates"), "promotion_gates", _boom
    )
    r = client.get("/api/portal/promotion-gates")
    assert r.status_code == 200
    data = r.json()
    assert data["trials"] == []
    assert data["count"] == 0
    assert "error" in data
