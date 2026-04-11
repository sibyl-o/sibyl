"""Logs sub-app command implementations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.console import Console

console = Console()


def _get_log_engine(log_dir: str | None = None) -> Any:
    """Create a LogQueryEngine."""
    try:
        from sibyl.monitoring.log_query import LogQueryEngine
    except ImportError:
        console.print("[red]DuckDB required for log querying.[/]")
        console.print("Install: [cyan]uv pip install 'sibyl[duckdb]'[/]")
        raise typer.Exit(1) from None

    search = log_dir or ""
    if not search:
        for candidate in ("logs/trading", "logs"):
            if Path(candidate).is_dir():
                search = candidate
                break
    if not search:
        console.print("[yellow]No log directory found. Specify --log-dir.[/]")
        raise typer.Exit(1)

    return LogQueryEngine(log_dir=search)


def logs_signals_impl(last_n: int, contract_id: str, log_dir: str | None) -> None:
    engine = _get_log_engine(log_dir)
    df = engine.signals(last_n=last_n, contract_id=contract_id)
    if df.empty:
        console.print("[yellow]No signals found.[/]")
        return
    console.print(f"[bold]Signals[/] ({len(df)} rows)")
    console.print(df.to_string(index=False))


def logs_fills_impl(since: str, contract_id: str, log_dir: str | None) -> None:
    engine = _get_log_engine(log_dir)
    df = engine.fills(since=since, contract_id=contract_id)
    if df.empty:
        console.print("[yellow]No fills found.[/]")
        return
    console.print(f"[bold]Fills[/] ({len(df)} rows)")
    console.print(df.to_string(index=False))


def logs_trace_impl(trace_id: str, log_dir: str | None) -> None:
    engine = _get_log_engine(log_dir)
    df = engine.trace(trace_id)
    if df.empty:
        console.print(f"[yellow]No events found for trace_id={trace_id}[/]")
        return
    console.print(f"[bold]Trace[/] {trace_id} ({len(df)} events)")
    console.print(df.to_string(index=False))


def logs_latency_impl(since: str, log_dir: str | None) -> None:
    engine = _get_log_engine(log_dir)
    df = engine.latency_stats(since=since)
    if df.empty:
        console.print("[yellow]No latency data found.[/]")
        return
    console.print("[bold]Latency Stats[/]")
    console.print(df.to_string(index=False))


def logs_query_impl(sql: str, log_dir: str | None) -> None:
    engine = _get_log_engine(log_dir)
    try:
        df = engine.query(sql)
    except Exception as e:
        console.print(f"[red]Query failed: {e}[/]")
        raise typer.Exit(1) from e
    if df.empty:
        console.print("[yellow]No results.[/]")
        return
    console.print(df.to_string(index=False))
