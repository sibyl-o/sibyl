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

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.markets.base import Side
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


def test_a_side_enum_is_valued_by_its_side():
    """#2509 round 1 (Kimi): ``markets.base.Side`` is a StrEnum whose value is lower
    case ("sell"), so a caller passing it was priced as long. Both functions normalise."""
    from sibyl.markets.base import Side

    assert ledger_mod.position_value_cents(Side.SELL, 7_700, 1) == -7_700
    assert ledger_mod.position_unrealized_cents(Side.SELL, 7_700, 1, 38_200) == 30_500
    assert ledger_mod.position_value_cents("sell", 7_700, 1) == -7_700
    assert ledger_mod.position_unrealized_cents("short", 7_700, 1, 38_200) == 30_500
    # must-survive control: a long enum stays long
    assert ledger_mod.position_value_cents(Side.BUY, 5_800, 1) == 5_800
    assert ledger_mod.position_unrealized_cents(Side.BUY, 5_800, 1, 32_300) == 5_800 - 32_300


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
    """A read that raises is an unreadable cash read, named by its account: the cash
    pass writes nothing for it and records a run error (#2509 round 1)."""
    from sibyl.positions.reconcilers.base import CashReadError

    rec, _, _, _ = _alpaca_world()
    rec._client._request = AsyncMock(side_effect=ConnectionError("alpaca timed out"))
    with pytest.raises(CashReadError) as err:
        rec.cash_balances()
    assert err.value.account == BPAPER
    assert "ConnectionError: alpaca timed out" in err.value.detail


# ── #2509 round 1 (MUST 1): an account body without a cash amount writes no row ──

_GOOD_ACCOUNT = {"id": "a", "status": "ACTIVE", "cash": "97245.95", "equity": "98305.59"}


def _account_reads(body: Any) -> Any:
    """The broker-paper reconciler whose real AlpacaClient answers GET /v2/account with
    ``body`` (the HTTP call is faked; the parse is the client's own)."""
    rec, _, _, _ = _alpaca_world()
    rec._client._request = AsyncMock(return_value=body)
    return rec


@pytest.mark.parametrize(
    "body",
    [
        {**_GOOD_ACCOUNT, "cash": None},
        {k: v for k, v in _GOOD_ACCOUNT.items() if k != "cash"},
        {**_GOOD_ACCOUNT, "cash": "invalid"},
        {**_GOOD_ACCOUNT, "cash": ""},
        {**_GOOD_ACCOUNT, "cash": "NaN"},
        {**_GOOD_ACCOUNT, "cash": "inf"},
        {**_GOOD_ACCOUNT, "cash": True},
        {**_GOOD_ACCOUNT, "cash": {"amount": "1.00"}},
        {**_GOOD_ACCOUNT, "equity": None},
        {k: v for k, v in _GOOD_ACCOUNT.items() if k != "equity"},
        {},  # what AlpacaClient._request returns for a 204 or an empty 200
    ],
    ids=["cash-null", "cash-missing", "cash-invalid", "cash-empty", "cash-nan", "cash-inf",
         "cash-bool", "cash-object", "equity-null", "equity-missing", "empty-body"],
)  # fmt: skip
def test_an_account_body_without_a_cash_amount_writes_no_cash_row(body):
    """OpenAI HIGH / GLM MEDIUM, CONFIRMED by repro_q1.py R1: at d29a46eda each of these
    200 bodies parsed to cash_cents=0 and cash_balances() returned a 0 row, which the cash
    pass wrote over the last good one (nav then showed $0 cash). The body is refused."""
    from sibyl.positions.reconcilers.base import CashReadError

    rec = _account_reads(body)
    with pytest.raises(CashReadError) as err:
        rec.cash_balances()
    assert err.value.account == BPAPER
    assert str(err.value).startswith(f"{BPAPER}: cash not read: ValueError")


