"""Tests for the broker cash-balance ledger + reconciler cash_balances (H3/M3)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.positions.balances import BalanceRow, BalancesLedger


# ── in-memory fake DB emulating broker_balances UPSERT(version bump) + SELECT ──
class _FakeCursor:
    def __init__(self, store: dict[tuple[str, str], dict]):
        self._store = store
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple) -> None:
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO broker_balances"):
            account, broker, cash, _ts, _extras = params
            key = (account, broker)
            if key in self._store:
                self._store[key]["cash_cents"] = cash
                self._store[key]["version"] += 1
            else:
                self._store[key] = {
                    "account": account,
                    "broker": broker,
                    "cash_cents": cash,
                    "reconciled_ts": _ts,
                    "version": 0,
                    "extras": {},
                    "created_at": _ts,
                }
            self._result = [(self._store[key]["version"],)]
        elif s.startswith("SELECT") and "FROM broker_balances" in s:
            acct = params[0] if params else None
            rows = [r for r in self._store.values() if acct is None or r["account"] == acct]
            self._result = [
                (
                    r["account"],
                    r["broker"],
                    r["cash_cents"],
                    r["reconciled_ts"],
                    r["version"],
                    r["extras"],
                    r["created_at"],
                )
                for r in rows
            ]

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return self._result

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, store):
        self._store = store

    def cursor(self):
        return _FakeCursor(self._store)


class _FakeDB:
    def __init__(self):
        self._store: dict[tuple[str, str], dict] = {}

    @contextmanager
    def transaction(self):
        yield _FakeConn(self._store)


@pytest.fixture
def ledger(monkeypatch) -> BalancesLedger:
    db = _FakeDB()
    monkeypatch.setattr("sibyl.positions.balances.get_db", lambda: db)
    return BalancesLedger()


def test_upsert_inserts_then_bumps_version(ledger):
    assert ledger.upsert(account="live:kalshi", broker="kalshi", cash_cents=10000) == 0
    assert ledger.upsert(account="live:kalshi", broker="kalshi", cash_cents=9500) == 1
    rows = ledger.snapshot()
    assert len(rows) == 1
    assert rows[0].cash_cents == 9500  # latest reading wins
    assert rows[0].version == 1


def test_snapshot_filter_by_account(ledger):
    ledger.upsert(account="live:kalshi", broker="kalshi", cash_cents=10000)
    ledger.upsert(account="live:equities-alpaca", broker="alpaca", cash_cents=500000)
    assert {r.account for r in ledger.snapshot()} == {"live:kalshi", "live:equities-alpaca"}
    only = ledger.snapshot(account="live:kalshi")
    assert len(only) == 1 and only[0].broker == "kalshi"


def test_upsert_rejects_unknown_broker(ledger):
    with pytest.raises(ValueError, match="unknown broker"):
        ledger.upsert(account="x", broker="bogus", cash_cents=1)


def test_balance_row_to_dict():
    row = BalanceRow(
        account="live:kalshi",
        broker="kalshi",
        cash_cents=10000,
        reconciled_ts=datetime(2026, 6, 2, tzinfo=UTC),
        version=2,
    )
    d = row.to_dict()
    assert d["cash_cents"] == 10000 and d["account"] == "live:kalshi" and d["version"] == 2


# ── reconciler cash_balances override ─────────────────────────────────────────
def test_alpaca_cash_balances_returns_tuple():
    """The row holds the account's CASH, never its equity (#2509 M3, live-02)."""
    from sibyl.exchanges.alpaca.schemas import AlpacaAccount
    from sibyl.positions.reconcilers.alpaca import AlpacaReconciler

    client = MagicMock()

    async def _account() -> AlpacaAccount:
        return AlpacaAccount.from_api({"id": "a", "cash": "4881.00", "equity": "9762.00"})

    client.get_account = _account
    rec = AlpacaReconciler(client=client, account="live:equities-alpaca")
    assert rec.cash_balances() == [("live:equities-alpaca", "alpaca", 488100)]


def test_cash_balances_fail_soft_on_broker_error():
    """A broker error is the one error the cash pass records, named by its account; it
    writes nothing for it, so the last good row stays (#2509 round 1). Nothing else is
    raised, so the reconcile job never breaks."""
    from sibyl.positions.reconcilers.alpaca import AlpacaReconciler
    from sibyl.positions.reconcilers.base import CashReadError

    client = MagicMock()

    async def _boom() -> int:
        raise RuntimeError("broker down")

    client.get_account = _boom
    rec = AlpacaReconciler(client=client, account="live:equities-alpaca")
    with pytest.raises(CashReadError) as err:
        rec.cash_balances()
    assert (err.value.account, err.value.detail) == (
        "live:equities-alpaca",
        "RuntimeError: broker down",
    )


