"""Tests for ops dashboard — data reader, metrics, API, CLI."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from sibyl.monitoring.ops_dashboard import DashboardDataReader, _compute_metrics

# ============================================================
# Fixtures
# ============================================================


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project root with data/, models/, research/."""
    (tmp_path / "data").mkdir()
    (tmp_path / "logs" / "trading").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def reader(project_root: Path, tmp_path: Path) -> DashboardDataReader:
    ipc_dir = tmp_path / "ipc"
    ipc_dir.mkdir()
    return DashboardDataReader(project_root, ipc_dir=ipc_dir, cache_ttl_s=0.1)


def _write_paper_state(
    data_dir: Path,
    version: int,
    *,
    cash_cents: int = 1_000_000,
    realized_pnl_cents: int = 0,
    trade_count: int = 0,
    winning_trades: int = 0,
    pnl_history: list[dict] | None = None,
) -> Path:
    state = {
        "initial_equity_cents": 1_000_000,
        "cash_cents": cash_cents,
        "realized_pnl_cents": realized_pnl_cents,
        "unrealized_pnl_cents": 0,
        "day_start_equity_cents": 1_000_000,
        "trade_count": trade_count,
        "winning_trades": winning_trades,
        "positions": {},
        "start_time": "2026-02-28T00:00:00+00:00",
        "pnl_history": pnl_history or [],
    }
    path = data_dir / f"paper_state_v{version}.json"
    path.write_text(json.dumps(state))
    return path


def _write_trades_jsonl(log_dir: Path, events: list[dict]) -> Path:
    path = log_dir / "trades.jsonl"
    with open(path, "w") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")
    return path


# ============================================================
# DashboardDataReader — paper states
# ============================================================