@pytest.mark.parametrize(
    ("cash", "cents"),
    [("0", 0), ("0.00", 0), ("-1234.56", -123_456), (4881, 488_100), (4881.5, 488_150)],
)
def test_a_zero_or_negative_cash_is_an_amount_and_is_written(cash, cents):
    """Must-survive controls: zero is an amount, margin cash is negative, and Alpaca's
    string encoding is not the only one the parse reads."""
    assert _account_reads({**_GOOD_ACCOUNT, "cash": cash}).cash_balances() == [
        (BPAPER, "alpaca", cents)
    ]


def _reconcile_run(
    monkeypatch, capsys, account_body: Any, positions_body: Any = None, ledgers: list | None = None
) -> tuple[int, list[Any], Any, str]:
    """Drive ``scripts/positions_reconcile.py``'s ``main()``: the broker-paper reconcile,
    then the cash pass's fresh reconciler, whose GET /v2/account returns ``account_body``
    (and GET /v2/positions ``positions_body``, default the recorded one). Each built
    reconciler's ledger is appended to ``ledgers``. The balances ledger records each
    upsert; no broker or database is touched."""
    import importlib.util
    import json
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[4] / "scripts" / "positions_reconcile.py"
    spec = importlib.util.spec_from_file_location("positions_reconcile_cash", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    def build(only: Any) -> list[Any]:
        rec, ledger, fx, _ = _alpaca_world()
        if ledgers is not None:
            ledgers.append(ledger)
        positions = fx["v2_positions"] if positions_body is None else positions_body
        bodies = {"/v2/positions": positions, "/v2/account": account_body}
        rec._client._request = AsyncMock(side_effect=lambda method, path, **kw: bodies[path])
        return [rec]

    upserts: list[tuple[str, str, int]] = []

    class Balances:
        def upsert(self, *, account: str, broker: str, cash_cents: int) -> None:
            upserts.append((account, broker, cash_cents))

    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", Balances)
    monkeypatch.setattr(mod, "_build_reconcilers", build)
    monkeypatch.setattr(mod, "_check_drift_after", lambda: {"n_breaches": 0})
    monkeypatch.setattr(mod, "_record_nav_snapshot", lambda: False)
    monkeypatch.setattr(mod, "_write_outcome_lesson", lambda summary, drift: None)
    monkeypatch.setattr(mod, "_escalate", lambda summary, drift: False)
    monkeypatch.setattr("sys.argv", ["positions_reconcile.py", "--only", "alpaca"])
    monkeypatch.delenv("SIBYL_RECONCILE_CLOSE_ABSENT", raising=False)
    rc = mod.main()
    out = capsys.readouterr().out
    return rc, upserts, json.loads(out.strip().splitlines()[-1]), out


def test_a_reconcile_run_keeps_the_last_cash_row_on_a_bad_account_body(monkeypatch, capsys):
    """The run writes nothing for the account (its last good row stays), records the
    unreadable cash read naming it, and counts it as a run error: exit 1."""
    rc, upserts, payload, out = _reconcile_run(
        monkeypatch, capsys, {"id": "a", "equity": "98305.59", "cash": None}
    )
    assert upserts == []
    assert rc == 1
    assert payload["total_errors"] == 1
    (unreadable,) = payload["cash_unreadable"]
    assert unreadable["account"] == BPAPER
    assert unreadable["error"].startswith("ValueError: cash is not an amount")
    assert f"[balances] {BPAPER}: cash not read, its last row is kept: ValueError" in out


def test_a_reconcile_run_writes_alpacas_cash(monkeypatch, capsys):
    """Must-survive control: the same run with the recorded body writes its cash, clean."""
    acct = _load("alpaca_paper_account_2026-10-09.json")["v2_account"]
    rc, upserts, payload, _ = _reconcile_run(monkeypatch, capsys, acct)
    assert upserts == [(BPAPER, "alpaca", 9_724_595)]
    assert (rc, payload["total_errors"], payload["cash_unreadable"]) == (0, 0, [])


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


# ── #2509 round 2 (Kimi LOW): an amount whose float or cents form overflows ─────


@pytest.mark.parametrize(
    "cash", [10**400, "1e307", "-1e307", 1e307], ids=["int-overflow", "str-cents-inf",
                                                       "neg-cents-inf", "float-cents-inf"]
)  # fmt: skip
def test_an_amount_whose_float_or_cents_form_overflows_is_refused_with_valueerror(cash):
    """``float(10**400)`` raised OverflowError past the ValueError guard; "1e307" passed
    it, and its cents form (x100) is inf, so the parse raised OverflowError. Both were
    contained (no row, a run error), but the docstring said ValueError: now it is one."""
    from sibyl.exchanges.alpaca.schemas import require_dollar_amounts
    from sibyl.positions.reconcilers.base import CashReadError

    with pytest.raises(ValueError, match="^cash is not an amount"):
        require_dollar_amounts({**_GOOD_ACCOUNT, "cash": cash}, ("cash", "equity"))
    with pytest.raises(CashReadError) as err:
        _account_reads({**_GOOD_ACCOUNT, "cash": cash}).cash_balances()
    assert str(err.value).startswith(f"{BPAPER}: cash not read: ValueError: cash is not an")


@pytest.mark.parametrize("cash", ["1e306", "-1e306", 10**300], ids=["str", "neg-str", "int"])
def test_a_large_amount_whose_cents_form_is_finite_is_read(cash):
    """Must-survive controls: the bound is finiteness, not size."""
    expected = round(float(cash) * 100)
    assert _account_reads({**_GOOD_ACCOUNT, "cash": cash}).cash_balances() == [
        (BPAPER, "alpaca", expected)
    ]


# ── #2509 round 3 (MUST 1): each holding carries Alpaca's own value, in Alpaca's sign ──
#
# The doctor's identity sums each holding's own market_value in ALPACA'S OWN SIGN, never
# re-signed by our side parse (ADJUDICATION_R3 MUST 1): round 2's abs-then-negate made
# the identity share any side error it was meant to catch. The recorded pair
# (tests/fixtures/alpaca/{positions,account}.json, 2026-08-19, 25 ms apart) lists 3
# shorts, each with a negative market_value, and the account's equity less its cash is
# the sum of all 18 to 1c.

CAPTURED = Path(__file__).resolve().parents[4] / "tests/fixtures/alpaca"


def _snapshot(body: Any) -> Any:
    rec, _, _, _ = _alpaca_world()
    rec._client._request = AsyncMock(return_value=body)
    return rec.fetch_snapshot()


def _positions() -> list[dict[str, Any]]:
    return _load("alpaca_paper_2026-10-09.json")["v2_positions"]


def _values(snap: Any) -> list[tuple[str, int | None]]:
    return [(h.contract_id, h.market_value_cents) for h in snap.holdings]


XOM = {"symbol": "XOM", "exchange": "NYSE", "asset_class": "us_equity", "qty": "0.3",
       "side": "long", "avg_entry_price": "110", "current_price": "112.4",
       "market_value": "33.72", "cost_basis": "33", "unrealized_pl": "0.72"}  # fmt: skip
SHORT_DROP = {**XOM, "symbol": "ZZZ", "qty": "-0.2", "side": "short", "market_value": "-10.5",
              "cost_basis": "-10", "unrealized_pl": "-0.5"}  # fmt: skip


def test_the_positions_read_carries_alpacas_own_market_value():
    snap = _snapshot(_positions())
    assert _values(snap) == [("DRI", 59_574), ("ADBE", 48_390), ("SPY261023P00745000", 5_800),
                             ("SPY261023P00750000", -7_800)]  # fmt: skip
    assert sum(v or 0 for _, v in _values(snap)) == 105_964
    assert [(h.raw_quantity, h.kept_quantity) for h in snap.holdings] == [
        ("3", 3), ("2", 2), ("1", 1), ("-1", 1)
    ]  # fmt: skip
    assert [h.side for h in snap.holdings] == [p.side for p in snap.positions]


def test_a_shorts_market_value_keeps_alpacas_own_sign():
    """Round 2 re-signed each value by our side parse (abs, then negated for a short). The
    value is now Alpaca's own: a short entry carrying an unsigned "78" is +7,800c, and the
    doctor names that holding's side as disagreeing with it."""
    body = [{**p, "market_value": p["market_value"].lstrip("-")} for p in _positions()]
    assert body[3]["market_value"] == "78"
    snap = _snapshot(body)
    assert _values(snap)[3] == ("SPY261023P00750000", 7_800)
    assert snap.holdings[3].side is Side.SELL


def test_the_captured_body_carries_a_negative_market_value_on_every_short():
    pos = json.loads((CAPTURED / "positions.json").read_text())
    acc = json.loads((CAPTURED / "account.json").read_text())["body"]
    snap = _snapshot(pos["body"])
    assert len(snap.holdings) == 18 and snap.dropped == () and snap.flat == ()
    shorts = [h for h in snap.holdings if h.side is Side.SELL]
    assert len(shorts) == 3 and all((h.market_value_cents or 0) < 0 for h in shorts)
    assert all((h.market_value_cents or 0) >= 0 for h in snap.holdings if h.side is Side.BUY)
    total = sum(h.market_value_cents or 0 for h in snap.holdings)
    assert total == 468_588 == _cents(acc["equity"]) - _cents(acc["cash"]) - 1


def test_a_dropped_holding_is_a_holding_with_nothing_kept():
    snap = _snapshot([*_positions(), XOM, SHORT_DROP])
    assert [(d.contract_id, d.raw_quantity) for d in snap.dropped] == [
        ("XOM", "0.3"),
        ("ZZZ", "-0.2"),
    ]
    assert _values(snap)[4:] == [("XOM", 3_372), ("ZZZ", -1_050)]
    assert [(h.kept_quantity, h.side) for h in snap.holdings[4:]] == [(0, Side.BUY), (0, Side.SELL)]


def test_a_position_listed_at_zero_is_not_a_holding():
    """A qty-0 entry is not a holding (``flat``): its market value, even absent, is no term."""
    flat = {k: v for k, v in XOM.items() if k != "market_value"} | {"symbol": "FLAT", "qty": "0"}
    snap = _snapshot([*_positions(), flat])
    assert snap.flat == ("FLAT",) and [c for c, _ in _values(snap)] == [
        "DRI", "ADBE", "SPY261023P00745000", "SPY261023P00750000"
    ]  # fmt: skip


@pytest.mark.parametrize("value", [None, "absent", "abc", "NaN", "inf", "1e307", True])
@pytest.mark.parametrize("where", ["kept", "dropped"])
def test_a_holding_without_a_market_value_carries_none(where, value):
    """Never 0, and never our parse's value: the doctor's identity is blind on it."""
    body = [*_positions(), XOM]
    i = 0 if where == "kept" else len(body) - 1
    body[i] = {k: v for k, v in body[i].items() if k != "market_value"}
    if value != "absent":
        body[i]["market_value"] = value
    snap = _snapshot(body)
    assert [h.market_value_cents is None for h in snap.holdings] == [j == i for j in range(5)]


def test_a_market_value_is_rounded_to_the_cent_not_truncated():
    """A survivor of the round-2 sweep (S5): "1.15" x 100 is 114.99999999999999 in
    floating point, so truncation reads 114c. Alpaca's $1.15 is 115c, long or short."""
    body = [*_positions(), {**XOM, "market_value": "1.15"},
            {**SHORT_DROP, "market_value": "-1.15"}]  # fmt: skip
    assert _values(_snapshot(body))[4:] == [("XOM", 115), ("ZZZ", -115)]


def test_a_snapshot_whose_holdings_skip_one_is_refused():
    """A partial list of holdings would make the broker's own sum a wrong number."""
    from sibyl.markets.base import PositionsSnapshot

    snap = _snapshot(_positions())
    with pytest.raises(ValueError, match="holdings"):
        PositionsSnapshot(positions=snap.positions, dropped=(), raw_count=4,
                          holdings=snap.holdings[:3])  # fmt: skip
    # Must-survive controls: every holding, or none (a client that reports no values).
    whole = PositionsSnapshot(positions=snap.positions, dropped=(), raw_count=4,
                              holdings=snap.holdings)  # fmt: skip
    assert whole.holdings == snap.holdings
    assert PositionsSnapshot(positions=snap.positions, dropped=(), raw_count=4).holdings == ()


# ── #2509 round 3 (MUST 4): the side parse fails closed ─────────────────────


@pytest.mark.parametrize(
    "side", ["absent", None, "", "buy", "sell", "longg", " long", 1, True],
    ids=["absent", "null", "empty", "buy", "sell", "longg", "padded", "int", "bool"],
)  # fmt: skip
def test_a_position_whose_side_is_not_long_or_short_fails_the_read(side):
    """``from_api`` read a missing side as "long", and the client anything but exactly
    "long" as short, so a leg entered the ledger, and the doctor's sum, with the wrong
    sign (tau's repro). Now the whole read raises ValueError, never a guessed sign."""
    from sibyl.exchanges.alpaca.schemas import AlpacaPosition

    entry = {k: v for k, v in _positions()[3].items() if k != "side"}
    if side != "absent":
        entry["side"] = side
    with pytest.raises(ValueError, match="side"):
        AlpacaPosition.from_api(entry)
    with pytest.raises(ValueError, match="side"):
        _snapshot([*_positions()[:3], entry])


@pytest.mark.parametrize(
    ("side", "expected"),
    [("long", Side.BUY), ("LONG", Side.BUY), ("Long", Side.BUY), ("short", Side.SELL),
     ("SHORT", Side.SELL)],
)  # fmt: skip
def test_a_side_is_read_in_any_case(side, expected):
    """MUST 4: case-insensitive. At b1863a660 "LONG" was not "long", so it was SELL."""
    snap = _snapshot([{**_positions()[0], "side": side}])
    assert snap.positions[0].side is expected and snap.holdings[0].side is expected


def test_a_reconcile_on_a_body_without_a_side_records_a_run_error_and_writes_no_row():
    """MUST 4: the reconciler's read fails, so it records a run error and writes nothing;
    at b1863a660 the short leg was written as a BUY row."""
    rec, ledger, fx, _ = _alpaca_world()
    before = {k: (r.local_qty, r.version, r.mark_cents) for k, r in ledger.rows.items()}
    body = [*fx["v2_positions"][:3],
            {k: v for k, v in fx["v2_positions"][3].items() if k != "side"}]  # fmt: skip
    rec._client._request = AsyncMock(return_value=body)
    result = rec.reconcile()
    assert len(result.errors) == 1 and not result.ok
    assert (
        result.errors[0].startswith("alpaca get_positions failed: ") and "side" in result.errors[0]
    )
    assert ledger.writes == []
    assert {k: (r.local_qty, r.version, r.mark_cents) for k, r in ledger.rows.items()} == before


def test_a_reconcile_run_on_a_body_without_a_side_exits_with_a_run_error(monkeypatch, capsys):
    """Through ``main()``: exit 1 (the run did not complete), no positions row written; the
    cash pass reads only the account, so it still writes the cash row."""
    acct = _load("alpaca_paper_account_2026-10-09.json")["v2_account"]
    positions = [{k: v for k, v in p.items() if k != "side"} for p in _positions()]
    ledgers: list[Any] = []
    rc, upserts, payload, _ = _reconcile_run(monkeypatch, capsys, acct, positions, ledgers)
    assert rc == 1 and payload["total_errors"] == 1
    assert ledgers and all(led.writes == [] for led in ledgers)
    assert upserts == [(BPAPER, "alpaca", 9_724_595)]
