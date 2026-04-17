"""Tests for FillTracker - async fill monitoring for Public.com/Alpaca orders.

Polls pending orders until they reach terminal state (FILLED, CANCELLED, etc).
Writes fill responses to IPC for OCaml strategies.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.fill_tracker import FillTracker


@pytest.fixture
def mock_bridge() -> MagicMock:
    """Mock DXBridge that records write_order_response calls."""
    bridge = MagicMock()
    bridge.write_order_response = MagicMock()
    return bridge


@pytest.fixture
def mock_client() -> AsyncMock:
    """Mock exchange client."""
    return AsyncMock()


@pytest.fixture
def tracker(mock_client: AsyncMock, mock_bridge: MagicMock) -> FillTracker:
    return FillTracker(
        client=mock_client,
        bridge=mock_bridge,
        poll_interval=0.01,
        max_pending_age_seconds=60.0,
    )


def _make_order(
    order_id: str = "order-123",
    status_name: str = "FILLED",
    price_cents: int = 5000,
    quantity: int = 10,
) -> MagicMock:
    """Create a mock order with the given status."""
    order = MagicMock()
    status = MagicMock()
    status.name = status_name
    order.status = status
    order.price_cents = price_cents
    order.quantity = quantity
    return order


class TestInit:
    def test_starts_empty(self, tracker: FillTracker) -> None:
        assert tracker.pending_count == 0
        assert tracker.fills_confirmed_count == 0

    def test_default_bridge_created_if_none(self, mock_client: AsyncMock) -> None:
        """Creates a default bridge if not provided (integration-friendly)."""
        t = FillTracker(client=mock_client)
        assert t._bridge is not None


class TestTrackOrder:
    def test_adds_to_pending(self, tracker: FillTracker) -> None:
        tracker.track_order("req-001", "order-123", strategy="vrp_harvest")
        assert tracker.pending_count == 1
        assert "order-123" in tracker._pending

    def test_stores_metadata(self, tracker: FillTracker) -> None:
        tracker.track_order("req-001", "order-123", strategy="iron_condor")
        info = tracker._pending["order-123"]
        assert info["request_id"] == "req-001"
        assert info["order_id"] == "order-123"
        assert info["strategy"] == "iron_condor"
        assert "submitted_at" in info

    def test_multiple_orders(self, tracker: FillTracker) -> None:
        tracker.track_order("req-001", "order-1")
        tracker.track_order("req-002", "order-2")
        tracker.track_order("req-003", "order-3")
        assert tracker.pending_count == 3


class TestPollPending:
    @pytest.mark.asyncio
    async def test_fill_writes_ipc_response(
        self, tracker: FillTracker, mock_client: AsyncMock, mock_bridge: MagicMock
    ) -> None:
        """FILLED order → bridge receives OrderResponse."""
        tracker.track_order("req-001", "order-123", "vrp")
        mock_client.get_order.return_value = _make_order(
            "order-123", "FILLED", price_cents=5000, quantity=10
        )

        await tracker._poll_pending()

        # Response written to IPC
        assert mock_bridge.write_order_response.called
        resp = mock_bridge.write_order_response.call_args[0][0]
        assert resp.request_id == "req-001"
        assert resp.status == "filled"
        assert resp.order_id == "order-123"
        assert resp.fill_price_cents == 5000
        assert resp.filled_quantity == 10

    @pytest.mark.asyncio
    async def test_fill_removes_from_pending(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        """After FILL, order is no longer polled."""
        tracker.track_order("req-001", "order-123")
        mock_client.get_order.return_value = _make_order("order-123", "FILLED")

        await tracker._poll_pending()

        assert tracker.pending_count == 0
        assert tracker.fills_confirmed_count == 1

    @pytest.mark.asyncio
    async def test_pending_order_stays(
        self, tracker: FillTracker, mock_client: AsyncMock, mock_bridge: MagicMock
    ) -> None:
        """Non-terminal status keeps order in pending pool."""
        tracker.track_order("req-001", "order-123")
        mock_client.get_order.return_value = _make_order("order-123", "PENDING")

        await tracker._poll_pending()

        assert tracker.pending_count == 1
        assert tracker.fills_confirmed_count == 0
        assert not mock_bridge.write_order_response.called

    @pytest.mark.asyncio
    async def test_cancelled_removes_from_pending(
        self, tracker: FillTracker, mock_client: AsyncMock, mock_bridge: MagicMock
    ) -> None:
        """CANCELLED = terminal but no fill response."""
        tracker.track_order("req-001", "order-123")
        mock_client.get_order.return_value = _make_order("order-123", "CANCELLED")

        await tracker._poll_pending()

        assert tracker.pending_count == 0
        assert tracker.fills_confirmed_count == 0
        # Non-FILLED terminal status doesn't write IPC response
        assert not mock_bridge.write_order_response.called

    @pytest.mark.asyncio
    async def test_rejected_removes_from_pending(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        tracker.track_order("req-001", "order-123")
        mock_client.get_order.return_value = _make_order("order-123", "REJECTED")

        await tracker._poll_pending()
        assert tracker.pending_count == 0
        assert tracker.fills_confirmed_count == 0

    @pytest.mark.asyncio
    async def test_canceled_alternate_spelling(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        """Handles both CANCELLED and CANCELED (some brokers use the other spelling)."""
        tracker.track_order("req-001", "order-123")
        mock_client.get_order.return_value = _make_order("order-123", "CANCELED")

        await tracker._poll_pending()
        assert tracker.pending_count == 0

    @pytest.mark.asyncio
    async def test_exception_keeps_order_pending(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        """API exception on get_order doesn't lose the order."""
        tracker.track_order("req-001", "order-123")
        mock_client.get_order.side_effect = RuntimeError("API timeout")

        await tracker._poll_pending()

        # Order still pending — we'll retry next cycle
        assert tracker.pending_count == 1

    @pytest.mark.asyncio
    async def test_multiple_orders_polled(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        """Each pending order is polled individually."""
        tracker.track_order("req-001", "order-1")
        tracker.track_order("req-002", "order-2")
        tracker.track_order("req-003", "order-3")

        async def mock_get_order(order_id: str):
            statuses = {"order-1": "FILLED", "order-2": "PENDING", "order-3": "FILLED"}
            return _make_order(order_id, statuses[order_id])

        mock_client.get_order.side_effect = mock_get_order

        await tracker._poll_pending()

        assert tracker.pending_count == 1  # only order-2 pending
        assert tracker.fills_confirmed_count == 2
        assert "order-2" in tracker._pending


class TestStaleExpiry:
    @pytest.mark.asyncio
    async def test_stale_order_expired(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        """Orders older than max_age are dropped even if still pending."""
        tracker.track_order("req-001", "order-123")
        # Manually age the order past max_pending_age_seconds (60s)
        tracker._pending["order-123"]["submitted_at"] = datetime.now(UTC) - timedelta(
            seconds=120
        )
        mock_client.get_order.return_value = _make_order("order-123", "PENDING")

        await tracker._poll_pending()

        assert tracker.pending_count == 0
        assert tracker.fills_confirmed_count == 0  # no fill, just expired

    @pytest.mark.asyncio
    async def test_fresh_order_not_expired(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        """Recent orders stay in pool even if still pending."""
        tracker.track_order("req-001", "order-123")
        mock_client.get_order.return_value = _make_order("order-123", "PENDING")

        await tracker._poll_pending()

        assert tracker.pending_count == 1


class TestNoClient:
    @pytest.mark.asyncio
    async def test_poll_without_client_is_noop(self, mock_bridge: MagicMock) -> None:
        """If no client configured, polling silently does nothing."""
        tracker = FillTracker(client=None, bridge=mock_bridge)
        tracker.track_order("req-001", "order-123")
        await tracker._poll_pending()
        # No exception, order still tracked
        assert tracker.pending_count == 1

    @pytest.mark.asyncio
    async def test_reconcile_without_client_returns_error(self) -> None:
        tracker = FillTracker(client=None)
        result = await tracker.reconcile()
        assert "error" in result


class TestReconcile:
    @pytest.mark.asyncio
    async def test_returns_exchange_positions(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        pos1 = MagicMock()
        pos1.contract_id = "AAPL"
        pos2 = MagicMock()
        pos2.contract_id = "NVDA"
        mock_client.get_positions.return_value = [pos1, pos2]

        result = await tracker.reconcile()

        assert result["exchange_positions"] == 2
        assert "AAPL" in result["exchange_symbols"]
        assert "NVDA" in result["exchange_symbols"]

    @pytest.mark.asyncio
    async def test_exception_returns_error(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        mock_client.get_positions.side_effect = RuntimeError("API down")
        result = await tracker.reconcile()
        assert "error" in result
        assert "API down" in result["error"]

    @pytest.mark.asyncio
    async def test_includes_pending_and_confirmed_counts(
        self, tracker: FillTracker, mock_client: AsyncMock
    ) -> None:
        tracker.track_order("req-001", "order-1")
        tracker.track_order("req-002", "order-2")
        tracker._fills_confirmed = 5
        mock_client.get_positions.return_value = []

        result = await tracker.reconcile()
        assert result["pending_orders"] == 2
        assert result["fills_confirmed"] == 5


class TestStop:
    def test_stop_flag(self, tracker: FillTracker) -> None:
        tracker._running = True
        tracker.stop()
        assert tracker._running is False
