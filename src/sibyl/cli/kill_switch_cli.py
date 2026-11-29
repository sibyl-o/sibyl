"""CLI: sibyl kill-switches {check, list, clear, status}."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

from sibyl.monitoring.strategy_kill_switch import (
    RuinClearRefused,
    WeatherClearRefused,
    check_all,
    clear_halt,
    is_halted,
)

console = Console()
kill_switch_app = typer.Typer(help="Per-strategy kill-switch automation")


@kill_switch_app.command("check")
def check_cmd(
    window_days: int = typer.Option(30, "--window-days"),
    bankroll_usd: float = typer.Option(100_000.0, "--bankroll-usd"),
) -> None:
    """Run the kill-switch check for all strategies; trip + alert if breached."""
    statuses = check_all(window_days=window_days, bankroll_usd=bankroll_usd)
    t = Table(title=f"Kill-switch check (window={window_days}d)")
    t.add_column("strategy")
    t.add_column("halted?", justify="center")
    t.add_column("dd", justify="right")
    t.add_column("threshold", justify="right")
    t.add_column("n_trades", justify="right")
    t.add_column("reason")
    for s in statuses:
        t.add_row(
            s.strategy,
            "[red]YES[/]" if s.halted else "[green]no[/]",
            f"{s.tripped_dd_pct * 100:.2f}%",
            f"{s.threshold_pct * 100:.1f}%",
            str(s.n_trades_in_window),
            s.reason,
        )
    console.print(t)


@kill_switch_app.command("list")
def list_cmd() -> None:
    """Show which strategies are currently halted."""
    from sibyl.monitoring.strategy_kill_switch import DEFAULT_TRIP_THRESHOLDS

    any_halted = False
    t = Table(title="Kill-switch state")
    t.add_column("strategy")
    t.add_column("state")
    for strategy in DEFAULT_TRIP_THRESHOLDS:
        halted = is_halted(strategy)
        any_halted = any_halted or halted
        t.add_row(strategy, "[red]HALTED[/]" if halted else "[green]active[/]")
    console.print(t)
    if not any_halted:
        console.print("[dim]no strategies halted[/]")


@kill_switch_app.command("clear")
def clear_cmd(
    strategy: str = typer.Argument(..., help="Strategy name (e.g. put_write, funding_harvest)"),
    reason: str = typer.Option("operator_cleared", "--reason"),
    ruin: bool = typer.Option(
        False,
        "--ruin",
        help=(
            "Acknowledge clearing a 'ruin' latch (equity at or below the ruin floor of the "
            "book's [risk] bankroll). Refused without it. The book's next boot re-checks "
            "its equity and trips again unless it is back above the floor."
        ),
    ),
) -> None:
    """Clear a strategy's halt flag. Operator ack required. A weather book is refused
    (``clear_halt`` itself refuses it; the message names the path to use instead), and
    so is a ``ruin`` latch without ``--ruin``. Stop the book's unit first: a running
    trader rewrites its checkpoint from memory."""
    try:
        ok = clear_halt(strategy, reason=reason, acknowledge_ruin=ruin)
    except (WeatherClearRefused, RuinClearRefused) as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    if ok:
        console.print(f"[green]cleared halt for {strategy}[/]")
    else:
        console.print(f"[yellow]{strategy} was not halted[/]")
