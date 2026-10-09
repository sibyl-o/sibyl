"""#2509 (plan M2, M3): a short leg is a liability, and Alpaca's cash row holds cash.

M2. A writer stores a short with a positive quantity and a positive basis (the
credit received), and the sign lives in ``side``: ``AlpacaClient.get_positions``
abs()es Alpaca's negative ``qty`` and maps ``short`` to SELL. ``Position.to_dict``
and nav.py ignored the side, so on 2026-10-09 the short put SPY261023P00747000
(credit 38200c, mark 7700c) showed value +7700c and unrealized -30500c, and the
11 SELL rows added +$2,947 to broker-paper NAV (positions-02).

M3. ``AlpacaReconciler.cash_balances`` stored ``account.equity`` in the
broker-paper cash row, and nav adds the position values on top, so broker-paper
NAV counted every position twice: $195.7k against Alpaca's $98.3k (live-02).

The broker side is DB-01's recorded ``/v2/positions`` body and a constructed
``/v2/account`` body (each fixture's ``_source`` says how it was made), parsed by
the real ``AlpacaClient``. No broker is called.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.positions import ledger as ledger_mod
from sibyl.positions import nav
from sibyl.positions.balances import BalanceRow
from sibyl.positions.ledger import VALID_BROKERS, VALID_SIDES, Position

from .test_absent_at_broker import FakeLedger, _load

BPAPER = "broker-paper:equities-alpaca"
TS = datetime(2026, 10, 9, 15, 6, tzinfo=UTC)


def _pos(side: str, *, basis: int, mark: int | None, qty: int = 1, account: str = BPAPER,
         contract_id: str = "SPY261023P00747000") -> Position:  # fmt: skip
    return Position(
        id=1, domain="options", account=account, broker="alpaca", contract_id=contract_id,
        side=side, local_qty=qty, local_basis_cents=basis, local_updated_ts=TS,
        local_source="alpaca", broker_qty=qty, broker_basis_cents=basis,
        broker_reconciled_ts=TS, drift_qty=0, drift_cents=0, version=1, mark_cents=mark,
        mark_ts=TS if mark is not None else None,
    )  # fmt: skip


def _value(p: Position) -> tuple[int | None, int | None]:
    d = p.to_dict()
    return d["market_value_cents"], d["unrealized_pnl_cents"]


# ── M2 red-first: the plan's leg, and its BUY control ──────────────────────


def test_a_short_leg_is_a_liability_and_its_unrealized_is_the_credit_less_the_cost_to_close():
    """GET /api/portal/positions/ledger @15:06Z showed (+7700, -30500) for this row."""
    assert _value(_pos("SELL", basis=38_200, mark=7_700)) == (-7_700, 30_500)


def test_the_buy_leg_control_is_unchanged():
    """SPY261023P00742000, the spread's long leg in the same payload: value is
    mark x qty and unrealized is that less the cost, as before #2509."""
    p = _pos("BUY", basis=32_300, mark=5_800, contract_id="SPY261023P00742000")
    assert _value(p) == (5_800, 5_800 - 32_300)


def test_a_two_lot_short_scales_with_its_quantity():
    """AAPL260904P00320000 on gmk: qty 2, credit 96000c, mark 2200c per contract."""
    assert _value(_pos("SELL", basis=96_000, mark=2_200, qty=2)) == (-4_400, 91_600)


def test_a_short_side_row_is_short_too():
    assert _value(_pos("SHORT", basis=38_200, mark=7_700)) == (-7_700, 30_500)


@pytest.mark.parametrize("side", sorted(VALID_SIDES - {"SELL", "SHORT"}))
def test_every_other_side_is_long(side):
    """YES/NO are long the contract they name; BUY/LONG are long."""
    assert _value(_pos(side, basis=400, mark=50, qty=10)) == (500, 100)


@pytest.mark.parametrize("side", ["SELL", "BUY"])
def test_an_unmarked_row_has_no_value_either_side(side):
    assert _value(_pos(side, basis=38_200, mark=None)) == (None, None)


def test_the_side_and_broker_sets_are_pinned():
    """trade_recorder.py imports exactly these two sets from ledger.py, and the weather
    books reach ledger.py only through it (trade_logger.py -> trade_recorder.py)."""
    assert VALID_SIDES == frozenset({"YES", "NO", "BUY", "SELL", "LONG", "SHORT"})
    assert VALID_BROKERS == frozenset(
        {"alpaca", "kalshi", "polymarket", "kraken", "bybit", "paper", "ibkr", "public"}
    )
    assert frozenset({"SELL", "SHORT"}) == ledger_mod.SHORT_SIDES
    assert ledger_mod.SHORT_SIDES <= VALID_SIDES


# ── M2 against Alpaca's own numbers, through the real client parse ──────────