class TestReadPaperStates:
    def test_reads_valid_states(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(
            project_root / "data", 11,
            cash_cents=1_050_000, realized_pnl_cents=50_000,
            trade_count=100, winning_trades=60,
        )
        _write_paper_state(
            project_root / "data", 12,
            cash_cents=980_000, realized_pnl_cents=-20_000,
            trade_count=50, winning_trades=20,
        )

        states = reader.read_paper_states()
        assert len(states) == 2
        assert states[0]["version"] == "v11"
        assert states[1]["version"] == "v12"
        assert states[0]["total_pnl_cents"] == 50_000
        assert states[0]["win_rate"] == 60.0
        assert states[1]["total_pnl_cents"] == -20_000

    def test_empty_data_dir(self, reader: DashboardDataReader):
        assert reader.read_paper_states() == []

    def test_corrupt_json_skipped(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, trade_count=5)
        (project_root / "data" / "paper_state_v99.json").write_text("{bad json")

        states = reader.read_paper_states()
        assert len(states) == 1
        assert states[0]["version"] == "v11"

    def test_pnl_percentage(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, realized_pnl_cents=50_000)
        states = reader.read_paper_states()
        assert states[0]["total_pnl_pct"] == pytest.approx(5.0)


# ============================================================
# DashboardDataReader — trade logs
# ============================================================


class TestReadTradeLog:
    def test_reads_jsonl(self, reader: DashboardDataReader, project_root: Path):
        events = [
            {"timestamp": "2026-02-28T01:00:00+00:00", "event": "signal",
             "data": {"contract_id": "C1"}},
            {"timestamp": "2026-02-28T02:00:00+00:00", "event": "fill",
             "data": {"contract_id": "C1"}},
        ]
        _write_trades_jsonl(project_root / "logs" / "trading", events)

        trades = reader.read_trade_log()
        assert len(trades) == 2
        assert trades[0]["event"] == "fill"  # sorted desc by timestamp

    def test_empty_log(self, reader: DashboardDataReader):
        trades = reader.read_trade_log()
        assert trades == []

    def test_limit_respected(self, reader: DashboardDataReader, project_root: Path):
        events = [
            {"timestamp": f"2026-02-28T{i:02d}:00:00+00:00", "event": "signal", "data": {}}
            for i in range(20)
        ]
        _write_trades_jsonl(project_root / "logs" / "trading", events)

        trades = reader.read_trade_log(limit=5)
        assert len(trades) == 5

    def test_versioned_log_dirs(self, reader: DashboardDataReader, project_root: Path):
        v11_dir = project_root / "logs" / "trading_v11"
        v11_dir.mkdir()
        events = [
            {"timestamp": "2026-02-28T01:00:00+00:00", "event": "fill",
             "data": {"contract_id": "VERSIONTEST"}},
        ]
        _write_trades_jsonl(v11_dir, events)

        trades = reader.read_trade_log()
        assert len(trades) == 1
        assert trades[0]["data"]["contract_id"] == "VERSIONTEST"

    def test_corrupt_line_skipped(self, reader: DashboardDataReader, project_root: Path):
        path = project_root / "logs" / "trading" / "trades.jsonl"
        path.write_text('{"event":"ok","timestamp":"2026-02-28T01:00:00+00:00","data":{}}\n{bad\n')

        trades = reader.read_trade_log()
        assert len(trades) == 1


# ============================================================
# DashboardDataReader — model registry
# ============================================================


class TestReadModelRegistry:
    def test_reads_registry(self, reader: DashboardDataReader, project_root: Path):
        registry = {
            "crypto_v11": {
                "domain": "crypto",
                "version": 11,
                "status": "production",
                "n_features": 31,
                "metrics": {"accuracy": 0.8745, "auc": 0.963},
                "trained_at": "2026-02-20T00:00:00+00:00",
            },
            "nfl_v3": {
                "domain": "nfl",
                "version": 3,
                "status": "production",
                "n_features": 418,
                "metrics": {"accuracy": 0.618, "auc": 0.661},
            },
        }
        (project_root / "models" / "registry.json").write_text(json.dumps(registry))

        models = reader.read_model_registry()
        assert len(models) == 2
        crypto = next(m for m in models if m["model_id"] == "crypto_v11")
        assert crypto["auc"] == 0.963
        assert crypto["status"] == "production"

    def test_missing_registry(self, reader: DashboardDataReader):
        assert reader.read_model_registry() == []


# ============================================================
# DashboardDataReader — IPC status
# ============================================================


class TestReadIpcStatus:
    def test_missing_ipc_files(self, reader: DashboardDataReader):
        result = reader.read_ipc_status()
        assert result["active_files"] == 0
        assert len(result["files"]) == 4  # 4 known files

    def test_present_ipc_file(self, reader: DashboardDataReader):
        ipc_dir = reader.ipc_dir
        data = {"direction": "bull", "updated_at": "2026-02-28T00:00:00Z"}
        (ipc_dir / "vol_regime.json").write_text(json.dumps(data))

        result = reader.read_ipc_status()
        assert result["active_files"] == 1
        vol = next(f for f in result["files"] if f["file"] == "vol_regime.json")
        assert vol["exists"] is True
        assert "age_seconds" in vol

    def test_stale_detection(self, reader: DashboardDataReader):
        ipc_dir = reader.ipc_dir
        path = ipc_dir / "metrics.json"
        path.write_text("{}")
        # Backdate mtime by 10 minutes
        import os
        old_time = time.time() - 600
        os.utime(path, (old_time, old_time))

        result = reader.read_ipc_status()
        metrics = next(f for f in result["files"] if f["file"] == "metrics.json")
        assert metrics["stale"] is True


# ============================================================
# DashboardDataReader — experiments
# ============================================================


class TestReadExperiments:
    def test_reads_experiments(self, reader: DashboardDataReader, project_root: Path):
        path = project_root / "logs" / "trading" / "experiments.jsonl"
        lines = [json.dumps({"rule": "max_loss", "triggered": False}) for _ in range(5)]
        path.write_text("\n".join(lines))

        exps = reader.read_experiments(limit=3)
        assert len(exps) == 3


# ============================================================
# DashboardDataReader — research
# ============================================================


class TestReadResearch:
    def test_aggregates_categories(self, reader: DashboardDataReader, project_root: Path):
        cat_dir = project_root / "research" / "categories"
        (cat_dir / "monitoring.json").write_text(json.dumps({
            "item-a": {"status": "implemented"},
            "item-b": {"status": "proposed"},
            "item-c": {"status": "implemented"},
        }))
        (cat_dir / "drift.json").write_text(json.dumps({
            "item-d": {"status": "implemented"},
        }))

        result = reader.read_research()
        assert result["total"] == 4
        assert result["implemented"] == 3
        assert result["proposed"] == 1
        assert result["categories"]["monitoring"]["implemented"] == 2
        assert result["categories"]["drift"]["total"] == 1


# ============================================================
# Cache behavior
# ============================================================


class TestCaching:
    def test_mtime_invalidation(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, trade_count=5)
        first = reader.read_paper_states()
        assert first[0]["trade_count"] == 5

        # Wait for TTL to expire
        time.sleep(0.15)

        # Overwrite with new data
        _write_paper_state(project_root / "data", 11, trade_count=10)
        second = reader.read_paper_states()
        assert second[0]["trade_count"] == 10

    def test_ttl_serves_cached(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, trade_count=5)
        reader.read_paper_states()

        # Overwrite immediately (within TTL)
        _write_paper_state(project_root / "data", 11, trade_count=99)
        cached = reader.read_paper_states()
        # Should still be 5 — TTL not expired
        assert cached[0]["trade_count"] == 5


# ============================================================
# Metrics computation
# ============================================================


class TestMetrics:
    def test_sharpe(self):
        # Constant returns: 1000 → 1010 → 1020 → 1030 → 1040
        equity = [1000, 1010, 1020, 1030, 1040]
        m = _compute_metrics(equity, 1000)
        assert m["sharpe"] is not None
        assert m["sharpe"] > 0

    def test_sortino_no_downside(self):
        # All positive: sortino should be inf
        equity = [1000, 1010, 1020, 1030]
        m = _compute_metrics(equity, 1000)
        assert m["sortino"] == float("inf")

    def test_sortino_with_downside(self):
        equity = [1000, 990, 1010, 995]
        m = _compute_metrics(equity, 1000)
        assert m["sortino"] is not None

    def test_calmar(self):
        equity = [1000, 1100, 900, 1050]
        m = _compute_metrics(equity, 1000)
        assert m["calmar"] is not None
        assert m["max_drawdown_pct"] > 0

    def test_max_drawdown(self):
        equity = [1000, 1200, 800, 1000]  # 33.3% drawdown from 1200→800
        m = _compute_metrics(equity, 1000)
        assert m["max_drawdown_pct"] == pytest.approx(33.33, abs=0.1)

    def test_no_history(self):
        m = _compute_metrics([], 1000)
        assert m["sharpe"] is None
        assert m["sortino"] is None
        assert m["calmar"] is None

    def test_single_point(self):
        m = _compute_metrics([1000], 1000)
        assert m["sharpe"] is None

    def test_flat_equity(self):
        m = _compute_metrics([1000, 1000, 1000], 1000)
        # All returns are 0, stdev is 0 → sharpe should be None
        assert m["sharpe"] is None
        assert m["max_drawdown_pct"] == 0.0


# ============================================================
# FastAPI endpoints
# ============================================================


class TestAPI:
    @pytest.fixture()
    def client(self, project_root: Path, tmp_path: Path):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root)
        return TestClient(app)

    def test_index(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "Sibyl" in r.text

    def test_status(self, client):
        r = client.get("/api/status")
        assert r.status_code == 200
        data = r.json()
        assert "total_pnl_cents" in data
        assert "timestamp" in data

    def test_trading(self, client, project_root: Path):
        _write_paper_state(project_root / "data", 11, trade_count=5)
        r = client.get("/api/trading")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["version"] == "v11"

    def test_models_empty(self, client):
        r = client.get("/api/models")
        assert r.status_code == 200
        assert r.json() == []

    def test_ipc(self, client):
        r = client.get("/api/ipc")
        assert r.status_code == 200
        data = r.json()
        assert "files" in data

    def test_trades_with_limit(self, client):
        r = client.get("/api/trades?limit=10")
        assert r.status_code == 200

    def test_experiments(self, client):
        r = client.get("/api/experiments")
        assert r.status_code == 200

    def test_risk(self, client):
        r = client.get("/api/risk")
        assert r.status_code == 200
        data = r.json()
        assert "kill_switch_active" in data

    def test_research(self, client):
        r = client.get("/api/research")
        assert r.status_code == 200
        data = r.json()
        assert "total" in data

    def test_equities_empty(self, client):
        r = client.get("/api/equities")
        assert r.status_code == 200
        data = r.json()
        assert data["holdings"] == []
        assert data["total_value_cents"] == 0

    def test_equities_with_data(self, client, project_root: Path):
        eq_dir = project_root / "data" / "equities" / "paper"
        eq_dir.mkdir(parents=True)
        state = {
            "positions": [
                {"ticker": "AAPL", "shares": 10, "cost_basis_cents": 17500,
                 "current_price_cents": 18000, "pnl_cents": 5000},
            ],
            "total_value_cents": 180000,
            "pnl_cents": 5000,
        }
        (eq_dir / "state.json").write_text(json.dumps(state))

        r = client.get("/api/equities")
        assert r.status_code == 200
        data = r.json()
        assert len(data["holdings"]) == 1
        assert data["holdings"][0]["ticker"] == "AAPL"
        assert data["total_value_cents"] == 180000
        assert data["pnl_cents"] == 5000

    def test_allocation_not_configured(self, client):
        r = client.get("/api/allocation")
        assert r.status_code == 200
        data = r.json()
        assert data["configured"] is False

    def test_allocation_with_data(self, client, project_root: Path):
        alloc = {
            "updated_at": "2026-02-28T12:00:00Z",
            "total_bankroll_cents": 2000000,
            "correlation_regime": 1,
            "exposure_factor": 1.0,
            "domains": {
                "crypto": {"weight": 0.3, "bankroll_cents": 600000},
                "nfl": {"weight": 0.2, "bankroll_cents": 400000},
            },
        }
        (project_root / "data" / "allocation.json").write_text(json.dumps(alloc))

        r = client.get("/api/allocation")
        assert r.status_code == 200
        data = r.json()
        assert data["configured"] is True
        assert "domains" in data
        assert data["domains"]["crypto"]["weight"] == 0.3

    def test_allocation_corrupt_json(self, client, project_root: Path):
        (project_root / "data" / "allocation.json").write_text("{bad json")
        r = client.get("/api/allocation")
        assert r.status_code == 200
        data = r.json()
        assert data["configured"] is False


# ============================================================
# DashboardDataReader — equities
# ============================================================


class TestReadEquities:
    def test_empty_when_no_dir(self, reader: DashboardDataReader):
        result = reader.read_equities()
        assert result["holdings"] == []
        assert result["total_value_cents"] == 0

    def test_reads_state_file(self, reader: DashboardDataReader, project_root: Path):
        eq_dir = project_root / "data" / "equities" / "paper"
        eq_dir.mkdir(parents=True)
        state = {
            "positions": [{"ticker": "MSFT", "shares": 5}],
            "total_value_cents": 250000,
            "pnl_cents": 10000,
        }
        (eq_dir / "state.json").write_text(json.dumps(state))

        result = reader.read_equities()
        assert len(result["holdings"]) == 1
        assert result["total_value_cents"] == 250000


# ============================================================
# DashboardDataReader — allocation
# ============================================================


class TestReadAllocation:
    def test_not_configured_when_missing(self, reader: DashboardDataReader):
        result = reader.read_allocation()
        assert result["configured"] is False

    def test_reads_allocation_json(self, reader: DashboardDataReader, project_root: Path):
        alloc = {
            "total_bankroll_cents": 1000000,
            "domains": {"crypto": {"weight": 0.5, "bankroll_cents": 500000}},
        }
        (project_root / "data" / "allocation.json").write_text(json.dumps(alloc))

        # Wait for TTL
        time.sleep(0.15)
        result = reader.read_allocation()
        assert result["configured"] is True
        assert "domains" in result

    def test_corrupt_json_returns_not_configured(
        self, reader: DashboardDataReader, project_root: Path
    ):
        (project_root / "data" / "allocation.json").write_text("{bad")
        result = reader.read_allocation()
        assert result["configured"] is False


# ============================================================
# CLI registration
# ============================================================


class TestCLI:
    def test_dashboard_command_exists(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["dashboard", "--help"])
        assert result.exit_code == 0
        assert "ops dashboard" in result.output.lower() or "port" in result.output.lower()
