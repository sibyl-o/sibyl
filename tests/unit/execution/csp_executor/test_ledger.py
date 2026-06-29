"""Tests for the JSONL CSP trade ledger."""

from __future__ import annotations

import json
from datetime import date

from sibyl.execution.csp_executor.core import OrderIntent
from sibyl.execution.csp_executor.expectancy import EXPIRED_WORTHLESS, CSPTrade
from sibyl.execution.csp_executor.greeks import PositionGreeks
from sibyl.execution.csp_executor.ledger import (
    JsonlTradeLedger,
    read_closed_trades,
    read_open_lots,
)
from sibyl.execution.csp_executor.ports import OrderResult


def _intent():
    return OrderIntent(
        ticker="AAPL",
        occ_symbol="AAPL260803P00092000",
        strike_cents=9200,
        expiry=date(2026, 8, 3),
        quantity=1,
        limit_price_cents=120,
        est_premium_cents=12000,
        greeks=PositionGreeks(delta=18.0, gamma=-2.0, vega=-30.0, theta=4.0),
    )


def test_appends_open_row(tmp_path):
    path = tmp_path / "csp_trades.jsonl"
    ledger = JsonlTradeLedger(path)
    ledger.record_open(
        run_id=90,
        intent=_intent(),
        dry_run=False,
        result=OrderResult(
            client_order_id="csp-90-AAPL-20260803-9200", accepted=True, broker_order_id="ord-1"
        ),
    )
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 1
    r = rows[0]
    assert r["event"] == "csp_open"
    assert r["festina_run_id"] == 90
    assert r["ticker"] == "AAPL"
    assert r["est_premium_cents"] == 12000
    assert r["greeks"]["vega"] == -30.0  # signed short-put greeks persisted
    assert r["accepted"] is True


def test_dry_run_row_has_null_result(tmp_path):
    path = tmp_path / "csp_trades.jsonl"
    JsonlTradeLedger(path).record_open(run_id=90, intent=_intent(), dry_run=True, result=None)
    r = json.loads(path.read_text().splitlines()[0])
    assert r["dry_run"] is True
    assert r["accepted"] is None


def test_appends_not_overwrites(tmp_path):
    path = tmp_path / "csp_trades.jsonl"
    ledger = JsonlTradeLedger(path)
    ledger.record_open(run_id=90, intent=_intent(), dry_run=True, result=None)
    ledger.record_open(run_id=91, intent=_intent(), dry_run=True, result=None)
    assert len(path.read_text().splitlines()) == 2


def _closed(pnl=120, run_id=90):
    return CSPTrade(
        ticker="AAPL",
        festina_run_id=run_id,
        strike_cents=9200,
        quantity=1,
        premium_cents=12000,
        outcome=EXPIRED_WORTHLESS,
        realized_pnl_cents=pnl,
        opened_at="2026-06-29T00:00:00Z",
        settled_at="2026-08-03T00:00:00Z",
        iv_rank=60.0,
        dte=35,
    )


def test_record_close_then_read_roundtrip(tmp_path):
    path = tmp_path / "csp_trades.jsonl"
    ledger = JsonlTradeLedger(path)
    # mix an open and two closes — read_closed_trades returns only the closes
    ledger.record_open(run_id=90, intent=_intent(), dry_run=False, result=None)
    ledger.record_close(_closed(pnl=120, run_id=90))
    ledger.record_close(_closed(pnl=-800, run_id=90))
    trades = read_closed_trades(path)
    assert len(trades) == 2
    assert {t.realized_pnl_cents for t in trades} == {120, -800}
    assert trades[0].premium_cents == 12000
    assert trades[0].iv_rank == 60.0


def test_read_closed_trades_missing_file_is_empty(tmp_path):
    assert read_closed_trades(tmp_path / "nope.jsonl") == []


def test_read_open_lots_excludes_closed(tmp_path):
    path = tmp_path / "csp_trades.jsonl"
    ledger = JsonlTradeLedger(path)
    ledger.record_open(run_id=90, intent=_intent(), dry_run=False, result=None)
    lots = read_open_lots(path)
    assert len(lots) == 1
    lot = lots[0]
    assert lot.occ_symbol == "AAPL260803P00092000"
    assert lot.premium_cents == 12000  # est_premium_cents(12000) * quantity(1)
    assert lot.expiry == date(2026, 8, 3)
    # closing the SAME contract removes it from the outstanding set
    ledger.record_close(
        CSPTrade(
            ticker="AAPL",
            festina_run_id=90,
            strike_cents=9200,
            quantity=1,
            premium_cents=12000,
            outcome=EXPIRED_WORTHLESS,
            realized_pnl_cents=12000,
            occ_symbol="AAPL260803P00092000",
        )
    )
    assert read_open_lots(path) == []
