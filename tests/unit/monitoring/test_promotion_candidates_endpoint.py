"""Tests for the /api/portal/promotion-candidates verdict surface (ADR-021 PR-D).

Pins that the route returns the combined backtest+live picture (candidates +
ledger + overrides + familywise), and that a failure in the assembler soft-fails
to a structured empty payload with an ``error`` key rather than 500-ing.
"""

from __future__ import annotations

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
    "candidates": [
        {
            "domain": "equities",
            "model_id": "equities_v8",
            "model_version": 8,
            "headline": "ADVISE-READY",
            "why": "live gate passed: PASS (superiority)",
            "is_override": False,
            "backtest": {
                "canary_deltas": {"ic": 0.2},
                "dsr": 0.7,
                "pbo": 0.1,
                "overfit_pass": True,
            },
            "live": {
                "verdict": "pass_superiority",
                "passed": True,
                "pre_registered": True,
                "n_matched": 30,
                "n_dropped_universe_mismatch": 2,
                "mismatch_frac": 0.0625,
                "mean_delta": 0.012,
                "incumbent_id": "equities_v7",
                "incumbent_version": 7,
            },
            "frozen_thresholds": {"min_n": 12, "superiority_n": 26},
        }
    ],
    "ledger": [{"model_id": "equities_v8", "domain": "equities", "outcome": "held"}],
    "overrides": [{"override_id": 1, "model_id": "equities_v8", "live_verdict": "insufficient"}],
    "familywise": {"n_challengers": 1, "confidence": 0.95, "expected_false_passes": 0.05},
    "generated_at": "2026-06-28T00:00:00+00:00",
}


def test_returns_combined_surface(client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "sibyl.autopilot.promotion_candidates.promotion_candidates", lambda *a, **k: _CANNED
    )
    r = client.get("/api/portal/promotion-candidates")
    assert r.status_code == 200
    data = r.json()
    assert data["candidates"][0]["headline"] == "ADVISE-READY"
    assert data["candidates"][0]["live"]["verdict"] == "pass_superiority"
    assert data["candidates"][0]["backtest"]["overfit_pass"] is True
    assert data["ledger"][0]["outcome"] == "held"
    assert data["overrides"][0]["override_id"] == 1
    assert data["familywise"]["expected_false_passes"] == 0.05


def test_renders_insufficient_and_block(client, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "candidates": [
            {
                "model_id": "a",
                "domain": "equities",
                "headline": "ADVISE-HOLD",
                "is_override": True,
                "live": {"verdict": "insufficient", "passed": False, "pre_registered": True},
            },
            {
                "model_id": "b",
                "domain": "equities",
                "headline": "BLOCK",
                "is_override": True,
                "live": {"verdict": "fail_degradation", "passed": False, "pre_registered": True},
            },
        ],
        "ledger": [],
        "overrides": [],
        "familywise": {"n_challengers": 2, "confidence": 0.95, "expected_false_passes": 0.1},
        "generated_at": "2026-06-28T00:00:00+00:00",
    }
    monkeypatch.setattr(
        "sibyl.autopilot.promotion_candidates.promotion_candidates", lambda *a, **k: payload
    )
    r = client.get("/api/portal/promotion-candidates")
    assert r.status_code == 200
    headlines = {c["model_id"]: c["headline"] for c in r.json()["candidates"]}
    assert headlines == {"a": "ADVISE-HOLD", "b": "BLOCK"}


def test_soft_fails_to_structured_empty(client, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*a, **k):
        raise RuntimeError("PG down")

    monkeypatch.setattr("sibyl.autopilot.promotion_candidates.promotion_candidates", _boom)
    r = client.get("/api/portal/promotion-candidates")
    assert r.status_code == 200
    data = r.json()
    assert data["candidates"] == []
    assert data["ledger"] == []
    assert data["overrides"] == []
    assert "error" in data
