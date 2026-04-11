"""Monitor sub-app command implementations."""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.table import Table

console = Console()


def _create_monitor_engine(config: str | None) -> Any:
    """Build a PaperMonitorEngine from config."""
    from sibyl.config.loader import load_config
    from sibyl.monitoring.paper_monitor import PaperMonitorEngine

    cfg = load_config(config)
    return PaperMonitorEngine(
        log_dir=cfg.monitoring.log_dir or "logs/trading",
        checkpoint_path=cfg.trader.checkpoint_path or "data/paper_state.json",
        monitor_config=cfg.monitor,
    )


def check_impl(config: str | None, dry_run: bool) -> None:
    """Run one monitor cycle."""
    engine = _create_monitor_engine(config)
    result = engine.run_cycle(dry_run=dry_run)

    if dry_run:
        console.print("[yellow]DRY RUN -- no actions taken[/]")

    r = result.reading
    console.print(f"\n[bold]Monitor Check[/] @ {r.timestamp:%Y-%m-%d %H:%M:%S}")
    table = Table(title="Readings")
    table.add_column("Metric", style="cyan")
    table.add_column("Value")
    table.add_row("Signals", str(r.total_signals))
    table.add_row("Fills", str(r.total_fills))
    table.add_row("Settlements", str(r.total_settlements))
    table.add_row("Win Rate", f"{r.win_rate:.1%}" if r.total_settlements > 0 else "N/A")
    table.add_row("Daily P&L", f"{r.daily_pnl_cents / 100:+.2f}")
    table.add_row("Equity", f"${r.equity_cents / 100:.2f}")
    table.add_row("Drawdown", f"{r.drawdown_pct:.1%}")
    table.add_row("Kill Switch", "[red]ACTIVE[/]" if r.kill_switch_active else "[green]OK[/]")
    table.add_row("Consecutive Losses", str(r.consecutive_losses))
    console.print(table)

    for rule in result.rules:
        if rule.triggered:
            console.print(f"  [red]x[/] {rule.rule_name}: {rule.action} -- {rule.detail}")
        else:
            console.print(f"  [green]v[/] {rule.rule_name}")

    if result.actions_taken:
        console.print(f"\n[bold]Actions:[/] {', '.join(result.actions_taken)}")
    else:
        console.print("\n[dim]No actions taken.[/]")


def status_impl(config: str | None) -> None:
    """Show current overrides and last cycle info."""
    engine = _create_monitor_engine(config)
    state = engine.get_status()

    console.print("[bold]Monitor Status[/]")

    overrides = state.get("overrides", {})
    if overrides:
        table = Table(title="Active Overrides")
        table.add_column("Key", style="cyan")
        table.add_column("Value")
        table.add_column("Reason", style="dim")
        reasons = state.get("reasons", {})
        for k, v in overrides.items():
            table.add_row(k, str(v), reasons.get(k, ""))
        console.print(table)
        console.print(f"  Updated: {state.get('updated_at', 'never')}")
        console.print(f"  Cycle count: {state.get('cycle_count', 0)}")
    else:
        console.print("[dim]No active overrides.[/]")

    last = state.get("last_cycle")
    if last:
        console.print(f"\n[bold]Last Cycle:[/] {last.get('timestamp', '?')}")
        triggered = [r for r in last.get("rules", []) if r.get("triggered")]
        if triggered:
            for r in triggered:
                console.print(f"  {r['rule']}: {r.get('action', '')} -- {r.get('detail', '')}")
        else:
            console.print("  [green]All rules passed[/]")


def reset_impl(config: str | None) -> None:
    """Clear all monitor overrides."""
    engine = _create_monitor_engine(config)
    engine.reset()
    console.print("[green]All overrides cleared.[/]")


def history_impl(config: str | None, last: int) -> None:
    """Show recent monitor experiment log entries."""
    engine = _create_monitor_engine(config)
    entries = engine.get_history(last_n=last)

    if not entries:
        console.print("[dim]No experiment log entries found.[/]")
        return

    console.print(f"[bold]Last {len(entries)} Monitor Cycles[/]\n")
    for entry in entries:
        ts = entry.get("timestamp", "?")
        reading = entry.get("reading", {})
        actions = entry.get("actions_taken", [])
        dry = entry.get("dry_run", False)
        prefix = "[yellow]DRY[/] " if dry else ""

        console.print(
            f"  {prefix}{ts}  "
            f"wins={reading.get('wins', 0)} losses={reading.get('losses', 0)} "
            f"pnl={reading.get('daily_pnl_cents', 0) / 100:+.2f}  "
            f"{'-> ' + ', '.join(actions) if actions else '[dim]no action[/]'}"
        )
