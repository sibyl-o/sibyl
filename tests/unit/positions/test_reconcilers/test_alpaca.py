"""Tests for AlpacaReconciler — pulls live equities into the ledger."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.positions.reconcilers.alpaca import AlpacaReconciler
from unit.positions.test_reconcilers._broker_snapshots import serve_snapshots


def _alpaca_position(
    *,
    contract_id: str = "AAPL",
    side: str = "buy",
    quantity: int = 10,
    avg_entry_cents: int = 18500,
    domain: str | None = None,
    asset_class: str | None = None,
):
    """Build a duck-typed object resembling sibyl.markets.base.Position."""
    p = MagicMock()
    p.contract_id = contract_id
    s = MagicMock()
    s.value = side
    p.side = s
    p.quantity = quantity
    p.avg_entry_cents = avg_entry_cents
    # Explicitly set as None when omitted so getattr() on the MagicMock
    # returns the test value rather than a child MagicMock (which would
    # otherwise pass the `isinstance(..., str)` check on str() coercion).
    p.domain = domain
    p.asset_class = asset_class
    return p


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.upsert.return_value = 0
    led.apply_broker_truth.return_value = True
    # RC-1 legacy adoption unpacks (moved, closed, held) at the top of reconcile().
    led.reassign_account.return_value = (0, 0, [])
    return led


@pytest.fixture(autouse=True)
def _fake_balances(monkeypatch) -> MagicMock:
    """Keep RC-1 legacy adoption away from a real database.

    reconcile() lazily builds a BalancesLedger when none is injected; a unit
    test must never let that construct a real PG-backed ledger (a dev
    Postgres on localhost would actually receive the adoption UPDATEs).
    """
    bal = MagicMock()
    bal.reassign_account.return_value = (0, 0)
    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", lambda: bal)
    return bal


@pytest.fixture
def fake_client() -> MagicMock:
    cli = MagicMock()
    cli.get_positions = AsyncMock(return_value=[])
    serve_snapshots(cli)
    return cli


# ── reconcile success path ────────────────────────────────────────────


class TestReconcileSuccess:
    def test_writes_each_alpaca_position(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _alpaca_position(contract_id="AAPL", side="buy", quantity=10, avg_entry_cents=18500),
            _alpaca_position(contract_id="MSFT", side="buy", quantity=5, avg_entry_cents=42000),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()

        assert result.rows_seen == 2
        assert result.rows_updated == 2
        assert result.errors == []
        assert result.ok is True
        assert fake_ledger.upsert.call_count == 2
        assert fake_ledger.apply_broker_truth.call_count == 2

    def test_basis_is_qty_times_avg_entry(self, fake_ledger, fake_client) -> None:
        # Explicit: this test exercises the "live" account label, so the
        # client mock must explicitly claim live mode. A bare MagicMock's
        # auto-attribute `is_paper` is truthy -> "broker-paper:" -- prior to
        # 2026-07-17 this assertion passed only because the account prefix
        # was a hardcoded "live:" constant regardless of is_paper (RC-1).
        fake_client.is_paper = False
        fake_client.get_positions.return_value = [
            _alpaca_position(contract_id="AAPL", side="buy", quantity=10, avg_entry_cents=18500),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["local_basis_cents"] == 10 * 18500
        assert kwargs["domain"] == "equities"
        assert kwargs["broker"] == "alpaca"
        assert kwargs["account"] == "live:equities-alpaca"
        assert kwargs["side"] == "BUY"  # uppercased from Side.BUY.value

    def test_options_position_routes_to_options_domain(self, fake_ledger, fake_client) -> None:
        """Position carrying domain='options' from get_positions writes options domain."""
        fake_client.get_positions.return_value = [
            _alpaca_position(
                contract_id="AAPL250620C00150000",
                domain="options",
                asset_class="us_option",
            ),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "options"
        assert kwargs["extras"]["asset_class"] == "us_option"

    def test_crypto_position_routes_to_crypto_domain(self, fake_ledger, fake_client) -> None:
        """Position carrying domain='crypto' from get_positions writes crypto domain."""
        fake_client.get_positions.return_value = [
            _alpaca_position(
                contract_id="BTCUSD",
                domain="crypto",
                asset_class="crypto",
            ),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "crypto"
        assert kwargs["extras"]["asset_class"] == "crypto"

    def test_legacy_position_without_domain_falls_back_to_equities(
        self, fake_ledger, fake_client
    ) -> None:
        """Position with empty/missing domain (legacy mocks) falls back to equities."""
        fake_client.get_positions.return_value = [
            _alpaca_position(contract_id="AAPL"),  # domain=None
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "equities"
        assert kwargs["extras"]["asset_class"] == ""

    def test_short_side_translates_to_sell(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _alpaca_position(contract_id="TSLA", side="sell", quantity=3, avg_entry_cents=22000),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        assert fake_ledger.upsert.call_args.kwargs["side"] == "SELL"

    def test_custom_account_label_propagates(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _alpaca_position(contract_id="AAPL", side="buy", quantity=1, avg_entry_cents=18500),
        ]
        rec = AlpacaReconciler(
            client=fake_client, ledger=fake_ledger, account="paper:equities-alpaca"
        )
        rec.reconcile()
        assert fake_ledger.upsert.call_args.kwargs["account"] == "paper:equities-alpaca"


# ── reconcile failure paths ───────────────────────────────────────────


class TestReconcileErrors:
    def test_client_init_failure_does_not_raise(self, fake_ledger) -> None:
        # Force lazy build to fail by monkey-patching after construction.
        rec = AlpacaReconciler(ledger=fake_ledger)

        def boom() -> None:
            raise RuntimeError("no api key")

        rec._get_client = boom  # type: ignore[assignment]
        result = rec.reconcile()
        assert result.ok is False
        assert any("alpaca client init failed" in e for e in result.errors)
        # Nothing should have been written.
        assert fake_ledger.upsert.call_count == 0

    def test_get_positions_failure_does_not_raise(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.side_effect = RuntimeError("network")
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert result.ok is False
        assert any("alpaca get_positions failed" in e for e in result.errors)

    def test_per_row_exception_isolates(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _alpaca_position(contract_id="AAPL", side="buy", quantity=10, avg_entry_cents=18500),
            _alpaca_position(contract_id="MSFT", side="buy", quantity=5, avg_entry_cents=42000),
        ]
        # First upsert blows up; reconciler keeps going.
        fake_ledger.upsert.side_effect = [RuntimeError("db down"), 0]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert len(result.errors) == 1
        assert "AAPL" in result.errors[0]
        # Second row processed.
        assert fake_ledger.upsert.call_count == 2

    def test_empty_position_list_clean_run(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = []
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert result.rows_seen == 0
        assert result.rows_updated == 0
        assert result.ok is True
