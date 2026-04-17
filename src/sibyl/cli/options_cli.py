"""Options CLI subcommands for Sibyl.

Usage:
    sibyl options scan          # Scan portfolio for CC/CSP/VRP/IC candidates
    sibyl options positions     # Show open options positions + Greeks
    sibyl options greeks        # Portfolio Greeks summary
    sibyl options roll          # Check for positions needing rolls
    sibyl options proxy         # Run the IPC order proxy service
"""

from __future__ import annotations

import asyncio
import logging

import typer
from rich.console import Console
from rich.table import Table

logger = logging.getLogger(__name__)
console = Console()

options_app = typer.Typer(help="Options trading commands")


@options_app.command()
def scan(
    model: str = typer.Option("models/equities_v5b", help="Model directory"),
    top: int = typer.Option(20, help="Number of stocks to scan"),
    iv_rank_min: float = typer.Option(30.0, help="Minimum IV rank for CC"),
) -> None:
    """Scan portfolio for options overlay candidates."""
    console.print("[bold green]Options Scan[/] — Covered Call / CSP / VRP / IC candidates\n")

    try:
        from sibyl.domains.equities.data.store import EquityDataStore

        store = EquityDataStore()

        table = Table(title="Options Overlay Candidates")
        table.add_column("#", style="dim")
        table.add_column("Ticker", style="cyan")
        table.add_column("Strategy", style="green")
        table.add_column("Strike", justify="right")
        table.add_column("DTE", justify="right")
        table.add_column("Premium", justify="right")
        table.add_column("Reason")

        # Load UW vol data for IV rank
        candidates_found = 0
        tickers = [
            "BR",
            "SMCI",
            "AXON",
            "FDS",
            "SYK",
            "CHD",
            "CMG",
            "CDW",
            "NVR",
            "POOL",
            "TYL",
            "CPRT",
            "MSFT",
            "NOW",
            "HD",
            "STE",
            "BRO",
            "PCAR",
            "TTWO",
            "AON",
        ]  # v5b top 20

        for ticker in tickers[:top]:
            try:
                vol_data = store.load_uw_volatility(ticker)
                if vol_data.empty:
                    continue

                latest = vol_data.iloc[-1]
                iv_rank = float(latest.get("uw_iv_rank", 0))
                iv = float(latest.get("uw_iv_current", 0.30))
                rv = float(latest.get("uw_rv_current", 0.20))

                # Determine best strategy
                if iv_rank >= 50:
                    strategy = "Iron Condor"
                    reason = f"IV Rank {iv_rank:.0f} > 50"
                elif iv_rank >= iv_rank_min:
                    strategy = "Covered Call"
                    reason = f"IV Rank {iv_rank:.0f} > {iv_rank_min:.0f}"
                elif iv_rank < 30 and iv - rv < 0:
                    strategy = "Protective Put"
                    reason = f"IV Rank {iv_rank:.0f} < 30, cheap vol"
                else:
                    continue

                candidates_found += 1
                table.add_row(
                    str(candidates_found),
                    ticker,
                    strategy,
                    "—",
                    "30-45",
                    "—",
                    reason,
                )
            except Exception:
                continue

        if candidates_found > 0:
            console.print(table)
        else:
            console.print(
                "[yellow]No candidates found. "
                "Run ingestion first: sibyl ingest equities uw_volatility[/]"
            )

    except Exception as exc:
        console.print(f"[red]Error: {exc}[/]")
        raise typer.Exit(1)


@options_app.command()
def positions() -> None:
    """Show open options positions with Greeks and P&L."""
    from sibyl.ipc.bridge import DXBridge
    from sibyl.monitoring.options_position_tracker import OptionsPositionTracker

    tracker = OptionsPositionTracker(DXBridge())
    tracker.update_from_ipc()

    if not tracker.positions:
        console.print("[yellow]No options positions found in IPC.[/]")
        console.print("Positions appear after the OCaml engine + Python proxy execute trades.")
        return

    table = Table(title="Options Positions")
    table.add_column("Symbol", style="cyan")
    table.add_column("Type")
    table.add_column("Qty", justify="right")
    table.add_column("Strike", justify="right")
    table.add_column("DTE", justify="right")
    table.add_column("Delta", justify="right")
    table.add_column("Theta", justify="right")
    table.add_column("P&L", justify="right")
    table.add_column("Strategy")

    for pos in tracker.positions:
        pnl_str = f"${pos.unrealized_pnl_cents / 100:.2f}"
        table.add_row(
            pos.symbol[:20],
            pos.option_type,
            str(pos.quantity),
            f"${pos.strike:.2f}",
            str(pos.days_to_expiry),
            f"{pos.delta:.3f}",
            f"${pos.theta:.2f}",
            pnl_str,
            pos.strategy,
        )

    console.print(table)


@options_app.command()
def greeks() -> None:
    """Show portfolio-level Greeks summary."""
    from sibyl.ipc.bridge import DXBridge
    from sibyl.monitoring.options_position_tracker import OptionsPositionTracker

    tracker = OptionsPositionTracker(DXBridge())
    tracker.update_from_ipc()
    summary = tracker.summary()

    table = Table(title="Portfolio Greeks")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    table.add_row("Positions", str(summary["n_positions"]))
    table.add_row("Net Delta", f"{summary['net_delta']:+.2f}")
    table.add_row("Net Gamma", f"{summary['net_gamma']:+.4f}")
    table.add_row("Net Theta", f"${summary['net_theta']:+.2f}/day")
    table.add_row("Net Vega", f"${summary['net_vega']:+.2f}/1% IV")
    table.add_row("Unrealized P&L", f"${summary['unrealized_pnl_cents'] / 100:+.2f}")
    table.add_row("Roll Candidates", str(summary["roll_candidates"]))
    table.add_row("Assignment Risk", str(summary["assignment_risk"]))

    console.print(table)


@options_app.command()
def roll() -> None:
    """Check for positions needing rolls."""
    from sibyl.ipc.bridge import DXBridge
    from sibyl.monitoring.options_position_tracker import OptionsPositionTracker

    tracker = OptionsPositionTracker(DXBridge())
    tracker.update_from_ipc()
    candidates = tracker.roll_candidates()

    if not candidates:
        console.print("[green]No positions need rolling.[/]")
        return

    table = Table(title="Roll Candidates")
    table.add_column("Symbol", style="cyan")
    table.add_column("Action", style="yellow")
    table.add_column("Urgency")
    table.add_column("Reason")

    for rc in candidates:
        urgency_style = "red bold" if rc.urgency == "automated" else "dim"
        table.add_row(
            rc.position.symbol[:20],
            rc.action,
            f"[{urgency_style}]{rc.urgency}[/{urgency_style}]",
            rc.reason,
        )

    console.print(table)


@options_app.command()
def proxy(
    exchange: str = typer.Option("alpaca", help="Exchange: alpaca (paper) or public (live)"),
    dry_run: bool = typer.Option(True, help="Dry run mode (no real orders)"),
) -> None:
    """Run the IPC order proxy (OCaml → exchange bridge)."""
    from sibyl.execution.options_proxy import OptionsOrderProxy

    console.print(f"[bold green]Options Proxy[/] — {exchange} ({'dry-run' if dry_run else 'LIVE'})")
    console.print("Polling IPC for OCaml order requests...")

    proxy_instance = OptionsOrderProxy(exchange=exchange, dry_run=dry_run)
    try:
        asyncio.run(proxy_instance.run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Proxy stopped.[/]")
