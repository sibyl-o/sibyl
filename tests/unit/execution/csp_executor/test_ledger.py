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


def test_config_identity_roundtrip_open_to_settled(tmp_path):
    """config_id/params_version stamped on the open flow through OpenLot →
    settle → csp_close → read_closed_trades (the per-config grouping key)."""
    from sibyl.execution.csp_executor.expectancy import group_by_config
    from sibyl.execution.csp_executor.settlement import SettlementParams, settle_csp

    path = tmp_path / "csp_trades.jsonl"
    ledger = JsonlTradeLedger(path)
    intent = OrderIntent(
        ticker="AAPL",
        occ_symbol="AAPL260803P00092000",
        strike_cents=9200,
        expiry=date(2026, 8, 3),
        quantity=1,
        limit_price_cents=120,
        est_premium_cents=12000,
        greeks=PositionGreeks(delta=18.0, gamma=-2.0, vega=-30.0, theta=4.0),
        config_id="csp-deadbeef",
        params_version=2,
    )
    ledger.record_open(run_id=90, intent=intent, dry_run=True, result=None)

    lots = read_open_lots(path)
    assert lots[0].config_id == "csp-deadbeef"
    assert lots[0].params_version == 2

    trade = settle_csp(
        lots[0],
        spot_at_settle_cents=9500,
        settled_at="2026-08-03T00:00:00.000000Z",
        params=SettlementParams(),
    )
    assert trade.config_id == "csp-deadbeef"
    assert trade.params_version == 2
    ledger.record_close(trade)

    closed = read_closed_trades(path)
    assert [(t.config_id, t.params_version) for t in closed] == [("csp-deadbeef", 2)]
    groups = group_by_config(closed)
    assert set(groups) == {("csp-deadbeef", 2)}


def test_legacy_rows_group_under_empty_identity(tmp_path):
    """Pre-stamping rows (no config_id keys) read back as ("", 1) — grouped
    apart, never pooled into a stamped config's series (forward-only)."""
    from sibyl.execution.csp_executor.expectancy import group_by_config

    path = tmp_path / "csp_trades.jsonl"
    ledger = JsonlTradeLedger(path)
    ledger.record_close(_closed(pnl=120))
    # Simulate a legacy line written before the identity fields existed.
    legacy = json.loads(path.read_text().splitlines()[0])
    del legacy["config_id"], legacy["params_version"]
    path.write_text(json.dumps(legacy) + "\n")

    trades = read_closed_trades(path)
    assert trades[0].config_id == ""
    assert trades[0].params_version == 1
    assert set(group_by_config(trades)) == {("", 1)}


def test_decide_stamps_config_identity():
    """decide() stamps every OrderIntent with csp_config_id(params) + the
    params_version; the hash is params_version-invariant."""
    from sibyl.execution.csp_executor.conviction import Conviction
    from sibyl.execution.csp_executor.core import (
        BookState,
        ChainData,
        CSPParams,
        OptionQuote,
        RiskLimits,
        csp_config_id,
        decide,
    )

    params = CSPParams(iv_rank_min=0.0, params_version=3)
    quote = OptionQuote(
        occ_symbol="AAPL260803P00092000",
        expiry=date(2026, 8, 3),
        strike_cents=9200,
        bid_cents=120,
        iv=0.3,
        delta=-0.25,
    )
    chain = ChainData(underlying="AAPL", spot_cents=10000, puts=(quote,))
    decision = decide(
        [Conviction(ticker="AAPL", verdict="HOLD", composite=0.9)],
        {"AAPL": chain},
        BookState(),
        RiskLimits(),
        params,
        today=date(2026, 7, 1),
    )
    assert len(decision.orders) == 1
    order = decision.orders[0]
    assert order.config_id == csp_config_id(params)
    assert order.params_version == 3
    # Bumping ONLY the version keeps the same config_id (hash excludes it).
    assert csp_config_id(CSPParams(iv_rank_min=0.0, params_version=9)) == order.config_id
    # Changing a gate changes the hash.
    assert csp_config_id(CSPParams(iv_rank_min=10.0)) != order.config_id
