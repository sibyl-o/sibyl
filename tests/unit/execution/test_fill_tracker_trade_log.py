"""FillTracker terminal-fill entries in the options trade log.

FillTracker._poll_pending confirms async (Public.com/Alpaca limit) fills that
OptionsOrderProxy._log_trade never sees — the proxy only logs one entry per
order RESPONSE, and a limit order that places-but-doesn't-fill logs
status="partial", filled_quantity=0. Without a terminal trade-log entry the
fill is invisible to OptionsSleeveLedger.replay (trading/sleeves/options_sleeve.py),
which books cumulative increments per request_id.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.fill_tracker import FillTracker
from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger


@pytest.fixture
def mock_bridge() -> MagicMock:
    bridge = MagicMock()
    bridge.write_order_response = MagicMock()
    return bridge


@pytest.fixture
def mock_client() -> AsyncMock:
    return AsyncMock()


def _make_order(status_name: str = "FILLED", price_cents: int = 450, quantity: int = 4):
    order = MagicMock()
    status = MagicMock()
    status.name = status_name
    order.status = status
    order.price_cents = price_cents
    order.quantity = quantity
    return order


class TestTerminalTradeLogEntry:
    @pytest.mark.asyncio
    async def test_filled_order_appends_terminal_trade_log_entry(
        self, mock_client: AsyncMock, mock_bridge: MagicMock, tmp_path
    ) -> None:
        log_path = tmp_path / "log.jsonl"
        tracker = FillTracker(client=mock_client, bridge=mock_bridge, trade_log_path=log_path)
        legs = [
            {"symbol": "AAPL260814P00290000", "side": "sell", "qty": 4, "limit_price_cents": 413}
        ]
        tracker.track_order("r1", "o1", "csp", underlying="AAPL", legs=legs)
        mock_client.get_order.return_value = _make_order("FILLED", price_cents=450, quantity=4)

        await tracker._poll_pending()

        assert log_path.exists()
        lines = log_path.read_text().strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["status"] == "filled"
        assert entry["filled_quantity"] == 4
        assert entry["fill_price_cents"] == 450
        assert entry["request_id"] == "r1"
        assert entry["strategy"] == "csp"
        assert entry["underlying"] == "AAPL"
        assert entry["order_id"] == "o1"
        assert entry["legs"] == legs

    @pytest.mark.asyncio
    async def test_non_filled_terminal_appends_nothing(
        self, mock_client: AsyncMock, mock_bridge: MagicMock, tmp_path
    ) -> None:
        log_path = tmp_path / "log.jsonl"
        tracker = FillTracker(client=mock_client, bridge=mock_bridge, trade_log_path=log_path)
        tracker.track_order("r1", "o1", "csp", underlying="AAPL", legs=[])
        mock_client.get_order.return_value = _make_order("CANCELED")

        await tracker._poll_pending()

        assert not log_path.exists()

    @pytest.mark.asyncio
    async def test_backward_compatible_track_order_without_underlying_legs(
        self, mock_client: AsyncMock, mock_bridge: MagicMock, tmp_path
    ) -> None:
        """Existing 3-arg call sites (request_id, order_id, strategy) keep working."""
        log_path = tmp_path / "log.jsonl"
        tracker = FillTracker(client=mock_client, bridge=mock_bridge, trade_log_path=log_path)
        tracker.track_order("r1", "o1", "csp")
        mock_client.get_order.return_value = _make_order("FILLED", price_cents=450, quantity=4)

        await tracker._poll_pending()

        entry = json.loads(log_path.read_text().strip().splitlines()[0])
        assert entry["underlying"] == ""
        assert entry["legs"] == []

    @pytest.mark.asyncio
    async def test_sleeve_ledger_books_increment_from_placement_plus_terminal(self) -> None:
        """The real prize: placement ("partial", 0) + terminal ("filled", 4) book
        exactly the 4-contract increment through OptionsSleeveLedger.replay."""
        legs = [
            {"symbol": "AAPL260814P00290000", "side": "sell", "qty": 4, "limit_price_cents": 413}
        ]
        placement_entry = {
            "timestamp": "2026-07-04T15:00:00+00:00",
            "request_id": "r1",
            "strategy": "csp",
            "underlying": "AAPL",
            "legs": legs,
            "status": "partial",
            "fill_price_cents": 413,
            "filled_quantity": 0,
            "order_id": "o1",
            "error": None,
        }
        terminal_entry = {
            "timestamp": "2026-07-04T15:05:00+00:00",
            "request_id": "r1",
            "strategy": "csp",
            "underlying": "AAPL",
            "legs": legs,
            "status": "filled",
            "fill_price_cents": 450,
            "filled_quantity": 4,
            "order_id": "o1",
            "error": None,
        }

        ledger = OptionsSleeveLedger()
        states = ledger.replay([placement_entry, terminal_entry])

        state = states["csp"]
        assert state.cash_cents == 450 * 4 * 100 == 180_000
        assert state.positions == {"AAPL260814P00290000": -4}