def test_base_reconciler_cash_balances_default_empty():
    from sibyl.positions.reconcilers.base import Reconciler, ReconcilerResult

    class _Stub(Reconciler):
        name = "stub"

        def reconcile(self) -> ReconcilerResult:
            return self._start_result()

    assert _Stub().cash_balances() == []


# ── reassign_account (2026-07-17 RC-1 legacy-prefix adoption) ─────────────────


@pytest.fixture
def sql_ledger(monkeypatch):
    """BalancesLedger over a MagicMock cursor.

    The stateful ``_FakeCursor`` above only emulates the UPSERT/SELECT pair;
    ``reassign_account`` is asserted at the SQL level instead, mirroring
    test_ledger.py's ``fake_db`` pattern.
    """
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    monkeypatch.setattr("sibyl.positions.balances.get_db", lambda: db)
    return BalancesLedger(), cur


class TestReassignAccount:
    OLD = "live:equities-alpaca"
    NEW = "broker-paper:equities-alpaca"

    # Statement order inside the one transaction (merge-gate hardening):
    # 0 = advisory lock, 1 = scar DELETE, 2 = guarded move, 3 = collision zero.

    def test_lock_serializes_adoption(self, sql_ledger) -> None:
        """Merge-gate A: same advisory key as PositionsLedger so the two
        tables' adoption serializes globally across processes."""
        ledger, cur = sql_ledger
        cur.rowcount = 0
        cur.fetchall.return_value = []
        ledger.reassign_account(old_account=self.OLD, new_account=self.NEW)
        lock_sql, lock_params = cur.execute.call_args_list[0].args
        assert "pg_advisory_xact_lock" in lock_sql
        assert "hashtext" in lock_sql
        assert lock_params == ("sibyl-alpaca-adoption",)

    def test_scar_delete_runs_before_the_move(self, sql_ledger) -> None:
        """Merge-gate B: a $0 scar under the TARGET key would block a
        flip-back move via the bare NOT EXISTS — then the real source row
        gets zeroed. Delete scars under BOTH accounts first."""
        ledger, cur = sql_ledger
        cur.rowcount = 0
        cur.fetchall.return_value = []
        ledger.reassign_account(old_account=self.OLD, new_account=self.NEW)
        scar_sql, scar_params = cur.execute.call_args_list[1].args
        assert "DELETE FROM broker_balances" in scar_sql
        assert "cash_cents = 0" in scar_sql
        assert scar_params == (self.OLD, self.NEW)

    def test_moves_rows_and_reports_counts(self, sql_ledger) -> None:
        ledger, cur = sql_ledger
        cur.rowcount = 1
        cur.fetchall.return_value = []
        assert ledger.reassign_account(old_account=self.OLD, new_account=self.NEW) == (1, 0)
        move_sql, move_params = cur.execute.call_args_list[2].args
        assert "UPDATE broker_balances" in move_sql
        # Collision guard: never violate UNIQUE(account, broker).
        assert "NOT EXISTS" in move_sql
        assert move_params == (self.NEW, self.OLD, self.NEW)

    def test_collision_rows_are_zeroed_not_merged(self, sql_ledger, caplog) -> None:
        import logging

        ledger, cur = sql_ledger
        cur.rowcount = 0
        cur.fetchall.return_value = [("alpaca", 17102801)]
        with caplog.at_level(logging.WARNING, logger="sibyl.positions.balances"):
            assert ledger.reassign_account(old_account=self.OLD, new_account=self.NEW) == (0, 1)
        zero_sql, zero_params = cur.execute.call_args_list[3].args
        # Cash from two eras must never be summed — the legacy reading is
        # zeroed under its old key. The <> 0 guard keeps re-runs silent.
        assert "cash_cents = 0" in zero_sql
        assert "cash_cents <> 0" in zero_sql
        assert zero_params == (self.OLD,)
        # Merge-gate D: pre-zero cash comes back via the prev CTE snapshot
        # (bare RETURNING on UPDATE yields the post-update zero) and the
        # warning logs the amount — history reconstructable from logs.
        assert "WITH prev AS" in zero_sql
        assert "prev.cash_cents" in zero_sql
        warnings = [r.getMessage() for r in caplog.records if "collision" in r.getMessage()]
        assert warnings and "17102801" in warnings[0]

    def test_same_account_is_a_noop(self, sql_ledger) -> None:
        ledger, cur = sql_ledger
        assert ledger.reassign_account(old_account=self.OLD, new_account=self.OLD) == (0, 0)
        cur.execute.assert_not_called()
