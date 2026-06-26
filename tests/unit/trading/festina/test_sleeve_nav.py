"""Tests for the festina live-sleeve NAV reconstruction.

festina's sleeve is empty in reality (not §7-live), so everything is synthetic.
The load-bearing test is the worked parity example: replaying a known fill
sequence through the PnLTracker engine must give NAV == cash + Σ(net_qty × mark)
== initial + realized + unrealized.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from sibyl.execution.order_ledger import OrderLedger
from sibyl.markets.base import Side
from sibyl.trading.festina.sleeve_nav import (
    SleeveMarkUnavailable,
    compute_sleeve_nav,
    load_sleeve_nav_readonly,
    sleeve_checkpoint_path,
)


def _fill(order_id, ticker, side, price_cents, qty):
    return SimpleNamespace(
        order_id=order_id, contract_id=ticker, side=side, price_cents=price_cents, quantity=qty
    )


def _ledger_with(tmp_path, orders) -> str:
    """orders: list of (order_id, ticker, paper[, qty]). Returns the ledger path."""
    path = str(tmp_path / "festina_order_ledger.jsonl")
    led = OrderLedger(path)
    for i, o in enumerate(orders):
        oid, ticker, paper = o[0], o[1], o[2]
        rec = {"status": "placed", "order_id": oid, "ticker": ticker, "paper": paper}
        if len(o) > 3 and o[3] is not None:
            rec["qty"] = o[3]  # for the bounded-reconcile short-circuit + clamp
        led.record(f"key-{i}", rec)
    return path


def _store(prices: dict[str, float]):
    store = MagicMock()
    store.load_prices.side_effect = lambda t: (
        pd.DataFrame({"close": [prices[t]]}) if t in prices else pd.DataFrame()
    )
    return store


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))


class TestParity:
    @pytest.mark.asyncio
    async def test_worked_example_nav(self, tmp_path):
        # $100,000 sleeve. BUY 100 AAPL@150, BUY 50 AAPL@160, SELL 60 AAPL@170,
        # BUY 30 MSFT@300. Marks AAPL 175.00, MSFT 310.00 → NAV $103,250.
        ledger_path = _ledger_with(
            tmp_path,
            [
                ("o1", "AAPL", False),
                ("o2", "AAPL", False),
                ("o3", "AAPL", False),
                ("o4", "MSFT", False),
            ],
        )
        fills = {
            "o1": [_fill("o1", "AAPL", Side.BUY, 15000, 100)],
            "o2": [_fill("o2", "AAPL", Side.BUY, 16000, 50)],
            "o3": [_fill("o3", "AAPL", Side.SELL, 17000, 60)],
            "o4": [_fill("o4", "MSFT", Side.BUY, 30000, 30)],
        }
        client = MagicMock()
        client.get_fills = AsyncMock(side_effect=lambda oid: fills.get(oid, []))

        res = await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({"AAPL": 175.00, "MSFT": 310.00}),
            initial_capital_cents=10_000_000,
        )

        assert res.nav_cents == 10_325_000  # $103,250
        assert res.realized_cents == 120_000  # 60 × (17000 − 15000)
        assert res.unrealized_cents == 205_000  # AAPL (2500×40+1500×50) + MSFT (1000×30)
        assert res.n_open_positions == 2  # AAPL (90 left), MSFT (30)
        assert res.is_empty is False
        # NAV == initial + realized + unrealized
        assert res.nav_cents == 10_000_000 + res.realized_cents + res.unrealized_cents

    @pytest.mark.asyncio
    async def test_persisted_then_readonly_matches(self, tmp_path):
        ledger_path = _ledger_with(tmp_path, [("o1", "AAPL", False)])
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15000, 100)]
        )
        store = _store({"AAPL": 175.00})

        res1 = await compute_sleeve_nav(
            client=client, ledger_path=ledger_path, store=store, initial_capital_cents=10_000_000
        )
        assert sleeve_checkpoint_path().exists()
        # Auto-trip pure-read over the SAME checkpoint + marks → identical NAV (no thrash).
        res2 = load_sleeve_nav_readonly(store=store)
        assert res2 is not None
        assert res2.nav_cents == res1.nav_cents
        # AAPL 100 @150 → cost 15000×100; mark 17500 → unrealized 2500×100=250000.
        assert res1.nav_cents == 10_000_000 + 0 + 250_000


class TestStates:
    @pytest.mark.asyncio
    async def test_empty_sleeve_skips(self, tmp_path):
        # No live orders → empty sleeve; no checkpoint written; NAV == seed.
        ledger_path = _ledger_with(tmp_path, [])
        client = MagicMock()
        client.get_fills = AsyncMock(return_value=[])
        res = await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({}),
            initial_capital_cents=10_000_000,
        )
        assert res.is_empty is True
        assert not sleeve_checkpoint_path().exists()  # empty → not persisted

    def test_readonly_none_when_no_checkpoint(self):
        assert load_sleeve_nav_readonly(store=_store({})) is None

    @pytest.mark.asyncio
    async def test_paper_orders_excluded(self, tmp_path):
        # A paper order_id in the shared ledger must NOT be booked into the live sleeve.
        ledger_path = _ledger_with(tmp_path, [("live1", "AAPL", False), ("paper1", "AAPL", True)])
        fills = {
            "live1": [_fill("live1", "AAPL", Side.BUY, 15000, 100)],
            "paper1": [_fill("paper1", "AAPL", Side.BUY, 15000, 999)],
        }
        client = MagicMock()
        client.get_fills = AsyncMock(side_effect=lambda oid: fills.get(oid, []))
        res = await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({"AAPL": 150.00}),
            initial_capital_cents=10_000_000,
        )
        # Only the 100-share live BUY booked; paper 999 ignored. Mark==cost → NAV==seed.
        assert res.n_open_positions == 1
        assert res.nav_cents == 10_000_000


class TestReconcileIdempotency:
    @pytest.mark.asyncio
    async def test_double_reconcile_no_double_book(self, tmp_path):
        ledger_path = _ledger_with(tmp_path, [("o1", "AAPL", False)])
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15000, 100)]
        )
        store = _store({"AAPL": 150.00})
        r1 = await compute_sleeve_nav(
            client=client, ledger_path=ledger_path, store=store, initial_capital_cents=10_000_000
        )
        r2 = await compute_sleeve_nav(
            client=client, ledger_path=ledger_path, store=store, initial_capital_cents=10_000_000
        )
        assert r1.nav_cents == r2.nav_cents == 10_000_000  # cost==mark, booked once

    @pytest.mark.asyncio
    async def test_partial_then_complete_fill(self, tmp_path):
        # Order fills 40 then (cumulative) 100 across two reconciles.
        ledger_path = _ledger_with(tmp_path, [("o1", "AAPL", False)])
        store = _store({"AAPL": 150.00})
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15000, 40)]
        )
        r1 = await compute_sleeve_nav(
            client=client, ledger_path=ledger_path, store=store, initial_capital_cents=10_000_000
        )
        assert r1.n_open_positions == 1
        # Cumulative grows to 100 (60 more booked).
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15000, 100)]
        )
        r2 = await compute_sleeve_nav(
            client=client, ledger_path=ledger_path, store=store, initial_capital_cents=10_000_000
        )
        # 100 @150 cost = 1,500,000; mark 150 → unrealized 0 → NAV == seed.
        assert r2.nav_cents == 10_000_000


class TestMarkUnavailable:
    @pytest.mark.asyncio
    async def test_compute_raises_when_unmarkable(self, tmp_path):
        ledger_path = _ledger_with(tmp_path, [("o1", "ZZZ", False)])
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "ZZZ", Side.BUY, 15000, 10)]
        )
        with pytest.raises(SleeveMarkUnavailable):
            await compute_sleeve_nav(
                client=client,
                ledger_path=ledger_path,
                store=_store({}),  # no ZZZ bar
                initial_capital_cents=10_000_000,
            )

    @pytest.mark.asyncio
    async def test_fallback_marks_used(self, tmp_path):
        ledger_path = _ledger_with(tmp_path, [("o1", "ZZZ", False)])
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "ZZZ", Side.BUY, 15000, 10)]
        )
        res = await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({}),
            initial_capital_cents=10_000_000,
            fallback_marks={"ZZZ": 16000},
        )
        # 10 @150 cost 150000; mark 160 → unrealized 1000×10=10000.
        assert res.nav_cents == 10_010_000

    @pytest.mark.asyncio
    async def test_nonpositive_fallback_mark_rejected(self, tmp_path):
        # A 0/negative fallback mark must NOT collapse the position to ≤$0; with no
        # other source it raises (CLI fails closed) rather than fake a marked NAV.
        ledger_path = _ledger_with(tmp_path, [("o1", "ZZZ", False)])
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "ZZZ", Side.BUY, 15000, 10)]
        )
        with pytest.raises(SleeveMarkUnavailable):
            await compute_sleeve_nav(
                client=client,
                ledger_path=ledger_path,
                store=_store({}),  # no ZZZ bar
                initial_capital_cents=10_000_000,
                fallback_marks={"ZZZ": 0},  # non-positive → not a valid mark
            )

    @pytest.mark.asyncio
    async def test_zero_close_treated_as_unavailable(self, tmp_path):
        # A blank/corrupt parquet bar (close 0.0) must NOT mark the position to $0;
        # it falls through to the fallback mark.
        ledger_path = _ledger_with(tmp_path, [("o1", "AAPL", False, 10)])
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15000, 10)]
        )
        res = await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({"AAPL": 0.0}),  # corrupt bar
            initial_capital_cents=10_000_000,
            fallback_marks={"AAPL": 15000},
        )
        assert res.nav_cents == 10_000_000  # marked at the fallback 15000 == cost, not $0


class TestSellAndExactNotional:
    @pytest.mark.asyncio
    async def test_sell_to_flat_all_cash_sleeve_still_gates(self, tmp_path):
        # BUY 100 @150, SELL 100 @140 → flat at a realized loss. The sleeve is
        # all-cash but NOT empty (booked fills) → the gate still measures it.
        ledger_path = _ledger_with(
            tmp_path, [("o1", "AAPL", False, 100), ("o2", "AAPL", False, 100)]
        )
        fills = {
            "o1": [_fill("o1", "AAPL", Side.BUY, 15000, 100)],
            "o2": [_fill("o2", "AAPL", Side.SELL, 14000, 100)],
        }
        client = MagicMock()
        client.get_fills = AsyncMock(side_effect=lambda oid: fills.get(oid, []))
        res = await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({}),
            initial_capital_cents=10_000_000,
        )
        assert res.is_empty is False  # booked fills → not empty even when flat
        assert res.n_open_positions == 0
        assert res.realized_cents == -100_000  # 100 × (14000 − 15000)¢ = −$1,000
        assert res.nav_cents == 9_900_000  # initial 10,000,000 + realized −100,000, all cash

    @pytest.mark.asyncio
    async def test_sell_clamped_to_held(self, tmp_path):
        # A corrupt SELL of 150 when only 100 is held clamps to 100 (no synthetic short).
        ledger_path = _ledger_with(
            tmp_path, [("o1", "AAPL", False, 100), ("o2", "AAPL", False, 150)]
        )
        fills = {
            "o1": [_fill("o1", "AAPL", Side.BUY, 15000, 100)],
            "o2": [_fill("o2", "AAPL", Side.SELL, 15000, 150)],
        }
        client = MagicMock()
        client.get_fills = AsyncMock(side_effect=lambda oid: fills.get(oid, []))
        res = await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({}),
            initial_capital_cents=10_000_000,
        )
        assert res.n_open_positions == 0  # clamped to flat, not -50 short
        assert res.nav_cents == 10_000_000  # sold at cost → no realized

    @pytest.mark.asyncio
    async def test_moving_average_partial_fill_bounded(self, tmp_path):
        # 40 @150.00 then cumulative 100 @152.00 (a moving average) over two
        # reconciles. Exact-notional booking keeps the NAV within ≤cents rounding.
        ledger_path = _ledger_with(tmp_path, [("o1", "AAPL", False, 100)])
        store = _store({"AAPL": 152.00})
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15000, 40)]
        )
        await compute_sleeve_nav(
            client=client, ledger_path=ledger_path, store=store, initial_capital_cents=10_000_000
        )
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15200, 100)]
        )
        res = await compute_sleeve_nav(
            client=client, ledger_path=ledger_path, store=store, initial_capital_cents=10_000_000
        )
        # mark == final avg 15200 → NAV ≈ seed within sub-cent-per-share delta rounding.
        assert abs(res.nav_cents - 10_000_000) <= 100


class TestSavedMarksFallback:
    @pytest.mark.asyncio
    async def test_readonly_uses_saved_mark_when_store_blank(self, tmp_path):
        # Execute marks AAPL via the store; later the parquet has no AAPL bar — the
        # pure-read auto-trip falls back to the checkpoint's saved mark (stays live).
        ledger_path = _ledger_with(tmp_path, [("o1", "AAPL", False, 100)])
        client = MagicMock()
        client.get_fills = AsyncMock(
            side_effect=lambda oid: [_fill("o1", "AAPL", Side.BUY, 15000, 100)]
        )
        await compute_sleeve_nav(
            client=client,
            ledger_path=ledger_path,
            store=_store({"AAPL": 175.00}),
            initial_capital_cents=10_000_000,
        )
        # Store now blank for AAPL → readonly uses the saved 17500 mark.
        res = load_sleeve_nav_readonly(store=_store({}))
        assert res is not None
        assert res.nav_cents == 10_250_000  # 100 × (17500 − 15000) unrealized