def _alpaca_world() -> tuple[Any, FakeLedger, dict[str, Any], dict[str, Any]]:
    """The recorded broker-paper ledger and an AlpacaClient answering both reads."""
    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient
    from sibyl.positions.reconcilers.alpaca import AlpacaReconciler
    from sibyl.positions.reconcilers.base import AbsentPolicy

    fx = _load("alpaca_paper_2026-10-09.json")
    acct = _load("alpaca_paper_account_2026-10-09.json")["v2_account"]
    ledger = FakeLedger()
    for row in fx["ledger"]:
        ledger.seed(fx["account"], "alpaca", row)
    bodies = {"/v2/positions": fx["v2_positions"], "/v2/account": acct}
    client = AlpacaClient(auth=AlpacaAuth(api_key="k", api_secret="s", paper=True))
    client._request = AsyncMock(side_effect=lambda method, path, **kw: bodies[path])  # type: ignore[method-assign]
    balances = MagicMock()
    balances.reassign_account.return_value = (0, 0)
    rec = AlpacaReconciler(client=client, ledger=ledger, balances=balances)  # type: ignore[arg-type]
    rec.absent_policy = AbsentPolicy(write=True, close=True)
    return rec, ledger, fx, acct


def _cents(dollars: str) -> int:
    return round(float(dollars) * 100)


def test_every_reconciled_row_is_valued_as_alpaca_values_it():
    """Alpaca's ``market_value`` and ``unrealized_pl`` are signed: the short P750 leg
    is -78.00 and +303.00. Each ledger row, after the reconcile, must say the same."""
    rec, ledger, fx, _ = _alpaca_world()
    assert rec.account == BPAPER and rec.reconcile().ok
    rows = {r.contract_id: r.to_dict() for r in ledger.snapshot(account=BPAPER)}
    assert set(rows) == {p["symbol"] for p in fx["v2_positions"]}
    for p in fx["v2_positions"]:
        row = rows[p["symbol"]]
        assert row["market_value_cents"] == _cents(p["market_value"]), p["symbol"]
        assert row["unrealized_pnl_cents"] == _cents(p["unrealized_pl"]), p["symbol"]
    assert rows["SPY261023P00750000"]["side"] == "SELL"


# ── M2 in nav ───────────────────────────────────────────────────────────────


def _aggregates(monkeypatch, rows: list[Position], balances: list[BalanceRow] | None = None):
    class Positions:
        def snapshot(self, *, open_only=True):
            return rows

    class Balances:
        def snapshot(self):
            return balances or []

    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", Positions)
    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", Balances)
    return nav._live_aggregates()


def _spread(account: str) -> list[Position]:
    """The SPY 2026-10-23 put spread in the 15:06Z payload (issue #2509 evidence)."""
    legs = [("SPY261023P00742000", "BUY", 32_300, 5_800), ("SPY261023P00745000", "BUY", 32_000, 6_800),
            ("SPY261023P00747000", "SELL", 38_200, 7_700), ("SPY261023P00750000", "SELL", 38_100, 9_200)]  # fmt: skip
    return [_pos(s, basis=b, mark=m, account=account, contract_id=c) for c, s, b, m in legs]


def test_the_short_legs_of_a_broker_paper_spread_subtract_from_nav(monkeypatch):
    """The issue's net spread: value -$43, not +$295."""
    agg = _aggregates(monkeypatch, _spread(BPAPER))
    assert agg[6] == 5_800 + 6_800 - 7_700 - 9_200 == -4_300
    assert agg[4]["broker_paper_value"] == {BPAPER: -4_300}


def test_a_live_short_leg_signs_live_value_and_unrealized(monkeypatch):
    agg = _aggregates(monkeypatch, _spread("live:equities-alpaca"))
    live_value, live_unreal, n_live = agg[1], agg[2], agg[3]
    assert live_value == -4_300
    # longs: value - cost; shorts: credit - cost to close
    assert live_unreal == (5_800 - 32_300) + (6_800 - 32_000) + (38_200 - 7_700) + (38_100 - 9_200)
    assert live_unreal == 7_700 and n_live == 4


# ── M3: the cash row is Alpaca's cash ──────────────────────────────────────


def test_the_alpaca_cash_row_is_cash_not_equity():
    rec, _, _, acct = _alpaca_world()
    assert rec.cash_balances() == [(BPAPER, "alpaca", _cents(acct["cash"]))]
    assert _cents(acct["cash"]) == 9_724_595 != _cents(acct["equity"])


def test_one_account_read_gives_cash_and_equity_together():
    rec, _, _, acct = _alpaca_world()
    a = rec.fetch_account()
    assert (a.cash_cents, a.equity_cents) == (9_724_595, 9_830_559)
    calls = [c.args[:2] for c in rec._client._request.await_args_list]
    assert calls == [("GET", "/v2/account")]


def test_an_account_read_that_fails_writes_no_cash_row():
    rec, _, _, _ = _alpaca_world()
    rec._client._request = AsyncMock(side_effect=ConnectionError("alpaca timed out"))
    assert rec.cash_balances() == []


def test_broker_paper_nav_is_alpacas_equity(monkeypatch):
    """The plan's M3 red-first: equity = cash + sum of positions at the broker, so the
    reconciled cash row plus the reconciled position values is the equity, once."""
    rec, ledger, _, acct = _alpaca_world()
    assert rec.reconcile().ok
    cash = [BalanceRow(account=a, broker=b, cash_cents=c, reconciled_ts=TS, version=1)
            for a, b, c in rec.cash_balances()]  # fmt: skip
    rows = ledger.snapshot(open_only=True)
    agg = _aggregates(monkeypatch, rows, cash)
    broker_paper_cash, broker_paper_value = agg[5], agg[6]
    assert broker_paper_cash + broker_paper_value == _cents(acct["equity"]) == 9_830_559
    snap = nav.compute_snapshot([], now=TS)
    assert snap.total_nav_cents == 9_830_559
