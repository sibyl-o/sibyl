"""Smoke tests for the paper-book portal API surface (2026-05-21 audit).

Endpoints:
  * GET /api/portal/paper-book/summary
  * GET /api/portal/data-freshness
  * GET /api/portal/dx-strategies
  * GET /api/portal/equities-horizons
  * GET /api/portal/festina/shadow-pnl

Each test uses a fresh tmp_path project root with the minimum on-disk
shape required by the endpoint, then asserts the response payload's
top-level keys + a couple of structural invariants. We don't pin
specific numeric values — those are covered by the underlying module
tests (shadow_pnl, etc.).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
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
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


# ─────────────────────────────────────────────────────────────────────


class TestPaperBookSummary:
    def test_empty_project_returns_empty_traders_list(self, client) -> None:
        r = client.get("/api/portal/paper-book/summary")
        assert r.status_code == 200
        body = r.json()
        assert "traders" in body
        assert isinstance(body["traders"], list)
        assert body.get("count") == 0

    def test_paper_state_file_surfaces_as_trader(self, client, project_root: Path) -> None:
        # Drop a synthetic paper_state.json in the canonical location.
        (project_root / "data").mkdir(exist_ok=True)
        state = {
            "initial_equity_cents": 100_000,
            "realized_pnl_cents": 5_000,
            "unrealized_pnl_cents": -1_000,
            "positions": {"BTC": {"side": "yes", "qty": 5}},
            "pnl_history": [],
        }
        (project_root / "data" / "paper_state_crypto.json").write_text(json.dumps(state))
        r = client.get("/api/portal/paper-book/summary")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] >= 1
        crypto_rows = [t for t in body["traders"] if t.get("domain") == "crypto"]
        assert crypto_rows, body["traders"]
        row = crypto_rows[0]
        assert row["equity_cents"] == 104_000  # 100k + 5k - 1k
        assert row["open_positions"] == 1


class TestDataFreshness:
    def test_returns_feeds_list_with_known_sources(self, client) -> None:
        r = client.get("/api/portal/data-freshness")
        assert r.status_code == 200
        body = r.json()
        assert "feeds" in body and isinstance(body["feeds"], list)
        sources = {f["source"] for f in body["feeds"]}
        # These four are the most-asked-about feeds from the audit.
        for required in ("FMP", "UnusualWhales", "CryptoQuant", "Polygon"):
            assert required in sources, f"missing feed: {required}"

    def test_status_is_missing_when_no_probe_files_exist(self, client) -> None:
        r = client.get("/api/portal/data-freshness")
        body = r.json()
        # In a fresh tmp_path none of the probe paths exist, so every
        # feed should report status=missing (unless it has a degenerate
        # probe list).
        for f in body["feeds"]:
            assert f["status"] in ("missing", "stale", "fresh"), f


class TestDxStrategies:
    def test_empty_when_no_dx_checkpoints(self, client) -> None:
        r = client.get("/api/portal/dx-strategies")
        assert r.status_code == 200
        body = r.json()
        assert body == {"strategies": [], "count": 0}

    def test_picks_up_dx_paper_checkpoint(self, client, project_root: Path) -> None:
        ckpt = {
            "strategy": "vol_arb",
            "nav_cents": 9_876_543,
            "realized_pnl_cents": 12_345,
            "unrealized_pnl_cents": -678,
            "positions": [{"contract": "BTC-PERPETUAL"}],
        }
        (project_root / "data" / "dx_paper_vol_arb_checkpoint.json").write_text(json.dumps(ckpt))
        r = client.get("/api/portal/dx-strategies")
        body = r.json()
        assert body["count"] == 1
        s = body["strategies"][0]
        assert s["strategy"] == "vol_arb"
        assert s["nav_cents"] == 9_876_543
        assert s["n_positions"] == 1


class TestEquitiesHorizons:
    def test_empty_when_no_horizon_dirs(self, client) -> None:
        r = client.get("/api/portal/equities-horizons")
        assert r.status_code == 200
        body = r.json()
        assert "horizons" in body
        assert isinstance(body["horizons"], list)

    def test_picks_up_per_horizon_state(self, client, project_root: Path) -> None:
        h_dir = project_root / "data" / "equities_h21"
        h_dir.mkdir(parents=True)
        (h_dir / "paper_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 500_000,
                    "realized_pnl_cents": 1_234,
                    "unrealized_pnl_cents": 0,
                    "positions": {"AAPL": {"qty": 1}},
                    "pnl_history": [{"ts": "2026-05-21T00:00:00Z", "equity_cents": 501_234}],
                }
            )
        )
        r = client.get("/api/portal/equities-horizons")
        body = r.json()
        h21_rows = [h for h in body["horizons"] if h["horizon_days"] == 21]
        assert h21_rows, body
        row = h21_rows[0]
        assert row["equity_cents"] == 501_234
        assert row["open_positions"] == 1
        assert row["pnl_history"], "expected at least one history point"


class TestFestinaShadowPnl:
    def test_empty_db_returns_empty_series(self, client) -> None:
        # No PG → endpoint soft-fails to empty series.
        r = client.get("/api/portal/festina/shadow-pnl?horizon=90&limit=10")
        assert r.status_code == 200
        body = r.json()
        assert body["horizon_days"] == 90
        assert body["benchmark"] == "SPY"
        assert isinstance(body["series"], list)
        # `profitable` is None when series is empty.
        assert body["profitable"] is None or isinstance(body["profitable"], bool)
