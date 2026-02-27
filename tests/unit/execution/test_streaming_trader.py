"""Tests for StreamingTrader — WebSocket streaming wrapper for LiveTrader."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.execution.streaming_trader import StreamingConfig, StreamingTrader

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@dataclass
class _FakeTraderConfig:
    """Minimal stand-in for LiveTraderConfig."""

    poll_interval_seconds: float = 5.0
    contract_ids: list[str] | None = None

    def __post_init__(self) -> None:
        if self.contract_ids is None:
            self.contract_ids = ["KXBTC-26-ABOVE-100K"]


def _make_mock_trader(
    poll_interval: float = 5.0,
    contract_ids: list[str] | None = None,
) -> MagicMock:
    """Create a mock LiveTrader with the attributes StreamingTrader needs."""
    trader = MagicMock()
    trader._config = _FakeTraderConfig(
        poll_interval_seconds=poll_interval,
        contract_ids=contract_ids or ["KXBTC-26-ABOVE-100K"],
    )
    trader.start = AsyncMock()
    trader.run = AsyncMock()
    trader.stop = AsyncMock()
    trader.stats = {
        "cycles": 0,
        "equity_cents": 10000,
        "trade_count": 0,
        "signals_generated": 0,
        "signals_approved": 0,
        "signals_blocked": 0,
        "cycle_signals": [],
    }
    return trader


def _make_mock_ws() -> MagicMock:
    """Create a mock KalshiWebSocket."""
    ws = MagicMock()
    ws.connect = AsyncMock()
    ws.disconnect = AsyncMock()
    ws.subscribe_tickers = AsyncMock()
    ws.subscribe_orderbooks = AsyncMock()
    ws.run_forever = AsyncMock()

    # Callbacks start as None (like the real KalshiWebSocket)
    ws.on_ticker = None
    ws.on_fill = None
    ws.on_disconnect = None
    return ws


def _make_price_history() -> MagicMock:
    """Create a mock PriceHistoryTracker."""
    ph = MagicMock()
    ph.record = MagicMock()
    return ph


# ---------------------------------------------------------------------------
# StreamingConfig tests
# ---------------------------------------------------------------------------


class TestStreamingConfig:
    """Test StreamingConfig defaults."""

    def test_defaults(self) -> None:
        cfg = StreamingConfig()
        assert cfg.enabled is False
        assert cfg.poll_slowdown_factor == 3.0
        assert cfg.max_signals_per_second == 10.0
        assert cfg.subscribe_orderbook is False
        assert cfg.reconnect_delay_seconds == 5.0
        assert cfg.max_reconnect_attempts == 10

    def test_custom_values(self) -> None:
        cfg = StreamingConfig(
            enabled=True,
            poll_slowdown_factor=5.0,
            max_signals_per_second=20.0,
            subscribe_orderbook=True,
            reconnect_delay_seconds=2.0,
            max_reconnect_attempts=3,
        )
        assert cfg.enabled is True
        assert cfg.poll_slowdown_factor == 5.0
        assert cfg.max_signals_per_second == 20.0
        assert cfg.subscribe_orderbook is True
        assert cfg.reconnect_delay_seconds == 2.0
        assert cfg.max_reconnect_attempts == 3


# ---------------------------------------------------------------------------
# StreamingTrader init
# ---------------------------------------------------------------------------


class TestStreamingTraderInit:
    """Test constructor and property access."""

    def test_init_stores_config(self) -> None:
        trader = _make_mock_trader()
        cfg = StreamingConfig(poll_slowdown_factor=4.0)
        st = StreamingTrader(live_trader=trader, config=cfg)

        assert st._config.poll_slowdown_factor == 4.0
        assert st._ws is None
        assert st.ws_connected is False

    def test_init_default_config(self) -> None:
        trader = _make_mock_trader()
        st = StreamingTrader(live_trader=trader)

        assert st._config.poll_slowdown_factor == 3.0

    def test_init_captures_base_poll_interval(self) -> None:
        trader = _make_mock_trader(poll_interval=7.0)
        st = StreamingTrader(live_trader=trader)

        assert st._base_poll_interval == 7.0

    def test_init_without_config_attr(self) -> None:
        """When trader has no _config, fall back to 5.0."""
        trader = MagicMock(spec=[])
        st = StreamingTrader(live_trader=trader)
        assert st._base_poll_interval == 5.0

    def test_ws_connected_property(self) -> None:
        st = StreamingTrader(live_trader=_make_mock_trader())
        assert st.ws_connected is False
        st._ws_connected = True
        assert st.ws_connected is True

    def test_stats_proxy(self) -> None:
        """Stats should include ws_connected and ws_reconnect_count."""
        trader = _make_mock_trader()
        st = StreamingTrader(live_trader=trader)
        stats = st.stats
        assert stats["ws_connected"] is False
        assert stats["ws_reconnect_count"] == 0
        assert "cycles" in stats


# ---------------------------------------------------------------------------
# start / stop lifecycle
# ---------------------------------------------------------------------------


class TestStreamingTraderLifecycle:
    """Test start/stop behavior."""

    @pytest.mark.asyncio
    async def test_start_without_ws(self) -> None:
        """REST-only mode: starts trader but no WS task."""
        trader = _make_mock_trader()
        st = StreamingTrader(live_trader=trader, ws_client=None)

        await st.start()

        trader.start.assert_awaited_once()
        assert st._ws_task is None

    @pytest.mark.asyncio
    async def test_start_with_ws(self) -> None:
        """When ws_client is provided, a background WS task is created."""
        trader = _make_mock_trader()
        ws = _make_mock_ws()
        # Make run_forever raise CancelledError immediately so the task completes
        ws.run_forever = AsyncMock(side_effect=asyncio.CancelledError)
        st = StreamingTrader(live_trader=trader, ws_client=ws)

        await st.start()
        assert st._ws_task is not None

        # Clean up
        st._ws_task.cancel()
        try:
            await st._ws_task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_stop_cancels_ws_task(self) -> None:
        """stop() cancels the WS task and disconnects."""
        trader = _make_mock_trader()
        ws = _make_mock_ws()

        # Create a task that just sleeps forever
        async def _sleep_forever() -> None:
            await asyncio.sleep(999)

        st = StreamingTrader(live_trader=trader, ws_client=ws)
        st._ws_task = asyncio.create_task(_sleep_forever())

        await st.stop()

        ws.disconnect.assert_awaited_once()
        trader.stop.assert_awaited_once()
        assert st._ws_task.cancelled() or st._ws_task.done()

    @pytest.mark.asyncio
    async def test_stop_without_ws(self) -> None:
        """stop() works fine with no WS client."""
        trader = _make_mock_trader()
        st = StreamingTrader(live_trader=trader, ws_client=None)

        await st.stop()

        trader.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_delegates_to_trader(self) -> None:
        """run() calls LiveTrader.run()."""
        trader = _make_mock_trader()
        st = StreamingTrader(live_trader=trader)

        await st.run()

        trader.run.assert_awaited_once()


# ---------------------------------------------------------------------------
# Ticker callback
# ---------------------------------------------------------------------------


class TestTickerCallback:
    """Test _on_ws_ticker price recording and rate limiting."""

    def test_ticker_feeds_price_history(self) -> None:
        """Valid ticker data is recorded in price history."""
        ph = _make_price_history()
        st = StreamingTrader(
            live_trader=_make_mock_trader(),
            price_history=ph,
        )
        # Reset rate limit so the first call goes through
        st._last_signal_time = 0.0

        # Simulate MarketData-like object from KalshiWebSocket
        ticker = SimpleNamespace(
            contract_id="KXBTC-26-ABOVE-100K",
            yes_price=65,
            volume=100,
        )
        st._on_ws_ticker(ticker)

        ph.record.assert_called_once_with(
            contract_id="KXBTC-26-ABOVE-100K",
            price_cents=65,
            volume=100,
        )

    def test_ticker_rate_limited(self) -> None:
        """Rapid tickers within the signal interval are dropped."""
        ph = _make_price_history()
        cfg = StreamingConfig(max_signals_per_second=2.0)
        st = StreamingTrader(
            live_trader=_make_mock_trader(),
            config=cfg,
            price_history=ph,
        )

        ticker = SimpleNamespace(
            contract_id="KXBTC-26-ABOVE-100K",
            yes_price=65,
            volume=100,
        )

        # First call should go through
        st._last_signal_time = 0.0
        st._on_ws_ticker(ticker)
        assert ph.record.call_count == 1

        # Second call immediately after should be rate-limited
        st._on_ws_ticker(ticker)
        assert ph.record.call_count == 1  # Still 1

    def test_ticker_no_price_history(self) -> None:
        """When no price_history is set, ticker is a no-op."""
        st = StreamingTrader(
            live_trader=_make_mock_trader(),
            price_history=None,
        )
        st._last_signal_time = 0.0

        ticker = SimpleNamespace(
            contract_id="KXBTC-26-ABOVE-100K",
            yes_price=65,
            volume=100,
        )
        # Should not raise
        st._on_ws_ticker(ticker)

    def test_ticker_missing_contract_id(self) -> None:
        """Ticker with empty contract_id is ignored."""
        ph = _make_price_history()
        st = StreamingTrader(
            live_trader=_make_mock_trader(),
            price_history=ph,
        )
        st._last_signal_time = 0.0

        ticker = SimpleNamespace(contract_id="", yes_price=65, volume=0)
        st._on_ws_ticker(ticker)
        ph.record.assert_not_called()

    def test_ticker_none_price(self) -> None:
        """Ticker with None yes_price is ignored."""
        ph = _make_price_history()
        st = StreamingTrader(
            live_trader=_make_mock_trader(),
            price_history=ph,
        )
        st._last_signal_time = 0.0

        ticker = SimpleNamespace(
            contract_id="KXBTC-26-ABOVE-100K",
            yes_price=None,
            volume=0,
        )
        st._on_ws_ticker(ticker)
        ph.record.assert_not_called()


# ---------------------------------------------------------------------------
# Poll interval management
# ---------------------------------------------------------------------------


class TestPollIntervalManagement:
    """Test extending and restoring the poll interval."""

    def test_extend_poll_interval(self) -> None:
        """When WS connects, poll interval is multiplied by slowdown factor."""
        trader = _make_mock_trader(poll_interval=5.0)
        cfg = StreamingConfig(poll_slowdown_factor=3.0)
        st = StreamingTrader(live_trader=trader, config=cfg)

        st._extend_poll_interval()

        assert trader._config.poll_interval_seconds == 15.0

    def test_restore_poll_interval(self) -> None:
        """On disconnect, poll interval returns to original."""
        trader = _make_mock_trader(poll_interval=5.0)
        cfg = StreamingConfig(poll_slowdown_factor=3.0)
        st = StreamingTrader(live_trader=trader, config=cfg)

        st._extend_poll_interval()
        assert trader._config.poll_interval_seconds == 15.0

        st._restore_poll_interval()
        assert trader._config.poll_interval_seconds == 5.0

    def test_disconnect_callback_restores_interval(self) -> None:
        """_on_ws_disconnect resets connected flag and restores poll."""
        trader = _make_mock_trader(poll_interval=5.0)
        cfg = StreamingConfig(poll_slowdown_factor=3.0)
        st = StreamingTrader(live_trader=trader, config=cfg)

        st._ws_connected = True
        st._extend_poll_interval()
        assert trader._config.poll_interval_seconds == 15.0

        st._on_ws_disconnect()

        assert st._ws_connected is False
        assert trader._config.poll_interval_seconds == 5.0


# ---------------------------------------------------------------------------
# Reconnect logic
# ---------------------------------------------------------------------------


class TestReconnectLogic:
    """Test exponential backoff reconnection."""

    @pytest.mark.asyncio
    async def test_reconnect_exponential_backoff(self) -> None:
        """Reconnect delays grow exponentially."""
        trader = _make_mock_trader()
        ws = _make_mock_ws()
        cfg = StreamingConfig(
            reconnect_delay_seconds=1.0,
            max_reconnect_attempts=3,
            ws_reboot_interval_seconds=0,
        )
        st = StreamingTrader(live_trader=trader, ws_client=ws, config=cfg)

        # Track reconnect delays
        sleep_calls: list[float] = []

        # Make connect fail each time, run_forever never called
        connect_count = 0

        async def _fail_connect() -> None:
            nonlocal connect_count
            connect_count += 1
            raise ConnectionError("test connection failure")

        ws.connect = AsyncMock(side_effect=_fail_connect)

        async def _mock_sleep(delay: float) -> None:
            sleep_calls.append(delay)

        with patch("sibyl.execution.streaming_trader.asyncio.sleep", side_effect=_mock_sleep):
            await st._ws_loop()

        # Should have tried max_reconnect_attempts reconnects
        assert st._reconnect_count > cfg.max_reconnect_attempts
        # Delays should increase: 1.0, 2.0, 4.0 (exponential)
        assert len(sleep_calls) == 3
        assert sleep_calls[0] == pytest.approx(1.0)
        assert sleep_calls[1] == pytest.approx(2.0)
        assert sleep_calls[2] == pytest.approx(4.0)

    @pytest.mark.asyncio
    async def test_max_reconnect_attempts(self) -> None:
        """After max attempts, the loop exits and stays in REST mode."""
        trader = _make_mock_trader()
        ws = _make_mock_ws()
        cfg = StreamingConfig(
            reconnect_delay_seconds=0.01,
            max_reconnect_attempts=2,
            ws_reboot_interval_seconds=0,
        )
        st = StreamingTrader(live_trader=trader, ws_client=ws, config=cfg)

        ws.connect = AsyncMock(side_effect=ConnectionError("fail"))

        await st._ws_loop()

        assert st._reconnect_count > cfg.max_reconnect_attempts
        assert st._ws_connected is False

    @pytest.mark.asyncio
    async def test_successful_reconnect_resets_count(self) -> None:
        """A successful connection resets the reconnect counter."""
        trader = _make_mock_trader()
        ws = _make_mock_ws()
        cfg = StreamingConfig(reconnect_delay_seconds=0.01)
        st = StreamingTrader(live_trader=trader, ws_client=ws, config=cfg)

        call_count = 0

        async def _connect_then_fail() -> None:
            nonlocal call_count
            call_count += 1

        ws.connect = AsyncMock(side_effect=_connect_then_fail)
        # run_forever succeeds once then raises CancelledError
        ws.run_forever = AsyncMock(side_effect=asyncio.CancelledError)

        await st._ws_loop()

        # After successful connect, reconnect_count was reset to 0
        # then CancelledError breaks the loop
        assert call_count == 1


# ---------------------------------------------------------------------------
# REST-only mode
# ---------------------------------------------------------------------------


class TestRestOnlyMode:
    """Test operation without a WebSocket client."""

    @pytest.mark.asyncio
    async def test_rest_only_full_lifecycle(self) -> None:
        """Full start/run/stop cycle works without WS."""
        trader = _make_mock_trader()
        st = StreamingTrader(live_trader=trader, ws_client=None)

        await st.start()
        assert st._ws_task is None
        assert st.ws_connected is False

        await st.run()
        trader.run.assert_awaited_once()

        await st.stop()
        trader.stop.assert_awaited_once()


# ---------------------------------------------------------------------------
# Schema integration
# ---------------------------------------------------------------------------


class TestSchemaIntegration:
    """Test that StreamingConfig is present in SibylConfig."""

    def test_sibyl_config_has_streaming(self) -> None:
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        assert hasattr(cfg, "streaming")
        assert cfg.streaming.enabled is False
        assert cfg.streaming.poll_slowdown_factor == 3.0

    def test_schema_streaming_config_defaults(self) -> None:
        from sibyl.config.schema import StreamingConfig as SchemaStreamingConfig

        cfg = SchemaStreamingConfig()
        assert cfg.enabled is False
        assert cfg.poll_slowdown_factor == 3.0
        assert cfg.max_signals_per_second == 10.0
        assert cfg.subscribe_orderbook is False
        assert cfg.reconnect_delay_seconds == 5.0
        assert cfg.max_reconnect_attempts == 10
