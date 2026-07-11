"""Sweep-fill mirror (2026-07-11 crypto phantom-flip incident).

Resting (non-IOC) orders fill inside ``PaperMarketClient`` on quote updates.
Before the fix, callers of ``update_quote``/``set_price`` discarded the
returned fills, so the client book diverged from ``PnLTracker`` — exit sizing
then read the inflated client quantity and the tracker's flip branch minted
phantom opposite-side residuals (134,100¢ across 4 contracts).

The fix: ``set_fill_listener`` notifies per sweep fill at the SOURCE, and
``LiveTrader._on_sweep_fill`` mirrors each into ``record_fill`` (hasattr-gated
cross-client mirror per .claude/rules/positions-ledger.md).
"""

from __future__ import annotations

import logging

import pytest

from sibyl.markets.base import Order, Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker


def _register(client: PaperMarketClient, cid: str = "KXBTC-26JUL1104-B64150") -> str:
    client.register_contract(cid, mid_price_cents=50, title=cid)
    return cid


def _resting_no_order(cid: str, qty: int = 100, price: int = 27, oid: str = "o-1") -> Order:
    return Order(
        order_id=oid,
        contract_id=cid,
        side=Side.NO,
        quantity=qty,
        price_cents=price,
    )


class TestSweepFillListener:
    @pytest.mark.asyncio
    async def test_update_quote_sweep_notifies_listener(self):
        """A resting order filled by a quote update fires the listener once,
        with the fill and its originating order."""
        client = PaperMarketClient(initial_balance_cents=1_000_000, ioc_mode=False)
        cid = _register(client)
        seen: list[tuple] = []
        client.set_fill_listener(lambda fill, order: seen.append((fill, order)))

        placed = await client.place_order(_resting_no_order(cid))
        assert not seen, "placement alone must not trigger the sweep listener"

        # NO 100@27 rests. NO fills when (100 - yes_ask) <= 27, i.e. yes_ask >= 73.
        fills = client.update_quote(cid, 74, 76, source="kalshi_live")
        assert fills, "quote through the resting level must fill"
        assert len(seen) == len(fills) == 1
        fill, order = seen[0]
        assert fill.contract_id == cid
        assert fill.side == Side.NO
        assert fill.quantity == 100
        assert order.order_id == placed.order_id

    @pytest.mark.asyncio
    async def test_listener_exception_never_breaks_quote_update(self):
        """A throwing listener is contained: the quote update still applies
        and the fill still happens (loud ERROR, no propagation)."""

        def _boom(fill, order):
            raise RuntimeError("listener exploded")

        client = PaperMarketClient(initial_balance_cents=1_000_000, ioc_mode=False)
        cid = _register(client)
        client.set_fill_listener(_boom)
        await client.place_order(_resting_no_order(cid))

        fills = client.update_quote(cid, 74, 76, source="kalshi_live")  # must not raise
        assert fills
        q = client.quote_quality(cid)
        assert q is not None and q["bid_cents"] == 74

    @pytest.mark.asyncio
    async def test_incident_shape_client_and_tracker_agree(self):
        """Regression for the incident invariant itself: after a sweep fill,
        the tracker holds the SAME position the client does — no divergence
        for exit sizing to amplify."""
        client = PaperMarketClient(initial_balance_cents=1_000_000, ioc_mode=False)
        cid = _register(client)
        tracker = PnLTracker(initial_equity_cents=1_000_000)
        client.set_fill_listener(
            lambda fill, order: tracker.record_fill(
                fill.contract_id,
                fill.side,
                fill.price_cents,
                fill.quantity,
                fee_cents=fill.fee_cents,
            )
        )
        await client.place_order(_resting_no_order(cid, qty=300, price=27))
        client.update_quote(cid, 74, 76, source="kalshi_live")

        client_pos = {p.contract_id: p for p in await client.get_positions()}
        assert cid in client_pos
        assert tracker.position_quantity(cid) == client_pos[cid].quantity == 300


class TestQuietFold:
    def test_fold_replay_logs_flips_at_debug(self, caplog):
        """A log_flips=False tracker demotes the flip warning to DEBUG —
        boot-time folds no longer re-log the historical warning wall."""
        quiet = PnLTracker(initial_equity_cents=1_000_000, log_flips=False)
        quiet.record_fill("KXTEST-1", Side.NO, 27, 100)
        with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.pnl_tracker"):
            quiet.record_fill("KXTEST-1", Side.YES, 96, 888)  # over-close → flip
        assert not [r for r in caplog.records if "Position flip" in r.getMessage()]
        # the flip is still TRACKED (observability preserved), just not re-logged
        assert quiet.position_flips and quiet.position_flips[-1]["actual_qty"] == 888

    def test_live_tracker_still_warns_on_flip(self, caplog):
        live = PnLTracker(initial_equity_cents=1_000_000)
        live.record_fill("KXTEST-1", Side.NO, 27, 100)
        with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.pnl_tracker"):
            live.record_fill("KXTEST-1", Side.YES, 96, 888)
        assert [r for r in caplog.records if "Position flip" in r.getMessage()]
