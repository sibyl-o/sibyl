"""LOB capture CLI — runs the 24/7 tick firehose and reports corpus status.

Subcommands
-----------

``start``
    Connect to an exchange's public WS, subscribe to LOB + trade
    channels for the given symbols, and stream events to per-day
    parquet files under ``--output-dir``. Runs until SIGINT/SIGTERM.

``list-corpus``
    Walk a previously-captured output dir, report per-day file size
    and row counts.

Systemd units (``deploy/systemd/sibyl-lob-capture-{bybit,kraken,alpaca}.service``)
invoke ``start``. The ``list-corpus`` subcommand is for operator
inspection.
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
from sibyl.ingestion.exchange_adapters import build_adapter  # noqa: E402

app = typer.Typer(add_completion=False, help="Sibyl LOB tick firehose CLI.")

logger = logging.getLogger("sibyl.ingestion.cli")


def _split_symbols(raw: str) -> list[str]:
    return [s.strip() for s in raw.split(",") if s.strip()]


@app.command()
def start(
    exchange: str = typer.Option(..., help="Exchange key: bybit|kraken|alpaca."),
    symbols: str = typer.Option(..., help="Comma-separated exchange-native symbols."),
    output_dir: Path = typer.Option(..., help="Root output directory for parquet files."),
    depth_levels: int = typer.Option(5, help="Book depth levels to request."),
    rotate_daily: bool = typer.Option(True, help="Rotate parquet files at UTC midnight."),
    flush_interval_s: float = typer.Option(30.0, help="Seconds between parquet flushes."),
) -> None:
    """Run the capturer for one exchange until the process is signaled."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = CaptureConfig(
        exchange=exchange,
        symbols=_split_symbols(symbols),
        output_dir=output_dir,
        depth_levels=depth_levels,
        rotate_daily=rotate_daily,
        flush_interval_s=flush_interval_s,
    )
    asyncio.run(_run(config))


async def _run(config: CaptureConfig) -> None:
    async with LOBCapturer(config, adapter_factory=build_adapter) as cap:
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

        run_task = asyncio.create_task(cap.run(), name="lob-capture-run")
        stop_task = asyncio.create_task(stop_event.wait(), name="lob-capture-stop")
        done, pending = await asyncio.wait(
            {run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await cap.stop()
        for task in done:
            if task is run_task and task.exception() is not None:
                raise task.exception()  # type: ignore[misc]


@app.command("list-corpus")
def list_corpus(
    output_dir: Path = typer.Option(..., help="Output dir to inspect."),
    exchange: str | None = typer.Option(None, help="(Informational) exchange label."),
    symbol: str | None = typer.Option(None, help="Filter to a single symbol."),
    since: str | None = typer.Option(None, help="ISO date (YYYY-MM-DD) lower bound."),
) -> None:
    """Summarise captured parquet files under ``output_dir``."""
    import pyarrow.parquet as pq  # noqa: WPS433 - defer heavy import

    if not output_dir.exists():
        typer.echo(f"No such directory: {output_dir}")
        raise typer.Exit(code=1)

    rows = []
    for path in sorted(output_dir.rglob("*.parquet")):
        # Names look like SYMBOL_YYYY-MM-DD_{book,trades}.parquet
        stem = path.stem  # drops .parquet
        parts = stem.rsplit("_", 2)
        if len(parts) != 3:
            continue
        sym, date, kind = parts
        if symbol and sym != symbol:
            continue
        if since and date < since:
            continue
        try:
            md = pq.read_metadata(path)
            n_rows = md.num_rows
        except Exception:  # noqa: BLE001
            n_rows = -1
        size = path.stat().st_size
        rows.append((sym, date, kind, n_rows, size, path))

    if not rows:
        label = f" for {exchange}" if exchange else ""
        typer.echo(f"No capture files found{label} under {output_dir}.")
        return

    typer.echo(f"{'symbol':<12} {'date':<10} {'kind':<6} {'rows':>10} {'size_kb':>10}  path")
    typer.echo("-" * 80)
    total_rows = 0
    total_size = 0
    for sym, date, kind, n_rows, size, path in rows:
        typer.echo(f"{sym:<12} {date:<10} {kind:<6} {n_rows:>10} {size / 1024:>10.1f}  {path}")
        total_rows += n_rows if n_rows > 0 else 0
        total_size += size
    typer.echo("-" * 80)
    typer.echo(f"{len(rows)} files, {total_rows} rows, {total_size / 1024 / 1024:.2f} MB total.")


if __name__ == "__main__":
    app()
