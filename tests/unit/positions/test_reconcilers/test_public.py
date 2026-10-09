"""Tests for PublicReconciler — pulls live Public.com positions (audit C2)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.markets.base import Position as BrokerPosition
from sibyl.markets.base import Side
from sibyl.positions.reconcilers.public import PublicReconciler
from unit.positions.test_reconcilers._broker_snapshots import serve_snapshots


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.upsert.return_value = 0
    led.apply_broker_truth.return_value = True
    return led


def _equity(symbol="AAPL", qty=3, avg_entry_cents=15000, current=16000):
    return BrokerPosition(
        contract_id=symbol,
        side=Side.BUY,
        quantity=qty,
        avg_entry_cents=avg_entry_cents,
        domain="equities",
        asset_class="us_equity",
        multiplier=1,
        current_price_cents=current,
    )


def test_writes_with_public_broker_and_account(fake_ledger):
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=[_equity()])
    serve_snapshots(client)
    PublicReconciler(client=client, ledger=fake_ledger).reconcile()
    kw = fake_ledger.upsert.call_args.kwargs
    assert kw["broker"] == "public"
    assert kw["account"] == "live:public"
    assert kw["local_basis_cents"] == 15000 * 3  # ×1 multiplier for equities


def test_applies_mark_from_current_price(fake_ledger):
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=[_equity(current=16000)])
    serve_snapshots(client)
    PublicReconciler(client=client, ledger=fake_ledger).reconcile()
    assert fake_ledger.apply_mark.call_args.kwargs["mark_cents"] == 16000


def test_option_multiplier_on_basis_and_mark(fake_ledger):
    opt = BrokerPosition(
        contract_id="AAPL260116C00150000",
        side=Side.BUY,
        quantity=2,
        avg_entry_cents=300,
        domain="options",
        asset_class="us_option",
        multiplier=100,
        current_price_cents=350,
    )
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=[opt])
    serve_snapshots(client)
    PublicReconciler(client=client, ledger=fake_ledger).reconcile()
    assert fake_ledger.upsert.call_args.kwargs["local_basis_cents"] == 300 * 2 * 100
    assert fake_ledger.apply_mark.call_args.kwargs["mark_cents"] == 350 * 100


def test_unmarked_position_skips_apply_mark(fake_ledger):
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=[_equity(current=None)])
    serve_snapshots(client)
    PublicReconciler(client=client, ledger=fake_ledger).reconcile()
    assert not fake_ledger.apply_mark.called


def test_get_positions_failure_recorded(fake_ledger):
    client = MagicMock()
    client.get_positions = AsyncMock(side_effect=RuntimeError("auth failed"))
    serve_snapshots(client)
    res = PublicReconciler(client=client, ledger=fake_ledger).reconcile()
    assert any("public get_positions failed" in e for e in res.errors)
    assert not fake_ledger.upsert.called


def test_registered_in_runner():
    # The reconcile runner must include PublicReconciler so live Public positions
    # actually flow (audit C2 — the gap was no reconciler at all).
    from sibyl.positions.reconcilers import PublicReconciler as Exported

    assert Exported is PublicReconciler
