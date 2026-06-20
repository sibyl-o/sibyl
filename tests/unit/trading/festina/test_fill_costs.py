"""Unit tests for FestinaFillCostRepository (Lever 1, piece a).

Exercises record_fill_costs + sum_turnover against an in-memory DB stub.
The actual PG schema lives in migration 038; these tests mock the
SibylDatabase.transaction()/get_connection() boundary so they run
without a live PostgreSQL. Fixtures mirror test_shadow_pnl.py exactly.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.monitoring.implementation_shortfall import ImplementationShortfallTracker
from sibyl.trading.festina.fill_costs import FestinaFillCostRepository


class _FakeCursor:
    """Records every SQL exec for assertion; returns queued rows."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._next_rows: list[tuple] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_args) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    def executemany(self, sql: str, rows: list[Any]) -> None:
        self.executed.append((sql, rows))

    def fetchone(self) -> tuple | None:
        return self._next_rows[0] if self._next_rows else None

    def fetchall(self) -> list[tuple]:
        rows = self._next_rows
        self._next_rows = []
        return rows

    def queue_rows(self, rows: list[tuple]) -> None:
        self._next_rows = list(rows)


@pytest.fixture(autouse=True)
def _patch_execute_values(monkeypatch):
    """Stub psycopg2.extras.execute_values so the FakeCursor doesn't need a
    real psycopg2 connection. The stub records SQL + rows the same way
    executemany would, so assertions still work."""
    import sibyl.trading.festina.fill_costs as mod

    def _fake_execute_values(cur, sql, rows, *args, **kwargs):
        cur.execute(sql, rows)

    monkeypatch.setattr(mod, "execute_values", _fake_execute_values, raising=False)
    import psycopg2.extras as _pe

    monkeypatch.setattr(_pe, "execute_values", _fake_execute_values)


class _FakeConn:
    def __init__(self, cur: _FakeCursor) -> None:
        self._cur = cur

    def cursor(self) -> _FakeCursor:
        return self._cur


class _FakeDB:
    """SibylDatabase stub with a single shared cursor."""

    def __init__(self) -> None:
        self.cursor = _FakeCursor()

    def _ctx(self):
        conn = _FakeConn(self.cursor)

        class _Ctx:
            def __enter__(_self):
                return conn

            def __exit__(_self, *_args):
                return None

        return _Ctx()

    def transaction(self):
        return self._ctx()

    def get_connection(self):
        return self._ctx()


def _row(**overrides) -> dict:
    base = {
        "run_id": 7,
        "ticker": "AAPL",
        "side": "BUY",
        "quantity": 10,
        "decision_price_cents": 20000,
        "fill_price_cents": 20050,
        "slippage_cents": 50,
        "est_cost_cents": 20,
        "paper": True,
        "broker_label": "alpaca-paper",
        "order_id": "ORD-1",
    }
    base.update(overrides)
    return base


class TestRecordFillCosts:
    def test_emits_insert_with_bound_rows(self):
        db = _FakeDB()
        repo = FestinaFillCostRepository(db=db)
        n = repo.record_fill_costs([_row()])
        assert n == 1
        # Captured the INSERT.
        sql, rows = db.cursor.executed[-1]
        assert "INSERT INTO festina_fill_costs" in sql
        # Bound row tuple shape: (run_id, ticker, side, quantity,
        # decision_price_cents, fill_price_cents, slippage_cents,
        # est_cost_cents, paper, broker_label, order_id).
        bound = rows[0]
        assert bound[0] == 7
        assert bound[1] == "AAPL"
        assert bound[2] == "BUY"
        assert bound[3] == 10
        assert bound[4] == 20000
        assert bound[5] == 20050
        assert bound[6] == 50
        assert bound[7] == 20
        assert bound[8] is True
        assert bound[9] == "alpaca-paper"
        assert bound[10] == "ORD-1"

    def test_empty_rows_is_noop(self):
        db = _FakeDB()
        repo = FestinaFillCostRepository(db=db)
        assert repo.record_fill_costs([]) == 0
        assert db.cursor.executed == []

    def test_buy_slippage_sign_positive_when_fill_above_decision(self):
        """A buy that fills above the decision price is unfavorable →
        positive slippage. record_decision_fill_gap is the source of
        truth for the value stored on the row."""
        tracker = ImplementationShortfallTracker()
        slippage = tracker.record_decision_fill_gap(
            decision_price_cents=20000, fill_price_cents=20050, side="buy", quantity=10
        )
        assert slippage == 50.0
        db = _FakeDB()
        repo = FestinaFillCostRepository(db=db)
        repo.record_fill_costs([_row(fill_price_cents=20050, slippage_cents=int(slippage))])
        bound = db.cursor.executed[-1][1][0]
        assert bound[6] == 50  # slippage_cents positive

    def test_sell_slippage_sign_positive_when_fill_below_decision(self):
        """A sell that fills below the decision price is unfavorable →
        positive slippage (decision − fill)."""
        tracker = ImplementationShortfallTracker()
        slippage = tracker.record_decision_fill_gap(
            decision_price_cents=20000, fill_price_cents=19950, side="sell", quantity=10
        )
        assert slippage == 50.0
        db = _FakeDB()
        repo = FestinaFillCostRepository(db=db)
        repo.record_fill_costs(
            [
                _row(
                    side="SELL",
                    fill_price_cents=19950,
                    slippage_cents=int(slippage),
                    order_id="ORD-2",
                )
            ]
        )
        bound = db.cursor.executed[-1][1][0]
        assert bound[6] == 50  # slippage_cents positive

    def test_pending_fill_stores_null_fill_price(self):
        """An async limit order that hasn't filled yet stores NULL fill
        price + NULL slippage; est_cost is still known."""
        db = _FakeDB()
        repo = FestinaFillCostRepository(db=db)
        repo.record_fill_costs([_row(fill_price_cents=None, slippage_cents=None, order_id="ORD-3")])
        bound = db.cursor.executed[-1][1][0]
        assert bound[5] is None  # fill_price_cents
        assert bound[6] is None  # slippage_cents
        assert bound[7] == 20  # est_cost_cents still populated


