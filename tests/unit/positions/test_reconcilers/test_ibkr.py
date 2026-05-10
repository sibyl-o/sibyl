"""Tests for IbkrReconciler — pulls live IBKR positions into the ledger.

Mirrors test_alpaca.py and adds:
* Domain-tag cases for STK / OPT(equity) / OPT(ForecastEx) / FUT,
  asserting the Position.domain (set by parse_position_data G2 from
  sec_type+exchange) flows through to PositionsLedger.upsert().
* Multiplier=100 case for an OPT (Stream 5 G7 fix) — basis_cents must
  scale with multiplier so options P&L isn't 100x understated.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.positions.reconcilers.ibkr import IbkrReconciler


def _ibkr_position(
    *,
    contract_id: str = "AAPL",
    side: str = "buy",
    quantity: int = 10,
    avg_entry_cents: int = 18500,
    domain: str = "equities",
    multiplier: int = 1,
    asset_class: str = "us_equity",
):
    """Build a duck-typed object resembling sibyl.markets.base.Position
    after parse_position_data has tagged it.
    """
    p = MagicMock()
    p.contract_id = contract_id
    s = MagicMock()
    s.value = side
    p.side = s
    p.quantity = quantity
    p.avg_entry_cents = avg_entry_cents
    p.domain = domain
    p.multiplier = multiplier
    # asset_class may or may not exist on Position depending on Stream-2
    # PR-18 merge state; the reconciler reads it via getattr with a
    # default, so always set it on the mock.
    p.asset_class = asset_class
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
    def test_writes_each_ibkr_position(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _ibkr_position(contract_id="AAPL", quantity=10, avg_entry_cents=18500),
            _ibkr_position(contract_id="MSFT", quantity=5, avg_entry_cents=42000),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()

        assert result.rows_seen == 2
        assert result.rows_updated == 2
        assert result.errors == []
        assert result.ok is True
        assert fake_ledger.upsert.call_count == 2
        assert fake_ledger.apply_broker_truth.call_count == 2

    def test_basis_is_qty_times_avg_entry_for_equity(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _ibkr_position(contract_id="AAPL", quantity=10, avg_entry_cents=18500, multiplier=1),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        # multiplier=1 for equity — basis = qty * avg
        assert kwargs["local_basis_cents"] == 10 * 18500
        assert kwargs["broker"] == "ibkr"
        assert kwargs["account"] == "live:ibkr"
        assert kwargs["side"] == "BUY"

    def test_short_side_translates_to_sell(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _ibkr_position(contract_id="TSLA", side="sell", quantity=3),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        assert fake_ledger.upsert.call_args.kwargs["side"] == "SELL"

    def test_custom_account_label_propagates(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _ibkr_position(contract_id="AAPL", quantity=1, avg_entry_cents=18500),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger, account="paper:ibkr")
        rec.reconcile()
        assert fake_ledger.upsert.call_args.kwargs["account"] == "paper:ibkr"


# ── domain tagging (G2) ───────────────────────────────────────────────


class TestDomainTagging:
    """Ensures the domain set by parse_position_data flows through."""

    def test_stk_position_writes_equities_domain(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _ibkr_position(
                contract_id="AAPL",
                domain="equities",
                asset_class="us_equity",
            ),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "equities"
        assert kwargs["extras"]["asset_class"] == "us_equity"

    def test_opt_equity_position_writes_equities_domain(self, fake_ledger, fake_client) -> None:
        # An OPT on a non-FORECASTX exchange (e.g. CBOE) maps to equities/us_option.
        fake_client.get_positions.return_value = [
            _ibkr_position(
                contract_id="AAPL_240517C00190000",
                domain="equities",
                asset_class="us_option",
                multiplier=100,
                quantity=2,
                avg_entry_cents=350,
            ),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "equities"
        assert kwargs["extras"]["asset_class"] == "us_option"

    def test_opt_forecastex_position_writes_economics_domain(
        self, fake_ledger, fake_client
    ) -> None:
        # ForecastEx OPT on FORECASTX -> economics / prediction_market.
        fake_client.get_positions.return_value = [
            _ibkr_position(
                contract_id="FED-RATE-CUT-MAY",
                domain="economics",
                asset_class="prediction_market",
                multiplier=1,
                quantity=10,
                avg_entry_cents=65,
            ),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "economics"
        assert kwargs["extras"]["asset_class"] == "prediction_market"

    def test_fut_position_writes_crypto_domain(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _ibkr_position(
                contract_id="MBT-202506",
                domain="crypto",
                asset_class="crypto_futures",
                multiplier=10,  # micro BTC: 0.1 BTC × $100/BTC-cent = 10
                quantity=1,
                avg_entry_cents=6_500_000,
            ),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["domain"] == "crypto"
        assert kwargs["extras"]["asset_class"] == "crypto_futures"

    def test_empty_domain_falls_back_to_equities(self, fake_ledger, fake_client) -> None:
        # If the position arrives with domain="" (e.g. parse_position_data
        # called with sec_type=""), the reconciler defaults to 'equities'
        # so the ledger never gets an empty-domain row.
        fake_client.get_positions.return_value = [
            _ibkr_position(contract_id="UNKNOWN", domain=""),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        assert fake_ledger.upsert.call_args.kwargs["domain"] == "equities"


# ── multiplier-aware basis (G7) ───────────────────────────────────────


class TestMultiplierAwareBasis:
    """Ensures basis_cents scales with the contract multiplier (G7 fix)."""

    def test_option_basis_scales_by_100(self, fake_ledger, fake_client) -> None:
        # 2 contracts of a $3.50 option = 2 * 350¢ * 100 = $700 cash basis.
        # Without the multiplier scaling, basis would be 700¢ ($7) — 100x off.
        fake_client.get_positions.return_value = [
            _ibkr_position(
                contract_id="AAPL_240517C00190000",
                quantity=2,
                avg_entry_cents=350,
                multiplier=100,
                domain="equities",
                asset_class="us_option",
            ),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["local_basis_cents"] == 2 * 350 * 100
        assert kwargs["extras"]["multiplier"] == 100

    def test_forecastex_basis_uses_multiplier_1(self, fake_ledger, fake_client) -> None:
        # ForecastEx prices in cents already (via _forecastex_to_cents),
        # multiplier stays 1 — basis is qty * cents.
        fake_client.get_positions.return_value = [
            _ibkr_position(
                contract_id="FED-RATE",
                quantity=10,
                avg_entry_cents=65,
                multiplier=1,
                domain="economics",
            ),
        ]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        kwargs = fake_ledger.upsert.call_args.kwargs
        assert kwargs["local_basis_cents"] == 10 * 65 * 1


# ── reconcile failure paths ───────────────────────────────────────────


class TestReconcileErrors:
    def test_client_init_failure_does_not_raise(self, fake_ledger) -> None:
        rec = IbkrReconciler(ledger=fake_ledger)

        def boom() -> None:
            raise RuntimeError("ib_async not installed")

        rec._get_client = boom  # type: ignore[assignment]
        result = rec.reconcile()
        assert result.ok is False
        assert any("ibkr client init failed" in e for e in result.errors)
        assert fake_ledger.upsert.call_count == 0

    def test_get_positions_failure_does_not_raise(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.side_effect = RuntimeError("gateway down")
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert result.ok is False
        assert any("ibkr get_positions failed" in e for e in result.errors)

    def test_per_row_exception_isolates(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _ibkr_position(contract_id="AAPL"),
            _ibkr_position(contract_id="MSFT"),
        ]
        fake_ledger.upsert.side_effect = [RuntimeError("db down"), 0]
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert len(result.errors) == 1
        assert "AAPL" in result.errors[0]
        # Second row processed.
        assert fake_ledger.upsert.call_count == 2

    def test_empty_position_list_clean_run(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = []
        rec = IbkrReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert result.rows_seen == 0
        assert result.rows_updated == 0
        assert result.ok is True


# ── name + registration sanity ────────────────────────────────────────


class TestRegistration:
    def test_reconciler_name_is_ibkr(self) -> None:
        assert IbkrReconciler.name == "ibkr"

    def test_exported_from_package(self) -> None:
        from sibyl.positions.reconcilers import IbkrReconciler as _R

        assert _R is IbkrReconciler
