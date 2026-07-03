"""Bybit LOB capture runner — the S5b forward-accruing corpus daemon.

Long-running entrypoint behind ``deploy/systemd-user/sibyl-bybit-lob-capture.service``.
Polls the Bybit v5 public REST market endpoints (no auth) for BTCUSDT +
ETHUSDT linear-perp orderbook snapshots and recent trades, and streams
them through :class:`sibyl.ingestion.lob_capture.LOBCapturer` into
per-day parquet files under ``data/lob/bybit/``:

    <output-dir>/<SYMBOL>_<YYYY-MM-DD>_book.parquet    (snapshot rows)
    <output-dir>/<SYMBOL>_<YYYY-MM-DD>_trades.parquet  (public prints)

Consumers:
- ``sibyl.domains.crypto.data.lob_store`` — latest-book + recent-trades
  reads for the crypto plugin's prediction context (staleness-guarded).
- ``sibyl.execution.lob_replay_engine`` / ``queue_position_model`` — the
  original per-day corpus consumers.

HONESTY (S5b): there is NO historical Bybit LOB corpus. Every training
sample that predates this daemon's first enable has the derived
``lob_bybit_*`` / ``dollar_bar_*`` features as NaN; the corpus accrues
value forward only from the day the unit is enabled on gmk.

sd_notify: sends READY=1 once the capturer is running and STOPPING=1 on
shutdown when launched under systemd; silently a no-op otherwise.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

import typer

# Add src/ to sys.path so the script can run outside `uv run` too.
_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sibyl.ingestion import CaptureConfig, LOBCapturer  # noqa: E402
from sibyl.ingestion.exchange_adapters import BybitRestLOBAdapter  # noqa: E402

app = typer.Typer(add_completion=False, help="Sibyl Bybit LOB capture daemon (S5b).")

logger = logging.getLogger("sibyl.ingestion.bybit_lob_runner")


def _sd_notify(state: str) -> None:
    """Best-effort systemd notification — a no-op outside systemd."""
    try:
        import sdnotify  # noqa: WPS433 - optional-at-runtime, core dep in prod

        sdnotify.SystemdNotifier().notify(state)
    except Exception:  # noqa: BLE001 - notification must never kill the daemon
        pass


@app.command()
def start(
    symbols: str = typer.Option("BTCUSDT,ETHUSDT", help="Comma-separated Bybit perp symbols."),
    output_dir: Path = typer.Option(
        Path("data/lob/bybit"), help="Root output directory for parquet files."
    ),
    depth_levels: int = typer.Option(50, help="Orderbook depth to request (1-500)."),
    poll_interval_s: float = typer.Option(5.0, help="Seconds between REST poll cycles."),
    rotate_daily: bool = typer.Option(True, help="Rotate parquet files at UTC midnight."),
    flush_interval_s: float = typer.Option(30.0, help="Seconds between parquet flushes."),
) -> None:
    """Run the Bybit REST capture loop until the process is signaled."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = CaptureConfig(
        exchange="bybit-rest",
        symbols=[s.strip() for s in symbols.split(",") if s.strip()],
        output_dir=output_dir,
        depth_levels=depth_levels,
        rotate_daily=rotate_daily,
        flush_interval_s=flush_interval_s,
    )
    asyncio.run(_run(config, poll_interval_s))


async def _run(config: CaptureConfig, poll_interval_s: float) -> None:
    def _adapter_factory(cfg: CaptureConfig) -> BybitRestLOBAdapter:
        return BybitRestLOBAdapter(cfg, poll_interval_s=poll_interval_s)

    async with LOBCapturer(config, adapter_factory=_adapter_factory) as cap:
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def _handle_signal(*_: object) -> None:
            logger.info("Signal received, draining capturer.")
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _handle_signal)
            except NotImplementedError:  # Windows fallback
                signal.signal(sig, lambda *_: _handle_signal())

        run_task = asyncio.create_task(cap.run(), name="bybit-lob-capture-run")
        stop_task = asyncio.create_task(stop_event.wait(), name="bybit-lob-capture-stop")
        _sd_notify("READY=1")
        logger.info(
            "Bybit LOB capture running: symbols=%s depth=%d poll=%.1fs flush=%.1fs → %s",
            ",".join(config.symbols),
            config.depth_levels,
            poll_interval_s,
            config.flush_interval_s,
            config.output_dir,
        )
        done, pending = await asyncio.wait(
            {run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        _sd_notify("STOPPING=1")
        for task in pending:
            task.cancel()
        await cap.stop()
        for task in done:
            if task is run_task and task.exception() is not None:
                raise task.exception()  # type: ignore[misc]


if __name__ == "__main__":
    app()