class TestSumTurnover:
    def test_sum_turnover_reads_aggregate(self):
        db = _FakeDB()
        db.cursor.queue_rows([(123,)])
        repo = FestinaFillCostRepository(db=db)
        total = repo.sum_turnover(run_id=7)
        assert total == 123
        sql, params = db.cursor.executed[-1]
        assert "SUM(est_cost_cents)" in sql
        assert params == (7,)

    def test_sum_turnover_none_returns_zero(self):
        db = _FakeDB()
        db.cursor.queue_rows([(None,)])
        repo = FestinaFillCostRepository(db=db)
        assert repo.sum_turnover(run_id=7) == 0


class TestRecentSummary:
    def test_rolls_up_per_run(self):
        from datetime import UTC, datetime

        placed = datetime(2026, 6, 23, 14, 30, tzinfo=UTC)
        db = _FakeDB()
        # One GROUP BY result row per run: (run_id, placed_at, n_fills,
        # n_unfilled, turnover_cents, total_est_cost_cents,
        # total_abs_slippage_cents, avg_slippage_cents).
        db.cursor.queue_rows(
            [
                (7, placed, 5, 1, 4_010_000, 800, 130, 32.5),
                (6, placed, 3, 0, 2_000_000, 400, 60, -20.0),
            ]
        )
        repo = FestinaFillCostRepository(db=db)
        out = repo.recent_summary(limit=10)

        assert len(out) == 2
        sql, params = db.cursor.executed[-1]
        assert "GROUP BY run_id" in sql
        assert "ORDER BY run_id DESC" in sql
        assert params == (10,)

        first = out[0]
        assert set(first) == {
            "run_id",
            "placed_at",
            "n_fills",
            "n_unfilled",
            "turnover_cents",
            "total_est_cost_cents",
            "total_abs_slippage_cents",
            "avg_slippage_cents",
        }
        assert first["run_id"] == 7
        assert first["placed_at"] == placed
        assert first["n_fills"] == 5
        assert first["n_unfilled"] == 1
        assert first["turnover_cents"] == 4_010_000
        assert first["total_est_cost_cents"] == 800
        assert first["total_abs_slippage_cents"] == 130
        assert first["avg_slippage_cents"] == 32.5

    def test_null_avg_slippage_maps_to_none(self):
        """A run where nothing filled has NULL avg slippage."""
        db = _FakeDB()
        db.cursor.queue_rows([(9, None, 2, 2, 4_000_000, 400, 0, None)])
        repo = FestinaFillCostRepository(db=db)
        out = repo.recent_summary()
        assert out[0]["avg_slippage_cents"] is None
        assert out[0]["placed_at"] is None

    def test_fail_open_on_db_error(self):
        class _BoomCursor(_FakeCursor):
            def execute(self, sql, params=None):  # noqa: ARG002
                raise RuntimeError("relation does not exist")

        db = _FakeDB()
        db.cursor = _BoomCursor()
        repo = FestinaFillCostRepository(db=db)
        # Never raises — returns the benign empty rollup.
        assert repo.recent_summary() == []
