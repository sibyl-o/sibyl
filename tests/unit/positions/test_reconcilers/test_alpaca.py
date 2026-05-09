"""Tests for AlpacaReconciler — pulls live equities into the ledger."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.positions.reconcilers.alpaca import AlpacaReconciler


def _alpaca_position(
    *,
    contract_id: str = "AAPL",
    side: str = "buy",
    quantity: int = 10,
    avg_entry_cents: int = 18500,
    domain: str | None = None,
):
    """Build a duck-typed object resembling sibyl.markets.base.Position.

    ``domain`` defaults to None so legacy tests (which never set it) keep
    exercising the reconciler's fallback-to-"equities" path. Tests that
    care about domain routing pass it explicitly.
    """
    p = MagicMock()
    p.contract_id = contract_id
    s = MagicMock()
    s.value = side
    p.side = s
    p.quantity = quantity
    p.avg_entry_cents = avg_entry_cents
    # Explicitly set domain to a string (or None) — without this MagicMock
    # auto-creates a MagicMock attribute which is truthy but not a string,
    # which the reconciler defends against via isinstance(..., str).
    p.domain = domain
    return p


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.upsert.return_value = 0
    led.apply_broker_truth.return_value = True
    return led


@pytest.fixture
def fake_client() -> MagicMock:
    cli = MagicMock()
    cli.get_positions = AsyncMock(return_value=[])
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


# ── domain routing (A1+A2: options visibility fix) ───────────────────


class TestDomainRouting:
    """The reconciler must propagate ``Position.domain`` into the ledger.

    Before this fix the reconciler hardcoded ``domain="equities"``, so
    any options positions held at Alpaca were silently misfiled and
    invisible to the dashboard's per-domain views. AlpacaClient now maps
    ``asset_class`` → domain; the reconciler must trust that mapping.
    """

    def test_alpaca_reconciler_writes_options_to_ledger(self, fake_ledger, fake_client) -> None:
        """An option position from Alpaca lands in the ledger as domain="options"."""
        fake_client.get_positions.return_value = [
            _alpaca_position(
                contract_id="AAPL250620C00150000",
                side="buy",
                quantity=1,
                avg_entry_cents=525,
                domain="options",
            ),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()

        assert result.rows_seen == 1
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "options"
        assert kwargs["broker"] == "alpaca"
        assert kwargs["contract_id"] == "AAPL250620C00150000"

    def test_alpaca_reconciler_writes_equities_to_ledger(self, fake_ledger, fake_client) -> None:
        """Backward-compat: equity positions still tag domain="equities"."""
        fake_client.get_positions.return_value = [
            _alpaca_position(
                contract_id="AAPL",
                side="buy",
                quantity=10,
                avg_entry_cents=18500,
                domain="equities",
            ),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "equities"

    def test_alpaca_reconciler_falls_back_to_equities_when_domain_missing(
        self, fake_ledger, fake_client
    ) -> None:
        """If a Position lacks a domain (legacy callers), fallback is "equities"."""
        fake_client.get_positions.return_value = [
            _alpaca_position(
                contract_id="AAPL",
                side="buy",
                quantity=10,
                avg_entry_cents=18500,
                domain=None,
            ),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "equities"

    def test_alpaca_reconciler_routes_crypto_to_crypto_domain(
        self, fake_ledger, fake_client
    ) -> None:
        """Crypto positions from Alpaca tag domain="crypto"."""
        fake_client.get_positions.return_value = [
            _alpaca_position(
                contract_id="BTCUSD",
                side="buy",
                quantity=1,
                avg_entry_cents=6_000_000,
                domain="crypto",
            ),
        ]
        rec = AlpacaReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "crypto"
