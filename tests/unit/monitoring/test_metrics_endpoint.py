"""Tests for the Prometheus `/metrics` exposition endpoint (T2.1).

Covers:
  * 200 + `text/plain` content type on GET /metrics
  * All declared metric families appear in the exposition body
  * Empty strategy attribution still returns a valid (no-label) response
  * Halted kill switch produces `sibyl_kill_switch_halted{strategy="..."} 1`
  * Exempt from bearer auth (scraped over localhost)
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project root — metrics collectors must handle missing data."""
    (tmp_path / "data").mkdir()
    (tmp_path / "logs" / "trading").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """FastAPI TestClient with auth disabled (matches existing test pattern)."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


@pytest.fixture()
def authed_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """Client with bearer auth enabled — verifies /metrics is exempt."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "test-token-xyz")
    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestMetricsEndpoint:
    def test_returns_200_with_plain_text(self, client):
        r = client.get("/metrics")
        assert r.status_code == 200
        # Prometheus exposition format uses text/plain with version qualifier.
        ctype = r.headers["content-type"]
        assert ctype.startswith("text/plain")

    def test_body_contains_expected_metric_families(self, client):
        r = client.get("/metrics")
        assert r.status_code == 200
        body = r.text
        expected = [
            "sibyl_strategy_realized_pnl_cents",
            "sibyl_strategy_filled_total",
            "sibyl_strategy_pending",
            "sibyl_kill_switch_halted",
            "sibyl_llm_budget_used_usd",
            "sibyl_heartbeat_age_seconds",
            "sibyl_open_positions",
            "sibyl_reconciliation_drift_cents",
        ]
        for name in expected:
            assert name in body, f"missing metric family: {name}"

    def test_help_and_type_lines_present(self, client):
        r = client.get("/metrics")
        body = r.text
        assert "# HELP sibyl_strategy_realized_pnl_cents" in body
        assert "# TYPE sibyl_strategy_realized_pnl_cents gauge" in body

    def test_empty_attribution_still_returns_200(self, client):
        """With zero strategies, the per-strategy families are label-less,
        but the scrape must still succeed."""

        def _empty(**_kwargs):
            return {}

        with patch(
            "sibyl.monitoring.strategy_attribution.compute_attribution",
            side_effect=_empty,
        ):
            r = client.get("/metrics")
        assert r.status_code == 200
        # The family declarations (HELP/TYPE) survive even without samples.
        assert "sibyl_strategy_realized_pnl_cents" in r.text

    def test_kill_switch_halted_gauge_set_to_1(self, client, monkeypatch: pytest.MonkeyPatch):
        """When strategy_kill_switch.is_halted returns True, the metric is 1."""
        from sibyl.monitoring.strategy_attribution import StrategyPnL

        fake_rollup = {
            "put_write": StrategyPnL(
                strategy="put_write",
                n_filled=3,
                n_pending=1,
                realized_30d_cents=12345,
            )
        }

        def _fake_attr(**_kwargs):
            return fake_rollup

        monkeypatch.setattr(
            "sibyl.monitoring.strategy_attribution.compute_attribution",
            _fake_attr,
        )
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch.is_halted",
            lambda _s: True,
        )

        r = client.get("/metrics")
        assert r.status_code == 200
        body = r.text
        # Prometheus text format: metric{label="val"} value
        assert 'sibyl_kill_switch_halted{strategy="put_write"} 1' in body
        assert 'sibyl_strategy_realized_pnl_cents{strategy="put_write"} 12345' in body
        assert 'sibyl_strategy_filled_total{strategy="put_write"} 3' in body
        assert 'sibyl_strategy_pending{strategy="put_write"} 1' in body

    def test_kill_switch_not_halted_gauge_set_to_0(self, client, monkeypatch: pytest.MonkeyPatch):
        from sibyl.monitoring.strategy_attribution import StrategyPnL

        monkeypatch.setattr(
            "sibyl.monitoring.strategy_attribution.compute_attribution",
            lambda **_k: {"funding_harvest": StrategyPnL(strategy="funding_harvest")},
        )
        monkeypatch.setattr("sibyl.monitoring.strategy_kill_switch.is_halted", lambda _s: False)

        r = client.get("/metrics")
        assert 'sibyl_kill_switch_halted{strategy="funding_harvest"} 0' in r.text

    def test_llm_budget_gauge_reads_data_file(self, client, project_root: Path):
        budget = project_root / "data" / "llm_budget.json"
        budget.write_text(json.dumps({"used_usd": 42.5, "limit_usd": 100.0}))
        r = client.get("/metrics")
        assert r.status_code == 200
        # prometheus_client emits floats; accept either "42.5" or "42.5e+0".
        assert "sibyl_llm_budget_used_usd 42.5" in r.text

    def test_reconciliation_drift_reads_latest_report(self, client, project_root: Path):
        recon_dir = project_root / "data" / "reconciliation"
        recon_dir.mkdir()
        (recon_dir / "2026-04-23.json").write_text(json.dumps({"balance_diff_cents": -500}))
        (recon_dir / "2026-04-24.json").write_text(json.dumps({"balance_diff_cents": 1234}))
        r = client.get("/metrics")
        # Latest file (sorted) is 2026-04-24 → |1234| = 1234.
        assert "sibyl_reconciliation_drift_cents 1234" in r.text

    def test_open_positions_aggregates_paper_states(self, client, project_root: Path):
        state = {
            "initial_equity_cents": 1_000_000,
            "cash_cents": 1_000_000,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "day_start_equity_cents": 1_000_000,
            "trade_count": 0,
            "winning_trades": 0,
            "positions": {
                "CID-A": {"quantity": 100},
                "CID-B": {"quantity": 50},
            },
            "pnl_history": [],
        }
        # A live book's file (B1: the invented paper_state_v11.json is no book).
        (project_root / "data" / "paper_economics_state.json").write_text(json.dumps(state))
        r = client.get("/metrics")
        assert r.status_code == 200
        # read_paper_states populates open_positions; total == 2 here.
        assert "sibyl_open_positions 2" in r.text

    def test_endpoint_exempt_from_bearer_auth(self, authed_client):
        """Prometheus scrapes over localhost with no token — must not 401."""
        r = authed_client.get("/metrics")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/plain")

    def test_survives_attribution_failure(self, client, monkeypatch: pytest.MonkeyPatch):
        """A broken data source must not crash the scrape."""

        def _boom(**_kwargs):
            raise RuntimeError("queue corrupted")

        monkeypatch.setattr(
            "sibyl.monitoring.strategy_attribution.compute_attribution",
            _boom,
        )
        r = client.get("/metrics")
        assert r.status_code == 200
        # The families we DON'T depend on attribution for must still appear.
        assert "sibyl_heartbeat_age_seconds" in r.text
        assert "sibyl_open_positions" in r.text
