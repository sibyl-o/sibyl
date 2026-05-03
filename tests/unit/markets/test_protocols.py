"""Tests for the MarketClient capability Protocols (Phase 1 chunk D.4a).

Verifies:

1. AccountSummary and FundingRate are immutable, carry the documented fields.
2. ``isinstance(client, LeveragedMarketClient)`` returns True only when the
   client implements all three required methods.
3. ``isinstance(client, FuturesMarketClient)`` requires the LeveragedMarketClient
   surface PLUS futures-specific methods.
4. Existing prediction-market / equity clients (Kalshi-shaped, Alpaca-shaped)
   do NOT satisfy any of the new Protocols — backwards-compat invariant.
5. A class implementing FuturesMarketClient also satisfies LeveragedMarketClient
   (capability composition).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sibyl.markets.base import (
    AccountSummary,
    FundingRate,
    FuturesMarketClient,
    LeveragedMarketClient,
    PerpetualMarketClient,
)


# ---------------------------------------------------------------------------
# Dataclass shapes
# ---------------------------------------------------------------------------


def test_account_summary_immutable() -> None:
    summary = AccountSummary(
        total_equity_cents=10_000_000,
        available_cents=8_700_000,
        initial_margin_used_cents=1_300_000,
        maintenance_margin_used_cents=1_180_000,
        open_pnl_cents=25_000,
        realized_pnl_today_cents=12_500,
    )
    try:
        summary.total_equity_cents = 0  # type: ignore[misc]
        assert False, "Should have raised"
    except AttributeError:
        pass


def test_funding_rate_immutable() -> None:
    fr = FundingRate(
        instrument_id="perp:bybit:BTCUSDT",
        rate=0.0001,
        interval_seconds=28_800,
        next_funding_at=datetime.now(UTC) + timedelta(hours=8),
    )
    try:
        fr.rate = 0.0002  # type: ignore[misc]
        assert False, "Should have raised"
    except AttributeError:
        pass


# ---------------------------------------------------------------------------
# Conformance — futures-shaped client
# ---------------------------------------------------------------------------


class _FuturesShapedClient:
    """Minimal class implementing the FuturesMarketClient surface (sync stubs
    suffice for isinstance() — Protocol checks structure, not async-ness)."""

    async def get_account_summary(self) -> AccountSummary:  # noqa: D401
        return AccountSummary(0, 0, 0, 0, 0, 0)

    async def get_margin_requirements(self, instrument, quantity: int) -> int:
        return 0

    async def set_leverage(self, instrument, leverage: int) -> None:
        return None

    async def get_settlement_price(self, instrument, settlement_date: date):
        return None

    async def get_active_contracts(self, root: str):
        return []


def test_futures_shaped_client_satisfies_futures_protocol() -> None:
    cli = _FuturesShapedClient()
    assert isinstance(cli, FuturesMarketClient)


def test_futures_shaped_client_also_satisfies_leveraged_protocol() -> None:
    """FuturesMarketClient extends LeveragedMarketClient, so a futures-capable
    client is implicitly leverage-capable."""
    cli = _FuturesShapedClient()
    assert isinstance(cli, LeveragedMarketClient)


# ---------------------------------------------------------------------------
# Conformance — perp-shaped client
# ---------------------------------------------------------------------------


class _PerpShapedClient:
    async def get_account_summary(self) -> AccountSummary:
        return AccountSummary(0, 0, 0, 0, 0, 0)

    async def get_margin_requirements(self, instrument, quantity: int) -> int:
        return 0

    async def set_leverage(self, instrument, leverage: int) -> None:
        return None

    async def get_funding_rate(self, instrument) -> FundingRate:
        return FundingRate("perp:bybit:BTCUSDT", 0.0, 28_800, datetime.now(UTC))

    async def get_funding_history(self, instrument, lookback_hours: int = 168):
        return []


def test_perp_shaped_client_satisfies_perp_protocol() -> None:
    cli = _PerpShapedClient()
    assert isinstance(cli, PerpetualMarketClient)


def test_perp_shaped_client_does_not_satisfy_futures_protocol() -> None:
    """Perp clients lack get_settlement_price + get_active_contracts."""
    cli = _PerpShapedClient()
    assert not isinstance(cli, FuturesMarketClient)


# ---------------------------------------------------------------------------
# Backwards-compat: existing non-futures clients fail conformance
# ---------------------------------------------------------------------------


class _KalshiShapedClient:
    """Mimics the surface of an existing prediction-market client. None of
    the new Protocols' methods are present."""

    async def place_order(self, order):
        pass

    async def cancel_order(self, order_id: str):
        pass

    async def get_positions(self):
        return []

    async def get_balance_cents(self) -> int:
        return 0


def test_kalshi_shaped_client_does_not_satisfy_leveraged_protocol() -> None:
    cli = _KalshiShapedClient()
    assert not isinstance(cli, LeveragedMarketClient)


def test_kalshi_shaped_client_does_not_satisfy_futures_protocol() -> None:
    cli = _KalshiShapedClient()
    assert not isinstance(cli, FuturesMarketClient)


def test_kalshi_shaped_client_does_not_satisfy_perp_protocol() -> None:
    cli = _KalshiShapedClient()
    assert not isinstance(cli, PerpetualMarketClient)


# ---------------------------------------------------------------------------
# Partial conformance — leveraged-only client (no futures, no perp)
# ---------------------------------------------------------------------------


class _LeveragedOnlyClient:
    """Implements just the LeveragedMarketClient surface — e.g. an equity-margin
    broker that doesn't trade futures or perps."""

    async def get_account_summary(self):
        return AccountSummary(0, 0, 0, 0, 0, 0)

    async def get_margin_requirements(self, instrument, quantity: int) -> int:
        return 0

    async def set_leverage(self, instrument, leverage: int) -> None:
        return None


def test_leveraged_only_client_satisfies_leveraged_protocol() -> None:
    cli = _LeveragedOnlyClient()
    assert isinstance(cli, LeveragedMarketClient)


def test_leveraged_only_client_does_not_satisfy_futures_protocol() -> None:
    cli = _LeveragedOnlyClient()
    assert not isinstance(cli, FuturesMarketClient)


def test_leveraged_only_client_does_not_satisfy_perp_protocol() -> None:
    cli = _LeveragedOnlyClient()
    assert not isinstance(cli, PerpetualMarketClient)
