"""Tests for LiveTrader's multi-venue support (Phase 1 D.3 of futures expansion).

Verifies:

1. Legacy `client=` callers still construct correctly. self._client and
   self._clients both point at the same instance.
2. New `clients=` callers populate the dict and self._client points at
   the primary venue.
3. `primary_venue=` selects which client `self._client` references when
   multiple are passed.
4. Constructor refuses neither-or-both errors with a clear message.
5. live_venues iterates all venues in live mode and is empty in paper mode.
6. ADR-002 production-venue policy walks ALL clients, not just the
   primary — a single forbidden client trips the policy even if it's
   not the primary.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.base import MarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy


def _stubs() -> dict:
    """Common stubs for LiveTrader construction."""
    return dict(
        config=LiveTraderConfig(mode="paper", contract_ids=["TEST"]),
        strategy=MagicMock(spec=TradingStrategy),
        risk_manager=MagicMock(spec=RiskManager),
        executor=MagicMock(spec=TradeExecutor),
        pnl_tracker=MagicMock(spec=PnLTracker),
    )


def _ibkr_client() -> MarketClient:
    """Mock client with class name 'IbkrClient' (passes ADR-002 policy)."""

    class IbkrClient(MarketClient):
        async def place_order(self, *a, **k):
            pass

        async def cancel_order(self, *a, **k):
            pass

        async def get_order(self, *a, **k):
            pass

        async def get_positions(self):
            return []

        async def get_balance_cents(self):
            return 0

        async def get_orderbook(self, *a, **k):
            pass

        async def get_market_data(self, *a, **k):
            pass

        async def get_contract(self, *a, **k):
            pass

        async def get_fills(self, *a, **k):
            return []

        async def cancel_all_orders(self):
            pass

    return IbkrClient()


def _kraken_client() -> MarketClient:
    """Mock with class name 'KrakenClient'."""

    class KrakenClient(MarketClient):
        async def place_order(self, *a, **k):
            pass

        async def cancel_order(self, *a, **k):
            pass

        async def get_order(self, *a, **k):
            pass

        async def get_positions(self):
            return []

        async def get_balance_cents(self):
            return 0

        async def get_orderbook(self, *a, **k):
            pass

        async def get_market_data(self, *a, **k):
            pass

        async def get_contract(self, *a, **k):
            pass

        async def get_fills(self, *a, **k):
            return []

        async def cancel_all_orders(self):
            pass

    return KrakenClient()


# ---------------------------------------------------------------------------
# Legacy single-client construction
# ---------------------------------------------------------------------------


def test_legacy_client_kwarg_populates_dict_under_default_venue() -> None:
    cli = _ibkr_client()
    trader = LiveTrader(client=cli, **_stubs())
    assert trader._client is cli
    assert trader._clients == {"ibkr": cli}
    assert trader._primary_venue == "ibkr"


def test_legacy_client_kwarg_with_explicit_primary_venue_overrides_default() -> None:
    cli = _ibkr_client()
    trader = LiveTrader(client=cli, primary_venue="custom_alias", **_stubs())
    assert trader._client is cli
    assert "custom_alias" in trader._clients


# ---------------------------------------------------------------------------
# New multi-client construction
# ---------------------------------------------------------------------------


def test_clients_kwarg_with_primary_venue_picks_correct_client() -> None:
    ibkr = _ibkr_client()
    kraken = _kraken_client()
    trader = LiveTrader(
        clients={"ibkr": ibkr, "kraken": kraken},
        primary_venue="kraken",
        **_stubs(),
    )
    assert trader._client is kraken
    assert trader._clients == {"ibkr": ibkr, "kraken": kraken}
    assert trader._primary_venue == "kraken"


def test_clients_kwarg_without_primary_defaults_to_first_insertion() -> None:
    ibkr = _ibkr_client()
    kraken = _kraken_client()
    trader = LiveTrader(
        clients={"ibkr": ibkr, "kraken": kraken},
        **_stubs(),
    )
    assert trader._client is ibkr
    assert trader._primary_venue == "ibkr"


# ---------------------------------------------------------------------------
# Validation errors
# ---------------------------------------------------------------------------


def test_neither_client_nor_clients_raises() -> None:
    with pytest.raises(ValueError, match="requires either client="):
        LiveTrader(**_stubs())


def test_unknown_primary_venue_raises() -> None:
    with pytest.raises(ValueError, match="not found in clients keys"):
        LiveTrader(
            clients={"ibkr": _ibkr_client()},
            primary_venue="bybit",
            **_stubs(),
        )


# ---------------------------------------------------------------------------
# live_venues exposes all venues
# ---------------------------------------------------------------------------


def test_live_venues_returns_empty_in_paper_mode() -> None:
    trader = LiveTrader(client=_ibkr_client(), **_stubs())
    assert trader.live_venues == frozenset()


def test_live_venues_returns_all_keys_in_live_mode() -> None:
    stubs = _stubs()
    stubs["config"] = LiveTraderConfig(mode="live", contract_ids=["TEST"])
    trader = LiveTrader(
        clients={"ibkr": _ibkr_client(), "kraken": _kraken_client()},
        **stubs,
    )
    assert trader.live_venues == frozenset({"ibkr", "kraken"})


# ---------------------------------------------------------------------------
# ADR-002 policy walks all clients, not just primary
# ---------------------------------------------------------------------------


def test_adr_002_blocks_kalshi_in_secondary_position() -> None:
    """A forbidden venue ANYWHERE in clients dict trips the policy, even if
    it's not the primary venue. Walking only the primary would let an
    operator sneak a Kalshi client into a multi-venue setup."""

    class KalshiClient(MarketClient):
        # Empty implementations elided for brevity
        async def place_order(self, *a, **k):
            pass

        async def cancel_order(self, *a, **k):
            pass

        async def get_order(self, *a, **k):
            pass

        async def get_positions(self):
            return []

        async def get_balance_cents(self):
            return 0

        async def get_orderbook(self, *a, **k):
            pass

        async def get_market_data(self, *a, **k):
            pass

        async def get_contract(self, *a, **k):
            pass

        async def get_fills(self, *a, **k):
            return []

        async def cancel_all_orders(self):
            pass

    stubs = _stubs()
    stubs["config"] = LiveTraderConfig(mode="live", contract_ids=["TEST"])
    with pytest.raises(RuntimeError, match="ADR-002"):
        LiveTrader(
            clients={"ibkr": _ibkr_client(), "kalshi_secondary": KalshiClient()},
            primary_venue="ibkr",
            **stubs,
        )
