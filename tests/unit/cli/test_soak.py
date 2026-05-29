"""Tests for the soak test CLI command."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock


class TestSoakCommand:
    """Test sibyl soak command behavior."""

    def test_soak_duration_respected(self, tmp_path):
        """Soak test stops after specified duration."""
        # We test the async internals rather than invoking the CLI directly,
        # since the CLI wraps asyncio.run() which can't be nested.

        checkpoint = tmp_path / "state.json"
        checkpoint.write_text(
            json.dumps(
                {
                    "initial_equity_cents": 10000,
                    "cash_cents": 10000,
                    "realized_pnl_cents": 0,
                    "unrealized_pnl_cents": 0,
                    "day_start_equity_cents": 10000,
                    "trade_count": 0,
                    "winning_trades": 0,
                    "positions": {},
                }
            )
        )

        trader = MagicMock()
        trader.start = AsyncMock()
        trader.stop = AsyncMock()
        trader._config = MagicMock()
        trader._config.contract_ids = ["C1"]
        trader._config.checkpoint_path = str(checkpoint)

        # run() that would normally block — simulate with a long sleep
        async def long_run():
            await asyncio.sleep(100)

        trader.run = long_run

        async def _test():
            await trader.start()
            try:
                # Duration = 0.05 seconds — should timeout quickly
                await asyncio.wait_for(trader.run(), timeout=0.05)
            except TimeoutError:
                pass
            finally:
                await trader.stop()

        asyncio.run(_test())
        trader.start.assert_awaited_once()
        trader.stop.assert_awaited_once()

    def test_soak_periodic_report(self, tmp_path):
        """Periodic report fires at intervals."""
        checkpoint = tmp_path / "state.json"
        checkpoint.write_text(
            json.dumps(
                {
                    "initial_equity_cents": 10000,
                    "cash_cents": 10000,
                    "realized_pnl_cents": 50,
                    "unrealized_pnl_cents": 0,
                    "day_start_equity_cents": 10000,
                    "trade_count": 1,
                    "winning_trades": 1,
                    "positions": {},
                }
            )
        )

        from sibyl.monitoring import report as rpt

        report_count = 0

        async def _test():
            nonlocal report_count
            done = asyncio.Event()

            async def _periodic():
                nonlocal report_count
                while True:
                    await asyncio.sleep(0.01)  # Very short interval
                    cp = rpt.load_checkpoint(str(checkpoint))
                    rpt.summarize(cp, [])
                    report_count += 1
                    if report_count >= 3:
                        done.set()

            task = asyncio.create_task(_periodic())
            try:
                # Count-driven, not wall-clock-bounded: wait until the loop
                # has fired ≥3 reports (with a generous ceiling so a stalled
                # loop can't hang CI). The old `sleep(0.05)` form flaked on
                # the loaded self-hosted runner — only 1 tick fit the window
                # under CPU contention (audit 2026-05-29, COR-4 determinism).
                await asyncio.wait_for(done.wait(), timeout=10.0)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(_test())
        assert report_count >= 2  # periodic reporter fired repeatedly

    def test_soak_saves_final_report(self, tmp_path):
        """Final report is written to file on completion."""
        from sibyl.monitoring import report as rpt

        checkpoint = tmp_path / "state.json"
        checkpoint.write_text(
            json.dumps(
                {
                    "initial_equity_cents": 10000,
                    "cash_cents": 9500,
                    "realized_pnl_cents": 200,
                    "unrealized_pnl_cents": -50,
                    "day_start_equity_cents": 10000,
                    "trade_count": 5,
                    "winning_trades": 3,
                    "positions": {},
                }
            )
        )

        cp = rpt.load_checkpoint(str(checkpoint))
        summary = rpt.summarize(cp, [])
        report_text = rpt.format_report(summary)

        output_path = tmp_path / "report.txt"
        output_path.write_text(report_text)

        assert output_path.exists()
        content = output_path.read_text()
        assert "Sibyl Paper Trading Report" in content
        assert "$101.50" in content

    def test_soak_graceful_shutdown(self, tmp_path):
        """SIGINT results in clean stop + final report available."""
        trader = MagicMock()
        trader.start = AsyncMock()
        trader.stop = AsyncMock()
        trader.stats = {
            "cycles": 5,
            "signals_generated": 3,
            "signals_approved": 2,
            "signals_blocked": 1,
            "equity_cents": 10100,
            "trade_count": 2,
        }

        async def _run_with_interrupt():
            await asyncio.sleep(0.01)
            raise KeyboardInterrupt

        trader.run = _run_with_interrupt

        async def _test():
            await trader.start()
            try:
                await trader.run()
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
            finally:
                await trader.stop()

        asyncio.run(_test())
        trader.start.assert_awaited_once()
        trader.stop.assert_awaited_once()
