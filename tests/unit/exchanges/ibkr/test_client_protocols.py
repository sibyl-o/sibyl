"""Tests for IBKRClient's FuturesMarketClient + LeveragedMarketClient
Protocol conformance (Phase 1 chunk D.4c).

Verifies:

1. ``isinstance(client, LeveragedMarketClient)`` is True.
2. ``isinstance(client, FuturesMarketClient)`` is True.
3. get_account_summary parses NetLiquidation, AvailableFunds, margin tags
   from the IBKR account summary stream into an AccountSummary dataclass.
4. get_margin_requirements returns family margin × quantity for known
   futures, 0 for unknown / non-futures.
5. set_leverage is a no-op (returns None without raising).
6. get_settlement_price returns None (Phase 1 stub).
7. get_active_contracts returns three contracts (front + 2 back) from
   the registry, or empty list for unknown roots.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.exchanges.ibkr.auth import IBKRAuth
from sibyl.exchanges.ibkr.client import IBKRClient, IBKRClientConfig
from sibyl.markets.base import (
    AccountSummary,
    FuturesMarketClient,
    LeveragedMarketClient,
)
from sibyl.markets.instruments import (
    EquityInstrument,
    Exchange,
    FutureInstrument,
    SettlementType,
)


@pytest.fixture()
def auth() -> IBKRAuth:
    return IBKRAuth(host="127.0.0.1", port=4002, client_id=1, paper=True)


@pytest.fixture()
def client(auth: IBKRAuth) -> IBKRClient:
    return IBKRClient(auth=auth, config=IBKRClientConfig())


def _es_future() -> FutureInstrument:
    return FutureInstrument(
        root="ES",
        contract_month="M26",
        underlying="S&P 500",
        exchange=Exchange.CME,
        expiry_date=date(2026, 6, 19),
        multiplier_cents=50,
        tick_size_cents=25,
        point_value_cents=5000,
        settlement_type=SettlementType.CASH,
    )


# ---------------------------------------------------------------------------
# Protocol conformance — structural typing
# ---------------------------------------------------------------------------


def test_ibkr_client_satisfies_leveraged_protocol(client: IBKRClient) -> None:
    assert isinstance(client, LeveragedMarketClient)


def test_ibkr_client_satisfies_futures_protocol(client: IBKRClient) -> None:
    assert isinstance(client, FuturesMarketClient)


# ---------------------------------------------------------------------------
# get_account_summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_summary_parses_all_tags(client: IBKRClient) -> None:
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib

    mock_ib.accountSummary.return_value = [
        SimpleNamespace(tag="NetLiquidation", currency="USD", value="100000.00"),
        SimpleNamespace(tag="AvailableFunds", currency="USD", value="87000.00"),
        SimpleNamespace(tag="InitMarginReq", currency="USD", value="13000.00"),
        SimpleNamespace(tag="MaintMarginReq", currency="USD", value="11800.00"),
        SimpleNamespace(tag="UnrealizedPnL", currency="USD", value="250.00"),
        SimpleNamespace(tag="RealizedPnL", currency="USD", value="125.00"),
    ]

    summary = await client.get_account_summary()
    assert isinstance(summary, AccountSummary)
    assert summary.total_equity_cents == 10_000_000
    assert summary.available_cents == 8_700_000
    assert summary.initial_margin_used_cents == 1_300_000
    assert summary.maintenance_margin_used_cents == 1_180_000
    assert summary.open_pnl_cents == 25_000
    assert summary.realized_pnl_today_cents == 12_500


@pytest.mark.asyncio
async def test_account_summary_handles_missing_tags(client: IBKRClient) -> None:
    """Tags not in the response default to 0 (common in paper mode)."""
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib
    mock_ib.accountSummary.return_value = [
        SimpleNamespace(tag="NetLiquidation", currency="USD", value="50000.00"),
    ]

    summary = await client.get_account_summary()
    assert summary.total_equity_cents == 5_000_000
    assert summary.initial_margin_used_cents == 0
    assert summary.realized_pnl_today_cents == 0


@pytest.mark.asyncio
async def test_account_summary_handles_garbage_value(client: IBKRClient) -> None:
    """Non-numeric values silently default to 0 — IBKR sometimes emits
    'BASE' or '--' for tags during reconnection."""
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib
    mock_ib.accountSummary.return_value = [
        SimpleNamespace(tag="NetLiquidation", currency="USD", value="not-a-number"),
        SimpleNamespace(tag="AvailableFunds", currency="USD", value="50000.00"),
    ]

    summary = await client.get_account_summary()
    assert summary.total_equity_cents == 0  # garbage parsed as 0
    assert summary.available_cents == 5_000_000


# ---------------------------------------------------------------------------
# get_margin_requirements
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_margin_requirements_for_known_es_future(client: IBKRClient) -> None:
    """Single ES contract: 13_000_00 cents (= $13,000) per configs/futures_margins.json."""
    es = _es_future()
    margin = await client.get_margin_requirements(es, quantity=1)
    assert margin == 1_300_000


@pytest.mark.asyncio
async def test_margin_requirements_scales_with_quantity(client: IBKRClient) -> None:
    es = _es_future()
    margin = await client.get_margin_requirements(es, quantity=3)
    assert margin == 1_300_000 * 3


@pytest.mark.asyncio
async def test_margin_requirements_uses_absolute_quantity(client: IBKRClient) -> None:
    """Margin is symmetric for long/short — quantity sign doesn't matter."""
    es = _es_future()
    margin = await client.get_margin_requirements(es, quantity=-2)
    assert margin == 1_300_000 * 2


