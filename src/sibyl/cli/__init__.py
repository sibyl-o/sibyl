"""
Sibyl CLI — command-line interface for the prediction market trading system.

Commands:
    sibyl run --strategy directional --domain nfl --paper
    sibyl run --strategy arbitrage --exchange kalshi
    sibyl monitor --dashboard
    sibyl validate --signal <json>
    sibyl config --show
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(
    name="sibyl",
    help="Sibyl — domain-agnostic prediction market trading system",
    no_args_is_help=True,
)
console = Console()


@app.command()
def run(
    strategy: str = typer.Option("directional", help="Strategy: directional, arbitrage, stat_arb, market_maker, hybrid"),
    domain: str = typer.Option("nfl", help="Domain plugin to use"),
    exchange: str = typer.Option("kalshi", help="Exchange to trade on"),
    paper: bool = typer.Option(True, help="Paper trading mode (simulated)"),
    config: Optional[str] = typer.Option(None, help="Path to config file"),
) -> None:
    """Run a trading strategy."""
    from sibyl.config.loader import load_config

    cfg = load_config(config)
    mode = "PAPER" if paper or cfg.paper_mode else "LIVE"

    console.print(f"[bold green]Sibyl[/] starting in [bold]{mode}[/] mode")
    console.print(f"  Strategy: [cyan]{strategy}[/]")
    console.print(f"  Domain:   [cyan]{domain}[/]")
    console.print(f"  Exchange: [cyan]{exchange}[/]")

    if mode == "LIVE":
        confirm = typer.confirm("You are about to trade with REAL money. Continue?")
        if not confirm:
            raise typer.Abort()

    # TODO: Wire up LiveTrader with strategy, domain, and exchange
    console.print("[yellow]LiveTrader integration coming soon[/]")


@app.command()
def monitor(
    dashboard: bool = typer.Option(False, help="Show live dashboard"),
    config: Optional[str] = typer.Option(None, help="Path to config file"),
) -> None:
    """Monitor trading activity and P&L."""
    console.print("[bold green]Sibyl Monitor[/]")
    if dashboard:
        console.print("[yellow]Dashboard mode coming soon[/]")
    else:
        console.print("Use --dashboard for live monitoring")


@app.command()
def validate(
    signal_json: str = typer.Argument(help="Signal as JSON string"),
) -> None:
    """Validate a trading signal through the risk pipeline."""
    try:
        data = json.loads(signal_json)
    except json.JSONDecodeError as e:
        console.print(f"[red]Invalid JSON: {e}[/]")
        raise typer.Exit(1) from e

    console.print("[bold]Signal Validation[/]")
    table = Table()
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    for k, v in data.items():
        table.add_row(k, str(v))
    console.print(table)
    # TODO: Run through RiskManager


@app.command("config")
def show_config(
    show: bool = typer.Option(True, help="Show current configuration"),
    path: Optional[str] = typer.Option(None, help="Path to config file"),
) -> None:
    """Show current configuration."""
    from sibyl.config.loader import load_config

    cfg = load_config(path)

    console.print("[bold green]Sibyl Configuration[/]")
    table = Table(title="Active Config")
    table.add_column("Section", style="cyan")
    table.add_column("Setting")
    table.add_column("Value")

    table.add_row("General", "paper_mode", str(cfg.paper_mode))
    table.add_row("Risk", "bankroll_cents", str(cfg.risk.bankroll_cents))
    table.add_row("Risk", "max_daily_loss_pct", f"{cfg.risk.max_daily_loss_pct:.0%}")
    table.add_row("Risk", "max_drawdown_pct", f"{cfg.risk.max_drawdown_pct:.0%}")
    table.add_row("Strategy", "directional.enabled", str(cfg.strategies.directional.enabled))
    table.add_row("Strategy", "arbitrage.enabled", str(cfg.strategies.arbitrage.enabled))
    table.add_row("Strategy", "stat_arb.enabled", str(cfg.strategies.stat_arb.enabled))
    table.add_row("Strategy", "market_maker.enabled", str(cfg.strategies.market_maker.enabled))
    table.add_row("Claude", "validator.enabled", str(cfg.claude_validator.enabled))

    for name, domain_cfg in cfg.domains.items():
        table.add_row("Domain", f"{name}.enabled", str(domain_cfg.enabled))

    console.print(table)


@app.command()
def version() -> None:
    """Show version information."""
    from sibyl import __version__

    console.print(f"sibyl {__version__}")


if __name__ == "__main__":
    app()
