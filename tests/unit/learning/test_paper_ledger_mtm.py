"""Tests for the SHADOW-gated MTM ledger producer (ADR-013 A2).

The futures book realizes via daily variation margin, not FIFO fills, so its
ledger coverage comes from ``mtm`` events. ``LedgerMtmSubscriber`` bridges the
``MarkToMarketEvent`` stream onto the log; this verifies the SHADOW gate, the
fold reproducing Σ daily_pnl, idempotency, and that both ``SettlementBus`` and
``PgEventBus`` deliver to it.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, date, datetime

from sibyl.learning.paper_ledger import fold_to_tracker, load_events
from sibyl.learning.paper_ledger_mtm import LedgerMtmSubscriber
from sibyl.learning.settlement_bus import MarkToMarketEvent, SettlementBus

TS = datetime(2026, 6, 1, 21, 0, 0, tzinfo=UTC)


# ── minimal in-memory DB mimicking UNIQUE(domain,account,idem) ON CONFLICT ──
class _FakeCursor:
    def __init__(self, store: list[dict]):
        self._store = store
        self.rowcount = 0
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple) -> None:
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO paper_ledger_events"):
            cols = (
                "domain account event_type contract_id side quantity price_cents "
                "fee_cents multiplier realized occurred_at trace_id idem"
            ).split()
            row = dict(zip(cols, params, strict=True))
            if any(
                r["domain"] == row["domain"]
                and r["account"] == row["account"]
                and r["idem"] == row["idem"]
                for r in self._store
            ):
                self.rowcount = 0
                return
            row["seq"] = len(self._store) + 1
            self._store.append(row)
            self.rowcount = 1
        elif s.startswith("SELECT") and "FROM paper_ledger_events" in s:
            domain, account = params
            rows = sorted(
                (r for r in self._store if r["domain"] == domain and r["account"] == account),
                key=lambda r: r["seq"],
            )
            self._result = [
                (
                    r["domain"],
                    r["account"],
                    r["event_type"],
                    r["contract_id"],
                    r["side"],
                    r["quantity"],
                    r["price_cents"],
                    r["fee_cents"],
                    r["multiplier"],
                    r["realized"],
                    r["occurred_at"],
                    r["trace_id"],
                    r["idem"],
                )
                for r in rows
            ]

    def fetchall(self) -> list[tuple]:
        return self._result

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, store: list[dict]):
        self._store = store

    def cursor(self):
        return _FakeCursor(self._store)


class _FakeDB:
    def __init__(self):
        self._store: list[dict] = []

    @contextmanager
    def transaction(self):
        yield _FakeConn(self._store)


def _mtm_event(
    *, instrument="ESM26.CME", contract="ESM26", day=date(2026, 6, 1), daily_pnl=12000, qty=2
) -> MarkToMarketEvent:
    return MarkToMarketEvent(
        instrument_id=instrument,
        contract_id=contract,
        settlement_date=day,
        settlement_price_cents=500000,
        prior_settlement_cents=500000 - daily_pnl,
        quantity=qty,
        daily_pnl_cents=daily_pnl,
        cumulative_pnl_cents=daily_pnl,
        margin_change_cents=daily_pnl,
        venue="ibkr",
        settled_at=TS,
    )


def test_mtm_producer_appends_and_fold_sums_daily_pnl(monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    db = _FakeDB()
    sub = LedgerMtmSubscriber(domain="futures", account="paper", db=db)
    sub.on_mark_to_market(_mtm_event(day=date(2026, 6, 1), daily_pnl=12000))
    sub.on_mark_to_market(_mtm_event(day=date(2026, 6, 2), daily_pnl=-4500))

    events = load_events("futures", account="paper", db=db)
    assert [e.event_type for e in events] == ["mtm", "mtm"]
    folded = fold_to_tracker(events, 1_000_000)
    assert folded.realized_pnl_cents == 7500  # 12000 - 4500
    assert folded._cash_cents == 1_007_500  # initial + variation (no open basis)


def test_mtm_producer_noop_when_shadow_off(monkeypatch):
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    db = _FakeDB()
    LedgerMtmSubscriber(db=db).on_mark_to_market(_mtm_event())
    assert load_events("futures", account="paper", db=db) == []


def test_mtm_producer_idempotent_per_instrument_date(monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    db = _FakeDB()
    sub = LedgerMtmSubscriber(db=db)
    ev = _mtm_event(day=date(2026, 6, 1))
    sub.on_mark_to_market(ev)
    sub.on_mark_to_market(ev)  # same (instrument, date) → ON CONFLICT no-op
    assert len(load_events("futures", account="paper", db=db)) == 1


def test_mtm_producer_short_side(monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    db = _FakeDB()
    LedgerMtmSubscriber(db=db).on_mark_to_market(_mtm_event(qty=-3, daily_pnl=-200))
    ev = load_events("futures", account="paper", db=db)[0]
    assert ev.side == "sell"
    assert ev.quantity == 3
    assert ev.realized_pnl_cents == -200


def test_delivered_via_settlement_bus(monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    db = _FakeDB()
    bus = SettlementBus()
    bus.subscribe_mtm(LedgerMtmSubscriber(db=db))
    bus.publish_mtm(_mtm_event())
    assert len(load_events("futures", account="paper", db=db)) == 1


def test_delivered_via_pg_event_bus(monkeypatch):
    """PgEventBus must forward subscribe_mtm/publish_mtm to its wrapped bus."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    from sibyl.learning.pg_event_bus import PgEventBus

    db = _FakeDB()
    bus = PgEventBus(enable_pg=False)
    bus.subscribe_mtm(LedgerMtmSubscriber(db=db))
    bus.publish_mtm(_mtm_event())
    assert len(load_events("futures", account="paper", db=db)) == 1
