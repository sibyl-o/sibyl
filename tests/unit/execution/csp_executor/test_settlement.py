"""Tests for CSP settlement with assignment realism."""

from __future__ import annotations

from datetime import date

from sibyl.execution.csp_executor.expectancy import ASSIGNED, EXPIRED_WORTHLESS
from sibyl.execution.csp_executor.settlement import (
    OpenLot,
    SettlementParams,
    settle_csp,
    settle_due,
)

EXPIRY = date(2026, 8, 3)


def _lot(ticker="AAPL", expiry=EXPIRY, premium=12000, strike=9200, qty=1):
    return OpenLot(
        ticker=ticker,
        festina_run_id=90,
        occ_symbol=f"{ticker}260803P{strike:08d}",
        strike_cents=strike,
        quantity=qty,
        premium_cents=premium,
        expiry=expiry,
        iv_rank=60.0,
        dte=35,
    )


def test_settle_worthless_keeps_premium():
    t = settle_csp(
        _lot(), spot_at_settle_cents=9500, settled_at="2026-08-03", params=SettlementParams()
    )
    assert t.outcome == EXPIRED_WORTHLESS
    assert t.realized_pnl_cents == 12000
    assert t.occ_symbol == "AAPL260803P00009200"


def test_settle_assigned_deducts_liquidation_cost():
    # spot 9000 < strike 9200 → intrinsic 20000; premium 12000 → -8000 before slippage.
    # assignment slippage 25bps of notional (9000*100*1 = 900000) = 2250.
    t = settle_csp(
        _lot(),
        spot_at_settle_cents=9000,
        settled_at="2026-08-03",
        params=SettlementParams(assignment_slippage_bps=25),
    )
    assert t.outcome == ASSIGNED
    assert t.realized_pnl_cents == 12000 - 20000 - 2250


def test_zero_slippage_matches_naive_intrinsic():
    t = settle_csp(
        _lot(),
        spot_at_settle_cents=9000,
        settled_at="x",
        params=SettlementParams(assignment_slippage_bps=0),
    )
    assert t.realized_pnl_cents == 12000 - 20000  # no liquidation cost


def test_settle_due_only_settles_expired_with_known_spot():
    future = _lot(ticker="MSFT", expiry=date(2026, 12, 31))  # not expired
    expired_known = _lot(ticker="AAPL", expiry=date(2026, 7, 1))  # expired, spot known
    expired_unknown = _lot(ticker="NVDA", expiry=date(2026, 7, 1))  # expired, no spot
    closed, still_open = settle_due(
        [future, expired_known, expired_unknown],
        spot_by_ticker={"AAPL": 9500},
        today=date(2026, 7, 15),
        settled_at="2026-07-15",
        params=SettlementParams(),
    )
    assert [c.ticker for c in closed] == ["AAPL"]
    # the not-yet-expired and the expired-but-priceless lots both remain open
    assert {o.ticker for o in still_open} == {"MSFT", "NVDA"}
