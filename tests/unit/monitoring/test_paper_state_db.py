"""Tests for PaperTradingStateDB — PostgreSQL-backed paper trading persistence."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.paper_state_db import PaperTradingStateDB


# ============================================================
# Helpers
# ============================================================


def _make_db() -> MagicMock:
    """Build a mock SibylDatabase with transaction context manager."""
    db = MagicMock()
    conn = MagicMock()
    cur = MagicMock()

    # transaction() returns a context manager yielding conn
    db.transaction.return_value.__enter__ = MagicMock(return_value=conn)
    db.transaction.return_value.__exit__ = MagicMock(return_value=False)

    # conn.cursor() returns a context manager yielding cur
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cur)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

    # Stash for assertions
    db._mock_conn = conn
    db._mock_cur = cur
    return db


def _sample_positions() -> list[dict]:
    return [
        {
            "contract_id": "KXBTC-26MAR-YES",
            "side": "yes",
            "quantity": 10,
            "avg_price": 55,
            "entry_time": "2026-03-26T10:00:00+00:00",
            "fills_fifo": [(55, 10)],
            "extras": {},
        },
    ]


def _sample_pnl_history() -> list[dict]:
    return [
        {"ts": "2026-03-26T09:00:00+00:00", "equity_cents": 100_000},
        {"ts": "2026-03-26T10:00:00+00:00", "equity_cents": 100_150},
    ]


def _sample_tracked_orders() -> list[dict]:
    return [
        {
            "order_id": "ord-001",
            "contract_id": "KXBTC-26MAR-YES",
            "side": "yes",
            "price_cents": 52,
            "quantity": 5,
            "edge_cents": 3,
            "model_prob": 0.55,
            "strategy": "directional",
            "status": "open",
            "submitted_at": "2026-03-26T10:01:00+00:00",
            "attempts": 1,
        },
    ]


# ============================================================
# Initialization
# ============================================================


class TestInit:
    def test_stores_state_id_and_domain(self):
        db = _make_db()
        sdb = PaperTradingStateDB("economics", "economics", db=db)
        assert sdb.state_id == "economics"
        assert sdb.domain == "economics"

    def test_lazy_db_fallback(self):
        """When db is None, accessing .db calls get_db()."""
        sdb = PaperTradingStateDB("nhl", "nhl", db=None)
        mock_db = MagicMock()
        with patch("sibyl.monitoring.paper_state_db.get_db", return_value=mock_db):
            assert sdb.db is mock_db

    def test_explicit_db_used(self):
        db = _make_db()
        sdb = PaperTradingStateDB("nhl", "nhl", db=db)
        assert sdb.db is db


# ============================================================
# save
# ============================================================


class TestSave:
    def test_save_opens_transaction(self):
        db = _make_db()
        sdb = PaperTradingStateDB("crypto", "crypto", db=db)
        sdb.save(
            initial_equity_cents=100_000,
            cash_cents=95_000,
            realized_pnl_cents=500,
            unrealized_pnl_cents=200,
            day_start_equity_cents=100_000,
            trade_count=5,
            winning_trades=3,
            start_time="2026-03-26T08:00:00+00:00",
            positions=[],
            pnl_history=[],
            tracked_orders=[],
        )
        db.transaction.assert_called_once()

    def test_save_upserts_state_row(self):
        db = _make_db()
        cur = db._mock_cur
        # fetchone for max(ts) query — no history to process
        cur.fetchone.return_value = (None,)

        sdb = PaperTradingStateDB("economics", "economics", db=db)
        sdb.save(
            initial_equity_cents=100_000,
            cash_cents=99_000,
            realized_pnl_cents=0,
            unrealized_pnl_cents=0,
            day_start_equity_cents=100_000,
            trade_count=0,
            winning_trades=0,
            start_time="2026-03-26T08:00:00+00:00",
            positions=[],
            pnl_history=[],
            tracked_orders=[],
            kill_switch={"active": False},
            drawdown={"max_dd": 0},
        )

        # First execute call is the UPSERT
        first_call = cur.execute.call_args_list[0]
        sql = first_call[0][0]
        params = first_call[0][1]
        assert "INSERT INTO paper_trading_state" in sql
        assert "ON CONFLICT (state_id) DO UPDATE" in sql
        assert params[0] == "economics"
        assert params[1] == "economics"
        assert params[2] == 100_000  # initial_equity_cents
        assert params[3] == 99_000   # cash_cents

    def test_save_with_positions(self):
        db = _make_db()
        cur = db._mock_cur
        cur.fetchone.return_value = (None,)

        sdb = PaperTradingStateDB("crypto", "crypto", db=db)
        positions = _sample_positions()
        sdb.save(
            initial_equity_cents=100_000,
            cash_cents=94_500,
            realized_pnl_cents=0,
            unrealized_pnl_cents=0,
            day_start_equity_cents=100_000,
            trade_count=1,
            winning_trades=0,
            start_time="2026-03-26T08:00:00+00:00",
            positions=positions,
            pnl_history=[],
            tracked_orders=[],
        )

        calls = [c[0][0] for c in cur.execute.call_args_list]
        assert any("DELETE FROM paper_trading_positions" in c for c in calls)
        assert any("INSERT INTO paper_trading_positions" in c for c in calls)

    def test_save_with_pnl_history_dedup(self):
        """New pnl_history entries after max existing ts are inserted."""
        db = _make_db()
        cur = db._mock_cur
        existing_max = datetime(2026, 3, 26, 9, 0, 0, tzinfo=timezone.utc)
        cur.fetchone.return_value = (existing_max,)

        sdb = PaperTradingStateDB("crypto", "crypto", db=db)
        history = _sample_pnl_history()  # 09:00 and 10:00
        sdb.save(
            initial_equity_cents=100_000,
            cash_cents=100_000,
            realized_pnl_cents=0,
            unrealized_pnl_cents=0,
            day_start_equity_cents=100_000,
            trade_count=0,
            winning_trades=0,
            start_time="2026-03-26T08:00:00+00:00",
            positions=[],
            pnl_history=history,
            tracked_orders=[],
        )

        calls_sql = [c[0][0] for c in cur.execute.call_args_list]
        assert any("max(ts)" in c for c in calls_sql)
        # Only the 10:00 entry (after max 09:00) should be inserted
        pnl_inserts = [c for c in cur.execute.call_args_list
                       if "INSERT INTO paper_pnl_history" in c[0][0]]
        assert len(pnl_inserts) == 1
        assert pnl_inserts[0][0][1][1] == "2026-03-26T10:00:00+00:00"

    def test_save_with_tracked_orders(self):
        db = _make_db()
        cur = db._mock_cur
        cur.fetchone.return_value = (None,)

        sdb = PaperTradingStateDB("crypto", "crypto", db=db)
        orders = _sample_tracked_orders()
        sdb.save(
            initial_equity_cents=100_000,
            cash_cents=99_000,
            realized_pnl_cents=0,
            unrealized_pnl_cents=0,
            day_start_equity_cents=100_000,
            trade_count=0,
            winning_trades=0,
            start_time="2026-03-26T08:00:00+00:00",
            positions=[],
            pnl_history=[],
            tracked_orders=orders,
        )

        calls_sql = [c[0][0] for c in cur.execute.call_args_list]
        assert any("DELETE FROM paper_tracked_orders" in c for c in calls_sql)

    def test_save_defaults_kill_switch_and_drawdown(self):
        """kill_switch and drawdown default to empty JSON objects."""
        db = _make_db()
        cur = db._mock_cur
        cur.fetchone.return_value = (None,)

        sdb = PaperTradingStateDB("nhl", "nhl", db=db)
        sdb.save(
            initial_equity_cents=50_000,
            cash_cents=50_000,
            realized_pnl_cents=0,
            unrealized_pnl_cents=0,
            day_start_equity_cents=50_000,
            trade_count=0,
            winning_trades=0,
            start_time=None,
            positions=[],
            pnl_history=[],
            tracked_orders=[],
        )

        # UPSERT params — kill_switch (index 10) and drawdown (index 11)
        upsert_params = cur.execute.call_args_list[0][0][1]
        assert upsert_params[10] == "{}"  # kill_switch
        assert upsert_params[11] == "{}"  # drawdown
        assert upsert_params[12] == "{}"  # extras


# ============================================================
# load
# ============================================================


class TestLoad:
    def test_load_returns_none_when_missing(self):
        db = _make_db()
        db.fetch_one_dict.return_value = None
        sdb = PaperTradingStateDB("missing", "missing", db=db)
        assert sdb.load() is None

    def test_load_returns_checkpoint_dict(self):
        db = _make_db()

        # Scalar state
        db.fetch_one_dict.return_value = {
            "state_id": "economics",
            "domain": "economics",
            "initial_equity_cents": 100_000,
            "cash_cents": 98_000,
            "realized_pnl_cents": 200,
            "unrealized_pnl_cents": -50,
            "day_start_equity_cents": 100_000,
            "trade_count": 3,
            "winning_trades": 2,
            "start_time": "2026-03-26T08:00:00+00:00",
            "kill_switch": {"active": False},
            "drawdown": {"max_dd": 500},
            "extras": {},
            "updated_at": "2026-03-26T12:00:00+00:00",
        }

        # Positions
        db.fetch_all_dicts.side_effect = [
            # positions query
            [
                {
                    "contract_id": "KXFEDRATE-YES",
                    "side": "yes",
                    "quantity": 10,
                    "avg_price": 65,
                    "entry_time": "2026-03-26T09:00:00+00:00",
                    "fills_fifo": [(65, 10)],
                    "extras": {},
                },
            ],
            # pnl_history query
            [
                {
                    "ts": datetime(2026, 3, 26, 9, 0, 0, tzinfo=timezone.utc),
                    "equity_cents": 100_000,
                },
            ],
            # tracked_orders query
            [
                {
                    "order_id": "ord-100",
                    "contract_id": "KXFEDRATE-YES",
                    "side": "yes",
                    "price_cents": 63,
                    "quantity": 5,
                    "edge_cents": 2,
                    "model_prob": 0.67,
                    "strategy": "directional",
                    "status": "open",
                    "submitted_at": datetime(2026, 3, 26, 9, 30, 0, tzinfo=timezone.utc),
                    "attempts": 1,
                },
            ],
        ]

        sdb = PaperTradingStateDB("economics", "economics", db=db)
        result = sdb.load()

        assert result is not None
        assert result["initial_equity_cents"] == 100_000
        assert result["cash_cents"] == 98_000
        assert result["realized_pnl_cents"] == 200
        assert result["unrealized_pnl_cents"] == -50
        assert result["trade_count"] == 3
        assert result["winning_trades"] == 2
        assert result["start_time"] == "2026-03-26T08:00:00+00:00"

        # Positions keyed by contract_id
        assert "KXFEDRATE-YES" in result["positions"]
        pos = result["positions"]["KXFEDRATE-YES"]
        assert pos["side"] == "yes"
        assert pos["quantity"] == 10

        # PnL history
        assert len(result["pnl_history"]) == 1
        assert result["pnl_history"][0]["equity_cents"] == 100_000

        # Tracked orders
        assert len(result["tracked_orders"]) == 1
        assert result["tracked_orders"][0]["order_id"] == "ord-100"
        assert result["tracked_orders"][0]["submitted_at"] == "2026-03-26T09:30:00+00:00"

        # Kill switch / drawdown
        assert result["kill_switch"] == {"active": False}
        assert result["drawdown"] == {"max_dd": 500}

    def test_load_empty_positions_and_orders(self):
        db = _make_db()
        db.fetch_one_dict.return_value = {
            "state_id": "nhl",
            "domain": "nhl",
            "initial_equity_cents": 50_000,
            "cash_cents": 50_000,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "day_start_equity_cents": 50_000,
            "trade_count": 0,
            "winning_trades": 0,
            "start_time": None,
            "kill_switch": {},
            "drawdown": {},
            "extras": {},
            "updated_at": "2026-03-26T12:00:00+00:00",
        }
        db.fetch_all_dicts.side_effect = [[], [], []]

        sdb = PaperTradingStateDB("nhl", "nhl", db=db)
        result = sdb.load()

        assert result is not None
        assert result["positions"] == {}
        assert result["pnl_history"] == []
        assert result["tracked_orders"] == []
        # Empty dicts become None for compatibility
        assert result["kill_switch"] is None
        assert result["drawdown"] is None

    def test_load_converts_datetime_start_time(self):
        """start_time stored as datetime is converted to isoformat string."""
        db = _make_db()
        db.fetch_one_dict.return_value = {
            "state_id": "crypto",
            "domain": "crypto",
            "initial_equity_cents": 100_000,
            "cash_cents": 100_000,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "day_start_equity_cents": 100_000,
            "trade_count": 0,
            "winning_trades": 0,
            "start_time": datetime(2026, 3, 26, 8, 0, 0, tzinfo=timezone.utc),
            "kill_switch": {},
            "drawdown": {},
            "extras": {},
            "updated_at": "2026-03-26T12:00:00+00:00",
        }
        db.fetch_all_dicts.side_effect = [[], [], []]

        sdb = PaperTradingStateDB("crypto", "crypto", db=db)
        result = sdb.load()
        assert result["start_time"] == "2026-03-26T08:00:00+00:00"


# ============================================================
# append_pnl_snapshot
# ============================================================


class TestAppendPnlSnapshot:
    def test_inserts_single_row(self):
        db = _make_db()
        sdb = PaperTradingStateDB("economics", "economics", db=db)
        sdb.append_pnl_snapshot("2026-03-26T12:00:00+00:00", 101_000)

        db.execute.assert_called_once()
        sql, params = db.execute.call_args[0]
        assert "INSERT INTO paper_pnl_history" in sql
        assert params == ("economics", "2026-03-26T12:00:00+00:00", 101_000)

    def test_multiple_snapshots(self):
        db = _make_db()
        sdb = PaperTradingStateDB("crypto", "crypto", db=db)
        sdb.append_pnl_snapshot("2026-03-26T12:00:00+00:00", 100_000)
        sdb.append_pnl_snapshot("2026-03-26T12:05:00+00:00", 100_050)
        assert db.execute.call_count == 2


# ============================================================
# exists
# ============================================================


class TestExists:
    def test_exists_true(self):
        db = _make_db()
        db.fetch_one.return_value = (1,)
        sdb = PaperTradingStateDB("economics", "economics", db=db)
        assert sdb.exists() is True

    def test_exists_false(self):
        db = _make_db()
        db.fetch_one.return_value = None
        sdb = PaperTradingStateDB("missing", "missing", db=db)
        assert sdb.exists() is False

    def test_exists_queries_correct_table(self):
        db = _make_db()
        db.fetch_one.return_value = None
        sdb = PaperTradingStateDB("nhl", "nhl", db=db)
        sdb.exists()

        sql, params = db.fetch_one.call_args[0]
        assert "paper_trading_state" in sql
        assert params == ("nhl",)


# ============================================================
# Round-trip (save then load)
# ============================================================


class TestRoundTrip:
    """Verify save/load produce compatible data structures."""

    def test_checkpoint_keys_present(self):
        """load() output has all keys expected by PnLTracker.from_checkpoint."""
        db = _make_db()
        db.fetch_one_dict.return_value = {
            "state_id": "crypto",
            "domain": "crypto",
            "initial_equity_cents": 100_000,
            "cash_cents": 95_000,
            "realized_pnl_cents": 500,
            "unrealized_pnl_cents": 200,
            "day_start_equity_cents": 100_000,
            "trade_count": 5,
            "winning_trades": 3,
            "start_time": "2026-03-26T08:00:00+00:00",
            "kill_switch": {"active": False, "pnl_cents": -200},
            "drawdown": {"max_dd": 500},
            "extras": {"version": 2},
            "updated_at": "2026-03-26T12:00:00+00:00",
        }
        db.fetch_all_dicts.side_effect = [[], [], []]

        sdb = PaperTradingStateDB("crypto", "crypto", db=db)
        result = sdb.load()

        required_keys = {
            "initial_equity_cents",
            "cash_cents",
            "realized_pnl_cents",
            "unrealized_pnl_cents",
            "day_start_equity_cents",
            "trade_count",
            "winning_trades",
            "positions",
            "start_time",
            "pnl_history",
            "kill_switch",
            "drawdown",
            "tracked_orders",
        }
        assert required_keys.issubset(set(result.keys()))
