#!/usr/bin/env python3
"""Live edge comparison: model probability vs Kalshi market price for economics contracts.

For each active Kalshi economics contract, computes model_prob vs market mid,
shows net edge after Kalshi taker fees.

Usage:
    uv run python scripts/economics_edge_scan.py
    uv run python scripts/economics_edge_scan.py --min-edge 5
    uv run python scripts/economics_edge_scan.py --series KXFEDDECISION
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rich.console import Console

# ---------------------------------------------------------------------------
# Kalshi fee model: taker fee = 0.07 × P × (1 - P) per contract side
# Round-trip (buy + sell or buy + settlement) = 2 × taker
# ---------------------------------------------------------------------------
KALSHI_TAKER_RATE = 0.07


def kalshi_fee_cents(price_cents: int) -> float:
    """Round-trip Kalshi taker fee in cents for a contract at price_cents."""
    p = price_cents / 100.0
    return 2.0 * KALSHI_TAKER_RATE * p * (1.0 - p) * 100.0


def main() -> None:
    ap = argparse.ArgumentParser(description="Economics edge scan vs Kalshi markets")
    ap.add_argument(
        "--min-edge",
        type=float,
        default=3.0,
        help="Minimum net edge (cents) to highlight (default: 3)",
    )
    ap.add_argument(
        "--series",
        type=str,
        default=None,
        help="Filter to a single series ticker (e.g. KXFEDDECISION)",
    )
    ap.add_argument("--model-dir", type=str, default="", help="Path to economics model directory")
    args = ap.parse_args()

    try:
        from rich.console import Console
        from rich.table import Table  # noqa: F401
    except ImportError:
        print("pip install rich", file=sys.stderr)
        sys.exit(1)

    asyncio.run(_scan(args, Console()))


async def _scan(args: argparse.Namespace, console: Console) -> None:
    from rich.table import Table

    from sibyl.domains.economics.market_scanner import (
        ECONOMICS_SERIES_TICKERS,
        EconomicsMarketScanner,
    )
    from sibyl.domains.economics.model import EconomicsPredictionModel
    from sibyl.domains.economics.parser import EconomicsContractParser
    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient

    auth = KalshiAuth.from_env()
    client = KalshiClient(auth=auth)
    parser = EconomicsContractParser()
    model = EconomicsPredictionModel(model_dir=args.model_dir)
    scanner = EconomicsMarketScanner(client, parser)

    console.print(f"\n[bold]Economics Edge Scan[/bold] — {datetime.now(UTC):%Y-%m-%d %H:%M UTC}")

    # Filter series if requested
    if args.series:
        from sibyl.domains.economics import market_scanner

        original = market_scanner.ECONOMICS_SERIES_TICKERS
        market_scanner.ECONOMICS_SERIES_TICKERS = [
            s for s in original if s.upper() == args.series.upper()
        ]
        if not market_scanner.ECONOMICS_SERIES_TICKERS:
            console.print(f"[red]Unknown series: {args.series}[/red]")
            console.print(f"Available: {', '.join(ECONOMICS_SERIES_TICKERS)}")
            return

    summary = await scanner.scan(status="open")

    if not summary.markets:
        console.print("[yellow]No active economics markets found.[/yellow]")
        return

    title = (
        f"Active Economics Markets"
        f" ({summary.markets_found} found,"
        f" {summary.markets_parsed} parsed)"
    )
    table = Table(
        title=title,
        show_header=True,
        header_style="bold cyan",
        title_style="bold",
    )
    table.add_column("Ticker", style="bold", min_width=28)
    table.add_column("Title", min_width=30, max_width=50)
    table.add_column("Mkt Mid", justify="right")
    table.add_column("Model", justify="right")
    table.add_column("Gross", justify="right")
    table.add_column("Fees", justify="right")
    table.add_column("Net Edge", justify="right")
    table.add_column("Signal", justify="center")

    rows = []
    for mkt in sorted(summary.active, key=lambda m: m.ticker):
        mid_cents = (
            (mkt.yes_bid + mkt.yes_ask) / 2.0 if (mkt.yes_bid + mkt.yes_ask) > 0 else mkt.last_price
        )
        if mid_cents <= 0:
            continue

        if mkt.parsed is None:
            continue

        try:
            result = model.predict_full(
                mkt.ticker,
                mkt.parsed,
                as_of=datetime.now(UTC),
            )
            model_prob_cents = result["probability"] * 100.0
        except Exception as e:
            console.print(f"[dim]  {mkt.ticker}: prediction failed: {e}[/dim]")
            continue

        gross_edge = model_prob_cents - mid_cents
        if gross_edge >= 0:
            fees = kalshi_fee_cents(int(mid_cents))
            net_edge = gross_edge - fees
        else:
            fees = kalshi_fee_cents(int(100 - mid_cents))
            net_edge = -(abs(gross_edge) - fees)

        # Signal: BUY YES if positive edge, BUY NO if negative
        if abs(net_edge) < args.min_edge:
            signal = "[dim]—[/dim]"
            edge_style = "dim"
        elif net_edge > 0:
            signal = "[bold green]BUY YES[/bold green]"
            edge_style = "green"
        else:
            signal = "[bold red]BUY NO[/bold red]"
            edge_style = "red"

        rows.append(
            (
                mkt.ticker,
                mkt.title[:50],
                f"{mid_cents:.0f}¢",
                f"{model_prob_cents:.1f}¢",
                f"{gross_edge:+.1f}¢",
                f"{fees:.1f}¢",
                f"[{edge_style}]{net_edge:+.1f}¢[/{edge_style}]",
                signal,
            )
        )

    for row in rows:
        table.add_row(*row)

    console.print()
    console.print(table)

    # Summary
    actionable = sum(1 for r in rows if "BUY" in r[7])
    console.print(
        f"\n  Actionable signals (|net edge| ≥ {args.min_edge}¢): [bold]{actionable}[/bold]"
    )
    console.print()


if __name__ == "__main__":
    main()
