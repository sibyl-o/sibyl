#!/usr/bin/env python3
"""Live edge scanner: crypto model v11 vs Kalshi market prices.

Scans open BTC/ETH contracts on Kalshi, runs the crypto prediction model,
and shows net edges after fees. Optionally places a trade in dry-run or live mode.

Usage:
    uv run python scripts/crypto_edge_scan.py
    uv run python scripts/crypto_edge_scan.py --min-edge 5
    uv run python scripts/crypto_edge_scan.py --min-edge 5 --trade --dry-run
    uv run python scripts/crypto_edge_scan.py --min-edge 5 --trade --max-spend 5000
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
from typing import Any

# ---------------------------------------------------------------------------
# Kalshi fee model
# ---------------------------------------------------------------------------
KALSHI_TAKER_RATE = 0.07


def kalshi_fee_cents(price_cents: float) -> float:
    """Round-trip Kalshi taker fee in cents."""
    p = price_cents / 100.0
    return 2.0 * KALSHI_TAKER_RATE * p * (1.0 - p) * 100.0


def kelly_fraction(edge_cents: float, price_cents: float) -> float:
    """Half-Kelly fraction for position sizing."""
    p_model = price_cents / 100.0 + edge_cents / 100.0
    p_model = max(0.01, min(0.99, p_model))
    p_market = price_cents / 100.0
    if p_market <= 0 or p_market >= 1:
        return 0.0
    b = (1.0 - p_market) / p_market  # odds
    q_model = 1.0 - p_model
    kelly = (p_model * b - q_model) / b
    return max(0.0, kelly * 0.5)  # half-Kelly


async def scan(args: argparse.Namespace) -> None:
    from rich.console import Console
    from rich.table import Table

    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.market_scanner import CryptoMarketScanner
    from sibyl.domains.crypto.model import CryptoPredictionModel
    from sibyl.domains.crypto.parser import CryptoContractParser
    from sibyl.domains.crypto.plugin import CryptoDomainPlugin
    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient

    console = Console()
    auth = KalshiAuth.from_env()
    client = KalshiClient(auth=auth)
    CryptoContractParser()

    # Initialize price service for OHLCV data
    store = CryptoDataStore("data/crypto")
    price_service = CryptoPriceService(store, interval="1h")
    price_service.preload(["BTC", "ETH"])

    model = CryptoPredictionModel(model_dir=args.model_dir, interval="1h")
    plugin = CryptoDomainPlugin(
        model_dir=args.model_dir,
        price_service=price_service,
    )
    scanner = CryptoMarketScanner(client)

    # Check balance
    balance = await client.get_balance_cents()
    console.print(f"\n[bold]Crypto Edge Scan[/bold] — {datetime.now(UTC):%Y-%m-%d %H:%M UTC}")
    console.print(f"  Balance: [bold]${balance / 100:.2f}[/bold]  |  Model: {args.model_dir}")

    # Scan open markets
    summary = await scanner.scan(status="open")
    console.print(f"  Markets: {summary.markets_found} found, {summary.markets_parsed} parsed")

    if not summary.markets:
        console.print("[yellow]No active crypto markets found.[/yellow]")
        return

    # Get prediction context (fetches spot prices)
    ctx_cache: dict[str, dict[str, Any]] = {}

    # Compute edges
    edges: list[dict] = []
    skipped_liq = 0
    for mkt in summary.markets:
        bid = mkt.yes_bid or 0
        ask = mkt.yes_ask or 0
        vol = mkt.volume or 0
        mid = (bid + ask) / 2.0 if (bid + ask) > 0 else 0
        if mid <= 0 or mkt.parsed is None:
            continue
        if bid < args.min_bid or vol < args.min_volume:
            skipped_liq += 1
            continue

        # Cache prediction context per asset
        asset = mkt.parsed.extra.get("asset", "BTC")
        if asset not in ctx_cache:
            try:
                ctx_cache[asset] = plugin.get_prediction_context(mkt.parsed)
            except Exception as e:
                console.print(f"[dim]  Context fetch failed for {asset}: {e}[/dim]")
                ctx_cache[asset] = {}

        ctx = ctx_cache.get(asset, {})

        try:
            result = model.predict_full(mkt.ticker, mkt.parsed, **ctx)
            model_prob = result["probability"] * 100.0
        except Exception:
            continue

        gross = model_prob - mid
        if gross >= 0:
            fees = kalshi_fee_cents(mid)
            net = gross - fees
            side = "YES"
            buy_price = int(mid)
        else:
            fees = kalshi_fee_cents(100 - mid)
            net = -(abs(gross) - fees)
            side = "NO"
            buy_price = int(100 - mid)

        edges.append(
            {
                "ticker": mkt.ticker,
                "title": mkt.title[:50] if mkt.title else "",
                "mid": mid,
                "model_prob": model_prob,
                "gross": gross,
                "fees": fees,
                "net": net,
                "side": side,
                "buy_price": buy_price,
                "kelly": kelly_fraction(abs(net), buy_price) if abs(net) > 0 else 0,
                "yes_bid": bid,
                "yes_ask": ask,
                "volume": mkt.volume or 0,
                "confidence": result.get("confidence", 0),
            }
        )

    # Filter and sort by |net edge|
    actionable = [e for e in edges if abs(e["net"]) >= args.min_edge]
    actionable.sort(key=lambda x: -abs(x["net"]))

    # Display
    table = Table(
        title=f"Crypto Edges ({len(actionable)} actionable of {len(edges)} with prices)",
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("Ticker", style="bold", min_width=28)
    table.add_column("Mid", justify="right")
    table.add_column("Model", justify="right")
    table.add_column("Net", justify="right")
    table.add_column("Side", justify="center")
    table.add_column("Kelly", justify="right")
    table.add_column("Bid/Ask", justify="right")
    table.add_column("Vol", justify="right")

    for e in actionable[:30]:
        style = "green" if e["net"] > 0 else "red"
        kelly_pct = f"{e['kelly']:.1%}" if e["kelly"] > 0 else "—"
        table.add_row(
            e["ticker"],
            f"{e['mid']:.0f}¢",
            f"{e['model_prob']:.1f}¢",
            f"[{style}]{e['net']:+.1f}¢[/{style}]",
            f"[bold {style}]{e['side']}[/bold {style}]",
            kelly_pct,
            f"{e['yes_bid']}/{e['yes_ask']}",
            str(e["volume"]),
        )

    console.print()
    console.print(table)

    # Spot price summary
    for asset, ctx in ctx_cache.items():
        spot = ctx.get("spot_price", "?")
        console.print(
            f"  {asset} spot: ${spot:,.2f}"
            if isinstance(spot, (int, float))
            else f"  {asset} spot: {spot}"
        )

    # Trade execution
    if args.trade and actionable:
        best = actionable[0]
        max_spend = args.max_spend  # cents
        qty = max(1, int(max_spend * best["kelly"] / max(best["buy_price"], 1)))
        qty = min(qty, max_spend // max(best["buy_price"], 1))  # can't exceed budget
        cost = qty * best["buy_price"]

        console.print("\n[bold]Best trade:[/bold]")
        ticker = best["ticker"]
        side = best["side"]
        bp = best["buy_price"]
        console.print(
            f"  {ticker}: BUY {side} @ {bp}¢"
            f" × {qty} = ${cost / 100:.2f}"
        )
        console.print(f"  Net edge: {best['net']:+.1f}¢  |  Half-Kelly: {best['kelly']:.1%}")

        if args.dry_run:
            console.print("[yellow]  DRY RUN — no order placed[/yellow]")
        else:
            if cost > balance:
                console.print(
                    f"[red]  BLOCKED: cost ${cost / 100:.2f} > balance ${balance / 100:.2f}[/red]"
                )
                return
            if abs(best["net"]) < 5:
                console.print(
                    f"[red]  BLOCKED: net edge {best['net']:+.1f}¢ < 5¢ minimum for live[/red]"
                )
                return

            from sibyl.markets.base import Order, Side

            order = Order(
                contract_id=best["ticker"],
                side=Side.YES if best["side"] == "YES" else Side.NO,
                price_cents=best["buy_price"],
                quantity=qty,
            )
            console.print("  [bold yellow]Placing order...[/bold yellow]")
            try:
                result = await client.place_order(order)
                console.print(f"  [bold green]ORDER PLACED: {result.order_id}[/bold green]")
                console.print(f"  Status: {result.status.value}")
            except Exception as e:
                console.print(f"  [bold red]ORDER FAILED: {e}[/bold red]")

    console.print()


def main() -> None:
    ap = argparse.ArgumentParser(description="Crypto edge scanner vs Kalshi markets")
    ap.add_argument(
        "--min-edge", type=float, default=5.0, help="Minimum net edge (cents) to show (default: 5)"
    )
    ap.add_argument(
        "--model-dir", type=str, default="models/crypto_v11", help="Path to crypto model directory"
    )
    ap.add_argument(
        "--trade", action="store_true", help="Attempt to place a trade on the best edge"
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Show trade details but don't execute (requires --trade)",
    )
    ap.add_argument(
        "--max-spend",
        type=int,
        default=5000,
        help="Maximum spend per trade in cents (default: $50)",
    )
    ap.add_argument(
        "--min-volume", type=int, default=0, help="Minimum volume to consider (default: 0)"
    )
    ap.add_argument(
        "--min-bid", type=int, default=0, help="Minimum yes_bid in cents to consider (default: 0)"
    )
    args = ap.parse_args()

    asyncio.run(scan(args))


if __name__ == "__main__":
    main()
