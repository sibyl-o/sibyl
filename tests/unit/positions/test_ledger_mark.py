"""Unit tests for PositionsLedger.apply_mark() — mark-to-market (#592, migration 029).

Marks refresh independently of qty/basis: a reconcile may re-price an unchanged
position, so ``apply_mark`` is a separate UPDATE rather than folded into upsert.
These tests cover the write (sets ``mark_cents``/``mark_ts``), persistence through
``snapshot()``, and the overwrite cascade. DB is mocked exactly like
``tests/unit/positions/test_ledger.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.positions.ledger import Position, PositionsLedger


def _row(
    *,
    id: int = 1,
    domain: str = "equities",
    account: str = "paper:equities",
    broker: str = "paper",
    contract_id: str = "AAPL",
    side: str = "BUY",
    local_qty: int = 10,
    local_basis_cents: int = 18500,
    local_source: str = "paper_equities.py",
    broker_qty: int | None = None,
    broker_basis_cents: int | None = None,
    broker_reconciled_ts: datetime | None = None,
    drift_qty: int = 0,
    drift_cents: int = 0,
    version: int = 0,
    extras: dict | None = None,
    mark_cents: int | None = None,
    mark_ts: datetime | None = None,
) -> tuple:
    """Build a SELECT row tuple matching the order of ``ledger._COLUMNS``.

    Extends ``test_ledger._row`` with the two mark columns (indices 18, 19)
    added in migration 029.
    """
    ts = datetime(2026, 5, 4, 12, 0, 0, tzinfo=UTC)
    return (
        id,
        domain,
        account,
        broker,
        contract_id,
        side,
        local_qty,
        local_basis_cents,
        ts,
        local_source,
        broker_qty,
        broker_basis_cents,
        broker_reconciled_ts,
        drift_qty,
        drift_cents,
        version,
        extras if extras is not None else {},
        ts,
        mark_cents,
        mark_ts,
    )


@pytest.fixture
def fake_db():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    return db, cur


@pytest.fixture
def ledger(fake_db, monkeypatch):
    db, _cur = fake_db
    monkeypatch.setattr("sibyl.positions.ledger.get_db", lambda: db)
    return PositionsLedger()


# ── apply_mark write ────────────────────────────────────────────────────


class TestApplyMark:
    def test_sets_mark_cents_and_ts(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        ts = datetime(2026, 5, 4, 14, 30, 0, tzinfo=UTC)
        ok = ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19000,
            ts=ts,
        )
        assert ok is True
        sql = cur.execute.call_args.args[0]
        assert "UPDATE positions_ledger" in sql
        assert "mark_cents = %s" in sql
        assert "mark_ts = %s" in sql
        # params order: (mark_cents, ts, account, contract_id, side)
        params = cur.execute.call_args.args[1]
        assert params == (19000, ts, "paper:equities", "AAPL", "BUY")

    def test_returns_true_when_row_updated(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        ok = ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19000,
        )
        assert ok is True

    def test_returns_false_when_no_row(self, ledger, fake_db) -> None:
        """Fail-soft: no matching row → False, no fabricated insert."""
        _db, cur = fake_db
        cur.rowcount = 0
        ok = ledger.apply_mark(
            account="paper:equities",
            contract_id="UNKNOWN",
            side="BUY",
            mark_cents=19000,
        )
        assert ok is False

    def test_defaults_ts_to_now_when_omitted(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        before = datetime.now(UTC)
        ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19000,
        )
        after = datetime.now(UTC)
        params = cur.execute.call_args.args[1]
        used_ts = params[1]
        assert before <= used_ts <= after

    def test_uses_explicit_ts_when_provided(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.rowcount = 1
        ts = datetime(2026, 5, 4, 13, 0, 0, tzinfo=UTC)
        ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19000,
            ts=ts,
        )
        params = cur.execute.call_args.args[1]
        assert params[1] == ts

    def test_mark_cents_coerced_to_int(self, ledger, fake_db) -> None:
        """Per-unit mark is stored as integer cents — no floats for money."""
        _db, cur = fake_db
        cur.rowcount = 1
        ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19000.0,  # type: ignore[arg-type]
        )
        params = cur.execute.call_args.args[1]
        assert params[0] == 19000
        assert isinstance(params[0], int)

    def test_unknown_side_rejected(self, ledger) -> None:
        with pytest.raises(ValueError, match="unknown side"):
            ledger.apply_mark(
                account="paper:equities",
                contract_id="AAPL",
                side="MAYBE",  # not in VALID_SIDES
                mark_cents=19000,
            )

    def test_does_not_touch_qty_or_basis(self, ledger, fake_db) -> None:
        """Mark refresh is orthogonal to position size — only mark columns set."""
        _db, cur = fake_db
        cur.rowcount = 1
        ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19000,
        )
        sql = cur.execute.call_args.args[0]
        assert "local_qty" not in sql
        assert "local_basis_cents" not in sql


# ── persistence through snapshot() ──────────────────────────────────────


class TestMarkPersistsThroughSnapshot:
    def test_snapshot_round_trips_mark_columns(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        mark_ts = datetime(2026, 5, 4, 14, 30, 0, tzinfo=UTC)
        cur.fetchall.return_value = [_row(mark_cents=19000, mark_ts=mark_ts)]
        rows = ledger.snapshot()
        assert len(rows) == 1
        assert rows[0].mark_cents == 19000
        assert rows[0].mark_ts == mark_ts
        # _COLUMNS must SELECT the mark columns for them to come back.
        sql = cur.execute.call_args.args[0]
        assert "mark_cents, mark_ts" in sql

    def test_get_round_trips_mark_columns(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        mark_ts = datetime(2026, 5, 4, 14, 30, 0, tzinfo=UTC)
        cur.fetchone.return_value = _row(mark_cents=19000, mark_ts=mark_ts)
        pos = ledger.get(account="paper:equities", contract_id="AAPL", side="BUY")
        assert pos is not None
        assert pos.mark_cents == 19000
        assert pos.mark_ts == mark_ts

    def test_unmarked_row_round_trips_as_none(self, ledger, fake_db) -> None:
        """A position never marked stays NULL rather than fabricating a value."""
        _db, cur = fake_db
        cur.fetchall.return_value = [_row(mark_cents=None, mark_ts=None)]
        rows = ledger.snapshot()
        assert rows[0].mark_cents is None
        assert rows[0].mark_ts is None

    def test_to_dict_derives_market_value_from_mark(self, ledger, fake_db) -> None:
        """Read path derives market_value = mark × local_qty (audit C1)."""
        _db, cur = fake_db
        cur.fetchall.return_value = [_row(local_qty=10, local_basis_cents=18500, mark_cents=19000)]
        d = ledger.snapshot()[0].to_dict()
        assert d["mark_cents"] == 19000
        assert d["market_value_cents"] == 19000 * 10
        assert d["unrealized_pnl_cents"] == 19000 * 10 - 18500

    def test_to_dict_market_value_none_when_unmarked(self, ledger, fake_db) -> None:
        _db, cur = fake_db
        cur.fetchall.return_value = [_row(mark_cents=None)]
        d = ledger.snapshot()[0].to_dict()
        assert d["market_value_cents"] is None
        assert d["unrealized_pnl_cents"] is None


# ── overwrite cascade ───────────────────────────────────────────────────


class TestMarkOverwriteCascade:
    def test_second_apply_mark_overwrites_first(self, ledger, fake_db) -> None:
        """Re-pricing an unchanged position issues a fresh UPDATE each time."""
        _db, cur = fake_db
        cur.rowcount = 1
        ts1 = datetime(2026, 5, 4, 14, 0, 0, tzinfo=UTC)
        ts2 = datetime(2026, 5, 4, 15, 0, 0, tzinfo=UTC)
        ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19000,
            ts=ts1,
        )
        ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19500,
            ts=ts2,
        )
        assert cur.execute.call_count == 2
        # The latest write carries the newer mark + timestamp.
        last_params = cur.execute.call_args_list[-1].args[1]
        assert last_params[0] == 19500
        assert last_params[1] == ts2

    def test_snapshot_reflects_latest_mark_after_overwrite(self, ledger, fake_db) -> None:
        """End-to-end: a snapshot taken after re-marking shows the newer value."""
        _db, cur = fake_db
        cur.rowcount = 1
        ledger.apply_mark(
            account="paper:equities",
            contract_id="AAPL",
            side="BUY",
            mark_cents=19500,
        )
        new_ts = datetime(2026, 5, 4, 15, 0, 0, tzinfo=UTC)
        cur.fetchall.return_value = [_row(mark_cents=19500, mark_ts=new_ts)]
        rows = ledger.snapshot()
        assert rows[0].mark_cents == 19500
        assert rows[0].mark_ts == new_ts


# ── Position.from_row mark parsing ──────────────────────────────────────


class TestPositionMarkParsing:
    def test_from_row_reads_mark_columns(self) -> None:
        mark_ts = datetime(2026, 5, 4, 14, 30, 0, tzinfo=UTC)
        pos = Position.from_row(_row(mark_cents=19000, mark_ts=mark_ts))
        assert pos.mark_cents == 19000
        assert pos.mark_ts == mark_ts

    def test_from_row_tolerates_legacy_row_without_mark_columns(self) -> None:
        """Pre-029 rows (18 cols) parse with mark_cents/mark_ts defaulting to None."""
        legacy = _row()[:18]
        pos = Position.from_row(legacy)
        assert pos.mark_cents is None
        assert pos.mark_ts is None
