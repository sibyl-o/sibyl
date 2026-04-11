"""KOL monitor sub-app command implementations."""

from __future__ import annotations

import json
from pathlib import Path

from rich.console import Console

console = Console()


def kol_monitor_impl(poll: float, ipc_dir: str) -> None:
    import asyncio as _asyncio

    from sibyl.monitoring.twitter_kol_monitor import KOLMonitorConfig, TwitterKOLMonitor

    config = KOLMonitorConfig(poll_interval_s=poll, ipc_dir=ipc_dir)
    monitor = TwitterKOLMonitor(config=config)
    console.print(f"[green]Starting KOL monitor (poll={poll}s)[/green]")
    try:
        _asyncio.run(monitor.run())
    except KeyboardInterrupt:
        console.print("[yellow]KOL monitor stopped.[/]")


def kol_status_impl(ipc_dir: str) -> None:
    path = Path(ipc_dir) / "kol_signals.json"
    if not path.exists():
        console.print("[yellow]No KOL signals found[/yellow]")
        return
    data = json.loads(path.read_text())
    console.print_json(json.dumps(data, indent=2))
