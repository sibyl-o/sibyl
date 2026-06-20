"""W2-T6 chart additions — unit tests.

Covers:
  - GET /api/portal/festina/details now returns ``conviction_distribution``
    and ``min_conviction`` keys.
  - PG-failure graceful degradation: conviction_distribution stays [] and
    min_conviction falls back to the AllocatorConfig default (0.3).

Test fixture pattern mirrors test_portal_audit_2026-05-02.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# ─────────────────────────────────────────────────────────────────────
# Fixtures — minimal copy of the audit fixture set (same pattern)
# ─────────────────────────────────────────────────────────────────────


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project tree exercised by every endpoint under test."""
    (tmp_path / "data" / "audit").mkdir(parents=True)
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "recommendations").mkdir(parents=True)
    (tmp_path / "data" / "research" / "voice_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "photo_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "scrape").mkdir(parents=True)
    (tmp_path / "data" / "llm_reports").mkdir(parents=True)
    (tmp_path / "data" / "equities").mkdir(parents=True)
    (tmp_path / "data" / "portal").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """Auth-disabled TestClient — PG patched to None (unit isolation)."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    monkeypatch.setattr(
        "sibyl.monitoring.decision_support._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        _reset_scraper_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_scraper_rate_limit()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


# ─────────────────────────────────────────────────────────────────────
# Tests: conviction_distribution + min_conviction keys
# ─────────────────────────────────────────────────────────────────────


class TestW2T6ConvictionDistribution:
    def test_conviction_distribution_key_present(self, client):
        """conviction_distribution key must be present in the response shape."""
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "conviction_distribution" in body, "conviction_distribution key missing"
        assert isinstance(body["conviction_distribution"], list)

    def test_min_conviction_key_present(self, client):
        """min_conviction key must be present (float, equals AllocatorConfig default 0.3)."""
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "min_conviction" in body, "min_conviction key missing"
        # When PG is unavailable the endpoint falls back to the AllocatorConfig
        # default (0.3) — that's the documented value in allocator.py.
        assert body["min_conviction"] == pytest.approx(0.3)

    def test_pg_failure_conviction_dist_degrades_gracefully(self, client, monkeypatch):
        """When PG raises, conviction_distribution stays [] and min_conviction is 0.3."""
        from sibyl import db as sibyl_db

        def _boom(*args, **kwargs):
            raise RuntimeError("PG simulated down for W2-T6 test")

        monkeypatch.setattr(sibyl_db, "get_db", _boom)
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        # PG failure must not 500; conviction_distribution stays empty list.
        assert body["conviction_distribution"] == []
        # min_conviction fallback must always be the documented default.
        assert body["min_conviction"] == pytest.approx(0.3)

    def test_conviction_distribution_empty_when_no_run(self, client):
        """Without a latest run_id the distribution is empty (no rows to bucket)."""
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        # No festina_meta.json written → latest is None → run_id is None →
        # distribution query skipped → stays [].
        assert body["conviction_distribution"] == []
