#!/usr/bin/env python3
"""Live market monitor — terminal dashboard for turmoil tracking.

Polls yfinance every 60s and displays key risk/macro indicators.
Designed to run in a tmux pane alongside paper trading.

Usage:
    uv run python scripts/market_monitor.py
    uv run python scripts/market_monitor.py --interval 30
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
from datetime import UTC, datetime

TICKERS = {
    # Equities
    "SPY": ("S&P 500", "equity"),
    "QQQ": ("Nasdaq 100", "equity"),
    "IWM": ("Russell 2000", "equity"),
    # Fear gauges
    "^VIX": ("VIX", "fear"),
    # Geopolitical / commodities
    "CL=F": ("Crude Oil", "geo"),
    "GC=F": ("Gold", "geo"),
    "ITA": ("Defense ETF", "geo"),
    "DXY=F": ("USD Index", "geo"),
    # Crypto
    "BTC-USD": ("Bitcoin", "crypto"),
    "ETH-USD": ("Ethereum", "crypto"),
    # Bonds
    "TLT": ("20Y Treasury", "bond"),
    "^TNX": ("10Y Yield", "bond"),
}

RUNNING = True


def _handle_signal(signum: int, frame: object) -> None:
    global RUNNING
    RUNNING = False


def _fetch_all() -> dict:
    """Fetch current data for all tickers."""
    import yfinance as yf

    results = {}
    symbols = list(TICKERS.keys())

    # Batch download for speed
    try:
        data = yf.download(
            symbols,
            period="5d",
            interval="1d",
            group_by="ticker",
            progress=False,
            threads=True,
        )
    except Exception:
        return results

    for sym in symbols:
        try:
            if len(symbols) > 1:
                df = data[sym] if sym in data.columns.get_level_values(0) else None
            else:
                df = data

            if df is None or df.empty:
                continue

            df = df.dropna(subset=["Close"])
            if len(df) < 2:
                continue

            close = float(df["Close"].iloc[-1])
            prev = float(df["Close"].iloc[-2])
            chg = close - prev
            chg_pct = (chg / prev * 100) if prev != 0 else 0

            results[sym] = {
                "close": close,
                "prev": prev,
                "chg": chg,
                "chg_pct": chg_pct,
                "high": float(df["High"].iloc[-1]),
                "low": float(df["Low"].iloc[-1]),
            }
        except Exception:
            continue

    return results


def _vrp_status() -> dict | None:
    """Read VRP paper state if available."""
    import json
    from pathlib import Path

    p = Path("data/paper_vrp_state.json")
    if not p.exists():
        return None
    try:
        with open(p) as f:
            s = json.load(f)
        return {
            "vrp": s.get("last_vrp"),
            "vix": s.get("last_vix"),
            "rvol": s.get("last_realized_vol"),
            "trades": s.get("trade_count", 0),
            "positions": len(s.get("positions", {})),
            "equity": (
                s.get("initial_equity_cents", 0)
                + s.get("realized_pnl_cents", 0)
                + s.get("unrealized_pnl_cents", 0)
            ),
        }
    except Exception:
        return None


def _render(console, data: dict, vrp: dict | None) -> None:
    """Render the dashboard."""
    from rich.columns import Columns
    from rich.panel import Panel
    from rich.table import Table

    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

    # Group by category
    categories = {
        "equity": ("Equities", "cyan"),
        "fear": ("Fear Gauges", "red"),
        "geo": ("Geopolitical / Commodities", "yellow"),
        "crypto": ("Crypto", "magenta"),
        "bond": ("Bonds / Rates", "green"),
    }

    tables = []
    for cat_key, (cat_name, cat_color) in categories.items():
        tbl = Table(
            title=f"[bold {cat_color}]{cat_name}[/]",
            show_header=True,
            header_style=f"bold {cat_color}",
            min_width=38,
            padding=(0, 1),
        )
        tbl.add_column("Ticker", style="bold", min_width=12)
        tbl.add_column("Price", justify="right", min_width=10)
        tbl.add_column("Chg%", justify="right", min_width=8)

        for sym, (label, group) in TICKERS.items():
            if group != cat_key:
                continue
            d = data.get(sym)
            if d is None:
                tbl.add_row(label, "[dim]N/A[/]", "[dim]--[/]")
                continue

            price = d["close"]
            chg_pct = d["chg_pct"]

            # Format price
            if price > 10000:
                price_str = f"${price:,.0f}"
            elif price > 100:
                price_str = f"${price:,.2f}"
            else:
                price_str = f"${price:.2f}"

            # Color change
            if abs(chg_pct) >= 3:
                style = "bold red" if chg_pct < 0 else "bold green"
            elif chg_pct < 0:
                style = "red"
            else:
                style = "green"

            sign = "+" if chg_pct >= 0 else ""
            chg_str = f"[{style}]{sign}{chg_pct:.2f}%[/{style}]"

            tbl.add_row(label, price_str, chg_str)

        tables.append(tbl)

    # VIX stress indicator
    vix_data = data.get("^VIX")
    oil_data = data.get("CL=F")
    stress_parts = []
    if vix_data:
        vix_val = vix_data["close"]
        if vix_val >= 35:
            stress_parts.append(f"[bold red]PANIC VIX={vix_val:.1f}[/]")
        elif vix_val >= 25:
            stress_parts.append(f"[bold yellow]ELEVATED VIX={vix_val:.1f}[/]")
        elif vix_val >= 20:
            stress_parts.append(f"[yellow]STRESSED VIX={vix_val:.1f}[/]")
        else:
            stress_parts.append(f"[green]CALM VIX={vix_val:.1f}[/]")

    if oil_data and oil_data["chg_pct"] > 3:
        stress_parts.append(f"[bold red]OIL SPIKE +{oil_data['chg_pct']:.1f}%[/]")

    stress_line = "  ".join(stress_parts) if stress_parts else ""

    # VRP status line
    vrp_line = ""
    if vrp:
        vrp_val = vrp.get("vrp")
        vrp.get("equity", 500000) - 500000
        if vrp_val is not None:
            vrp_line = (
                f"VRP={vrp_val:.1f}  "
                f"Trades={vrp['trades']}  "
                f"Pos={vrp['positions']}  "
                f"Eq=${vrp['equity'] / 100:,.2f}"
            )

    header = f"[bold]Market Monitor[/bold]  {now}\n{stress_line}"
    if vrp_line:
        header += f"\n[dim]VRP Paper: {vrp_line}[/dim]"

    console.clear()
    console.print(Panel(header, border_style="blue", expand=True))

    # Print tables in columns (2 per row)
    for i in range(0, len(tables), 2):
        pair = tables[i : i + 2]
        console.print(Columns(pair, padding=(0, 2)))

    console.print(f"\n[dim]Refreshing every {INTERVAL}s  |  Ctrl+C to stop[/dim]")


INTERVAL = 60


def main() -> None:
    global INTERVAL

    parser = argparse.ArgumentParser(description="Live market monitor")
    parser.add_argument("--interval", type=int, default=60, help="Refresh interval (seconds)")
    args = parser.parse_args()
    INTERVAL = args.interval

    try:
        from rich.console import Console
    except ImportError:
        print("pip install rich yfinance", file=sys.stderr)
        sys.exit(1)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    console = Console()

    while RUNNING:
        try:
            data = _fetch_all()
            vrp = _vrp_status()
            _render(console, data, vrp)
        except Exception as e:
            console.print(f"[red]Error: {e}[/red]")

        if not RUNNING:
            break
        time.sleep(INTERVAL)

    console.print("[dim]Monitor stopped.[/dim]")


if __name__ == "__main__":
    main()