@pytest.mark.asyncio
async def test_margin_requirements_zero_for_equity_instrument(client: IBKRClient) -> None:
    spy = EquityInstrument(ticker="SPY", exchange=Exchange.IBKR)
    margin = await client.get_margin_requirements(spy, quantity=100)
    assert margin == 0


# ---------------------------------------------------------------------------
# set_leverage no-op
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_leverage_returns_none(client: IBKRClient) -> None:
    es = _es_future()
    result = await client.set_leverage(es, leverage=5)
    assert result is None


# ---------------------------------------------------------------------------
# get_settlement_price stub
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_settlement_price_for_non_future_returns_none(client: IBKRClient) -> None:
    """Protocol contract: only FutureInstrument inputs return prices."""
    spy = EquityInstrument(ticker="SPY", exchange=Exchange.IBKR, is_etf=True)
    price = await client.get_settlement_price(spy, settlement_date=date(2026, 5, 2))
    assert price is None


@pytest.mark.asyncio
async def test_settlement_price_returns_close_in_cents(client: IBKRClient) -> None:
    """Live path: bar.close is converted from dollars to cents.

    Skipped when ib_async isn't installed (the live path needs to build
    an IBContract object); fallback-path tests exercise degradation
    without the dependency.
    """
    pytest.importorskip("ib_async")
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib

    bar = SimpleNamespace(close=5285.50, date=date(2026, 5, 2))
    mock_ib.reqHistoricalDataAsync = AsyncMock(return_value=[bar])

    es = _es_future()
    price = await client.get_settlement_price(es, settlement_date=date(2026, 5, 2))
    assert price == 528_550  # $5285.50 × 100 cents


@pytest.mark.asyncio
async def test_settlement_price_empty_bars_returns_none(client: IBKRClient) -> None:
    """No bars returned (settlement not yet published) → None."""
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib
    mock_ib.reqHistoricalDataAsync = AsyncMock(return_value=[])

    es = _es_future()
    price = await client.get_settlement_price(es, settlement_date=date(2026, 5, 2))
    assert price is None


@pytest.mark.asyncio
async def test_settlement_price_request_exception_returns_none(
    client: IBKRClient,
) -> None:
    """Network / API error during the historical-data request → None."""
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib
    mock_ib.reqHistoricalDataAsync = AsyncMock(side_effect=RuntimeError("timeout"))

    es = _es_future()
    price = await client.get_settlement_price(es, settlement_date=date(2026, 5, 2))
    assert price is None


# ---------------------------------------------------------------------------
# get_active_contracts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_contracts_uses_live_data_when_available(
    client: IBKRClient,
) -> None:
    """When IBKR's reqContractDetailsAsync returns rows, those are preferred
    over the registry-based fallback.

    Skipped when ib_async isn't installed (live path constructs an
    IBContract for the partial query); fallback-path tests cover the
    no-dependency case.
    """
    pytest.importorskip("ib_async")
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib

    # Simulate two ES contracts returned by IBKR
    detail_jun = SimpleNamespace(
        contract=SimpleNamespace(
            symbol="ES",
            secType="FUT",
            exchange="CME",
            lastTradeDateOrContractMonth="20260619",
        )
    )
    detail_sep = SimpleNamespace(
        contract=SimpleNamespace(
            symbol="ES",
            secType="FUT",
            exchange="CME",
            lastTradeDateOrContractMonth="20260918",
        )
    )
    mock_ib.reqContractDetailsAsync = AsyncMock(return_value=[detail_sep, detail_jun])

    contracts = await client.get_active_contracts("ES")
    # Sorted ascending by expiry_date
    assert len(contracts) == 2
    assert contracts[0].expiry_date == date(2026, 6, 19)
    assert contracts[1].expiry_date == date(2026, 9, 18)
    assert contracts[0].contract_month == "M26"
    assert contracts[1].contract_month == "U26"


@pytest.mark.asyncio
async def test_active_contracts_falls_back_to_registry_on_empty_live(
    client: IBKRClient,
) -> None:
    """Live query returns nothing → fall back to registry's 3-month view."""
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib
    mock_ib.reqContractDetailsAsync = AsyncMock(return_value=[])

    contracts = await client.get_active_contracts("ES")
    # Registry fallback returns front + 2 back months
    assert len(contracts) == 3
    assert all(c.root == "ES" for c in contracts)


@pytest.mark.asyncio
async def test_active_contracts_falls_back_on_exception(client: IBKRClient) -> None:
    client._gateway.ensure_connected = AsyncMock()
    mock_ib = MagicMock()
    client._gateway._ib = mock_ib
    mock_ib.reqContractDetailsAsync = AsyncMock(side_effect=RuntimeError("conn lost"))

    contracts = await client.get_active_contracts("ES")
    assert len(contracts) == 3  # registry fallback


@pytest.mark.asyncio
async def test_active_contracts_empty_for_unknown_root(client: IBKRClient) -> None:
    contracts = await client.get_active_contracts("XYZ")
    assert contracts == []
