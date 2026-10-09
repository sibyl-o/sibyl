"""Mark-to-market wiring (dashboard audit C1 + H10).

Covers the pure mark helper, Position.to_dict's derived market value / unrealized,
and that the Kalshi + Alpaca reconcilers fetch a mark and apply it (Kalshi
side-aware YES/NO; Alpaca multiplier-scaled), all fail-soft.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.positions.ledger import Position
from sibyl.positions.reconcilers.kalshi import KalshiReconciler, _yes_no_mark_cents
from unit.positions.test_reconcilers._broker_snapshots import serve_snapshots

# ── _yes_no_mark_cents helper ──────────────────────────────────────────


def _md(yes_bid=0, yes_ask=0, last=0):
    return SimpleNamespace(yes_bid_cents=yes_bid, yes_ask_cents=yes_ask, last_price_cents=last)


class TestYesNoMark:
    def test_yes_uses_mid(self):
        assert _yes_no_mark_cents(_md(yes_bid=58, yes_ask=62), "YES") == 60

    def test_no_is_complement(self):
        # YES mid 60 → a held NO contract is worth 100 - 60 = 40.
        assert _yes_no_mark_cents(_md(yes_bid=58, yes_ask=62), "NO") == 40

    def test_falls_back_to_last_when_no_book(self):
        assert _yes_no_mark_cents(_md(last=73), "YES") == 73

    def test_none_when_no_price(self):
        assert _yes_no_mark_cents(_md(), "YES") is None

    def test_clamped_to_1_99(self):
        # Degenerate last=0 → None; a >99 mid is clamped (defensive).
        assert _yes_no_mark_cents(_md(yes_bid=99, yes_ask=120), "YES") == 99


# ── Position.to_dict derived value ─────────────────────────────────────


def _position(*, local_qty=10, basis=400, mark=None):
    return Position(
        id=1,
        domain="crypto",
        account="live:kalshi",
        broker="kalshi",
        contract_id="KXBTC-X",
        side="YES",
        local_qty=local_qty,
        local_basis_cents=basis,
        local_updated_ts=datetime.now(UTC),
        local_source="kalshi",
        broker_qty=local_qty,
        broker_basis_cents=basis,
        broker_reconciled_ts=datetime.now(UTC),
        drift_qty=0,
        drift_cents=0,
        version=1,
        mark_cents=mark,
    )


class TestPositionMarketValue:
    def test_unmarked_value_is_none(self):
        d = _position(mark=None).to_dict()
        assert d["market_value_cents"] is None
        assert d["unrealized_pnl_cents"] is None

    def test_marked_value_and_unrealized(self):
        # qty 10 @ basis 400¢; mark 95¢/unit → value 950¢, unreal +550¢.
        d = _position(local_qty=10, basis=400, mark=95).to_dict()
        assert d["market_value_cents"] == 950
        assert d["unrealized_pnl_cents"] == 550


# ── KalshiReconciler mark path ─────────────────────────────────────────


def _kpos(*, contract_id="KXBTC-26-T95", side="yes", quantity=10, avg_entry_cents=40):
    p = MagicMock()
    p.contract_id = contract_id
    p.side = SimpleNamespace(value=side)
    p.quantity = quantity
    p.avg_entry_cents = avg_entry_cents
    return p


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.upsert.return_value = 0
    led.apply_broker_truth.return_value = True
    # RC-1 legacy adoption unpacks (moved, closed, held) at the top of reconcile().
    led.reassign_account.return_value = (0, 0, [])
    return led


def test_kalshi_applies_side_aware_mark(fake_ledger):
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=[_kpos(side="yes")])
    serve_snapshots(client)
    client.get_market_data = AsyncMock(return_value=_md(yes_bid=58, yes_ask=62))
    KalshiReconciler(client=client, ledger=fake_ledger).reconcile()
    assert fake_ledger.apply_mark.called
    assert fake_ledger.apply_mark.call_args.kwargs["mark_cents"] == 60


def test_kalshi_mark_failsoft_no_apply(fake_ledger):
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=[_kpos(side="yes")])
    serve_snapshots(client)
    client.get_market_data = AsyncMock(side_effect=RuntimeError("market data down"))
    res = KalshiReconciler(client=client, ledger=fake_ledger).reconcile()
    # The broker truth still lands; the mark is simply skipped (NULL), no error.
    assert fake_ledger.apply_broker_truth.called
    assert not fake_ledger.apply_mark.called
    assert res.errors == []


# ── AlpacaReconciler multiplier (H10) + mark (C1) ──────────────────────


def test_alpaca_option_multiplier_and_mark(fake_ledger):
    from sibyl.markets.base import Position as BrokerPosition
    from sibyl.markets.base import Side
    from sibyl.positions.reconcilers.alpaca import AlpacaReconciler

    # 3 option contracts @ $2.00/share entry, now $2.50/share, ×100 multiplier.
    opt = BrokerPosition(
        contract_id="AAPL260116C00150000",
        side=Side.BUY,
        quantity=3,
        avg_entry_cents=200,
        domain="options",
        asset_class="us_option",
        multiplier=100,
        current_price_cents=250,
    )
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=[opt])
    serve_snapshots(client)
    # Inject a fake balances ledger — RC-1 legacy adoption would otherwise
    # lazily build a REAL BalancesLedger inside reconcile() (unit tests must
    # never reach a database).
    balances = MagicMock()
    balances.reassign_account.return_value = (0, 0)
    AlpacaReconciler(client=client, ledger=fake_ledger, balances=balances).reconcile()
    # basis = 200 × 3 × 100 = 60000¢ (multiplier applied — audit H10).
    assert fake_ledger.upsert.call_args.kwargs["local_basis_cents"] == 60000
    # mark = current_price 250¢ × 100 = 25000¢ per contract (audit C1).
    assert fake_ledger.apply_mark.call_args.kwargs["mark_cents"] == 25000
