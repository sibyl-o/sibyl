"""Tests for the reconciler-less multi-venue reconciliation fallback (AD-14 / D11).

When ``LiveTrader`` is constructed without a ``Reconciler``, the periodic
``_reconciliation_loop`` falls back to a basic position/balance probe. Per D11
(PR #585) that fallback iterates *every* venue in ``self._clients`` — not just
the primary — wrapping each venue query in its own ``try/except`` and
aggregating ``positions`` + ``balance`` across the whole book. This matters for
ADR-003 Phase-1 multi-venue setups (ibkr+kraken): polling only the primary made
secondary-venue drift invisible on this path.

These tests pin that behaviour:

1. Single-venue traders still probe their one venue (no regression).
2. Multi-venue traders probe ALL venues, not just the primary.
3. A failing venue is isolated — the sweep still queries the healthy ones.
4. A balance-query failure is isolated the same way a positions failure is.
5. Totals are aggregated across venues (asserted via the summary log line).

The loop is driven until it emits its per-sweep ``Reconciliation: ...`` summary
line, which is the deterministic "a full sweep completed" barrier — every venue
has been iterated and every successful venue accumulated — rather than racing a
fixed wall-clock sleep window on a loaded CI runner.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock

from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.base import MarketClient, Position, Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy

_RECON_LOGGER = "sibyl.execution.live_trader"


def _position(contract_id: str = "TEST", quantity: int = 1) -> Position:
    return Position(
        contract_id=contract_id,
        side=Side.YES,
        quantity=quantity,
        avg_entry_cents=50,
    )


def _venue_client(
    *,
    positions: list[Position] | None = None,
    balance_cents: int = 0,
    positions_exc: Exception | None = None,
    balance_exc: Exception | None = None,
) -> MarketClient:
    """An ``AsyncMock`` MarketClient whose probe methods are wired for the test."""
    cli = AsyncMock(spec=MarketClient)
    if positions_exc is not None:
        cli.get_positions = AsyncMock(side_effect=positions_exc)
    else:
        cli.get_positions = AsyncMock(return_value=positions or [])
    if balance_exc is not None:
        cli.get_balance_cents = AsyncMock(side_effect=balance_exc)
    else:
        cli.get_balance_cents = AsyncMock(return_value=balance_cents)
    return cli


def _make_trader(clients: dict[str, MarketClient]) -> LiveTrader:
    """Construct a LiveTrader with mocked deps and no reconciler (paper mode)."""
    config = LiveTraderConfig(
        mode="paper",
        contract_ids=["TEST"],
        poll_interval_seconds=0.01,
    )
    return LiveTrader(
        config=config,
        clients=clients,
        primary_venue=next(iter(clients)),
        strategy=MagicMock(spec=TradingStrategy),
        risk_manager=MagicMock(spec=RiskManager),
        executor=MagicMock(spec=TradeExecutor),
        pnl_tracker=MagicMock(spec=PnLTracker),
    )


async def _drive_until_summary(trader: LiveTrader, *, timeout: float = 2.0) -> str:
    """Run ``_reconciliation_loop`` until it logs one per-sweep summary line.

    Returns that ``Reconciliation: ...`` message so callers can assert on the
    aggregated totals. A captured summary guarantees a *complete* sweep ran, so
    per-venue call assertions can't race a half-finished iteration.
    """
    interval = 0.005
    trader._running = True
    trader._config.reconciliation_interval_seconds = interval

    summaries: list[str] = []
    done = asyncio.Event()

    class _SummaryCapture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            msg = record.getMessage()
            if msg.startswith("Reconciliation:"):
                summaries.append(msg)
                done.set()

    rec_logger = logging.getLogger(_RECON_LOGGER)
    handler = _SummaryCapture()
    prev_level = rec_logger.level
    rec_logger.addHandler(handler)
    rec_logger.setLevel(logging.INFO)

    task = asyncio.create_task(trader._reconciliation_loop())
    try:
        await asyncio.wait_for(done.wait(), timeout)
    finally:
        trader._running = False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        rec_logger.removeHandler(handler)
        rec_logger.setLevel(prev_level)

    return summaries[0] if summaries else ""


# ---------------------------------------------------------------------------
# Single-venue path (no regression vs the pre-D11 direct call)
# ---------------------------------------------------------------------------


async def test_single_venue_fallback_probes_its_venue() -> None:
    cli = _venue_client(positions=[_position()], balance_cents=100_000)
    trader = _make_trader({"ibkr": cli})
    assert trader._reconciler is None

    summary = await _drive_until_summary(trader)

    cli.get_positions.assert_awaited()
    cli.get_balance_cents.assert_awaited()
    assert summary == "Reconciliation: 1 positions, balance=100000¢"


# ---------------------------------------------------------------------------
# Multi-venue path — every venue probed, not just the primary
# ---------------------------------------------------------------------------


async def test_multi_venue_fallback_probes_all_venues() -> None:
    ibkr = _venue_client(positions=[_position("A")], balance_cents=10_000)
    kraken = _venue_client(positions=[_position("B")], balance_cents=42_000)
    trader = _make_trader({"ibkr": ibkr, "kraken": kraken})
    assert trader._primary_venue == "ibkr"

    await _drive_until_summary(trader)

    # Both venues queried — pre-D11 only the primary (ibkr) was.
    ibkr.get_positions.assert_awaited()
    ibkr.get_balance_cents.assert_awaited()
    kraken.get_positions.assert_awaited()
    kraken.get_balance_cents.assert_awaited()


async def test_multi_venue_fallback_aggregates_positions_and_balance() -> None:
    ibkr = _venue_client(
        positions=[_position("A"), _position("B")],  # 2 positions
        balance_cents=10_000,
    )
    kraken = _venue_client(
        positions=[_position("C"), _position("D"), _position("E")],  # 3 positions
        balance_cents=42_000,
    )
    trader = _make_trader({"ibkr": ibkr, "kraken": kraken})

    summary = await _drive_until_summary(trader)

    # Aggregated across BOTH venues: 2+3 = 5 positions, 10000+42000 = 52000¢.
    assert summary == "Reconciliation: 5 positions, balance=52000¢"


# ---------------------------------------------------------------------------
# Per-venue try/except isolates a failing venue
# ---------------------------------------------------------------------------


async def test_failing_venue_does_not_block_healthy_venues() -> None:
    broken = _venue_client(positions_exc=RuntimeError("venue down"))
    healthy = _venue_client(positions=[_position()], balance_cents=5_000)
    # Broken venue is the primary — the healthy secondary must still be swept.
    trader = _make_trader({"broken": broken, "ibkr": healthy})

    summary = await _drive_until_summary(trader)

    broken.get_positions.assert_awaited()
    healthy.get_positions.assert_awaited()
    healthy.get_balance_cents.assert_awaited()
    # Broken venue contributes nothing; only the healthy venue's totals land.
    assert summary == "Reconciliation: 1 positions, balance=5000¢"


async def test_balance_failure_isolated_per_venue() -> None:
    # First venue's balance query blows up after its positions succeed; the
    # second venue must still contribute its positions + balance to the totals.
    flaky = _venue_client(
        positions=[_position("A")],
        balance_exc=RuntimeError("balance api 500"),
    )
    healthy = _venue_client(positions=[_position("B")], balance_cents=7_000)
    trader = _make_trader({"flaky": flaky, "ibkr": healthy})

    summary = await _drive_until_summary(trader)

    healthy.get_positions.assert_awaited()
    healthy.get_balance_cents.assert_awaited()
    # The flaky venue is dropped wholesale (its balance raised before the
    # accumulate step), so only the healthy venue's 1 position / 7000¢ land.
    assert summary == "Reconciliation: 1 positions, balance=7000¢"
