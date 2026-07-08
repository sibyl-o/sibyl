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
from sibyl.execution.strategy_cost_presets import cost_model_for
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
        # Net-of-cost (Phase-5 W1-A): the sell books 450 * 4 * 100 = 180_000 gross,
        # minus the spy_option preset's per-side debit for the 4-contract fill.
        per_side = cost_model_for("spy_option", price_cents=450).per_side_cost_cents(450)
        assert state.cash_cents == 450 * 4 * 100 - per_side * 4 * 100 == 177_600
        assert state.positions == {"AAPL260814P00290000": -4}


class TestAlpacaUnfilledLimitEnrollment:
    @pytest.mark.asyncio
    async def test_alpaca_unfilled_limit_enrolls_in_fill_tracker(self, tmp_path) -> None:
        """The Alpaca single-leg branch must _track_pending an accepted-but-unfilled
        limit order — otherwise the primary (dx-paper → Alpaca) path never gets a
        terminal trade-log entry and the fill stays invisible to the sleeves."""
        from sibyl.execution.options_proxy import OptionsOrderProxy
        from sibyl.ipc.message import OrderLeg, OrderRequest

        proxy = OptionsOrderProxy(exchange="alpaca", dry_run=False)
        placed = MagicMock()
        placed_status = MagicMock()
        placed_status.name = "ACCEPTED"
        placed.status = placed_status
        placed.exchange_order_id = "alp-o1"
        placed.order_id = "alp-o1"
        placed.price_cents = 0
        placed.quantity = 0
        client = AsyncMock()
        client.place_options_order.return_value = placed
        proxy._client = client

        req = OrderRequest(
            request_id="r-alp-1",
            underlying="AAPL",
            strategy="csp",
            order_type="limit",
            legs=[
                OrderLeg(
                    symbol="AAPL260814P00290000",
                    side="SELL",
                    quantity=1,
                    limit_price_cents=413,
                )
            ],
            created_at="2026-07-04T15:00:00Z",
        )
        resp = await proxy._execute_single(client, req, "2026-07-04T15:00:01Z")

        assert resp.status == "partial"
        assert proxy._fill_tracker is not None
        info = proxy._fill_tracker._pending.get("alp-o1")
        assert info is not None
        assert info["strategy"] == "csp"
        assert info["underlying"] == "AAPL"
        assert info["legs"] == [
            {"symbol": "AAPL260814P00290000", "side": "SELL", "qty": 1, "limit_price_cents": 413}
        ]


class TestPanelReviewFixes:
    @pytest.mark.asyncio
    async def test_lazy_tracker_inherits_proxy_trade_log_path(self, tmp_path) -> None:
        """The lazily-created FillTracker must write to the SAME file _log_trade
        uses — otherwise placement and terminal entries split across files and
        the sleeve never sees the fill (panel review #1201)."""
        from sibyl.execution.options_proxy import OptionsOrderProxy

        proxy = OptionsOrderProxy(exchange="alpaca", dry_run=False)
        proxy._trade_log_path = tmp_path / "custom_trades.jsonl"
        proxy._client = AsyncMock()
        proxy._track_pending("r1", "o1", "csp", underlying="AAPL", legs=[])
        assert proxy._fill_tracker._trade_log_path == tmp_path / "custom_trades.jsonl"

    @pytest.mark.asyncio
    async def test_trade_log_append_happens_before_ledger_update(
        self, mock_client: AsyncMock, mock_bridge: MagicMock, tmp_path
    ) -> None:
        """Once the OrderLedger says 'filled' the order is never re-polled — a
        failed append after that flip would lose the fill forever, so the
        append MUST come first (panel review #1201)."""
        calls: list[str] = []

        class _Ledger:
            def update_status(self, request_id, status):
                calls.append("ledger")

        log_path = tmp_path / "log.jsonl"
        tracker = FillTracker(
            client=mock_client, bridge=mock_bridge, ledger=_Ledger(), trade_log_path=log_path
        )
        import sibyl.execution.fill_tracker as ft_mod

        orig_append = ft_mod.append_trade_log_entry

        def _spy_append(*a, **kw):
            calls.append("append")
            return orig_append(*a, **kw)

        ft_mod.append_trade_log_entry = _spy_append
        try:
            tracker.track_order(
                "r1",
                "o1",
                "csp",
                underlying="AAPL",
                legs=[
                    {
                        "symbol": "AAPL260814P00290000",
                        "side": "sell",
                        "qty": 1,
                        "limit_price_cents": 413,
                    }
                ],
            )
            mock_client.get_order.return_value = _make_order("FILLED", 450, 1)
            await tracker._poll_pending()
        finally:
            ft_mod.append_trade_log_entry = orig_append
        assert calls == ["append", "ledger"]
        assert log_path.exists()

    @pytest.mark.asyncio
    async def test_canceled_terminal_warns_about_uncaptured_partial(
        self, mock_client: AsyncMock, mock_bridge: MagicMock, tmp_path, caplog
    ) -> None:
        import logging as _logging

        log_path = tmp_path / "log.jsonl"
        tracker = FillTracker(client=mock_client, bridge=mock_bridge, trade_log_path=log_path)
        tracker.track_order("r1", "o1", "csp", underlying="AAPL", legs=[])
        mock_client.get_order.return_value = _make_order("CANCELED")
        with caplog.at_level(_logging.WARNING):
            await tracker._poll_pending()
        assert not log_path.exists()
        assert any("realized partial" in r.message for r in caplog.records)
