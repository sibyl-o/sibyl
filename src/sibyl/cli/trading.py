"""Trading commands: run, validate, paper, compare, arb, soak, etc."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.table import Table

if TYPE_CHECKING:
    pass

console = Console()


# Exchanges that route to real money or to a regulated venue. LIVE mode against
# any of these requires the two-flag gate (--yes AND --i-mean-it) plus, for the
# prediction-market venues that ADR-002 explicitly bans for production routing,
# an additional environment override.
_REAL_MONEY_EXCHANGES = frozenset({"public", "alpaca", "kraken", "ibkr"})
_ADR002_FORBIDDEN_LIVE = frozenset({"kalshi", "polymarket", "deribit"})


def _enforce_live_gate(exchange: str, yes: bool, i_mean_it: bool) -> None:
    """Refuse LIVE routing on dangerous exchanges without explicit two-flag intent.

    Pure function — raises typer.Exit(1) on refusal, returns None on pass.
    Extracted from run_impl() so it can be unit-tested without paying the
    full subprocess + uv-bootstrap cost.
    """
    # ADR-002: prediction-market live routing is forbidden in production
    # unless the operator explicitly overrides via env var.
    if exchange in _ADR002_FORBIDDEN_LIVE and os.environ.get("SIBYL_ALLOW_PREDMKT_LIVE") != "1":
        console.print(
            f"[red]REFUSED:[/] LIVE routing to '{exchange}' is forbidden by ADR-002 "
            "(prediction markets are research-only). Set SIBYL_ALLOW_PREDMKT_LIVE=1 "
            "to override (and document why in the audit trail)."
        )
        raise typer.Exit(1)
    # Two-flag gate: --yes alone is not enough for any real-money exchange.
    if exchange in _REAL_MONEY_EXCHANGES:
        if yes and not i_mean_it:
            console.print(
                f"[red]REFUSED:[/] LIVE on '{exchange}' with --yes requires "
                "--i-mean-it as well (two-flag gate). This prevents stray --yes "
                "from CI jobs or shell history routing real orders."
            )
            raise typer.Exit(1)
        if not yes:
            confirm = typer.confirm(
                f"LIVE on {exchange.upper()}. You are about to trade REAL money. Continue?"
            )
            if not confirm:
                raise typer.Abort()
    elif not yes:
        # Other LIVE exchanges (rare): keep the legacy single-flag prompt.
        confirm = typer.confirm("You are about to trade with REAL money. Continue?")
        if not confirm:
            raise typer.Abort()


def run_impl(
    strategy: str,
    domain: str,
    exchange: str,
    paper: bool,
    config: str | None,
    log_level: str,
    log_format: str | None,
    streaming: bool,
    ppo_tuner: bool,
    yes: bool,
    i_mean_it: bool = False,
) -> None:
    """Implementation of the 'run' command."""
    from sibyl.cli import (
        VALID_DOMAINS,
        VALID_EXCHANGES,
        VALID_STRATEGIES,
        _validate_exchange_credentials,
        _validate_option,
    )
    from sibyl.config.loader import load_config

    # Fix 1: Friendly error on config parse failure
    try:
        cfg = load_config(config)
    except Exception as e:
        path_display = config or "(auto-discovered)"
        console.print(f"[red]Failed to load config [bold]{path_display}[/bold]: {e}[/]")
        raise typer.Exit(1) from e

    # Configure structured logging
    from sibyl.log_config import configure_logging

    json_output: bool | None = None
    if log_format == "json":
        json_output = True
    elif log_format in ("pretty", "console", "text"):
        json_output = False

    configure_logging(
        level=log_level,
        json_output=json_output,
        log_dir=cfg.logging.log_dir,
        domain_levels=cfg.logging.domain_levels or None,
    )
    domain = domain or cfg.trader.domain or "nfl"
    mode = "PAPER" if paper or cfg.paper_mode else "LIVE"

    # Fix 2: Validate CLI option values
    _validate_option(strategy, VALID_STRATEGIES, "strategy")
    domain_names = [name.strip() for name in domain.split(",")]
    if not all(domain_names):
        console.print(f"[red]Invalid domain list: {domain!r} (empty member)[/]")
        raise typer.Exit(1)
    for name in domain_names:
        _validate_option(name, VALID_DOMAINS, "domain")
    domain = ",".join(domain_names)
    _validate_option(exchange, VALID_EXCHANGES, "exchange")

    # Fix 3: Detect incompatible flags
    if streaming and ppo_tuner:
        console.print(
            "[red]--streaming and --ppo-tuner cannot be used together.[/]\n"
            "  Streaming mode uses WebSocket real-time ticks;\n"
            "  PPO tuner requires synchronous poll cycles."
        )
        raise typer.Exit(1)

    console.print(f"[bold green]Sibyl[/] starting in [bold]{mode}[/] mode")
    console.print(f"  Strategy: [cyan]{strategy}[/]")
    console.print(f"  Domain:   [cyan]{domain}[/]")
    console.print(f"  Exchange: [cyan]{exchange}[/]")

    if mode == "LIVE":
        _enforce_live_gate(exchange, yes, i_mean_it)
        _validate_exchange_credentials(exchange)

    import asyncio

    is_paper = mode == "PAPER"

    # Override streaming config from CLI flag
    if streaming:
        cfg.streaming.enabled = True

    # Override PPO tuner from CLI flag
    if ppo_tuner:
        cfg.ppo_tuner.enabled = True

    try:
        if cfg.streaming.enabled:
            from sibyl.cli.factory import create_streaming_trader

            trader = create_streaming_trader(
                cfg,
                strategy=strategy,
                domain=domain,
                exchange=exchange,
                paper=is_paper,
            )
            console.print("  Streaming: [cyan]enabled[/]")
        else:
            from sibyl.cli.factory import create_live_trader

            trader = create_live_trader(
                cfg,
                strategy=strategy,
                domain=domain,
                exchange=exchange,
                paper=is_paper,
            )
    except Exception as e:
        console.print(f"[red]Failed to create trader: {e}[/]")
        raise typer.Exit(1) from e

    # StreamingTrader wraps LiveTrader; get the inner trader for config access
    inner_trader = getattr(trader, "_trader", trader)
    # Wire config path for SIGUSR1 hot-reload
    inner_trader._config_path = config
    n_contracts = len(inner_trader._config.contract_ids)
    console.print(f"  Contracts: [cyan]{n_contracts}[/]")
    console.print()

    def _cycle_reporter(t: Any) -> None:
        """Print a summary after each poll cycle."""
        from datetime import datetime

        s = t.stats
        now = datetime.now().strftime("%H:%M:%S")
        cycle = s["cycles"]
        signals = s["cycle_signals"]
        equity = s["equity_cents"]
        initial = cfg.risk.bankroll_cents
        pnl = equity - initial
        pnl_pct = pnl / initial * 100 if initial else 0
        pnl_color = "green" if pnl >= 0 else "red"

        fills = s.get("fill_count", 0)
        positions = s.get("position_count", 0)
        console.print(
            f"[dim]{now}[/] [bold]Cycle {cycle}[/]"
            f"  equity=[{pnl_color}]${equity / 100:.2f}[/]"
            f"  P&L=[{pnl_color}]{pnl / 100:+.2f}[/]"
            f" ({pnl_pct:+.1f}%)"
            f"  fills={fills}  positions={positions}"
            f"  trades={s['trade_count']}"
        )

        if signals:
            for sig in signals:
                cid = sig["contract_id"]
                # Shorten ticker for display
                short = cid.replace("KXBTC-", "BTC:").replace("KXETH-", "ETH:")
                side = sig["side"].upper()
                side_color = "green" if side == "YES" else "red"
                qty = sig["quantity"]
                price = sig["price_cents"]
                edge = sig.get("edge_cents", 0)
                prob = sig.get("model_prob")
                approved = sig.get("approved", True)

                if approved:
                    prob_str = f" prob={prob:.1%}" if prob else ""
                    console.print(
                        f"  [green]BUY[/] [{side_color}]{side:>3}[/] {qty:>3}x {short}"
                        f" @{price}\u00a2 edge={edge}\u00a2{prob_str}"
                    )
                else:
                    reason = sig.get("reason", "?")
                    console.print(
                        f"  [dim]{side:>3} {qty:>3}x {short} @{price}\u00a2 BLOCKED: {reason}[/]"
                    )
        elif cycle > 0:
            n_pos = s.get("position_count", 0)
            n_contracts_inner = len(inner_trader._config.contract_ids)
            if n_pos > 0 and n_pos >= n_contracts_inner:
                console.print(f"  [dim]holding {n_pos} positions, no new signals[/]")
            elif n_pos > 0:
                console.print(f"  [dim]holding {n_pos} positions, no edge on remaining[/]")
            else:
                console.print("  [dim]no edge found[/]")

    inner_trader._on_cycle = _cycle_reporter

    async def _run() -> None:
        await trader.start()
        console.print("[green]Trader started. Press Ctrl+C to stop.[/]")
        console.print()
        try:
            await trader.run()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await trader.stop()
            # Final summary
            s = trader.stats
            console.print()
            console.print("[yellow]Trader stopped.[/]")
            console.print(
                f"  Cycles: {s['cycles']}"
                f"  Signals: {s['signals_generated']}"
                f"  Approved: {s['signals_approved']}"
                f"  Blocked: {s['signals_blocked']}"
            )
            console.print(
                f"  Final equity: ${s['equity_cents'] / 100:.2f}"
                f"  Fills: {s.get('fill_count', 0)}"
                f"  Trades: {s['trade_count']}"
            )

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


def validate_impl(
    signal_json: str,
    config: str | None,
) -> None:
    """Implementation of the 'validate' command."""
    from sibyl.cli.factory import create_risk_manager
    from sibyl.config.loader import load_config
    from sibyl.markets.base import Side
    from sibyl.trading.signal import Signal

    try:
        data = json.loads(signal_json)
    except json.JSONDecodeError as e:
        console.print(f"[red]Invalid JSON: {e}[/]")
        raise typer.Exit(1) from e

    # Display input signal
    console.print("[bold]Signal Validation[/]")
    input_table = Table(title="Input Signal")
    input_table.add_column("Field", style="cyan")
    input_table.add_column("Value")
    for k, v in data.items():
        input_table.add_row(k, str(v))
    console.print(input_table)

    # Parse signal
    try:
        side_str = data.get("side", "yes").lower()
        side = Side.YES if side_str == "yes" else Side.NO
        signal = Signal(
            contract_id=data["contract_id"],
            side=side,
            quantity=int(data.get("quantity", 10)),
            price_cents=int(data.get("price_cents", 50)),
            edge_cents=int(data.get("edge_cents", 5)),
            model_prob=float(data.get("model_prob", 0.55)),
            confidence=float(data.get("confidence", 0.7)),
            strategy=data.get("strategy", "directional"),
        )
    except (KeyError, TypeError) as e:
        console.print(f"[red]Invalid signal fields: {e}[/]")
        raise typer.Exit(1) from e

    # Create risk manager from config and check signal
    cfg = load_config(config)
    risk_mgr, _vpin = create_risk_manager(cfg)
    result = risk_mgr.check_signal(signal)

    # Display result
    console.print()
    result_table = Table(title="Risk Check Result")
    result_table.add_column("Field", style="cyan")
    result_table.add_column("Value")

    status = "[green]APPROVED[/]" if result.approved else "[red]BLOCKED[/]"
    result_table.add_row("Status", status)
    result_table.add_row("Layer", result.layer or "all_passed")
    if result.reason:
        result_table.add_row("Reason", result.reason)
    result_table.add_row("Original Qty", str(result.original_quantity))
    result_table.add_row("Final Qty", str(result.signal.quantity))
    if result.reduced:
        result_table.add_row("Reduced", "[yellow]Yes[/]")

    console.print(result_table)


def paper_impl(domain: str) -> None:
    """Implementation of the 'paper' command."""
    import subprocess

    if domain != "equities":
        console.print(f"[yellow]Paper shortcut only supports equities (got: {domain})[/]")
        console.print("Use: sibyl run --paper --config configs/paper_<domain>.toml")
        raise typer.Exit(1)

    # Pre-flight checks
    model_path = Path("models/equities_v1")
    if not (model_path / "model.json").exists():
        console.print("[red]Model not found at models/equities_v1/[/]")
        console.print("Train first: sibyl train equities --preset value --boruta")
        raise typer.Exit(1)

    # Determine exchange: prefer Public.com if configured, fall back to Alpaca
    exchange = "alpaca"
    if os.environ.get("PUBLIC_API_SECRET") and os.environ.get("PUBLIC_ACCOUNT_ID"):
        exchange = "public"
    elif not os.environ.get("ALPACA_API_KEY"):
        console.print("[red]No exchange credentials found.[/]")
        console.print("Set PUBLIC_API_SECRET + PUBLIC_ACCOUNT_ID (preferred)")
        console.print("  or ALPACA_API_KEY + ALPACA_SECRET_KEY")
        raise typer.Exit(1)

    config_path = Path("configs/paper_equities.toml")
    if not config_path.exists():
        console.print(f"[red]Config not found: {config_path}[/]")
        raise typer.Exit(1)

    # Show current top picks before starting
    exchange_label = "Public.com" if exchange == "public" else "Alpaca"
    console.print("[bold green]Sibyl Paper Trading -- Equities Value[/]")
    console.print(f"  Config:   [cyan]{config_path}[/]")
    console.print(f"  Model:    [cyan]{model_path}[/]")
    console.print(f"  Exchange: [cyan]{exchange_label}[/]")
    console.print("  Mode:     [cyan]paper[/]")
    console.print()

    # Launch paper trader
    cmd = [
        "uv",
        "run",
        "sibyl",
        "run",
        "--paper",
        "--exchange",
        exchange,
        "--config",
        str(config_path),
        "--domain",
        "equities",
        "--yes",
    ]
    console.print(f"[dim]Running: {' '.join(cmd)}[/]")
    subprocess.run(cmd)


def compare_impl(
    asset: str | None,
    min_diff: int,
    output: str | None,
    demo: bool,
) -> None:
    """Implementation of the 'compare' command."""
    import asyncio

    async def _run_compare() -> None:
        import httpx

        from sibyl.domains.crypto.contract_registry import UnifiedContractRegistry
        from sibyl.domains.crypto.market_scanner import CryptoMarketScanner
        from sibyl.domains.crypto.polymarket_scanner import (
            GAMMA_BASE_URL,
            PolymarketCryptoScanner,
        )
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient as KClient

        # Kalshi client (requires credentials)
        try:
            auth = KalshiAuth.from_env()
            kalshi = KClient(auth=auth, demo=demo)
        except Exception as e:
            console.print(f"[red]Kalshi auth failed: {e}[/]")
            console.print("[dim]Set KALSHI_KEY_ID and KALSHI_PRIVATE_KEY env vars.[/]")
            raise typer.Exit(1) from e

        # Gamma client (public, no auth)
        gamma = httpx.AsyncClient(base_url=GAMMA_BASE_URL, timeout=30.0)

        kalshi_scanner = CryptoMarketScanner(kalshi)
        poly_scanner = PolymarketCryptoScanner(gamma_http=gamma)

        try:
            console.print("[bold green]Sibyl Compare[/] -- cross-exchange crypto prices")
            console.print("  Scanning Kalshi + Polymarket in parallel...")
            console.print()

            # Run both scanners concurrently
            kalshi_scan, poly_scan = await asyncio.gather(
                kalshi_scanner.scan(),
                poly_scanner.scan(),
            )

            console.print(
                f"  Kalshi:     [cyan]{kalshi_scan.markets_found}[/] markets "
                f"({kalshi_scan.events_searched} events)"
            )
            console.print(
                f"  Polymarket: [cyan]{poly_scan.markets_found}[/] markets "
                f"({poly_scan.events_searched} events)"
            )

            # Build unified registry
            registry = UnifiedContractRegistry()
            registry.update_from_kalshi(kalshi_scan)
            registry.update_from_polymarket(poly_scan)

            matched = registry.get_matched()

            # Filter by asset
            if asset:
                matched = [m for m in matched if m.canonical.asset == asset.upper()]

            # Filter by minimum diff
            if min_diff > 0:
                matched = [m for m in matched if abs(m.price_diff_cents or 0) >= min_diff]

            if not matched:
                console.print("\n[yellow]No matched contracts found.[/]")
                return

            # Display table
            table = Table(title=f"Cross-Exchange Matches ({len(matched)})")
            table.add_column("Asset", style="cyan")
            table.add_column("Strike", justify="right")
            table.add_column("Expiry")
            table.add_column("Dir")
            table.add_column("Kalshi", justify="right", style="yellow")
            table.add_column("Poly", justify="right", style="blue")
            table.add_column("Diff", justify="right")
            table.add_column("Spread(K)", justify="right")
            table.add_column("Spread(P)", justify="right")

            for m in matched:
                c = m.canonical
                k_info = m.exchanges.get("kalshi")
                p_info = m.exchanges.get("polymarket")
                diff = m.price_diff_cents
                diff_str = ""
                if diff is not None:
                    color = "green" if abs(diff) >= 3 else "dim"
                    diff_str = f"[{color}]{diff:+d}\u00a2[/]"

                table.add_row(
                    c.asset,
                    f"${c.strike:,}",
                    c.expiry_date,
                    c.direction[:2],
                    f"{k_info.price_yes_cents}\u00a2" if k_info else "-",
                    f"{p_info.price_yes_cents}\u00a2" if p_info else "-",
                    diff_str,
                    f"{k_info.spread_cents}\u00a2" if k_info else "-",
                    f"{p_info.spread_cents}\u00a2" if p_info else "-",
                )

            console.print()
            console.print(table)

            # Summary stats
            diffs = [abs(m.price_diff_cents or 0) for m in matched]
            avg_diff = sum(diffs) / len(diffs) if diffs else 0
            console.print(f"\n  Matched:  [cyan]{len(matched)}[/] contracts")
            console.print(f"  Avg diff: [cyan]{avg_diff:.1f}\u00a2[/]")

            # JSON output
            if output:
                data = []
                for m in matched:
                    data.append(
                        {
                            "asset": m.canonical.asset,
                            "strike": m.canonical.strike,
                            "expiry": m.canonical.expiry_date,
                            "direction": m.canonical.direction,
                            "kalshi_yes_cents": k.price_yes_cents
                            if (k := m.exchanges.get("kalshi"))
                            else None,
                            "polymarket_yes_cents": p.price_yes_cents
                            if (p := m.exchanges.get("polymarket"))
                            else None,
                            "price_diff_cents": m.price_diff_cents,
                        }
                    )
                Path(output).write_text(json.dumps(data, indent=2))
                console.print(f"\n[green]Results written to {output}[/]")

        finally:
            await kalshi.close()
            await gamma.aclose()

    try:
        asyncio.run(_run_compare())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


def arb_impl(
    paper: bool,
    config: str | None,
    scan_interval: float,
    yes: bool,
) -> None:
    """Implementation of the 'arb' command."""
    import asyncio

    from sibyl.cli import _validate_exchange_credentials
    from sibyl.config.loader import load_config

    cfg = load_config(config)
    mode = "PAPER" if paper or cfg.paper_mode else "LIVE"

    # Override scan interval from CLI
    cfg.strategies.cross_exchange_arb.enabled = True
    cfg.strategies.cross_exchange_arb.scan_interval_seconds = scan_interval

    console.print(f"[bold green]Sibyl Arb[/] starting in [bold]{mode}[/] mode")
    console.print(f"  Scan interval: [cyan]{scan_interval}s[/]")
    console.print(
        f"  Min edge:      [cyan]{cfg.strategies.cross_exchange_arb.min_edge_cents}\u00a2[/]",
    )

    if mode == "LIVE" and not yes:
        confirm = typer.confirm(
            "Cross-exchange arb will trade on BOTH exchanges. Continue?",
        )
        if not confirm:
            raise typer.Abort()

    if mode == "LIVE":
        _validate_exchange_credentials("kalshi")
        _validate_exchange_credentials("polymarket")

    from sibyl.cli.factory import create_arb_trader

    is_paper = mode == "PAPER"
    try:
        trader, orchestrator = create_arb_trader(cfg, paper=is_paper)
    except Exception as e:
        console.print(f"[red]Failed to create arb trader: {e}[/]")
        raise typer.Exit(1) from e

    if orchestrator is None:
        console.print("[yellow]No orchestrator created -- running single-exchange only.[/]")
        console.print("[dim]Enable cross_exchange_arb in config and set credentials.[/]")
        raise typer.Exit(1)

    console.print("[green]Dual-exchange arb trader ready.[/]")

    async def _run() -> None:
        await trader.start()
        await orchestrator.start()
        console.print("[green]Arb orchestrator started. Press Ctrl+C to stop.[/]")
        console.print()
        try:
            await asyncio.gather(trader.run(), orchestrator.run())
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await orchestrator.stop()
            await trader.stop()
            s = orchestrator.stats
            console.print()
            console.print("[yellow]Arb stopped.[/]")
            console.print(f"  Scans: {s['scan_count']}  Signals: {s['signals_submitted']}")
            strat = s.get("strategy", {})
            console.print(
                f"  Completed arbs: {strat.get('completed_arbs', 0)}"
                f"  Profit: {strat.get('total_profit_cents', 0)}\u00a2"
            )

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


def soak_impl(
    config: str,
    domain: str,
    duration_hours: float,
    report_interval_hours: float,
    output: str | None,
) -> None:
    """Implementation of the 'soak' command."""
    import asyncio

    from sibyl.cli.factory import create_live_trader
    from sibyl.config.loader import load_config
    from sibyl.monitoring import report as rpt

    cfg = load_config(config)

    console.print("[bold green]Sibyl Soak Test[/]")
    console.print(f"  Domain:   [cyan]{domain}[/]")
    console.print(f"  Duration: [cyan]{duration_hours}h[/]")
    console.print(f"  Reports:  every [cyan]{report_interval_hours}h[/]")
    console.print()

    try:
        trader = create_live_trader(
            cfg,
            strategy="directional",
            domain=domain,
            exchange="kalshi",
            paper=True,
        )
    except Exception as e:
        console.print(f"[red]Failed to create trader: {e}[/]")
        raise typer.Exit(1) from e

    n_contracts = len(trader._config.contract_ids)
    console.print(f"  Contracts: [cyan]{n_contracts}[/]")
    console.print()

    checkpoint_path = cfg.trader.checkpoint_path or "data/paper_state.json"

    async def _periodic_report(interval_seconds: float) -> None:
        """Print periodic reports during the soak test."""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                cp = rpt.load_checkpoint(checkpoint_path)
                summary = rpt.summarize(cp, [])
                console.print()
                console.print(rpt.format_report(summary))
                console.print()
            except FileNotFoundError:
                console.print("[dim]No checkpoint yet -- waiting...[/]")

    async def _run_soak() -> None:
        await trader.start()
        console.print(f"[green]Soak test started. Will auto-stop after {duration_hours}h.[/]")
        console.print()

        report_task = asyncio.create_task(
            _periodic_report(report_interval_hours * 3600),
        )
        try:
            await asyncio.wait_for(
                trader.run(),
                timeout=duration_hours * 3600,
            )
        except TimeoutError:
            console.print("\n[yellow]Duration reached. Stopping...[/]")
        except (KeyboardInterrupt, asyncio.CancelledError):
            console.print("\n[yellow]Interrupted. Stopping...[/]")
        finally:
            report_task.cancel()
            try:
                await report_task
            except asyncio.CancelledError:
                pass
            await trader.stop()

        # Final report
        console.print("\n[bold green]Final Soak Test Report[/]")
        try:
            cp = rpt.load_checkpoint(checkpoint_path)
            summary = rpt.summarize(cp, [])
            report_text = rpt.format_report(summary)
            console.print(report_text)

            if output:
                Path(output).write_text(report_text)
                console.print(f"\n[green]Report saved to {output}[/]")
        except FileNotFoundError:
            console.print("[red]No checkpoint found -- no trades executed?[/]")

    try:
        asyncio.run(_run_soak())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


def prices_impl(
    contract: str,
    config_path: str,
    exchange: str,
    paper: bool,
    polls: int,
    interval: float,
) -> None:
    """Implementation of the 'prices' command."""
    import asyncio

    from sibyl.config.loader import load_config
    from sibyl.execution.price_history import PriceHistoryTracker

    cfg = load_config(config_path)

    async def _poll() -> None:
        from sibyl.cli.factory import create_market_client

        client = create_market_client(cfg, exchange, paper=paper)

        # Paper client needs contract registration to respond
        if hasattr(client, "register_contract"):
            client.register_contract(contract, mid_price_cents=50)

        tracker = PriceHistoryTracker(lookback_window=max(polls, 2))

        console.print(
            f"[bold]Polling {contract}[/bold] ({polls} polls, {interval}s interval)",
        )

        for i in range(polls):
            try:
                md = await client.get_market_data(contract)
                tracker.record(contract, md.last_price_cents, md.volume_24h)
                console.print(f"  [{i + 1}/{polls}] price={md.last_price_cents}\u00a2")
            except Exception as e:
                console.print(f"  [{i + 1}/{polls}] [red]error: {e}[/red]")
            if i < polls - 1:
                await asyncio.sleep(interval)

        stats = tracker.get_stats(contract)
        if stats is None:
            console.print("[yellow]Not enough observations for stats[/yellow]")
            return

        table = Table(title=f"Price Stats: {contract}")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")
        table.add_row("Observations", str(stats.observation_count))
        table.add_row("Mean", f"{stats.mean:.2f}\u00a2")
        table.add_row("Std Dev", f"{stats.std:.4f}")
        table.add_row(
            "Z-Score",
            f"{stats.z_score:.4f}" if stats.z_score is not None else "N/A",
        )
        table.add_row(
            "Velocity",
            f"{stats.velocity:.1f}" if stats.velocity is not None else "N/A",
        )
        table.add_row(
            "Acceleration",
            f"{stats.acceleration:.1f}" if stats.acceleration is not None else "N/A",
        )
        console.print(table)

    try:
        asyncio.run(_poll())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted[/]")


def flow_impl(
    name: str,
    assets: str,
    start: str,
    val_year: int,
    output: str | None,
    data_dir: str,
    staleness_days: int,
    model_dir: str,
    tune: bool,
    mlflow_enabled: bool,
    experiment: str,
) -> None:
    """Implementation of the 'flow' command."""
    from sibyl.integrations import has_prefect

    if not has_prefect():
        console.print("[red]Prefect not installed. Run: uv pip install 'sibyl[prefect]'[/]")
        raise typer.Exit(1)

    asset_list = [a.strip().upper() for a in assets.split(",")]

    if name == "crypto-data":
        from sibyl.integrations.prefect_flows import crypto_data_flow

        console.print("[bold green]Sibyl Flow[/] -- crypto-data")
        console.print(f"  Assets: [cyan]{asset_list}[/]")
        console.print(f"  Start:  [cyan]{start}[/]")
        console.print()
        result = crypto_data_flow(assets=asset_list, data_dir=data_dir, start=start)
        for key, value in sorted(result.items()):
            console.print(f"  {key}: [cyan]{value}[/] records")

    elif name == "crypto-train":
        if not output:
            console.print(
                "[red]crypto-train requires --output[/] (e.g. [cyan]--output models/crypto_v17[/])."
            )
            console.print(
                "[yellow]No default is provided on purpose: it would regenerate "
                "a deprecated dir or overwrite the live production model.[/]"
            )
            raise typer.Exit(1)

        from sibyl.integrations.prefect_flows import crypto_train_flow

        console.print("[bold green]Sibyl Flow[/] -- crypto-train")
        console.print(f"  Val year: [cyan]{val_year}[/]")
        console.print(f"  Output:   [cyan]{output}[/]")
        if tune:
            console.print("  Tuning:   [cyan]enabled[/]")
        if mlflow_enabled:
            console.print(f"  MLflow:   [cyan]{experiment}[/]")
        console.print()
        metrics = crypto_train_flow(
            val_year=val_year,
            output=output,
            data_dir=data_dir,
            tune=tune,
            mlflow=mlflow_enabled,
            experiment=experiment,
        )
        for key, value in sorted(metrics.items()):
            if isinstance(value, float):
                console.print(f"  {key}: [cyan]{value:.4f}[/]")
            else:
                console.print(f"  {key}: [cyan]{value}[/]")

    elif name == "crypto-daily":
        from sibyl.integrations.prefect_flows import crypto_daily_flow

        console.print("[bold green]Sibyl Flow[/] -- crypto-daily")
        console.print(f"  Model dir:      [cyan]{model_dir}[/]")
        console.print(f"  Staleness days: [cyan]{staleness_days}[/]")
        console.print()
        result = crypto_daily_flow(
            data_dir=data_dir,
            model_dir=model_dir,
            staleness_days=staleness_days,
        )
        console.print(f"  Retrained: [cyan]{result['retrained']}[/]")
        if result.get("metrics"):
            for key, value in sorted(result["metrics"].items()):
                if isinstance(value, float):
                    console.print(f"  {key}: [cyan]{value:.4f}[/]")

    else:
        console.print(f"[red]Unknown flow: {name}[/]")
        console.print("Valid flows: crypto-data, crypto-train, crypto-daily")
        raise typer.Exit(1)

    console.print("\n[bold green]Flow complete![/]")


_DASHBOARD_PID = Path("/tmp/sibyl-dashboard.pid")


def dashboard_impl(
    port: int,
    host: str,
    open_browser: bool,
    background: bool,
    stop: bool,
    status: bool,
) -> None:
    """Implementation of the 'dashboard' command."""
    if status:
        _dashboard_status()
        return

    if stop:
        _dashboard_stop()
        return

    try:
        import uvicorn  # noqa: F401
    except ImportError:
        console.print("[red]Install dashboard deps: uv pip install 'sibyl[dashboard]'")
        raise typer.Exit(1)

    # Check if already running
    if _dashboard_pid_alive():
        pid = int(_DASHBOARD_PID.read_text().strip())
        console.print(f"[yellow]Dashboard already running (PID {pid}) -> http://{host}:{port}")
        raise typer.Exit(0)

    if background:
        _dashboard_start_bg(host, port, open_browser)
    else:
        _dashboard_start_fg(host, port, open_browser)


def _dashboard_pid_alive() -> bool:
    """Check if the PID file exists and the process is alive."""
    if not _DASHBOARD_PID.is_file():
        return False
    try:
        pid = int(_DASHBOARD_PID.read_text().strip())
        os.kill(pid, 0)  # signal 0 = check existence
        return True
    except (ValueError, ProcessLookupError, PermissionError, OSError):
        _DASHBOARD_PID.unlink(missing_ok=True)
        return False


def _dashboard_start_fg(host: str, port: int, open_browser: bool) -> None:
    """Start dashboard in foreground."""
    import uvicorn

    from sibyl.monitoring.ops_dashboard import create_app

    dash_app = create_app()
    _DASHBOARD_PID.write_text(str(os.getpid()))
    console.print(f"[green]Dashboard -> http://{host}:{port}")
    try:
        if open_browser:
            import threading
            import webbrowser

            threading.Timer(1.0, webbrowser.open, args=[f"http://{host}:{port}"]).start()
        uvicorn.run(dash_app, host=host, port=port, log_level="warning")
    finally:
        _DASHBOARD_PID.unlink(missing_ok=True)


def _dashboard_start_bg(host: str, port: int, open_browser: bool) -> None:
    """Fork to background and write PID file."""
    import subprocess
    import sys

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "sibyl.monitoring.ops_dashboard:_bg_app_factory",
        "--factory",
        "--host",
        host,
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _DASHBOARD_PID.write_text(str(proc.pid))
    console.print(f"[green]Dashboard started (PID {proc.pid}) -> http://{host}:{port}")

    if open_browser:
        import threading
        import webbrowser

        threading.Timer(1.5, webbrowser.open, args=[f"http://{host}:{port}"]).start()


def _dashboard_stop() -> None:
    """Stop background dashboard."""
    import signal

    if not _dashboard_pid_alive():
        console.print("[dim]Dashboard is not running.")
        return
    pid = int(_DASHBOARD_PID.read_text().strip())
    try:
        os.kill(pid, signal.SIGTERM)
        console.print(f"[green]Dashboard stopped (PID {pid}).")
    except ProcessLookupError:
        console.print("[dim]Dashboard process already exited.")
    _DASHBOARD_PID.unlink(missing_ok=True)


def _dashboard_status() -> None:
    """Print dashboard status."""
    if _dashboard_pid_alive():
        pid = int(_DASHBOARD_PID.read_text().strip())
        console.print(f"[green]Dashboard running (PID {pid})")
    else:
        console.print("[dim]Dashboard is not running.")


def allocate_impl(
    total_bankroll: int,
    log_path: str,
    output: str,
    domains: str,
    entropy_views: bool,
    checkpoint_dir: str | None,
    *,
    book_split: bool = True,
    apply_book_bias: bool = True,
    book_output: str = "data/book_allocation.json",
) -> None:
    """Implementation of the 'allocate' command."""
    from sibyl.trading.portfolio_orchestrator import (
        AllocationResult,
        OrchestratorConfig,
        PortfolioOrchestrator,
    )

    domain_list = [d.strip() for d in domains.split(",")]
    # Load allocation.toml overrides if present
    _alloc_toml: dict = {}
    import pathlib as _pathlib

    _alloc_path = _pathlib.Path("configs/allocation.toml")
    if _alloc_path.exists():
        try:
            import tomllib

            with open(_alloc_path, "rb") as _f:
                _alloc_toml = tomllib.load(_f).get("allocation", {})
        except Exception:
            pass

    config = OrchestratorConfig(
        domains=domain_list,
        total_bankroll_cents=total_bankroll,
        output_path=output,
        use_entropy_pooling=entropy_views,
        min_history_days=_alloc_toml.get("min_history_days", 30),
        use_portfolio_kelly=_alloc_toml.get("use_portfolio_kelly", False),
        portfolio_kelly_cap=_alloc_toml.get("portfolio_kelly_cap", 0.25),
        vol_targeting_enabled=_alloc_toml.get("vol_targeting_enabled", False),
        vol_target_annual=_alloc_toml.get("vol_target_annual", 0.10),
        correlation_regime_scaling=_alloc_toml.get("correlation_regime_scaling", True),
        high_corr_exposure_factor=_alloc_toml.get("high_corr_exposure_factor", 0.7),
        min_weight=_alloc_toml.get("min_weight", 0.05),
        max_weight=_alloc_toml.get("max_weight", 0.60),
        book_output_path=book_output,
        apply_book_bias=apply_book_bias,
        # Lever 2: futures-sleeve efficacy gate (clamps the futures book share
        # to its floor until the sleeve's measured returns clear a real PSR).
        futures_efficacy_gate=_alloc_toml.get("futures_efficacy_gate", True),
        futures_returns_path=_alloc_toml.get("futures_returns_path", "data/futures_returns.json"),
        futures_min_returns=_alloc_toml.get("futures_min_returns", 30),
        futures_min_psr=_alloc_toml.get("futures_min_psr", 0.5),
        futures_floor_share=_alloc_toml.get("futures_floor_share", 0.0),
    )
    orch = PortfolioOrchestrator(config)

    if checkpoint_dir is not None:
        # Auto-discover checkpoint files from directory
        ckpt_dir = Path(checkpoint_dir)
        checkpoint_paths = _discover_checkpoints(ckpt_dir, domain_list)

        if checkpoint_paths:
            console.print(f"[bold]Extracting returns from checkpoints in[/] {checkpoint_dir}")
            for domain_name, path in sorted(checkpoint_paths.items()):
                console.print(f"  {domain_name}: [cyan]{path}[/]")
            returns = PortfolioOrchestrator.extract_returns_from_checkpoints(
                checkpoint_paths=checkpoint_paths,
            )
        else:
            console.print("[yellow]No checkpoint files found, using empty returns[/]")
            returns = PortfolioOrchestrator.extract_returns(
                log_path=log_path,
                domains=domain_list,
                bankroll_cents=total_bankroll,
            )
    else:
        console.print(f"[bold]Extracting returns from[/] {log_path}")
        returns = PortfolioOrchestrator.extract_returns(
            log_path=log_path,
            domains=domain_list,
            bankroll_cents=total_bankroll,
        )

    if returns.empty or len(returns) < config.min_history_days:
        from datetime import UTC, datetime

        console.print(
            f"[yellow]Insufficient trade history "
            f"({len(returns)} days, need {config.min_history_days}). "
            f"Writing equal-weight allocation.[/]"
        )
        n = len(domain_list)
        weight = 1.0 / n
        result = AllocationResult(
            weights={d: weight for d in domain_list},
            bankroll_cents={d: total_bankroll // n for d in domain_list},
            correlation_regime=-1,
            exposure_factor=1.0,
            updated_at=datetime.now(UTC).isoformat(),
        )
    else:
        console.print(f"[bold]{len(returns)} days of history across {len(domain_list)} domains[/]")
        result = orch.allocate(returns)

    orch.save(result)

    # PR-6c / FU2: also compute + save the equity-vs-futures book split.
    # Independent of the per-domain allocation above; bias kill-switches
    # make this safe regardless of ES soak state.
    if book_split:
        # Lever 2: refresh the futures sleeve's measured daily-return series
        # from its paper book BEFORE the efficacy gate reads it. Fail-soft —
        # a missing checkpoint writes an empty series and the gate then fails
        # closed to the futures floor.
        if config.futures_efficacy_gate:
            from sibyl.trading.futures_efficacy import (
                persist_futures_psr_point,
                write_futures_returns,
            )

            n_rets = write_futures_returns(out_path=config.futures_returns_path)
            console.print(
                f"[cyan]Futures returns refreshed: {n_rets} daily returns "
                f"→ {config.futures_returns_path}[/]"
            )
            # ADR-015/021: persist the per-strategy PSR series point over the same
            # series (+ jsonl headline mirror). Same floor as the gate; fail-soft
            # inside — a measurement failure never breaks the allocation run.
            point = persist_futures_psr_point(
                min_returns=config.futures_min_returns,
                returns_path=config.futures_returns_path,
            )
            if point is not None:
                console.print(
                    f"[cyan]Futures PSR series point persisted: "
                    f"psr={point.get('psr'):.3f} n={point.get('n_observations')}[/]"
                )

        book_result = orch.allocate_book_split()
        orch.save_book_split(book_result)
        console.print(f"[cyan]Book split saved to {config.book_output_path}[/]")
        for d in config.book_domains:
            w = book_result.weights.get(d, 0.0)
            b = book_result.bankroll_cents.get(d, 0)
            console.print(f"  {d}: {w:.1%}  ${b / 100:,.0f}")
        if book_result.book_bias_applied is not None:
            bias = book_result.book_bias_applied
            tag = "applied" if bias.biased else "skipped"
            console.print(
                f"  bias {tag}: reason={bias.reason}"
                + (f"  es_mean={bias.es_mean:+.4f}" if bias.es_mean is not None else "")
            )
        if book_result.futures_efficacy_gate is not None:
            gate = book_result.futures_efficacy_gate
            tag = "CLAMPED→floor" if gate["clamped"] else "passed"
            psr = gate.get("psr")
            psr_str = f"{psr:.3f}" if psr is not None else "n/a"
            console.print(
                f"  futures efficacy gate {tag}: reason={gate['reason']}  "
                f"psr={psr_str}  n_returns={gate['n_returns']}"
            )

    console.print(f"\n[bold green]Allocation saved to {output}[/]\n")
    table = Table(title="Domain Weights")
    table.add_column("Domain", style="bold")
    table.add_column("Weight", justify="right")
    table.add_column("Bankroll", justify="right", style="green")
    for d in sorted(result.weights):
        w = result.weights[d]
        b = result.bankroll_cents[d]
        table.add_row(d, f"{w:.1%}", f"${b / 100:,.0f}")
    console.print(table)

    regime_labels = {-1: "N/A", 0: "Low", 1: "Normal", 2: "High"}
    console.print(
        f"Correlation regime: [bold]{regime_labels.get(result.correlation_regime, '?')}[/]  "
        f"Exposure factor: [bold]{result.exposure_factor:.0%}[/]"
    )


def _discover_checkpoints(
    ckpt_dir: Path,
    domains: list[str],
) -> dict[str, str]:
    """Auto-discover paper trading checkpoint files in a directory."""
    # Map known checkpoint filenames to domains
    domain_patterns: dict[str, list[str]] = {
        "crypto": ["paper_state_v11.json", "paper_state_v14.json", "paper_state_v13.json"],
        "nhl": ["paper_nhl_state.json"],
        "weather": ["paper_state_weather_v2.json", "paper_state_weather_v1.json"],
        "economics": ["paper_economics_state.json"],
        "vrp": ["paper_vrp_state.json"],
    }

    found: dict[str, str] = {}
    for domain in domains:
        patterns = domain_patterns.get(domain, [])
        # Also try generic patterns
        patterns.extend(
            [
                f"paper_state_{domain}.json",
                f"paper_{domain}_state.json",
            ]
        )
        for pattern in patterns:
            path = ckpt_dir / pattern
            if path.exists():
                found[domain] = str(path)
                break

    return found


def report_impl(
    checkpoint: str,
    log: str | None,
    last_n: int,
) -> None:
    """Implementation of the 'report' command."""
    from sibyl.monitoring import report as rpt

    # Load checkpoint
    try:
        cp = rpt.load_checkpoint(checkpoint)
    except FileNotFoundError:
        console.print(f"[red]Checkpoint not found: {checkpoint}[/]")
        console.print("[dim]Run paper trading first, or specify --checkpoint PATH[/]")
        raise typer.Exit(1) from None

    # Auto-detect trade log path
    log_path = log
    if log_path is None:
        # Try common locations
        for candidate in ("logs/trades.jsonl", "data/trades.jsonl"):
            if Path(candidate).is_file():
                log_path = candidate
                break

    events = rpt.load_trade_log(log_path) if log_path else []
    summary = rpt.summarize(cp, events)
    console.print(rpt.format_report(summary))


def execution_report_impl(shortfall_path: str) -> None:
    """Implementation of the 'execution-report' command."""
    from sibyl.monitoring.implementation_shortfall import (
        ImplementationShortfallTracker,
    )

    tracker = ImplementationShortfallTracker()
    tracker.load(shortfall_path)

    history = tracker.get_history()
    stats = tracker.get_stats()

    if stats.n_fills == 0:
        console.print("[yellow]No shortfall data found.[/]")
        return

    # Summary table
    summary = Table(title="Implementation Shortfall Summary")
    summary.add_column("Metric", style="cyan")
    summary.add_column("Value", style="green")
    summary.add_row("Total fills", str(stats.n_fills))
    summary.add_row("Mean total shortfall", f"{stats.mean_total_bps:.1f} bps")
    summary.add_row("Mean delay cost", f"{stats.mean_total_bps - stats.mean_impact_bps:.1f} bps")
    summary.add_row("Mean impact cost", f"{stats.mean_impact_bps:.1f} bps")
    summary.add_row("Mean delay", f"{stats.mean_delay_seconds:.2f}s")
    console.print(summary)

    # Per-fill detail table (last 20 fills)
    detail = Table(title="Recent Fills (last 20)")
    detail.add_column("Contract", style="cyan")
    detail.add_column("Side")
    detail.add_column("Total (bps)", justify="right")
    detail.add_column("Delay (bps)", justify="right")
    detail.add_column("Impact (bps)", justify="right")
    detail.add_column("Latency (s)", justify="right")

    for r in history[-20:]:
        total_style = "red" if r.total_bps > 0 else "green"
        detail.add_row(
            r.contract_id,
            r.side,
            f"[{total_style}]{r.total_bps:.1f}[/]",
            f"{r.delay_bps:.1f}",
            f"{r.impact_bps:.1f}",
            f"{r.delay_seconds:.2f}",
        )

    console.print(detail)


def train_ppo_impl(
    log_dir: str,
    output: str,
    timesteps: int,
) -> None:
    """Implementation of the 'train-ppo' command."""
    try:
        from sibyl.trading.ppo_tuner import PPOStrategyTuner, PPOTunerConfig
    except ImportError:
        console.print("[red]stable-baselines3 not installed. Run: pip install 'sibyl[rl]'[/]")
        raise typer.Exit(1)

    console.print(f"[bold green]Training PPO tuner[/] from {log_dir}")
    console.print(f"  Timesteps: {timesteps}")
    console.print(f"  Output:    {output}")

    tuner = PPOStrategyTuner(
        config=PPOTunerConfig(
            enabled=True,
            offline_log_dir=log_dir,
            offline_training_steps=timesteps,
        ),
    )
    try:
        metrics = tuner.train_offline()
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1) from e

    tuner.save(output)
    console.print(f"\n[green]PPO model saved to {output}[/]")
    for k, v in metrics.items():
        console.print(f"  {k}: {v}")


def version_impl() -> None:
    """Implementation of the 'version' command."""
    from sibyl import __version__

    console.print(f"sibyl {__version__}")
