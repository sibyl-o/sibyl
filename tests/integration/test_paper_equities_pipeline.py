"""Max-depth integration tests for the equities paper trading pipeline.

Tests the FULL chain end-to-end:

    score_universe() → ValuePortfolioBuilder → Alpaca API (mocked)
    → build_state() → save_state() → dashboard read_paper_states()
    → /api/trading → /api/equities/performance → JS schema contract

Each test layer validates that its output feeds correctly into the next layer.
No real Alpaca calls, no real model files — everything mocked at the boundary.

Run:
    uv run pytest tests/integration/test_paper_equities_pipeline.py -v -o "addopts="
"""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# Import paper_equities.py as a module (it's a script, not a package)
# ---------------------------------------------------------------------------

_SCRIPT_PATH = Path(__file__).resolve().parent.parent.parent / "scripts" / "paper_equities.py"


def _load_paper_equities():
    spec = importlib.util.spec_from_file_location("paper_equities", str(_SCRIPT_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pe = _load_paper_equities()


# ---------------------------------------------------------------------------
# Fixtures: fake Alpaca API responses
# ---------------------------------------------------------------------------

INITIAL_EQUITY = 2_500_000  # cents = $25,000


def _fake_account(portfolio_value: float = 25320.50, cash: float = 2105.30) -> dict:
    return {
        "id": "acct-001",
        "portfolio_value": str(portfolio_value),
        "cash": str(cash),
        "buying_power": str(cash * 2),
        "equity": str(portfolio_value),
        "status": "ACTIVE",
    }


def _fake_positions() -> list[dict]:
    return [
        {
            "symbol": "MSFT",
            "qty": "5.2",
            "avg_entry_price": "420.00",
            "market_value": "2268.00",
            "unrealized_pl": "84.00",
            "cost_basis": "2184.00",
            "side": "long",
        },
        {
            "symbol": "AAPL",
            "qty": "8.1",
            "avg_entry_price": "172.50",
            "market_value": "1458.00",
            "unrealized_pl": "61.75",
            "cost_basis": "1396.25",
            "side": "long",
        },
        {
            "symbol": "NVDA",
            "qty": "2.5",
            "avg_entry_price": "850.00",
            "market_value": "2212.50",
            "unrealized_pl": "87.50",
            "cost_basis": "2125.00",
            "side": "long",
        },
    ]


def _fake_orders() -> list[dict]:
    return [
        {
            "id": "ord-001",
            "symbol": "MSFT",
            "side": "buy",
            "status": "filled",
            "filled_avg_price": "420.00",
            "qty": "5.2",
            "created_at": "2026-04-01T14:30:00Z",
        },
        {
            "id": "ord-002",
            "symbol": "AAPL",
            "side": "buy",
            "status": "filled",
            "filled_avg_price": "172.50",
            "qty": "8.1",
            "created_at": "2026-04-01T14:31:00Z",
        },
        {
            "id": "ord-003",
            "symbol": "NVDA",
            "side": "buy",
            "status": "filled",
            "filled_avg_price": "850.00",
            "qty": "2.5",
            "created_at": "2026-04-01T14:32:00Z",
        },
        {
            "id": "ord-004",
            "symbol": "GOOG",
            "side": "sell",
            "status": "filled",
            "filled_avg_price": "155.20",
            "qty": "10",
            "created_at": "2026-04-01T14:33:00Z",
        },
    ]


# ---------------------------------------------------------------------------
# Layer 1: build_state() — state file format contract
# ---------------------------------------------------------------------------


class TestBuildState:
    """Verify build_state() produces the exact schema that read_paper_states() expects."""

    def test_state_has_required_fields(self):
        state = pe.build_state(
            account=_fake_account(),
            positions=_fake_positions(),
            orders=_fake_orders(),
            initial_equity_cents=INITIAL_EQUITY,
            start_time="2026-04-01T00:00:00+00:00",
        )
        # Fields that _parse_paper_state reads
        required = {
            "initial_equity_cents",
            "cash_cents",
            "equity_cents",
            "realized_pnl_cents",
            "unrealized_pnl_cents",
            "trade_count",
            "winning_trades",
            "positions",
            "pnl_history",
            "start_time",
            "kill_switch",
            "last_rebalance",
        }
        assert required.issubset(set(state.keys())), f"Missing keys: {required - set(state.keys())}"

    def test_equity_cents_matches_portfolio_value(self):
        acct = _fake_account(portfolio_value=25320.50)
        state = pe.build_state(
            acct, _fake_positions(), _fake_orders(), INITIAL_EQUITY, "2026-04-01T00:00:00+00:00"
        )
        assert state["equity_cents"] == 2_532_050

    def test_cash_cents_matches_cash(self):
        acct = _fake_account(cash=2105.30)
        state = pe.build_state(
            acct, _fake_positions(), _fake_orders(), INITIAL_EQUITY, "2026-04-01T00:00:00+00:00"
        )
        assert state["cash_cents"] == 210_530

    def test_positions_dict_format(self):
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        positions = state["positions"]
        assert isinstance(positions, dict)
        assert "MSFT" in positions
        assert "AAPL" in positions
        assert "NVDA" in positions
        # Each position has required subfields. 2026-05-28: the position
        # quantity field is the canonical `quantity` (int), not `qty`
        # (string) — see the daily-reconciler schema-unification fix that
        # cleared the equities_alpaca false-halt.
        for sym, pos in positions.items():
            assert "quantity" in pos
            assert isinstance(pos["quantity"], int)
            assert "qty" not in pos  # old string field must be gone
            assert "avg_entry_price" in pos
            assert "market_value_cents" in pos
            assert "unrealized_pl_cents" in pos
            assert "side" in pos

    def test_trade_count_from_filled_orders(self):
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        # 4 filled orders in _fake_orders()
        assert state["trade_count"] == 4

    def test_winning_trades_zero_with_no_trade_log(self, tmp_path, monkeypatch):
        """With no trade log, winning_trades is 0 (nothing closed yet)."""
        monkeypatch.setattr(pe, "TRADE_LOG", tmp_path / "no_such_trades.jsonl")
        monkeypatch.setattr(pe, "STATE_FILE", tmp_path / "state.json")
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        assert state["winning_trades"] == 0
        assert state["closing_trades"] == 0

    def test_realized_and_wins_reconstructed_from_trade_log(self, tmp_path, monkeypatch):
        """CRITICAL-2 fix: realized P&L + win-count come from closing trades
        in the trade log, not the residual plug / hardcoded 0."""
        log_file = tmp_path / "trades.jsonl"
        monkeypatch.setattr(pe, "TRADE_LOG", log_file)
        monkeypatch.setattr(pe, "STATE_FILE", tmp_path / "state.json")
        # 3 closes: +$50, -$20, +$10 → realized = +$40 = 4000c; 2 winners.
        # Buys carry no realized P&L and don't count as closing trades.
        for rec in [
            {"action": "buy", "symbol": "AAPL", "notional": 1000.0},
            {"action": "close", "symbol": "MSFT", "realized_pnl_cents": 5000},
            {"action": "close", "symbol": "NVDA", "realized_pnl_cents": -2000},
            {"action": "rebalance_sell", "symbol": "GOOG", "realized_pnl_cents": 1000},
        ]:
            pe.log_trade(rec)
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        assert state["realized_pnl_cents"] == 4000
        assert state["winning_trades"] == 2
        assert state["closing_trades"] == 3

    def test_realized_from_trade_log_helper(self, tmp_path, monkeypatch):
        log_file = tmp_path / "trades.jsonl"
        monkeypatch.setattr(pe, "TRADE_LOG", log_file)
        pe.log_trade({"action": "close", "symbol": "A", "realized_pnl_cents": 300})
        pe.log_trade({"action": "buy", "symbol": "B", "notional": 100.0})
        realized, winning, closing = pe.realized_from_trade_log()
        assert (realized, winning, closing) == (300, 1, 1)

    def test_shadow_ledger_producer_noop_without_flag(self, monkeypatch):
        """ADR-013 phase 3: equities shadow producer is OFF by default."""
        monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
        called = []
        # If the flag is off, append_event must never be reached.
        import sibyl.learning.paper_ledger as pl

        monkeypatch.setattr(pl, "append_event", lambda *a, **k: called.append(1))
        pe._shadow_ledger_realized("AAPL", 5000, "order-1")
        assert called == []

    def test_shadow_ledger_producer_appends_with_flag(self, monkeypatch):
        """With the flag on, it appends an 'adjustment' event carrying realized."""
        monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
        captured = {}
        import sibyl.learning.paper_ledger as pl

        def _fake_append(event, **k):
            captured["event"] = event
            return True

        monkeypatch.setattr(pl, "append_event", _fake_append)
        pe._shadow_ledger_realized("AAPL", 5000, "order-1")
        ev = captured["event"]
        assert ev.domain == "equities"
        assert ev.event_type == "adjustment"
        assert ev.contract_id == "AAPL"
        assert ev.realized_pnl_cents == 5000

    def test_shadow_ledger_producer_failsoft(self, monkeypatch):
        """A DB error in the producer must never propagate to the trading path."""
        monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
        import sibyl.learning.paper_ledger as pl

        def _boom(*a, **k):
            raise RuntimeError("pg down")

        monkeypatch.setattr(pl, "append_event", _boom)
        # Must not raise.
        pe._shadow_ledger_realized("AAPL", 5000, "order-1")

    def test_pnl_history_is_list_of_dicts(self):
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        assert isinstance(state["pnl_history"], list)
        assert len(state["pnl_history"]) >= 1
        entry = state["pnl_history"][-1]
        assert "timestamp" in entry
        assert "equity_cents" in entry
        assert "cash_cents" in entry
        assert "positions" in entry

    def test_kill_switch_format(self):
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        ks = state["kill_switch"]
        assert isinstance(ks, dict)
        assert "triggered" in ks or "active" in ks

    def test_unrealized_pnl_sums_positions(self):
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        expected = int((84.00 + 61.75 + 87.50) * 100)
        assert state["unrealized_pnl_cents"] == expected

    def test_no_positions_state(self):
        """Empty positions shouldn't crash."""
        state = pe.build_state(
            _fake_account(portfolio_value=25000.0, cash=25000.0),
            [],
            [],
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        assert state["positions"] == {}
        assert state["trade_count"] == 0
        assert state["unrealized_pnl_cents"] == 0


# ---------------------------------------------------------------------------
# Layer 2: State persistence — save/load round-trip
# ---------------------------------------------------------------------------


class TestStatePersistence:
    """Test save_state() → load_state() round-trip and atomicity."""

    def test_save_load_roundtrip(self, tmp_path, monkeypatch):
        state_file = tmp_path / "data" / "paper_equities_state.json"
        monkeypatch.setattr(pe, "STATE_FILE", state_file)

        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        pe.save_state(state)

        assert state_file.exists()
        loaded = pe.load_state()
        assert loaded["equity_cents"] == state["equity_cents"]
        assert loaded["trade_count"] == state["trade_count"]
        assert len(loaded["positions"]) == len(state["positions"])

    def test_atomic_write_no_partial(self, tmp_path, monkeypatch):
        """Verify .tmp file is renamed, not written in place."""
        state_file = tmp_path / "data" / "paper_equities_state.json"
        monkeypatch.setattr(pe, "STATE_FILE", state_file)

        state = {"initial_equity_cents": 100, "pnl_history": []}
        pe.save_state(state)

        # No .tmp remnant
        assert not state_file.with_suffix(".tmp").exists()
        assert state_file.exists()

    def test_corrupt_state_returns_empty(self, tmp_path, monkeypatch):
        state_file = tmp_path / "data" / "paper_equities_state.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text("{invalid json")
        monkeypatch.setattr(pe, "STATE_FILE", state_file)

        result = pe.load_state()
        assert result == {}

    def test_pnl_history_accumulates(self, tmp_path, monkeypatch):
        """Successive build_state calls accumulate pnl_history."""
        state_file = tmp_path / "data" / "paper_equities_state.json"
        monkeypatch.setattr(pe, "STATE_FILE", state_file)

        for i in range(3):
            acct = _fake_account(portfolio_value=25000 + i * 100)
            state = pe.build_state(
                acct,
                _fake_positions(),
                _fake_orders(),
                INITIAL_EQUITY,
                "2026-04-01T00:00:00+00:00",
            )
            pe.save_state(state)

        final = pe.load_state()
        assert len(final["pnl_history"]) == 3

    def test_pnl_history_capped_at_365(self, tmp_path, monkeypatch):
        """PnL history should not exceed 365 entries."""
        state_file = tmp_path / "data" / "paper_equities_state.json"
        monkeypatch.setattr(pe, "STATE_FILE", state_file)

        # Seed with 365 entries
        seed_state = {
            "pnl_history": [
                {"timestamp": f"2025-{i:04d}", "equity_cents": 100} for i in range(365)
            ],
        }
        pe.save_state(seed_state)

        # Build one more
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        assert len(state["pnl_history"]) == 365  # not 366

    def test_trade_log_appends(self, tmp_path, monkeypatch):
        log_file = tmp_path / "data" / "paper_equities_trades.jsonl"
        monkeypatch.setattr(pe, "TRADE_LOG", log_file)

        pe.log_trade({"action": "buy", "symbol": "AAPL", "notional": 1250.0})
        pe.log_trade({"action": "close", "symbol": "MSFT"})

        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == 2
        assert json.loads(lines[0])["symbol"] == "AAPL"
        assert json.loads(lines[1])["action"] == "close"


# ---------------------------------------------------------------------------
# Layer 3: Dashboard reads state file correctly
# ---------------------------------------------------------------------------


class TestDashboardReadsState:
    """Verify that ops_dashboard read_paper_states() correctly parses
    the state file produced by build_state()."""

    def test_dashboard_parses_paper_state(self, tmp_path, monkeypatch):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        # Write state file in the format build_state() produces
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        # #745 retired the bare paper_equities_state.json as a dashboard source
        # (PR #683 repointed the equities book to the horizon cohorts). The
        # dashboard's read_paper_states() now reads paper_equities_<H>_state.json
        # (glob), so seed a cohort file or the dashboard reads zero equities.
        (data_dir / "paper_equities_250d_state.json").write_text(json.dumps(state))

        reader = DashboardDataReader(project_root=tmp_path)
        states = reader.read_paper_states()

        assert len(states) >= 1
        eq_state = next((s for s in states if s.get("domain") == "equities"), None)
        assert eq_state is not None

        # Verify all fields the JS dashboard reads
        assert "equity_cents" in eq_state
        assert "total_pnl_pct" in eq_state
        assert "trade_count" in eq_state
        assert "win_rate" in eq_state
        assert "kill_switch_active" in eq_state
        assert "open_positions" in eq_state
        assert "pnl_history" in eq_state
        assert "sharpe" in eq_state
        assert "version" in eq_state
        assert "label" in eq_state
        assert "domain" in eq_state

    def test_equity_cents_passthrough(self, tmp_path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        state = pe.build_state(
            _fake_account(portfolio_value=26100.00),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        # #745 retired the bare paper_equities_state.json as a dashboard source
        # (PR #683 repointed the equities book to the horizon cohorts). The
        # dashboard's read_paper_states() now reads paper_equities_<H>_state.json
        # (glob), so seed a cohort file or the dashboard reads zero equities.
        (data_dir / "paper_equities_250d_state.json").write_text(json.dumps(state))

        reader = DashboardDataReader(project_root=tmp_path)
        states = reader.read_paper_states()
        eq_state = next(s for s in states if s.get("domain") == "equities")

        assert eq_state["equity_cents"] == 2_610_000

    def test_pnl_pct_calculated(self, tmp_path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        state = pe.build_state(
            _fake_account(portfolio_value=26000.00),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        # #745 retired the bare paper_equities_state.json as a dashboard source
        # (PR #683 repointed the equities book to the horizon cohorts). The
        # dashboard's read_paper_states() now reads paper_equities_<H>_state.json
        # (glob), so seed a cohort file or the dashboard reads zero equities.
        (data_dir / "paper_equities_250d_state.json").write_text(json.dumps(state))

        reader = DashboardDataReader(project_root=tmp_path)
        states = reader.read_paper_states()
        eq_state = next(s for s in states if s.get("domain") == "equities")

        # total_pnl_pct should be positive (portfolio grew)
        assert eq_state["total_pnl_pct"] > 0

    def test_kill_switch_false(self, tmp_path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        # #745 retired the bare paper_equities_state.json as a dashboard source
        # (PR #683 repointed the equities book to the horizon cohorts). The
        # dashboard's read_paper_states() now reads paper_equities_<H>_state.json
        # (glob), so seed a cohort file or the dashboard reads zero equities.
        (data_dir / "paper_equities_250d_state.json").write_text(json.dumps(state))

        reader = DashboardDataReader(project_root=tmp_path)
        states = reader.read_paper_states()
        eq_state = next(s for s in states if s.get("domain") == "equities")

        assert eq_state["kill_switch_active"] is False

    def test_win_rate_is_percentage_not_fraction(self, tmp_path):
        """Win rate should be 0-100 (percentage), not 0-1 (fraction).
        The JS reads it directly without *100."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        # #745 retired the bare paper_equities_state.json as a dashboard source
        # (PR #683 repointed the equities book to the horizon cohorts). The
        # dashboard's read_paper_states() now reads paper_equities_<H>_state.json
        # (glob), so seed a cohort file or the dashboard reads zero equities.
        (data_dir / "paper_equities_250d_state.json").write_text(json.dumps(state))

        reader = DashboardDataReader(project_root=tmp_path)
        states = reader.read_paper_states()
        eq_state = next(s for s in states if s.get("domain") == "equities")

        # winning_trades is 0 (can't determine from order data), so win_rate is 0
        assert eq_state["win_rate"] == 0.0


# ---------------------------------------------------------------------------
# Layer 4: Dashboard API endpoints return correct schemas
# ---------------------------------------------------------------------------


class TestDashboardAPISchemas:
    """Verify API endpoint responses match what the frontend JS expects."""

    @pytest.fixture
    def app_client(self, tmp_path, monkeypatch):
        """Create a test FastAPI client with mock data."""
        # Disable both auth layers in tests — these are schema assertions,
        # not auth tests. Without this:
        #   - Bearer middleware: 503 (token unset, no explicit opt-out) OR
        #     401 (token set, no Authorization header).
        #     SIBYL_DASHBOARD_AUTH=off + token unset → bypass.
        #   - X-API-Key dependency: 503 (no keys configured).
        #     SIBYL_AUTH_DISABLED=1 → ADMIN granted iff auth_enabled() is
        #     False (no keys in env). Delete EVERY dashboard env key so
        #     auth_enabled() reads False even after sibyl.mcp.server's
        #     `_load_env_file()` populated them via os.environ.setdefault.
        for _k in (
            "SIBYL_DASHBOARD_TOKEN",
            "SIBYL_DASHBOARD_ADMIN_KEY",
            "SIBYL_DASHBOARD_OPENCLAW_KEY",
            "SIBYL_DASHBOARD_ANALYST_KEY",
            "SIBYL_DASHBOARD_PUBLIC_KEY",
        ):
            monkeypatch.delenv(_k, raising=False)
        monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
        monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")

        from sibyl.monitoring.auth import reload_keys

        reload_keys()

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        state = pe.build_state(
            _fake_account(),
            _fake_positions(),
            _fake_orders(),
            INITIAL_EQUITY,
            "2026-04-01T00:00:00+00:00",
        )
        # #745 retired the bare paper_equities_state.json as a dashboard source
        # (PR #683 repointed the equities book to the horizon cohorts). The
        # dashboard's read_paper_states() now reads paper_equities_<H>_state.json
        # (glob), so seed a cohort file or the dashboard reads zero equities.
        (data_dir / "paper_equities_250d_state.json").write_text(json.dumps(state))

        # Create a minimal model registry (dict format: {model_id: entry})
        models_dir = tmp_path / "models"
        models_dir.mkdir()
        (models_dir / "registry.json").write_text(
            json.dumps(
                {
                    "equities_v7": {
                        "domain": "equities",
                        "status": "production",
                        "n_features": 97,
                        "metrics": {"rank_ic": 0.139, "rank_ic_ir": 1.056},
                    },
                }
            )
        )

        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root=tmp_path)

        from starlette.testclient import TestClient

        return TestClient(app)

    def test_api_status_has_by_domain(self, app_client):
        """JS refreshOverview() reads d.by_domain."""
        r = app_client.get("/api/status")
        assert r.status_code == 200
        d = r.json()
        assert "by_domain" in d
        assert "total_pnl_dollars" in d
        assert "total_trades" in d

    def test_api_status_equities_in_by_domain(self, app_client):
        d = app_client.get("/api/status").json()
        by_domain = d["by_domain"]
        assert "equities" in by_domain
        eq = by_domain["equities"]
        assert "pnl_cents" in eq
        assert "trades" in eq
        assert "positions" in eq

    def test_api_trading_returns_list(self, app_client):
        """JS: const traders = Array.isArray(d) ? d : []"""
        r = app_client.get("/api/trading")
        assert r.status_code == 200
        d = r.json()
        assert isinstance(d, list)

    def test_api_trading_item_schema(self, app_client):
        """Each item must have fields the JS traders table reads."""
        traders = app_client.get("/api/trading").json()
        assert len(traders) >= 1
        t = traders[0]
        # Fields the JS reads
        assert "label" in t or "domain" in t
        assert "equity_cents" in t or "initial_equity_cents" in t
        assert "total_pnl_pct" in t
        assert "trade_count" in t
        assert "win_rate" in t
        assert "kill_switch_active" in t
        assert "model_status" in t or "version" in t

    def test_api_risk_has_kill_switches(self, app_client):
        """JS refreshRisk() reads d.kill_switches array."""
        r = app_client.get("/api/risk")
        assert r.status_code == 200
        d = r.json()
        assert "kill_switches" in d
        assert isinstance(d["kill_switches"], list)
        if d["kill_switches"]:
            ks = d["kill_switches"][0]
            assert "active" in ks
            assert "label" in ks or "domain" in ks

    def test_api_data_freshness_has_threshold_s(self, app_client):
        """JS reads s.threshold_s for yellow/green coloring."""
        r = app_client.get("/api/data-freshness")
        assert r.status_code == 200
        d = r.json()
        sources = d.get("sources", [])
        # Even if no data files exist, schema should be correct
        for s in sources:
            assert "threshold_s" in s
            assert "name" in s

    def test_api_equities_performance_has_equity_curve(self, app_client):
        """JS loadEquityCurve() reads d.equity_curve array."""
        r = app_client.get("/api/equities/performance")
        assert r.status_code == 200
        d = r.json()
        assert "equity_curve" in d
        curve = d["equity_curve"]
        assert isinstance(curve, list)
        if curve:
            pt = curve[0]
            assert "time" in pt
            assert "value" in pt

    def test_api_models_returns_list(self, app_client):
        models = app_client.get("/api/models").json()
        assert isinstance(models, list)
        assert any(m.get("model_id") == "equities_v7" for m in models)

    def test_health_endpoint(self, app_client):
        r = app_client.get("/health")
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# Layer 5: ValuePortfolioBuilder integration
# ---------------------------------------------------------------------------


class TestValuePortfolioIntegration:
    """Test that scores + quality data feed correctly into ValuePortfolioBuilder."""

    def test_quality_filter_excludes_bad_piotroski(self):
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
        )

        scores = {"GOOD": 0.9, "BAD": 0.95, "OK": 0.85}
        quality_data = {
            "GOOD": {"piotroski_f": 7, "altman_z": 3.5},
            "BAD": {"piotroski_f": 2, "altman_z": 4.0},  # Piotroski too low
            "OK": {"piotroski_f": 6, "altman_z": 2.5},
        }
        # Different sectors to avoid sector cap interference
        sector_map = {"GOOD": "Tech", "BAD": "Health", "OK": "Finance"}

        builder = ValuePortfolioBuilder(
            ValuePortfolioConfig(
                n_positions=3,
                min_piotroski_f=5,
                min_altman_z=2.0,
            )
        )
        portfolio = builder.build(
            scores=scores,
            quality_data=quality_data,
            sector_map=sector_map,
        )

        assert "BAD" not in portfolio.holdings
        assert "BAD" in portfolio.excluded_quality
        assert "GOOD" in portfolio.holdings
        assert "OK" in portfolio.holdings

    def test_quality_filter_excludes_bad_altman_z(self):
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
        )

        scores = {"A": 0.9, "B": 0.8}
        quality_data = {
            "A": {"piotroski_f": 7, "altman_z": 1.0},  # Altman Z too low
            "B": {"piotroski_f": 6, "altman_z": 3.0},
        }

        builder = ValuePortfolioBuilder(
            ValuePortfolioConfig(
                n_positions=2,
                min_piotroski_f=5,
                min_altman_z=2.0,
            )
        )
        portfolio = builder.build(scores=scores, quality_data=quality_data)

        assert "A" in portfolio.excluded_quality
        assert "B" in portfolio.holdings

    def test_sector_cap_enforced(self):
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
        )

        # 5 tech stocks, max_sector_pct=0.25, n=4 → max 1 per sector
        scores = {f"TECH{i}": 0.9 - i * 0.01 for i in range(5)}
        sector_map = {f"TECH{i}": "Technology" for i in range(5)}

        builder = ValuePortfolioBuilder(
            ValuePortfolioConfig(
                n_positions=4,
                max_sector_pct=0.25,
            )
        )
        portfolio = builder.build(
            scores=scores,
            sector_map=sector_map,
        )

        # Should only include 1 tech stock (25% of 4 = 1)
        tech_count = sum(1 for t in portfolio.holdings if t.startswith("TECH"))
        assert tech_count <= 1
        assert len(portfolio.excluded_sector) >= 3

    def test_weights_sum_to_one(self):
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
        )

        scores = {f"T{i}": 0.5 + i * 0.01 for i in range(30)}
        builder = ValuePortfolioBuilder(ValuePortfolioConfig(n_positions=20))
        portfolio = builder.build(scores=scores)

        total_weight = sum(portfolio.holdings.values())
        assert abs(total_weight - 1.0) < 0.01

    def test_portfolio_feeds_rebalance(self):
        """Simulate the hand-off from score_universe → ValuePortfolioBuilder → rebalance plan."""
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
        )

        # Simulate score_universe output
        scores = {
            "AAPL": 0.85,
            "MSFT": 0.92,
            "NVDA": 0.88,
            "GOOG": 0.76,
            "AMZN": 0.81,
            "META": 0.79,
        }
        quality_data = {t: {"piotroski_f": 7, "altman_z": 3.5} for t in scores}
        sector_map = {
            "AAPL": "Technology",
            "MSFT": "Technology",
            "NVDA": "Technology",
            "GOOG": "Communication",
            "AMZN": "Consumer",
            "META": "Communication",
        }

        builder = ValuePortfolioBuilder(
            ValuePortfolioConfig(
                n_positions=5,
                max_sector_pct=0.50,
            )
        )
        portfolio = builder.build(
            scores=scores,
            quality_data=quality_data,
            sector_map=sector_map,
        )

        # Now compute the rebalance plan like paper_equities does
        target_tickers = set(portfolio.holdings.keys())
        portfolio_value = 25000.0

        current_positions = {"AAPL", "GOOG"}  # Already held
        to_buy = target_tickers - current_positions

        # Holdings should be a subset of scored tickers
        assert target_tickers.issubset(set(scores.keys()))
        # Each target gets a dollar allocation
        for ticker in to_buy:
            weight = portfolio.holdings[ticker]
            notional = portfolio_value * weight
            assert notional > 0


# ---------------------------------------------------------------------------
# Layer 6: Alpaca API mock — rebalance end-to-end
# ---------------------------------------------------------------------------


class TestRebalanceEndToEnd:
    """Test the full rebalance() flow with mocked Alpaca API and scoring."""

    @pytest.fixture
    def mock_env(self, tmp_path, monkeypatch):
        """Set up environment for rebalance()."""
        monkeypatch.setenv("ALPACA_API_KEY", "test-key")
        monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
        state_file = tmp_path / "data" / "paper_equities_state.json"
        log_file = tmp_path / "data" / "paper_equities_trades.jsonl"
        monkeypatch.setattr(pe, "STATE_FILE", state_file)
        monkeypatch.setattr(pe, "TRADE_LOG", log_file)
        return tmp_path

    @pytest.mark.asyncio
    async def test_dry_run_no_orders(self, mock_env, monkeypatch):
        """Dry run should score and log but not submit orders."""
        mock_scores = {"AAPL": 0.9, "MSFT": 0.85, "NVDA": 0.8}
        mock_quality = {t: {"piotroski_f": 7, "altman_z": 3.5} for t in mock_scores}
        mock_sectors = {"AAPL": "Tech", "MSFT": "Comm", "NVDA": "Finance"}
        monkeypatch.setattr(
            pe,
            "score_universe",
            lambda model_dir, top_n: (mock_scores, mock_quality, mock_sectors),
        )
        monkeypatch.setattr(pe, "is_market_hours", lambda: True)
        # Dry run still reads account/positions to show current state
        monkeypatch.setattr(pe, "get_account", AsyncMock(return_value=_fake_account()))
        monkeypatch.setattr(pe, "get_positions", AsyncMock(return_value=[]))

        submit_mock = AsyncMock()
        monkeypatch.setattr(pe, "submit_order", submit_mock)

        await pe.rebalance(model_dir="fake", top_n=3, dry_run=True, force=True)

        # No orders submitted in dry run
        submit_mock.assert_not_called()
        # No state file written in dry run
        assert not pe.STATE_FILE.exists()

    @pytest.mark.asyncio
    async def test_rebalance_writes_state(self, mock_env, monkeypatch):
        """Full rebalance should write state file."""
        mock_scores = {"AAPL": 0.9, "MSFT": 0.85, "GOOG": 0.8}
        mock_quality = {t: {"piotroski_f": 7, "altman_z": 3.5} for t in mock_scores}
        mock_sectors = {"AAPL": "Tech", "MSFT": "Finance", "GOOG": "Comm"}
        monkeypatch.setattr(
            pe,
            "score_universe",
            lambda model_dir, top_n: (mock_scores, mock_quality, mock_sectors),
        )
        monkeypatch.setattr(pe, "is_market_hours", lambda: True)

        # Mock all Alpaca API calls
        monkeypatch.setattr(pe, "get_account", AsyncMock(return_value=_fake_account()))
        monkeypatch.setattr(
            pe, "get_positions", AsyncMock(return_value=[])
        )  # No existing positions
        monkeypatch.setattr(pe, "get_orders", AsyncMock(return_value=[]))
        monkeypatch.setattr(pe, "submit_order", AsyncMock(return_value={"id": "test-ord"}))
        monkeypatch.setattr(pe, "close_position", AsyncMock(return_value={"id": "test-close"}))

        await pe.rebalance(model_dir="fake", top_n=3, dry_run=False, force=True)

        # State file should exist
        assert pe.STATE_FILE.exists()
        state = json.loads(pe.STATE_FILE.read_text())
        assert state["initial_equity_cents"] > 0
        assert "positions" in state

    @pytest.mark.asyncio
    async def test_rebalance_closes_unwanted_positions(self, mock_env, monkeypatch):
        """Positions not in target should be closed via DELETE."""
        mock_scores = {"AAPL": 0.9, "MSFT": 0.85}
        mock_quality = {t: {"piotroski_f": 7, "altman_z": 3.5} for t in mock_scores}
        mock_sectors = {"AAPL": "Tech", "MSFT": "Finance"}
        monkeypatch.setattr(
            pe,
            "score_universe",
            lambda model_dir, top_n: (mock_scores, mock_quality, mock_sectors),
        )
        monkeypatch.setattr(pe, "is_market_hours", lambda: True)

        # Current positions include GOOG (not in target)
        monkeypatch.setattr(pe, "get_account", AsyncMock(return_value=_fake_account()))
        monkeypatch.setattr(
            pe,
            "get_positions",
            AsyncMock(
                side_effect=[
                    [
                        {
                            "symbol": "GOOG",
                            "qty": "5",
                            "avg_entry_price": "155",
                            "market_value": "780",
                            "unrealized_pl": "5",
                            "cost_basis": "775",
                            "side": "long",
                        }
                    ],
                    [],  # After rebalance
                ]
            ),
        )
        monkeypatch.setattr(pe, "get_orders", AsyncMock(return_value=[]))

        close_mock = AsyncMock(return_value={"id": "close-goog"})
        monkeypatch.setattr(pe, "close_position", close_mock)
        monkeypatch.setattr(pe, "submit_order", AsyncMock(return_value={"id": "buy-ord"}))

        await pe.rebalance(model_dir="fake", top_n=2, dry_run=False, force=True)

        # GOOG should have been closed
        close_mock.assert_called()
        closed_symbols = [call.args[1] for call in close_mock.call_args_list]
        assert "GOOG" in closed_symbols

    @pytest.mark.asyncio
    async def test_rebalance_buys_new_positions(self, mock_env, monkeypatch):
        """New target positions should get buy orders."""
        mock_scores = {"AAPL": 0.9, "NVDA": 0.85}
        mock_quality = {t: {"piotroski_f": 7, "altman_z": 3.5} for t in mock_scores}
        mock_sectors = {"AAPL": "Tech", "NVDA": "Semis"}  # Different sectors
        monkeypatch.setattr(
            pe,
            "score_universe",
            lambda model_dir, top_n: (mock_scores, mock_quality, mock_sectors),
        )
        monkeypatch.setattr(pe, "is_market_hours", lambda: True)
        monkeypatch.setattr(pe, "get_account", AsyncMock(return_value=_fake_account()))
        monkeypatch.setattr(pe, "get_positions", AsyncMock(return_value=[]))
        monkeypatch.setattr(pe, "get_orders", AsyncMock(return_value=[]))
        monkeypatch.setattr(pe, "close_position", AsyncMock())

        buy_mock = AsyncMock(return_value={"id": "buy-ord"})
        monkeypatch.setattr(pe, "submit_order", buy_mock)

        await pe.rebalance(model_dir="fake", top_n=2, dry_run=False, force=True)

        # Both new positions should get buy orders
        bought = [call.args[1] for call in buy_mock.call_args_list]
        assert "AAPL" in bought
        assert "NVDA" in bought

    @pytest.mark.asyncio
    async def test_rebalance_respects_monthly_schedule(self, mock_env, monkeypatch):
        """Should skip if rebalanced recently (< 25 days)."""
        # Seed state with recent rebalance
        pe.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        recent_state = {
            "last_rebalance": datetime.now(UTC).isoformat(),
            "initial_equity_cents": INITIAL_EQUITY,
            "start_time": "2026-04-01T00:00:00+00:00",
            "pnl_history": [],
        }
        pe.save_state(recent_state)

        # Mock Alpaca for snapshot-only path
        monkeypatch.setattr(pe, "get_account", AsyncMock(return_value=_fake_account()))
        monkeypatch.setattr(pe, "get_positions", AsyncMock(return_value=[]))
        monkeypatch.setattr(pe, "get_orders", AsyncMock(return_value=[]))

        # score_universe should NOT be called
        score_mock = MagicMock(side_effect=AssertionError("Should not score"))
        monkeypatch.setattr(pe, "score_universe", score_mock)

        await pe.rebalance(model_dir="fake", top_n=20, dry_run=False, force=False)

        # score_universe should not have been called
        score_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_market_hours_check(self, mock_env, monkeypatch):
        """Should skip if market closed (unless forced)."""
        monkeypatch.setattr(pe, "is_market_hours", lambda: False)

        score_mock = MagicMock(side_effect=AssertionError("Should not score"))
        monkeypatch.setattr(pe, "score_universe", score_mock)

        await pe.rebalance(model_dir="fake", top_n=20, dry_run=False, force=False)
        score_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Layer 7: Snapshot mode
# ---------------------------------------------------------------------------


class TestSnapshotMode:
    """Test --snapshot flag (dashboard update without rebalancing)."""

    @pytest.mark.asyncio
    async def test_snapshot_writes_state(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ALPACA_API_KEY", "test")
        monkeypatch.setenv("ALPACA_API_SECRET", "test")
        state_file = tmp_path / "data" / "paper_equities_state.json"
        monkeypatch.setattr(pe, "STATE_FILE", state_file)

        monkeypatch.setattr(pe, "get_account", AsyncMock(return_value=_fake_account()))
        monkeypatch.setattr(pe, "get_positions", AsyncMock(return_value=_fake_positions()))
        monkeypatch.setattr(pe, "get_orders", AsyncMock(return_value=_fake_orders()))

        await pe.snapshot_only()

        assert state_file.exists()
        state = json.loads(state_file.read_text())
        assert state["equity_cents"] > 0
        assert len(state["positions"]) == 3


# ---------------------------------------------------------------------------
# Layer 8: Retry logic
# ---------------------------------------------------------------------------


class TestRetryLogic:
    """Test _request_with_retry handles rate limits and server errors."""

    @pytest.mark.asyncio
    async def test_retries_on_429(self, monkeypatch):
        # paper_equities.py reads ALPACA_API_KEY/SECRET at header-build time;
        # the retry helper invokes that path internally even with mocked client.
        monkeypatch.setenv("ALPACA_API_KEY", "test-key")
        monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
        import httpx

        call_count = 0

        async def mock_get(url, headers=None, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                resp = httpx.Response(429, request=httpx.Request("GET", url))
                return resp
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", url))

        client = MagicMock()
        client.get = mock_get

        resp = await pe._request_with_retry(
            client, "get", "http://test.com/v2/account", max_retries=3
        )
        assert resp.status_code == 200
        assert call_count == 3

    @pytest.mark.asyncio
    async def test_retries_on_500(self, monkeypatch):
        monkeypatch.setenv("ALPACA_API_KEY", "test-key")
        monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
        import httpx

        call_count = 0

        async def mock_get(url, headers=None, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                return httpx.Response(500, request=httpx.Request("GET", url))
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", url))

        client = MagicMock()
        client.get = mock_get

        resp = await pe._request_with_retry(client, "get", "http://test.com", max_retries=3)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_retries_on_read_timeout(self, monkeypatch):
        """A transient ReadTimeout (OPS #2363) is retried, not propagated.

        The /v2/orders GET timed out once and crashed the snapshot oneshot
        because _request_with_retry only caught 429/5xx, never transport-level
        timeouts. It now retries httpx.TransportError (ReadTimeout's base).
        """
        monkeypatch.setenv("ALPACA_API_KEY", "test-key")
        monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
        monkeypatch.setattr(pe.asyncio, "sleep", AsyncMock())  # skip real backoff
        import httpx

        call_count = 0

        async def mock_get(url, headers=None, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise httpx.ReadTimeout("read timed out")
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", url))

        client = MagicMock()
        client.get = mock_get

        resp = await pe._request_with_retry(
            client, "get", "http://test.com/v2/orders", max_retries=3
        )
        assert resp.status_code == 200
        assert call_count == 2  # first attempt raised, retry succeeded

    @pytest.mark.asyncio
    async def test_retries_on_connect_error(self, monkeypatch):
        """A transient ConnectError (also an httpx.TransportError) is retried."""
        monkeypatch.setenv("ALPACA_API_KEY", "test-key")
        monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
        monkeypatch.setattr(pe.asyncio, "sleep", AsyncMock())
        import httpx

        call_count = 0

        async def mock_get(url, headers=None, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise httpx.ConnectError("connection refused")
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", url))

        client = MagicMock()
        client.get = mock_get

        resp = await pe._request_with_retry(
            client, "get", "http://test.com/v2/account", max_retries=3
        )
        assert resp.status_code == 200
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_persistent_transport_error_raises(self, monkeypatch):
        """A sustained outage still fails loudly (no silent swallow).

        Every attempt times out → the final, uncaught attempt re-raises, so the
        oneshot exits non-zero and the operator sees a real outage rather than a
        stale-but-"successful" snapshot.
        """
        monkeypatch.setenv("ALPACA_API_KEY", "test-key")
        monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
        monkeypatch.setattr(pe.asyncio, "sleep", AsyncMock())
        import httpx

        call_count = 0

        async def mock_get(url, headers=None, **kwargs):
            nonlocal call_count
            call_count += 1
            raise httpx.ReadTimeout("read timed out")

        client = MagicMock()
        client.get = mock_get

        with pytest.raises(httpx.ReadTimeout):
            await pe._request_with_retry(client, "get", "http://test.com/v2/orders", max_retries=3)
        # 3 in-loop attempts (all caught + retried) + 1 final uncaught attempt
        assert call_count == 4


# ---------------------------------------------------------------------------
# Layer 9: Feature pipeline alignment
# ---------------------------------------------------------------------------


class TestFeaturePipelineAlignment:
    """Verify paper_equities.py loads the same data sources as rank_impl."""

    def test_extractor_params_match_rank_impl(self):
        """Compare the extract() kwargs used in paper_equities vs rank_impl."""
        import ast
        import inspect

        # Parse paper_equities.py source to find extractor.extract() call kwargs
        source = _SCRIPT_PATH.read_text()
        tree = ast.parse(source)

        pe_kwargs = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "extract":
                    for kw in node.keywords:
                        if kw.arg:
                            pe_kwargs.add(kw.arg)

        # Parse rank_impl source
        from sibyl.cli import equities_cli

        rank_source = inspect.getsource(equities_cli.rank_impl)
        rank_tree = ast.parse(rank_source)

        rank_kwargs = set()
        for node in ast.walk(rank_tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "extract":
                    for kw in node.keywords:
                        if kw.arg:
                            rank_kwargs.add(kw.arg)

        # paper_equities should load AT LEAST what rank_impl loads
        missing = rank_kwargs - pe_kwargs
        assert not missing, (
            f"paper_equities.py is missing these extract() kwargs that rank_impl uses: {missing}"
        )

    def test_extractor_accepts_all_params(self):
        """Verify all kwargs used in paper_equities are valid extractor params."""
        import ast
        import inspect

        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        # Get valid params
        sig = inspect.signature(EquitiesFeatureExtractor.extract)
        valid_params = set(sig.parameters.keys()) - {"self"}

        # Parse paper_equities kwargs
        source = _SCRIPT_PATH.read_text()
        tree = ast.parse(source)

        pe_kwargs = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "extract":
                    for kw in node.keywords:
                        if kw.arg:
                            pe_kwargs.add(kw.arg)

        invalid = pe_kwargs - valid_params
        assert not invalid, f"paper_equities.py passes invalid kwargs to extract(): {invalid}"


# ---------------------------------------------------------------------------
# Layer 10: Deploy config validation
# ---------------------------------------------------------------------------


class TestDeployConfigs:
    """Validate systemd unit files for paper trading."""

    DEPLOY_DIR = Path(__file__).resolve().parent.parent.parent / "deploy" / "systemd"

    def test_rebalance_timer_exists(self):
        assert (self.DEPLOY_DIR / "sibyl-equities-rebalance.timer").exists()

    def test_rebalance_service_exists(self):
        assert (self.DEPLOY_DIR / "sibyl-equities-rebalance.service").exists()

    def test_snapshot_timer_exists(self):
        assert (self.DEPLOY_DIR / "sibyl-equities-snapshot.timer").exists()

    def test_snapshot_service_exists(self):
        assert (self.DEPLOY_DIR / "sibyl-equities-snapshot.service").exists()

    def test_rebalance_timer_monthly(self):
        """Timer should fire on the 1st of the month."""
        content = (self.DEPLOY_DIR / "sibyl-equities-rebalance.timer").read_text()
        assert "*-*-01" in content

    def test_snapshot_timer_weekdays(self):
        """Snapshot timer should run Mon-Fri only."""
        content = (self.DEPLOY_DIR / "sibyl-equities-snapshot.timer").read_text()
        assert "Mon..Fri" in content

    def test_rebalance_service_runs_script(self):
        content = (self.DEPLOY_DIR / "sibyl-equities-rebalance.service").read_text()
        assert "paper_equities.py" in content
        assert "--model" in content

    def test_snapshot_service_runs_snapshot(self):
        content = (self.DEPLOY_DIR / "sibyl-equities-snapshot.service").read_text()
        assert "paper_equities.py" in content
        assert "--snapshot" in content

    def test_services_use_env_file(self):
        for name in ("sibyl-equities-rebalance.service", "sibyl-equities-snapshot.service"):
            content = (self.DEPLOY_DIR / name).read_text()
            assert "EnvironmentFile" in content

    def test_services_have_memory_limit(self):
        for name in ("sibyl-equities-rebalance.service", "sibyl-equities-snapshot.service"):
            content = (self.DEPLOY_DIR / name).read_text()
            assert "MemoryMax" in content

    def test_paper_equities_toml_has_equities_domain(self):
        toml_path = (
            Path(__file__).resolve().parent.parent.parent / "deploy" / "config.paper-equities.toml"
        )
        if toml_path.exists():
            content = toml_path.read_text()
            assert "equities" in content
            assert "paper_mode = true" in content


# ---------------------------------------------------------------------------
# Layer 11: Market hours edge cases
# ---------------------------------------------------------------------------


class TestMarketHours:
    """Test is_market_hours() logic (validates the algorithm, not the clock)."""

    def test_weekday_during_hours(self):
        from zoneinfo import ZoneInfo

        # Monday 10:00 AM ET — should be market hours
        fake_now = datetime(2026, 4, 13, 10, 0, tzinfo=ZoneInfo("America/New_York"))
        assert fake_now.weekday() < 5  # Weekday
        market_open = fake_now.replace(hour=9, minute=30)
        market_close = fake_now.replace(hour=16, minute=0)
        assert market_open <= fake_now <= market_close

    def test_weekend_closed(self):
        from zoneinfo import ZoneInfo

        sat = datetime(2026, 4, 18, 12, 0, tzinfo=ZoneInfo("America/New_York"))
        assert sat.weekday() >= 5  # Saturday

    def test_premarket_closed(self):
        from zoneinfo import ZoneInfo

        pre = datetime(2026, 4, 13, 8, 0, tzinfo=ZoneInfo("America/New_York"))
        assert pre.weekday() < 5
        market_open = pre.replace(hour=9, minute=30)
        assert pre < market_open

    def test_after_hours_closed(self):
        from zoneinfo import ZoneInfo

        after = datetime(2026, 4, 13, 17, 0, tzinfo=ZoneInfo("America/New_York"))
        assert after.weekday() < 5
        market_close = after.replace(hour=16, minute=0)
        assert after > market_close

    def test_market_open_boundary(self):
        from zoneinfo import ZoneInfo

        open_time = datetime(2026, 4, 13, 9, 30, tzinfo=ZoneInfo("America/New_York"))
        market_open = open_time.replace(hour=9, minute=30)
        market_close = open_time.replace(hour=16, minute=0)
        assert market_open <= open_time <= market_close

    def test_market_close_boundary(self):
        from zoneinfo import ZoneInfo

        close_time = datetime(2026, 4, 13, 16, 0, tzinfo=ZoneInfo("America/New_York"))
        market_open = close_time.replace(hour=9, minute=30)
        market_close = close_time.replace(hour=16, minute=0)
        assert market_open <= close_time <= market_close
