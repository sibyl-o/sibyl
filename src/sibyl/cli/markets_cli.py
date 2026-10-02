"""Markets command implementation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def markets_impl(
    action: str,
    domain: str,
    exchange: str,
    event_ticker: str | None,
    demo: bool,
    output: str | None,
    show_all: bool,
) -> None:
    """Implementation of the 'markets' command."""
    import asyncio

    if exchange != "kalshi":
        console.print(f"[red]Unknown exchange: {exchange}[/]")
        raise typer.Exit(1)

    async def _run_scan() -> None:
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient as KClient

        auth = KalshiAuth.from_env()
        client = KClient(auth=auth, demo=demo)

        try:
            if domain == "crypto":
                from sibyl.domains.crypto.market_scanner import CryptoMarketScanner

                scanner = CryptoMarketScanner(client)
                if action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for crypto markets...")
                    crypto_summary = await scanner.scan(status=None if show_all else "open")
                    _display_crypto_scan(crypto_summary, output)
                else:
                    console.print("[red]Usage: sibyl markets scan --domain crypto[/]")
                    raise typer.Exit(1)
            elif domain == "nfl":
                from sibyl.domains.nfl.market_scanner import NFLMarketScanner

                nfl_scanner = NFLMarketScanner(client)
                if action == "event" and event_ticker:
                    console.print(f"[bold green]Scanning event[/] [cyan]{event_ticker}[/]")
                    results = await nfl_scanner.scan_event(event_ticker)
                    _display_scan_results(results, output)
                elif action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for NFL markets...")
                    status_filter = None if show_all else "open"
                    nfl_summary = await nfl_scanner.scan(
                        status=status_filter, include_inactive=show_all
                    )
                    _display_scan_summary(nfl_summary, output)
                else:
                    console.print(
                        "[red]Usage: sibyl markets scan | sibyl markets event --event KXSB-25[/]"
                    )
                    raise typer.Exit(1)
            elif domain == "weather":
                from sibyl.domains.weather.market_scanner import WeatherMarketScanner

                wx_scanner = WeatherMarketScanner(client)
                if action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for weather markets...")
                    wx_summary = await wx_scanner.scan(status=None if show_all else "open")
                    _display_weather_scan(wx_summary, output)
                else:
                    console.print("[red]Usage: sibyl markets scan --domain weather[/]")
                    raise typer.Exit(1)
            elif domain == "mlb":
                from sibyl.domains.mlb.market_scanner import MLBMarketScanner

                mlb_scanner = MLBMarketScanner(client)
                if action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for MLB markets...")
                    mlb_summary = await mlb_scanner.scan(
                        status=None if show_all else "open", include_inactive=show_all
                    )
                    _display_group_scan(mlb_summary, output, "MLB")
                elif action == "event" and event_ticker:
                    console.print(f"[bold green]Scanning event[/] [cyan]{event_ticker}[/]")
                    mlb_results = await mlb_scanner.scan_event(event_ticker)
                    _display_event_results(mlb_results)
                else:
                    console.print(
                        "[red]Usage: sibyl markets scan --domain mlb"
                        " | event --domain mlb --event KXMLB-26[/]"
                    )
                    raise typer.Exit(1)
            elif domain == "nhl":
                from sibyl.domains.nhl.market_scanner import NHLMarketScanner

                nhl_scanner = NHLMarketScanner(client)
                if action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for NHL markets...")
                    nhl_summary = await nhl_scanner.scan(
                        status=None if show_all else "open", include_inactive=show_all
                    )
                    _display_group_scan(nhl_summary, output, "NHL")
                elif action == "event" and event_ticker:
                    console.print(f"[bold green]Scanning event[/] [cyan]{event_ticker}[/]")
                    nhl_results = await nhl_scanner.scan_event(event_ticker)
                    _display_event_results(nhl_results)
                else:
                    console.print("[red]Usage: sibyl markets scan --domain nhl[/]")
                    raise typer.Exit(1)
            elif domain == "economics":
                from sibyl.domains.economics.market_scanner import EconomicsMarketScanner

                econ_scanner = EconomicsMarketScanner(client)
                if action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for economics markets...")
                    econ_summary = await econ_scanner.scan(
                        status=None if show_all else "open", include_inactive=show_all
                    )
                    _display_economics_scan(econ_summary, output)
                elif action == "event" and event_ticker:
                    console.print(f"[bold green]Scanning event[/] [cyan]{event_ticker}[/]")
                    econ_results = await econ_scanner.scan_event(event_ticker)
                    _display_economics_event(econ_results)
                else:
                    console.print("[red]Usage: sibyl markets scan --domain economics[/]")
                    raise typer.Exit(1)
            elif domain == "equities":
                from sibyl.domains.equities.contract_generator import generate_equities_contracts

                data_dir = "data/equities"
                console.print("[bold green]Scanning[/] local equities data store...")
                tickers = generate_equities_contracts(data_dir=data_dir)
                console.print(f"  [cyan]{len(tickers)}[/] prediction-ready tickers")
                for t in tickers:
                    console.print(f"    {t}")
            else:
                console.print(
                    f"[red]Unknown domain: {domain}. Valid: nfl, crypto,"
                    " weather, mlb, nhl, economics, equities[/]"
                )
                raise typer.Exit(1)
        finally:
            await client.close()

    try:
        asyncio.run(_run_scan())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


def _display_crypto_scan(summary: Any, output: str | None) -> None:
    console.print("\n[bold]Crypto Scan Results[/]")
    console.print(f"  Events searched: [cyan]{summary.events_searched}[/]")
    console.print(f"  Markets found:   [cyan]{summary.markets_found}[/]")
    console.print(f"  Markets parsed:  [cyan]{summary.markets_parsed}[/]")
    for asset, markets in sorted(summary.by_asset.items()):
        console.print(f"\n[bold yellow]{asset}[/] ({len(markets)} markets)")
        table = Table()
        table.add_column("Ticker", style="cyan", max_width=40)
        table.add_column("Title", max_width=50)
        table.add_column("Bid", justify="right")
        table.add_column("Ask", justify="right")
        table.add_column("Vol", justify="right")
        for mkt in sorted(markets, key=lambda m: m.volume or 0, reverse=True):
            table.add_row(
                mkt.ticker,
                mkt.title[:50],
                str(mkt.yes_bid) if mkt.yes_bid else "-",
                str(mkt.yes_ask) if mkt.yes_ask else "-",
                str(mkt.volume) if mkt.volume else "-",
            )
        console.print(table)


def _display_weather_scan(summary: Any, output: str | None) -> None:
    console.print("\n[bold]Weather Scan Results[/]")
    console.print(f"  Events searched: [cyan]{summary.events_searched}[/]")
    console.print(f"  Markets found:   [cyan]{summary.markets_found}[/]")
    console.print(f"  Markets parsed:  [cyan]{summary.markets_parsed}[/]")
    for city, markets in sorted(summary.by_city.items()):
        console.print(f"\n[bold yellow]{city}[/] ({len(markets)} markets)")
        table = Table()
        table.add_column("Ticker", style="cyan", max_width=40)
        table.add_column("Type", max_width=12)
        table.add_column("Date", max_width=12)
        table.add_column("Threshold", justify="right")
        table.add_column("Bid", justify="right")
        table.add_column("Ask", justify="right")
        table.add_column("Vol", justify="right")
        for mkt in sorted(markets, key=lambda m: m.volume or 0, reverse=True):
            table.add_row(
                mkt.ticker,
                mkt.contract_type,
                mkt.target_date,
                str(mkt.threshold),
                str(mkt.yes_bid) if mkt.yes_bid else "-",
                str(mkt.yes_ask) if mkt.yes_ask else "-",
                str(mkt.volume) if mkt.volume else "-",
            )
        console.print(table)
    if output:
        Path(output).write_text(
            json.dumps(
                [
                    {
                        "ticker": m.ticker,
                        "city": m.city,
                        "type": m.contract_type,
                        "date": m.target_date,
                        "threshold": m.threshold,
                        "yes_bid": m.yes_bid,
                        "yes_ask": m.yes_ask,
                        "volume": m.volume,
                    }
                    for m in summary.markets
                ],
                indent=2,
            )
        )
        console.print(f"\n[green]Results written to {output}[/]")


def _display_group_scan(summary: Any, output: str | None, label: str) -> None:
    console.print(f"\n[bold]{label} Scan Results[/]")
    console.print(f"  Events searched: [cyan]{summary.events_searched}[/]")
    console.print(f"  Markets found:   [cyan]{summary.markets_found}[/]")
    console.print(f"  Markets parsed:  [cyan]{summary.markets_parsed}[/]")
    for group_name, markets in sorted(summary.by_group.items()):
        console.print(f"\n[bold yellow]{group_name.upper()}[/] ({len(markets)} markets)")
        table = Table()
        table.add_column("Ticker", style="cyan", max_width=40)
        table.add_column("Type", max_width=14)
        table.add_column("Bid", justify="right")
        table.add_column("Ask", justify="right")
        table.add_column("Vol", justify="right")
        table.add_column("OI", justify="right")
        for mkt in sorted(markets, key=lambda m: m.volume or 0, reverse=True):
            table.add_row(
                mkt.ticker,
                mkt.parsed.contract_type if mkt.parsed else "-",
                str(mkt.yes_bid) if mkt.yes_bid else "-",
                str(mkt.yes_ask) if mkt.yes_ask else "-",
                str(mkt.volume) if mkt.volume else "-",
                str(mkt.open_interest) if mkt.open_interest else "-",
            )
        console.print(table)
    if output:
        Path(output).write_text(
            json.dumps(
                [
                    {
                        "ticker": m.ticker,
                        "group": m.market_group,
                        "type": m.parsed.contract_type if m.parsed else None,
                        "yes_bid": m.yes_bid,
                        "yes_ask": m.yes_ask,
                        "volume": m.volume,
                        "open_interest": m.open_interest,
                    }
                    for m in summary.markets
                ],
                indent=2,
            )
        )
        console.print(f"\n[green]Results written to {output}[/]")


def _display_event_results(results: list) -> None:
    table = Table()
    table.add_column("Ticker", style="cyan", max_width=40)
    table.add_column("Title", max_width=50)
    table.add_column("Bid", justify="right")
    table.add_column("Ask", justify="right")
    table.add_column("Vol", justify="right")
    for r in results:
        table.add_row(
            r.ticker,
            r.title[:50],
            str(r.yes_bid) if r.yes_bid else "-",
            str(r.yes_ask) if r.yes_ask else "-",
            str(r.volume) if r.volume else "-",
        )
    console.print(table)


def _display_economics_scan(summary: Any, output: str | None) -> None:
    console.print("\n[bold]Economics Scan Results[/]")
    console.print(f"  Events searched: [cyan]{summary.events_searched}[/]")
    console.print(f"  Markets found:   [cyan]{summary.markets_found}[/]")
    console.print(f"  Markets parsed:  [cyan]{summary.markets_parsed}[/]")
    for indicator, markets in sorted(summary.by_indicator.items()):
        console.print(f"\n[bold yellow]{indicator.upper()}[/] ({len(markets)} markets)")
        table = Table()
        table.add_column("Ticker", style="cyan", max_width=40)
        table.add_column("Title", max_width=50)
        table.add_column("Bid", justify="right")
        table.add_column("Ask", justify="right")
        table.add_column("Vol", justify="right")
        table.add_column("OI", justify="right")
        for mkt in sorted(markets, key=lambda m: m.volume or 0, reverse=True):
            table.add_row(
                mkt.ticker,
                mkt.title[:50],
                str(mkt.yes_bid) if mkt.yes_bid else "-",
                str(mkt.yes_ask) if mkt.yes_ask else "-",
                str(mkt.volume) if mkt.volume else "-",
                str(mkt.open_interest) if mkt.open_interest else "-",
            )
        console.print(table)
    if output:
        Path(output).write_text(
            json.dumps(
                [
                    {
                        "ticker": m.ticker,
                        "indicator": m.indicator_group,
                        "yes_bid": m.yes_bid,
                        "yes_ask": m.yes_ask,
                        "volume": m.volume,
                        "open_interest": m.open_interest,
                    }
                    for m in summary.markets
                ],
                indent=2,
            )
        )
        console.print(f"\n[green]Results written to {output}[/]")


def _display_economics_event(results: list) -> None:
    table = Table()
    table.add_column("Ticker", style="cyan", max_width=40)
    table.add_column("Title", max_width=50)
    table.add_column("Indicator", max_width=12)
    table.add_column("Bid", justify="right")
    table.add_column("Ask", justify="right")
    table.add_column("Vol", justify="right")
    for r in results:
        table.add_row(
            r.ticker,
            r.title[:50],
            r.indicator_group,
            str(r.yes_bid) if r.yes_bid else "-",
            str(r.yes_ask) if r.yes_ask else "-",
            str(r.volume) if r.volume else "-",
        )
    console.print(table)


def _display_scan_summary(summary: Any, output: str | None) -> None:
    from dataclasses import asdict

    console.print("\n[bold]Scan Results[/]")
    console.print(f"  Events searched: [cyan]{summary.events_searched}[/]")
    console.print(f"  Markets found:   [cyan]{summary.markets_found}[/]")
    console.print(f"  Markets parsed:  [cyan]{summary.markets_parsed}[/]")
    groups = summary.by_group
    for group_name, markets in sorted(groups.items()):
        console.print(f"\n[bold yellow]{group_name.upper()}[/] ({len(markets)} markets)")
        table = Table()
        table.add_column("Ticker", style="cyan", max_width=40)
        table.add_column("Title", max_width=50)
        table.add_column("Bid", justify="right")
        table.add_column("Ask", justify="right")
        table.add_column("Vol", justify="right")
        table.add_column("Parsed", justify="center")
        for mkt in sorted(markets, key=lambda m: m.volume or 0, reverse=True):
            parsed_icon = "[green]Y[/]" if mkt.parsed else "[dim]-[/]"
            table.add_row(
                mkt.ticker,
                mkt.title[:50],
                str(mkt.yes_bid) if mkt.yes_bid else "-",
                str(mkt.yes_ask) if mkt.yes_ask else "-",
                str(mkt.volume) if mkt.volume else "-",
                parsed_icon,
            )
        console.print(table)
    if output:
        data = []
        for r in summary.markets:
            d = asdict(r)
            if d.get("parsed"):
                d["parsed"] = asdict(d["parsed"])
            data.append(d)
        Path(output).write_text(json.dumps(data, indent=2, default=str))
        console.print(f"\n[green]Results written to {output}[/]")


def _display_scan_results(results: list, output: str | None) -> None:
    from dataclasses import asdict

    console.print(f"\n[bold]{len(results)} markets found[/]")
    table = Table()
    table.add_column("Ticker", style="cyan", max_width=40)
    table.add_column("Title", max_width=50)
    table.add_column("Bid", justify="right")
    table.add_column("Ask", justify="right")
    table.add_column("Vol", justify="right")
    table.add_column("Type", style="yellow")
    for mkt in sorted(results, key=lambda m: m.volume or 0, reverse=True):
        table.add_row(
            mkt.ticker,
            mkt.title[:50],
            str(mkt.yes_bid) if mkt.yes_bid else "-",
            str(mkt.yes_ask) if mkt.yes_ask else "-",
            str(mkt.volume) if mkt.volume else "-",
            mkt.market_group,
        )
    console.print(table)
    if output:
        data = []
        for r in results:
            d = asdict(r)
            if d.get("parsed"):
                d["parsed"] = asdict(d["parsed"])
            data.append(d)
        Path(output).write_text(json.dumps(data, indent=2, default=str))
        console.print(f"\n[green]Results written to {output}[/]")
