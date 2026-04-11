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
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.table import Table

from sibyl.constants import IPC_BASE_DIR

if TYPE_CHECKING:
    from sibyl.domains.nfl.market_scanner import ScanResult, ScanSummary


def _bootstrap_env() -> None:
    """Load .env into os.environ early so all commands can read credentials.

    In test mode (SIBYL_TEST_MODE=1), only DB_* keys are injected to
    prevent contamination (e.g. ANTHROPIC_API_KEY leaking into tests
    that assert heuristic fallback when LLM is unavailable).
    """
    env_file = Path(__file__).resolve().parents[3] / ".env"
    test_mode = os.environ.get("SIBYL_TEST_MODE") == "1"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if k not in os.environ:
                    if test_mode and not k.startswith("DB_"):
                        continue
                    os.environ[k] = v


_bootstrap_env()


def _validate_exchange_credentials(exchange: str) -> None:
    """Validate that required exchange credentials are present.

    Raises typer.Exit(1) with actionable error if credentials are missing.
    """
    if exchange == "kalshi":
        key_id = os.environ.get("KALSHI_KEY_ID", "")
        private_key = os.environ.get("KALSHI_PRIVATE_KEY", "")
        if not key_id or not private_key:
            console.print("[red]Missing Kalshi credentials.[/]")
            if not key_id:
                console.print("  Set KALSHI_KEY_ID environment variable")
            if not private_key:
                console.print("  Set KALSHI_PRIVATE_KEY environment variable")
            raise typer.Exit(1)

    elif exchange == "polymarket":
        missing = []
        for var in (
            "POLYMARKET_API_KEY",
            "POLYMARKET_API_SECRET",
            "POLYMARKET_PASSPHRASE",
            "POLYMARKET_ADDRESS",
        ):
            if not os.environ.get(var, ""):
                missing.append(var)
        if missing:
            console.print("[red]Missing Polymarket credentials.[/]")
            for var in missing:
                console.print(f"  Set {var} environment variable")
            console.print("[dim]See docs/POLYMARKET_SETUP.md for setup guide.[/]")
            raise typer.Exit(1)

        # Validate address format
        address = os.environ.get("POLYMARKET_ADDRESS", "")
        if not address.startswith("0x") or len(address) != 42:
            console.print(
                f"[red]Invalid POLYMARKET_ADDRESS: {address!r}[/]\n"
                "  Must be a 42-character hex address starting with 0x"
            )
            raise typer.Exit(1)


app = typer.Typer(
    name="sibyl",
    help="Sibyl — domain-agnostic prediction market trading system",
    no_args_is_help=True,
)
console = Console()

# Valid option values for CLI validation
VALID_DOMAINS = ("nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities")
VALID_EXCHANGES = ("kalshi", "polymarket", "alpaca", "kraken", "ibkr", "public", "paper")
VALID_STRATEGIES = (
    "directional",
    "market_maker",
    "hybrid",
    "arbitrage",
    "stat_arb",
    "cross_exchange_arb",
    "longshot_fader",
    "mean_reversion",
    "microarb",
    "vrp_harvest",
)


def _validate_option(value: str, valid: tuple[str, ...], label: str) -> None:
    """Validate a CLI option against a set of allowed values.

    Raises typer.BadParameter with a helpful message listing valid options.
    """
    if value and value not in valid:
        valid_list = ", ".join(valid)
        console.print(
            f"[red]Invalid {label}: [bold]{value}[/bold][/]\n  Valid options: {valid_list}"
        )
        raise typer.Exit(1)


def _auto_register_model(output_dir: str, domain: str, metrics: dict) -> None:
    """Register a newly trained model in the registry as experimental."""
    try:
        from sibyl.models.registry import ModelRegistry

        registry_path = Path(output_dir).parent / "registry.json"
        registry = ModelRegistry(path=registry_path)
        scanned = ModelRegistry.scan_models_dir(
            models_dir=Path(output_dir).parent,
            registry_path=registry_path,
        )
        model_id = Path(output_dir).name
        entry = scanned.get(model_id)
        if entry is not None:
            # Preserve existing status if already registered, else experimental
            existing = registry.get(model_id)
            if existing is None:
                entry.status = "experimental"
            registry.register(entry)
            console.print(
                f"\n[dim]Registered [cyan]{model_id}[/] ({entry.status}) in {registry_path}[/]",
            )
    except Exception as e:
        # Registry failure should never block training
        console.print(f"[dim]Registry update skipped: {e}[/]")


@app.command()
def run(
    strategy: str = typer.Option(
        "directional",
        help="Strategy: directional, arbitrage, stat_arb, market_maker, hybrid",
    ),
    domain: str = typer.Option("", help="Domain plugin to use (default: from config or 'nfl')"),
    exchange: str = typer.Option("kalshi", help="Exchange to trade on"),
    paper: bool = typer.Option(True, help="Paper trading mode (simulated)"),
    config: str | None = typer.Option(None, help="Path to config file"),
    log_level: str = typer.Option("INFO", "--log-level", help="Log level (DEBUG/INFO/WARNING)"),
    log_format: str | None = typer.Option(
        None,
        "--log-format",
        help="Log format: json or pretty (auto-detect if omitted)",
    ),
    streaming: bool = typer.Option(
        False,
        "--streaming",
        help="Enable WebSocket streaming (real-time ticks, reduced polling)",
    ),
    ppo_tuner: bool = typer.Option(
        False,
        "--ppo-tuner",
        help="Enable PPO strategy tuner (RL parameter adjustment)",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip confirmation prompt (for headless/systemd)",
    ),
) -> None:
    """Run a trading strategy."""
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
    _validate_option(domain, VALID_DOMAINS, "domain")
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

    if mode == "LIVE" and not yes:
        confirm = typer.confirm("You are about to trade with REAL money. Continue?")
        if not confirm:
            raise typer.Abort()

    # Validate exchange credentials before starting
    if mode == "LIVE":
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
                        f" @{price}¢ edge={edge}¢{prob_str}"
                    )
                else:
                    reason = sig.get("reason", "?")
                    console.print(
                        f"  [dim]{side:>3} {qty:>3}x {short} @{price}¢ BLOCKED: {reason}[/]"
                    )
        elif cycle > 0:
            n_pos = s.get("position_count", 0)
            n_contracts = len(inner_trader._config.contract_ids)
            if n_pos > 0 and n_pos >= n_contracts:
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


# ── Monitor subcommands ──────────────────────────────────────────────
monitor_app = typer.Typer(help="Autonomous paper trading monitor.")
app.add_typer(monitor_app, name="monitor")


def _create_monitor_engine(
    config: str | None,
) -> Any:
    """Build a PaperMonitorEngine from config."""
    from sibyl.config.loader import load_config
    from sibyl.monitoring.paper_monitor import PaperMonitorEngine

    cfg = load_config(config)
    return PaperMonitorEngine(
        log_dir=cfg.monitoring.log_dir or "logs/trading",
        checkpoint_path=cfg.trader.checkpoint_path or "data/paper_state.json",
        monitor_config=cfg.monitor,
    )


@monitor_app.command()
def check(
    config: str | None = typer.Option(None, help="Path to config file"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Evaluate only, don't act"),
) -> None:
    """Run one monitor cycle (collect → evaluate → execute)."""
    engine = _create_monitor_engine(config)
    result = engine.run_cycle(dry_run=dry_run)

    if dry_run:
        console.print("[yellow]DRY RUN — no actions taken[/]")

    # Display readings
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

    # Display rules
    for rule in result.rules:
        if rule.triggered:
            console.print(f"  [red]✗[/] {rule.rule_name}: {rule.action} — {rule.detail}")
        else:
            console.print(f"  [green]✓[/] {rule.rule_name}")

    if result.actions_taken:
        console.print(f"\n[bold]Actions:[/] {', '.join(result.actions_taken)}")
    else:
        console.print("\n[dim]No actions taken.[/]")


@monitor_app.command()
def status(
    config: str | None = typer.Option(None, help="Path to config file"),
) -> None:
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
                console.print(f"  {r['rule']}: {r.get('action', '')} — {r.get('detail', '')}")
        else:
            console.print("  [green]All rules passed[/]")


@monitor_app.command()
def reset(
    config: str | None = typer.Option(None, help="Path to config file"),
) -> None:
    """Clear all monitor overrides."""
    engine = _create_monitor_engine(config)
    engine.reset()
    console.print("[green]All overrides cleared.[/]")


@monitor_app.command()
def history(
    config: str | None = typer.Option(None, help="Path to config file"),
    last: int = typer.Option(10, "--last", help="Number of recent entries"),
) -> None:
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
            f"{'→ ' + ', '.join(actions) if actions else '[dim]no action[/]'}"
        )


@app.command()
def validate(
    signal_json: str = typer.Argument(help="Signal as JSON string"),
    config: str | None = typer.Option(None, help="Path to config file"),
) -> None:
    """Validate a trading signal through the risk pipeline."""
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


config_app = typer.Typer(name="config", help="Configuration management")
app.add_typer(config_app, name="config")


@config_app.command("show")
def config_show(
    config: str | None = typer.Option(None, "--config", "-c", help="Config file path"),
) -> None:
    """Show current configuration."""
    from sibyl.config.loader import load_config

    cfg = load_config(config)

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

    table.add_row("Trader", "mode", cfg.trader.mode)
    table.add_row("Trader", "poll_interval_seconds", str(cfg.trader.poll_interval_seconds))
    table.add_row("Trader", "contract_ids", str(len(cfg.trader.contract_ids)))

    console.print(table)


@config_app.command("validate")
def config_validate(
    config: str | None = typer.Option(None, "--config", "-c", help="Config file path"),
    strict: bool = typer.Option(False, "--strict", help="Reject unknown keys"),
) -> None:
    """Validate configuration and report issues.

    Checks config sources, exchange credentials, domain model paths,
    and risk thresholds. With --strict, unknown TOML keys cause an error.
    """
    from sibyl.config.loader import config_sources, load_config

    warnings: list[str] = []

    # --- 1. Show config sources ---
    console.print("[bold green]Config Sources[/]")
    sources_table = Table()
    sources_table.add_column("Source", style="cyan")
    sources_table.add_column("Path")
    sources_table.add_column("Status")
    for label, path, exists in config_sources():
        status = "[green]found[/]" if exists else "[dim]not found[/]"
        sources_table.add_row(label, str(path), status)
    if config:
        sources_table.add_row("explicit", config, "[green]specified[/]")
    console.print(sources_table)
    console.print()

    # --- 2. Load config (strict mode raises on unknown keys) ---
    try:
        cfg = load_config(config, strict=strict)
    except ValueError as exc:
        console.print(f"[red]Strict validation error:[/] {exc}")
        raise typer.Exit(1)

    # --- 3. Check exchange credentials ---
    console.print("[bold green]Exchange Credentials[/]")
    exchange_table = Table()
    exchange_table.add_column("Exchange", style="cyan")
    exchange_table.add_column("Status")

    # Kalshi
    kalshi_ok = bool(cfg.exchange_kalshi.api_key)
    exchange_table.add_row(
        "Kalshi",
        "[green]configured[/]" if kalshi_ok else "[yellow]not configured[/]",
    )
    if not kalshi_ok:
        warnings.append("Kalshi API key is empty")

    # Polymarket
    poly_ok = bool(cfg.exchange_polymarket.api_key)
    exchange_table.add_row(
        "Polymarket",
        "[green]configured[/]" if poly_ok else "[yellow]not configured[/]",
    )
    if not poly_ok:
        warnings.append("Polymarket API key is empty")

    # Kraken
    kraken_ok = bool(cfg.exchange_kraken.api_key)
    exchange_table.add_row(
        "Kraken",
        "[green]configured[/]" if kraken_ok else "[yellow]not configured[/]",
    )
    if not kraken_ok:
        warnings.append("Kraken API key is empty")

    # IBKR (socket-based — just note connection target)
    ibkr_info = f"{cfg.exchange_ibkr.host}:{cfg.exchange_ibkr.port}"
    ibkr_label = f"[green]{ibkr_info}[/]"
    if cfg.exchange_ibkr.paper:
        ibkr_label += " [dim](paper)[/]"
    exchange_table.add_row("IBKR", ibkr_label)

    # Alpaca
    alpaca_ok = bool(cfg.exchange_alpaca.api_key)
    exchange_table.add_row(
        "Alpaca",
        "[green]configured[/]" if alpaca_ok else "[yellow]not configured[/]",
    )
    if not alpaca_ok:
        warnings.append("Alpaca API key is empty")

    # Public.com
    public_ok = bool(cfg.exchange_public.api_secret)
    exchange_table.add_row(
        "Public.com",
        "[green]configured[/]" if public_ok else "[yellow]not configured[/]",
    )
    if not public_ok:
        warnings.append("Public.com API secret is empty")

    console.print(exchange_table)
    console.print()

    # --- 4. Check domain model_dir paths ---
    if cfg.domains:
        console.print("[bold green]Domain Model Paths[/]")
        domain_table = Table()
        domain_table.add_column("Domain", style="cyan")
        domain_table.add_column("Enabled")
        domain_table.add_column("model_dir")
        domain_table.add_column("Status")
        from pathlib import Path

        for name, dcfg in cfg.domains.items():
            enabled_str = "[green]yes[/]" if dcfg.enabled else "[dim]no[/]"
            if dcfg.enabled and dcfg.model_dir:
                exists = Path(dcfg.model_dir).exists()
                status = "[green]exists[/]" if exists else "[red]missing[/]"
                if not exists:
                    warnings.append(f"Domain {name}: model_dir {dcfg.model_dir!r} does not exist")
            elif dcfg.enabled and not dcfg.model_dir:
                status = "[yellow]not set[/]"
            else:
                status = "[dim]--[/]"
            domain_table.add_row(name, enabled_str, dcfg.model_dir or "(default)", status)
        console.print(domain_table)
        console.print()

    # --- 5. Risk thresholds summary ---
    console.print("[bold green]Risk Thresholds[/]")
    risk_table = Table()
    risk_table.add_column("Parameter", style="cyan")
    risk_table.add_column("Value")
    risk_table.add_row("bankroll_cents", f"${cfg.risk.bankroll_cents / 100:,.2f}")
    risk_table.add_row("max_daily_loss_pct", f"{cfg.risk.max_daily_loss_pct:.0%}")
    risk_table.add_row("max_drawdown_pct", f"{cfg.risk.max_drawdown_pct:.0%}")
    risk_table.add_row("max_total_exposure_pct", f"{cfg.risk.max_total_exposure_pct:.0%}")
    risk_table.add_row("kill_switch", str(cfg.risk.enforce_kill_switch))
    risk_table.add_row("cvar_gate", str(cfg.risk.enforce_cvar_gate))
    risk_table.add_row("vpin_gate", str(cfg.risk.enforce_vpin_gate))
    risk_table.add_row("flash_crash", str(cfg.risk.enforce_flash_crash))
    console.print(risk_table)
    console.print()

    # --- 6. Summary ---
    if warnings:
        console.print(f"[yellow]Config has {len(warnings)} warning(s):[/]")
        for w in warnings:
            console.print(f"  [yellow]- {w}[/]")
    else:
        console.print("[green]Config valid[/]")


@app.command()
def ingest(
    domain: str = typer.Argument(help="Domain (nfl)"),
    source: str = typer.Argument(
        help="Data source: pbp, schedule, injuries, tracking, bulk, "
        "odds, odds-backfill, scores, qbr, qbr-history, "
        "coaching, coaching-staff, news, all",
    ),
    season: int | None = typer.Option(None, help="Season year (default: current)"),
    week: int | None = typer.Option(None, help="Week number (for odds/scores/qbr)"),
    seasons: str | None = typer.Option(None, help="Comma-separated seasons (for bulk ingesters)"),
    start_season: int | None = typer.Option(
        None,
        help="Start season (for backfill/coaching-staff)",
    ),
    end_season: int | None = typer.Option(None, help="End season (for backfill/coaching-staff)"),
    backfill: bool = typer.Option(False, help="Backfill mode for QBR/news (all weeks in range)"),
    tickers: str | None = typer.Option(None, help="Comma-separated stock tickers (equities only)"),
    lookback_days: int = typer.Option(
        1100,
        "--lookback-days",
        help="Price lookback in days (equities, 2500=~10yr)",
    ),
    include_boxscores: bool = typer.Option(False, help="Include per-game boxscores (MLB only)"),
    include_statcast: bool = typer.Option(
        False,
        help="Include Statcast batting/pitching (MLB only)",
    ),
) -> None:
    """Ingest data for a domain."""
    import asyncio
    import subprocess

    if domain == "crypto":
        _ingest_crypto(source, season, console)
        return

    if domain == "mlb":
        _ingest_mlb(
            seasons,
            console,
            include_boxscores=include_boxscores,
            include_statcast=include_statcast,
        )
        return

    if domain == "nhl":
        _ingest_nhl(seasons, console)
        return

    if domain == "equities":
        _ingest_equities(source, tickers, console, lookback_days=lookback_days)
        return

    if domain != "nfl":
        console.print(f"[red]Unknown domain: {domain}. Valid: nfl, crypto, mlb, nhl, equities[/]")
        raise typer.Exit(1)

    # R-based ingestion sources
    r_sources = {
        "pbp": "ingest_pbp.R",
        "schedule": "ingest_current_season.R",
        "injuries": "ingest_injuries.R",
        "tracking": "ingest_tracking.R",
        "qbr-history": "ingest_qbr.R",
        "coaching": "ingest_coaching.R",
        "bulk": "ingest_bulk.R",
    }

    # Python-based ingestion sources
    py_sources = {"odds", "odds-backfill", "scores", "qbr", "coaching-staff", "news"}

    ingestion_dir = Path(__file__).resolve().parent.parent / "domains" / "nfl" / "ingestion"

    # Handle "all" orchestrator
    if source == "all":
        _ingest_all(ingestion_dir, season, console)
        return

    if source in r_sources:
        script = ingestion_dir / r_sources[source]
        if not script.exists():
            console.print(f"[red]R script not found: {script}[/]")
            raise typer.Exit(1)

        cmd = ["Rscript", str(script)]
        if seasons is not None:
            cmd.extend(["--seasons", seasons])
        elif season is not None:
            cmd.extend(["--season", str(season)])

        console.print(f"[bold green]Ingesting[/] {source} via [cyan]{r_sources[source]}[/]")
        result = subprocess.run(cmd, capture_output=False)
        if result.returncode != 0:
            console.print(f"[red]Ingestion failed with exit code {result.returncode}[/]")
            raise typer.Exit(result.returncode)

    elif source in py_sources:
        if source == "coaching-staff":
            _ingest_coaching_staff(start_season or 2018, end_season or 2024, console)
            return

        if source == "qbr" and backfill:
            _ingest_qbr_backfill(start_season or 2006, end_season or 2025, console)
            return

        if source == "odds-backfill":
            _ingest_odds_backfill(start_season or 2022, end_season or 2024, console)
            return

        if source == "news":
            _ingest_news(season, week, backfill, console)
            return

        if season is None or week is None:
            console.print("[red]--season and --week are required for Python ingesters[/]")
            raise typer.Exit(1)

        console.print(f"[bold green]Ingesting[/] {source} for season={season} week={week}")

        if source == "odds":
            from sibyl.domains.nfl.ingestion.odds_ingest import OddsConfig, OddsIngester

            config = OddsConfig.from_env()
            if not config.api_key:
                console.print("[red]ODDS_API_KEY environment variable is required[/]")
                raise typer.Exit(1)
            ingester = OddsIngester(config=config)
            try:
                count = asyncio.run(ingester.ingest(season=season, week=week))
            finally:
                asyncio.run(ingester.close())

        elif source == "scores":
            from sibyl.domains.nfl.ingestion.scores_ingest import ScoresIngester

            scores_ing = ScoresIngester()
            try:
                count = asyncio.run(scores_ing.ingest(season=season, week=week))
            finally:
                asyncio.run(scores_ing.close())

        elif source == "qbr":
            from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester

            qbr_ing = QBRIngester()
            try:
                count = asyncio.run(qbr_ing.ingest(season=season, week=week))
            finally:
                asyncio.run(qbr_ing.close())

        console.print(f"[green]Done.[/] {count} records processed.")

    else:
        valid = sorted(list(r_sources.keys()) + list(py_sources) + ["all"])
        console.print(f"[red]Unknown source: {source}[/]")
        console.print(f"Valid sources: {', '.join(valid)}")
        raise typer.Exit(1)


def _ingest_coaching_staff(start_season: int, end_season: int, console: Console) -> None:
    """Run PFR coaching scraper for OC/DC data."""
    console.print(f"[bold green]Scraping[/] coaching staff from PFR ({start_season}-{end_season})")

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.scrape_coaching import CoachingScraper, load_into_db

    scraper = CoachingScraper()
    records = scraper.scrape_all(start_season, end_season)

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    try:
        stored = load_into_db(records, db)
        console.print(f"[green]Done.[/] {stored} coaching records stored.")
    finally:
        db.close()


def _ingest_qbr_backfill(start_season: int, end_season: int, console: Console) -> None:
    """Backfill QBR via ESPN API across all seasons/weeks."""
    import asyncio

    console.print(f"[bold green]Backfilling[/] QBR via ESPN API ({start_season}-{end_season})")

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    ingester = QBRIngester(db=db)
    try:
        count = asyncio.run(ingester.backfill(start_season, end_season))
        console.print(f"[green]Done.[/] {count} QBR records backfilled.")
    finally:
        asyncio.run(ingester.close())
        db.close()


def _ingest_odds_backfill(start_season: int, end_season: int, console: Console) -> None:
    """Backfill historical odds via The Odds API (targeted — only missing data)."""
    import asyncio

    console.print(f"[bold green]Backfilling[/] historical odds ({start_season}-{end_season})")

    from sibyl.domains.nfl.ingestion.backfill_odds import run_backfill

    seasons = list(range(start_season, end_season + 1))
    asyncio.run(run_backfill(seasons=seasons, resume=True))
    console.print("[green]Done.[/] Odds backfill complete.")


def _ingest_news(
    season: int | None,
    week: int | None,
    backfill: bool,
    console: Console,
) -> None:
    """Ingest NFL news articles into semantic_news."""
    import asyncio

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.ingest_news import NewsIngester

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    ingester = NewsIngester(db=db)

    try:
        if backfill:
            if season is None:
                from datetime import date

                today = date.today()
                season = today.year if today.month >= 9 else today.year - 1
            console.print(f"[bold green]Backfilling[/] news for season {season}")
            s = season

            async def _run() -> int:
                try:
                    return await ingester.backfill(s)
                finally:
                    await ingester.close()

        elif season is not None and week is not None:
            console.print(f"[bold green]Ingesting[/] news for all teams S{season}W{week}")
            s, w = season, week

            async def _run() -> int:
                try:
                    return await ingester.ingest_all_teams(s, w)
                finally:
                    await ingester.close()

        else:
            console.print("[red]--season and --week required (or use --backfill)[/]")
            raise typer.Exit(1)
        count = asyncio.run(_run())
        console.print(f"[green]Done.[/] {count} news articles stored.")
    finally:
        db.close()


def _ingest_all(ingestion_dir: Path, season: int | None, console: Console) -> None:
    """Run all NFL ingestion in correct order."""
    import subprocess

    yr = season
    if yr is None:
        from datetime import date

        today = date.today()
        yr = today.year if today.month >= 9 else today.year - 1

    rscript = "Rscript"
    s = str(yr)
    steps = [
        ("schedule", [rscript, str(ingestion_dir / "ingest_current_season.R"), "--season", s]),
        ("injuries", [rscript, str(ingestion_dir / "ingest_injuries.R"), "--season", s]),
        ("tracking", [rscript, str(ingestion_dir / "ingest_tracking.R"), "--season", s]),
        ("coaching (HC)", [rscript, str(ingestion_dir / "ingest_coaching.R"), "--season", s]),
        ("qbr-history", [rscript, str(ingestion_dir / "ingest_qbr.R"), "--season", s]),
        ("bulk (rosters+)", [rscript, str(ingestion_dir / "ingest_bulk.R"), "--seasons", s]),
    ]

    console.print(f"[bold green]Sibyl Ingest All[/] for season {yr}")
    console.print(f"Running {len(steps)} ingestion steps...\n")

    for name, cmd in steps:
        console.print(f"  [{name}] ", end="")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            console.print("[green]OK[/]")
        else:
            console.print(f"[red]FAILED[/] (exit {result.returncode})")
            if result.stderr:
                console.print(f"    {result.stderr[:200]}")

    console.print(f"\n[green]All ingestion steps complete for season {yr}[/]")


def _ingest_crypto(source: str, _season: int | None, console: Console) -> None:
    """Handle crypto data ingestion commands."""
    import asyncio

    if source != "prices":
        console.print(f"[red]Unknown crypto source: {source}[/]")
        console.print("Valid sources: prices")
        raise typer.Exit(1)

    from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore()
    fetcher = CryptoDataFetcher()

    async def _fetch_all() -> int:
        total = 0
        try:
            for asset in ("BTC", "ETH"):
                console.print(f"  Fetching [cyan]{asset}[/] daily OHLCV...")
                bars = await fetcher.fetch_klines(asset, "1d")
                count = store.save(asset, "1d", bars)
                console.print(f"    [green]{count}[/] rows stored")
                total += count
        finally:
            await fetcher.close()
        return total

    console.print("[bold green]Ingesting[/] crypto price data from Binance")
    total = asyncio.run(_fetch_all())
    console.print(f"[green]Done.[/] {total} total rows across all assets.")


def _ingest_mlb(
    seasons_str: str | None,
    console: Console,
    *,
    include_boxscores: bool = False,
    include_statcast: bool = False,
) -> None:
    """Handle MLB data ingestion commands."""
    from sibyl.domains.mlb.data.ingestion import MLBIngestion
    from sibyl.domains.mlb.db import MLBDatabase

    db = MLBDatabase()
    db.ensure_schema()
    ingestion = MLBIngestion(db)
    if seasons_str:
        season_list = [int(s.strip()) for s in seasons_str.split(",")]
    elif include_boxscores:
        season_list = [2022, 2023, 2024, 2025]
        console.print(
            "[yellow]No --seasons specified, defaulting to 2022-2025 for boxscore ingestion[/]"
        )
        est_mins = len(season_list) * 13
        console.print(
            f"[yellow]Estimated time: ~{est_mins} minutes "
            f"({len(season_list)} seasons × ~2400 games × 0.33s rate limit)[/]"
        )
    else:
        season_list = [2024]
    extras = []
    if include_boxscores:
        extras.append("boxscores")
    if include_statcast:
        extras.append("statcast")
    label = f" (+ {', '.join(extras)})" if extras else ""
    console.print(f"[bold green]Ingesting[/] MLB data for seasons {season_list}{label}")
    for s in season_list:
        console.print(f"  Ingesting season {s}...")
        counts = ingestion.ingest_season(
            s,
            include_boxscores=include_boxscores,
            include_statcast=include_statcast,
        )
        for table_name, count in counts.items():
            console.print(f"    {table_name}: [cyan]{count}[/] rows")
    console.print("[green]MLB ingestion complete[/]")
    db.close()


def _ingest_nhl(seasons_str: str | None, console: Console) -> None:
    """Handle NHL data ingestion commands."""
    from sibyl.domains.nhl.data.ingestion import NHLIngestion
    from sibyl.domains.nhl.db import NHLDatabase

    db = NHLDatabase()
    db.ensure_schema()
    ingestion = NHLIngestion(db)
    season_list = [int(s.strip()) for s in seasons_str.split(",")] if seasons_str else [2026]
    console.print(f"[bold green]Ingesting[/] NHL data for seasons {season_list}")
    for s in season_list:
        console.print(f"  Ingesting season {s}...")
        counts = ingestion.ingest_season(s)
        for table_name, count in counts.items():
            console.print(f"    {table_name}: [cyan]{count}[/] rows")
    console.print("[green]NHL ingestion complete[/]")
    db.close()


def _ingest_equities(
    source: str,
    tickers: str | None,
    console: Console,
    *,
    lookback_days: int = 1100,
) -> None:
    """Handle equities data ingestion commands."""
    import asyncio

    from sibyl.domains.equities.ingestion import VALID_SOURCES, EquityIngestion

    if source not in VALID_SOURCES:
        console.print(
            f"[red]Unknown source: {source}[/]\nValid: {', '.join(sorted(VALID_SOURCES))}"
        )
        raise typer.Exit(1)

    ticker_list = None
    if tickers:
        ticker_list = [t.strip().upper() for t in tickers.split(",")]

    console.print(f"[bold green]Ingesting[/] equities source: [cyan]{source}[/]")
    ingestion = EquityIngestion()
    try:
        counts = asyncio.run(
            ingestion.ingest(source, tickers=ticker_list, lookback_days=lookback_days)
        )
    finally:
        asyncio.run(ingestion.close())

    for src_name, count in counts.items():
        console.print(f"  {src_name}: [cyan]{count}[/] rows")
    console.print("[green]Equities ingestion complete[/]")


@app.command()
def db(
    action: str = typer.Argument(help="Action: init, status"),
) -> None:
    """Database management for NFL domain."""
    if action == "init":
        schema_path = (
            Path(__file__).resolve().parent.parent / "domains" / "nfl" / "ingestion" / "schema.sql"
        )
        if not schema_path.exists():
            console.print(f"[red]Schema file not found: {schema_path}[/]")
            raise typer.Exit(1)

        console.print(f"[bold green]Initializing NFL database[/] from {schema_path.name}")

        from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

        db_config = NFLDatabaseConfig.from_env()
        database = NFLDatabase(db_config)
        try:
            schema_sql = schema_path.read_text()
            database.execute(schema_sql)
            console.print("[green]Schema applied successfully.[/]")
        except Exception as e:
            console.print(f"[red]Error applying schema: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            database.close()

    elif action == "status":
        from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

        db_config = NFLDatabaseConfig.from_env()
        database = NFLDatabase(db_config)
        try:
            tables = [
                "games",
                "plays",
                "injuries",
                "team_injury_load",
                "nextgen_passing",
                "nextgen_rushing",
                "nextgen_receiving",
                "odds_history",
                "espn_qbr",
                "coaching_staff",
                "rosters_weekly",
                "snap_counts",
                "pfr_passing",
                "pfr_defense",
                "combine",
                "depth_charts",
                "ftn_charting",
                "participation",
                "semantic_news",
            ]
            table = Table(title="NFL Database Status")
            table.add_column("Table", style="cyan")
            table.add_column("Rows", justify="right")

            for tbl in tables:
                try:
                    from psycopg2 import sql

                    q = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(tbl))
                    with database.get_connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute(q)
                            row = cur.fetchone()
                    count = row[0] if row else "N/A"
                except Exception:
                    count = "[red]missing[/]"
                table.add_row(tbl, str(count))

            console.print(table)
        finally:
            database.close()

    else:
        console.print(f"[red]Unknown action: {action}[/]")
        console.print("Valid actions: init, status")
        raise typer.Exit(1)


@app.command()
def train(
    domain: str = typer.Argument(
        "nfl", help="Domain to train (nfl, crypto, mlb, nhl, weather, equities, economics)"
    ),
    seasons: str = typer.Option("2022,2023,2024", help="Comma-separated training seasons (NFL)"),
    val_season: int = typer.Option(2025, help="Validation season/year (temporal holdout)"),
    output: str | None = typer.Option(None, help="Output directory for model artifacts"),
    data_dir: str = typer.Option("data/crypto", help="Data directory (crypto)"),
    mlflow: bool = typer.Option(False, "--mlflow", help="Enable MLflow experiment tracking"),
    experiment: str = typer.Option("sibyl-training", help="MLflow experiment name"),
    tune: bool = typer.Option(False, "--tune", help="Run hyperparameter grid search"),
    include_fg: bool = typer.Option(
        False,
        "--include-fg",
        help="Include Fear & Greed features (crypto)",
    ),
    use_boruta: bool = typer.Option(
        False,
        "--boruta",
        help="BorutaSHAP feature selection (crypto)",
    ),
    use_rfe_stability: bool = typer.Option(
        False,
        "--rfe-stability",
        help="RFE stability selection (crypto)",
    ),
    denoise: bool = typer.Option(
        False,
        "--denoise",
        help="Savitzky-Golay feature denoising (crypto)",
    ),
    compute_pbo: bool = typer.Option(
        False,
        "--pbo",
        help="Compute CPCV Probability of Backtest Overfit (crypto)",
    ),
    use_target_perm: bool = typer.Option(
        False,
        "--target-perm",
        help="Target permutation feature pruning (crypto)",
    ),
    use_frac_diff: bool = typer.Option(
        False,
        "--frac-diff",
        help="Fractional differencing for stationarity (De Prado AFML Ch.5, crypto)",
    ),
    regime_moe: bool = typer.Option(
        False,
        "--regime-moe",
        help="Train per-regime CatBoost meta-stackers (crypto)",
    ),
    regime_conformal: bool = typer.Option(
        False,
        "--regime-conformal",
        help="Train per-regime conformal predictors (crypto)",
    ),
    sample_uniqueness: bool = typer.Option(
        False,
        "--sample-uniqueness",
        help="De Prado AFML sample uniqueness weights (crypto)",
    ),
    cusum_features: bool = typer.Option(
        False,
        "--cusum-features",
        help="Include CUSUM structural break features (crypto)",
    ),
    tail_augment: bool = typer.Option(
        False,
        "--tail-augment",
        help="TailGAN synthetic tail-risk augmentation (crypto, requires torch)",
    ),
    use_tft: bool = typer.Option(
        False,
        "--tft",
        help="Train TFT ensemble expert (crypto, requires torch)",
    ),
    use_chronos: bool = typer.Option(
        False,
        "--chronos",
        help="Train ChronosLite Transformer expert (crypto, requires torch)",
    ),
    use_neural_regime: bool = typer.Option(
        False,
        "--neural-regime",
        help="Train NeuralRegimeDetector via HMM distillation (crypto, requires torch)",
    ),
    use_itransformer: bool = typer.Option(
        False,
        "--itransformer",
        help="Train iTransformer ensemble expert (crypto, requires torch)",
    ),
    use_patch_tst: bool = typer.Option(
        False,
        "--patch-tst",
        help="Train PatchTST ensemble expert (crypto, requires torch)",
    ),
    use_mamba: bool = typer.Option(
        False,
        "--mamba",
        help="Train Mamba SSM ensemble expert (crypto, requires torch)",
    ),
    use_kan: bool = typer.Option(
        False,
        "--kan",
        help="Train KAN ensemble expert (crypto, requires torch)",
    ),
    use_diffusion: bool = typer.Option(
        False,
        "--diffusion",
        help="Train Diffusion (TimeGrad) ensemble expert (crypto, requires torch)",
    ),
    use_transformer_xl: bool = typer.Option(
        False,
        "--transformer-xl",
        help="Train Transformer-XL ensemble expert (crypto, requires torch)",
    ),
    use_fincast: bool = typer.Option(
        False,
        "--fincast",
        help="Train FinCast foundation model expert (crypto, requires torch)",
    ),
    use_gnn: bool = typer.Option(
        False,
        "--gnn",
        help="Train GNN cross-asset expert (crypto, requires torch)",
    ),
    use_wavenet: bool = typer.Option(
        False,
        "--wavenet",
        help="Train WaveNet ensemble expert (crypto, requires torch)",
    ),
    use_neural_stacker: bool = typer.Option(
        False,
        "--neural-stacker",
        help="Use MLP neural stacker instead of Dirichlet (crypto)",
    ),
    use_pretrain: bool = typer.Option(
        False,
        "--pretrain",
        help="Self-supervised MAE pretraining before DL experts (crypto)",
    ),
    target_mode: str = typer.Option(
        "outcome",
        "--target-mode",
        help="Target: outcome (P>K), edge_residual (label-bs), "
        "edge_class (|residual|>15¢), directional (return>0)",
    ),
    nan_filter: bool = typer.Option(
        False,
        "--nan-filter",
        help="Pre-filter features with <5%% availability before selection (crypto)",
    ),
    use_consensus: bool = typer.Option(
        False,
        "--consensus",
        help="Consensus feature selector (N=10 models, rank-based voting) (crypto)",
    ),
    v6: bool = typer.Option(
        False,
        "--v6",
        help="Use v6 structural alpha (multi-horizon, residuals, peers) (equities)",
    ),
    universe_file: str | None = typer.Option(
        None,
        "--universe-file",
        help="Path to fixed ticker universe file (equities, one ticker per line)",
    ),
    feature_allowlist_file: str | None = typer.Option(
        None,
        "--feature-allowlist-file",
        help="Path to feature allowlist file (equities, one feature per line)",
    ),
    bayesian: bool = typer.Option(
        False,
        "--bayesian",
        help="Train Bayesian expert via R/Stan (requires R + cmdstanr)",
    ),
    bayesian_test: bool = typer.Option(
        False,
        "--bayesian-test",
        help="Run Bayesian training in test mode (synthetic data, fast)",
    ),
    horizon: int = typer.Option(
        21,
        "--horizon",
        help="Target horizon in trading days (equities, default 21 ≈ 1 month)",
    ),
    ranker: str = typer.Option(
        "xgboost",
        "--ranker",
        help="Model type: xgboost (default) or lambdarank (equities)",
    ),
    preset: str = typer.Option(
        "",
        "--preset",
        help="Config preset: 'value' for buy-and-hold value investing (equities)",
    ),
    expanding: bool = typer.Option(
        False,
        "--expanding",
        help="Expanding window training (use all history, equities)",
    ),
    causal: bool = typer.Option(
        False,
        "--causal",
        help="Post-Boruta causal feature selection via PC algorithm (equities)",
    ),
    multi_horizon: bool = typer.Option(
        False,
        "--multi-horizon",
        help="Train 63d+126d+252d ensemble (equities)",
    ),
) -> None:
    """Train prediction models for a domain."""
    # --bayesian-test implies --bayesian
    if bayesian_test:
        bayesian = True

    # Economics is Bayesian-only (no XGBoost model)
    if domain == "economics":
        if not bayesian:
            console.print("[yellow]Economics only supports --bayesian training[/]")
            console.print("Usage: sibyl train economics --bayesian")
            raise typer.Exit(1)
        _train_bayesian("economics", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "crypto":
        _train_crypto(
            val_year=val_season,
            output=output,
            data_dir=data_dir,
            mlflow=mlflow,
            experiment=experiment,
            tune=tune,
            include_fg=include_fg,
            use_boruta=use_boruta,
            use_rfe_stability=use_rfe_stability,
            denoise=denoise,
            compute_pbo=compute_pbo,
            use_target_perm=use_target_perm,
            use_frac_diff=use_frac_diff,
            use_regime_moe=regime_moe,
            use_regime_conformal=regime_conformal,
            use_sample_uniqueness=sample_uniqueness,
            use_cusum_features=cusum_features,
            use_tail_augmentation=tail_augment,
            use_tft=use_tft,
            use_chronos=use_chronos,
            use_neural_regime=use_neural_regime,
            use_itransformer=use_itransformer,
            use_patch_tst=use_patch_tst,
            use_mamba=use_mamba,
            use_kan=use_kan,
            use_wavenet=use_wavenet,
            use_diffusion=use_diffusion,
            use_transformer_xl=use_transformer_xl,
            use_fincast=use_fincast,
            use_gnn=use_gnn,
            use_neural_stacker=use_neural_stacker,
            use_pretrain=use_pretrain,
            target_mode=target_mode,
            nan_filter=nan_filter,
            use_consensus=use_consensus,
        )
        if bayesian:
            _train_bayesian("crypto", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "mlb":
        _train_mlb(
            seasons=seasons,
            val_season=val_season,
            output=output,
            mlflow=mlflow,
            experiment=experiment,
            tune=tune,
        )
        if bayesian:
            _train_bayesian("mlb", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "nhl":
        _train_nhl(
            seasons=seasons,
            val_season=val_season,
            output=output,
            mlflow=mlflow,
            experiment=experiment,
            tune=tune,
        )
        if bayesian:
            _train_bayesian("nhl", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "weather":
        _train_weather(output=output, xgboost=tune, tune=tune)
        if bayesian:
            _train_bayesian("weather", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "equities":
        _train_equities(
            output=output,
            use_boruta=use_boruta,
            v6=v6,
            universe_file=universe_file,
            feature_allowlist_file=feature_allowlist_file,
            horizon_days=horizon,
            model_type=ranker,
            preset=preset,
            expanding_window=expanding,
            use_causal=causal,
            multi_horizon=multi_horizon,
        )
        if bayesian:
            _train_bayesian("equities", output_dir=output, test_mode=bayesian_test)
        return

    if domain != "nfl":
        valid = "nfl, crypto, mlb, nhl, weather, equities, economics"
        console.print(f"[red]Unknown domain: {domain}. Valid: {valid}[/]")
        raise typer.Exit(1)

    season_list = [int(s.strip()) for s in seasons.split(",")]

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.trainer import NFLModelTrainer

    db_config = NFLDatabaseConfig.from_env()
    database = NFLDatabase(db_config)

    if output:
        output_dir = output
    else:
        output_dir = str(
            Path(__file__).resolve().parent.parent
            / "domains"
            / "nfl"
            / "models"
            / "game_outcome_v2"
        )

    console.print(f"[bold green]Sibyl Train[/] — {domain.upper()} domain")
    console.print(f"  Seasons:    [cyan]{season_list}[/]")
    console.print(f"  Validation: [cyan]{val_season}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker = None
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: pip install mlflow[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "nfl", "val_season": str(val_season)},
        )

    trainer = NFLModelTrainer(db=database, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(
                        seasons=season_list,
                        val_season=val_season,
                        progress_cb=progress_cb,
                        tune=tune,
                        min_feature_importance=0.005,
                        tracker=tracker,
                    )
            else:
                metrics = trainer.train(
                    seasons=season_list,
                    val_season=val_season,
                    progress_cb=progress_cb,
                    tune=tune,
                    min_feature_importance=0.005,
                )
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            database.close()

    # Display metrics
    console.print()
    table = Table(title="Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "nfl", metrics)

    if bayesian:
        _train_bayesian("nfl", output_dir=output, test_mode=bayesian_test)


# -- Bayesian R/Stan training dispatch ----------------------------------------

# Per-domain R script resolution and CLI arg conventions
_BAYESIAN_SCRIPTS: dict[str, dict[str, Any]] = {
    "nfl": {
        "script": "train_nfl.R",
        "arg_style": "positional",  # Rscript train_nfl.R <output_dir>
        "has_test": False,
    },
    "crypto": {
        "script": "train_crypto.R",
        "arg_style": "positional",  # Rscript train_crypto.R <output_dir> [--test]
        "has_test": True,
    },
    "mlb": {
        "script": "train_mlb.R",
        "arg_style": "named",  # --output <dir> [--test]
        "has_test": True,
    },
    "nhl": {
        "script": "train_nhl.R",
        "arg_style": "named",
        "has_test": True,
    },
    "weather": {
        "script": "train_weather.R",
        "arg_style": "weather",  # --data <csv> --output <dir>
        "has_test": False,
    },
    "equities": {
        "script": "train_equities_bayesian.R",
        "arg_style": "named",
        "has_test": True,
    },
    "economics": {
        "script": "train_economics_v3.R",
        "arg_style": "named",
        "has_test": True,
    },
}

_BAYESIAN_DEFAULT_OUTPUTS: dict[str, str] = {
    "nfl": "models/nfl_bayesian_v1/bayesian",
    "crypto": "models/crypto_bayesian_v1/bayesian",
    "mlb": "models/mlb_bayesian_v1/bayesian",
    "nhl": "models/nhl_bayesian_v1/bayesian",
    "weather": "models/weather_bayesian_v1/bayesian",
    "equities": "models/equities_bayesian_v1/bayesian",
    "economics": "models/economics_bayesian_v3/bayesian",
}


def _train_bayesian(
    domain: str,
    output_dir: str | None = None,
    test_mode: bool = False,
) -> None:
    """Train a Bayesian expert via R/Stan subprocess.

    Resolves the domain-specific R script, builds the command with the
    correct arg convention, runs it, and validates the posterior.json output.
    """
    import subprocess

    spec = _BAYESIAN_SCRIPTS.get(domain)
    if spec is None:
        console.print(f"[red]No Bayesian training script for domain '{domain}'[/]")
        raise typer.Exit(1)

    # Resolve script path
    script_dir = Path(__file__).resolve().parent.parent / "domains" / domain / "bayesian"
    script_path = script_dir / spec["script"]
    if not script_path.exists():
        console.print(f"[red]R script not found: {script_path}[/]")
        raise typer.Exit(1)

    # Resolve output directory
    out = output_dir or _BAYESIAN_DEFAULT_OUTPUTS[domain]
    # For non-economics domains with XGBoost + Bayesian, nest under bayesian/
    if output_dir and not output_dir.endswith("/bayesian"):
        out = str(Path(output_dir) / "bayesian")

    # Build command based on arg convention
    cmd: list[str] = ["Rscript", str(script_path)]
    arg_style = spec["arg_style"]

    if arg_style == "positional":
        cmd.append(out)
    elif arg_style == "named":
        cmd.extend(["--output", out])
    elif arg_style == "weather":
        data_path = "data/weather/training_residuals.csv"
        if test_mode:
            # Generate minimal synthetic CSV for smoke test
            _generate_weather_test_csv(data_path)
        elif not Path(data_path).exists():
            console.print(
                f"[red]Weather training data not found: {data_path}[/]\n"
                "Run: python scripts/generate_weather_residuals.py"
            )
            raise typer.Exit(1)
        cmd.extend(["--data", data_path, "--output", out])

    if test_mode and spec["has_test"]:
        cmd.append("--test")

    console.print(f"[bold green]Sibyl Train[/] -- {domain.upper()} Bayesian expert (R/Stan)")
    console.print(f"  Script:   [cyan]{script_path.name}[/]")
    console.print(f"  Output:   [cyan]{out}[/]")
    console.print(f"  Test:     [cyan]{test_mode}[/]")
    console.print(f"  Command:  [dim]{' '.join(cmd)}[/]")
    console.print()

    # Run R subprocess
    try:
        subprocess.run(
            cmd,
            check=True,
            capture_output=False,
            timeout=7200,  # 2 hours max for MCMC
        )
    except FileNotFoundError:
        console.print(
            "[red]Rscript not found. Install R:[/]\n"
            "  pacman -S r\n"
            '  Rscript -e "renv::restore()"\n'
            '  Rscript -e "cmdstanr::install_cmdstan()"'
        )
        raise typer.Exit(1)
    except subprocess.CalledProcessError as e:
        console.print(f"[red]Bayesian training failed (exit {e.returncode})[/]")
        raise typer.Exit(1) from e
    except subprocess.TimeoutExpired:
        console.print("[red]Bayesian training timed out (2h limit)[/]")
        raise typer.Exit(1)

    # Validate output
    posterior_path = Path(out) / "posterior.json"
    if not posterior_path.exists():
        console.print(f"[yellow]Warning: posterior.json not found at {posterior_path}[/]")
        console.print("[yellow]Training may have succeeded but export step was skipped.[/]")
        return

    posterior = json.loads(posterior_path.read_text())
    diagnostics = posterior.get("diagnostics", {})
    max_rhat = diagnostics.get("max_rhat", float("inf"))
    min_ess = diagnostics.get("min_ess_bulk", 0)
    n_draws = posterior.get("n_draws", 0)
    n_features = len(posterior.get("feature_names", []))

    # Validate convergence
    if max_rhat > 1.01:
        console.print(f"[red]Convergence check FAILED: max Rhat = {max_rhat:.4f} > 1.01[/]")
        console.print("[red]Model may not have converged. Inspect diagnostics.[/]")
    else:
        console.print(f"[green]Convergence OK: max Rhat = {max_rhat:.4f}[/]")

    # Summary table
    table = Table(title=f"{domain.upper()} Bayesian Training Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")
    table.add_row("Max Rhat", f"{max_rhat:.4f}")
    table.add_row("Min ESS (bulk)", str(min_ess))
    table.add_row("Draws", str(n_draws))
    table.add_row("Features", str(n_features))
    table.add_row("Output", out)
    console.print(table)


def _generate_weather_test_csv(path: str) -> None:
    """Generate a minimal synthetic weather CSV for --bayesian-test smoke tests."""
    import csv

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    cities = ["NYC", "LAX", "ORD", "DFW"]
    seasons = ["winter", "summer"]
    rows = []
    import random

    rng = random.Random(42)
    for city in cities:
        bias = {"NYC": 1.5, "LAX": -0.5, "ORD": 2.0, "DFW": -1.0}[city]
        for season in seasons:
            seasonal = 1.0 if season == "summer" else -0.5
            for _ in range(25):
                forecast = rng.gauss(70.0, 15.0)
                observed = forecast - bias - seasonal + rng.gauss(0, 2.0)
                rows.append(
                    {
                        "city": city,
                        "season": season,
                        "forecast_temp": round(forecast, 1),
                        "observed_temp": round(observed, 1),
                    }
                )

    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["city", "season", "forecast_temp", "observed_temp"])
        writer.writeheader()
        writer.writerows(rows)

    console.print(f"[dim]Generated synthetic weather CSV: {path} ({len(rows)} rows)[/]")


def _train_crypto(
    val_year: int = 2025,
    output: str | None = None,
    data_dir: str = "data/crypto",
    mlflow: bool = False,
    experiment: str = "sibyl-training",
    tune: bool = False,
    include_fg: bool = False,
    use_boruta: bool = False,
    use_rfe_stability: bool = False,
    denoise: bool = False,
    compute_pbo: bool = False,
    use_target_perm: bool = False,
    use_frac_diff: bool = False,
    use_regime_moe: bool = False,
    use_regime_conformal: bool = False,
    use_sample_uniqueness: bool = False,
    use_cusum_features: bool = False,
    use_tail_augmentation: bool = False,
    use_tft: bool = False,
    use_chronos: bool = False,
    use_neural_regime: bool = False,
    use_itransformer: bool = False,
    use_patch_tst: bool = False,
    use_mamba: bool = False,
    use_kan: bool = False,
    use_wavenet: bool = False,
    use_diffusion: bool = False,
    use_transformer_xl: bool = False,
    use_fincast: bool = False,
    use_gnn: bool = False,
    use_neural_stacker: bool = False,
    use_pretrain: bool = False,
    target_mode: str = "outcome",
    nan_filter: bool = False,
    use_consensus: bool = False,
) -> None:
    """Train crypto XGBoost model."""
    from sibyl.domains.crypto.trainer import CryptoModelTrainer

    output_dir = output or "models/crypto_v1"

    console.print("[bold green]Sibyl Train[/] — CRYPTO domain")
    console.print(f"  Data dir:   [cyan]{data_dir}[/]")
    console.print(f"  Validation: [cyan]{val_year}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if include_fg:
        console.print("  Fear&Greed: [cyan]included[/]")
    if use_boruta:
        console.print("  Boruta:     [cyan]enabled[/]")
    if use_rfe_stability:
        console.print("  RFE Stab:   [cyan]enabled[/]")
    if denoise:
        console.print("  Denoise:    [cyan]enabled[/]")
    if compute_pbo:
        console.print("  PBO:        [cyan]enabled[/]")
    if use_target_perm:
        console.print("  TargetPerm: [cyan]enabled[/]")
    if use_frac_diff:
        console.print("  FracDiff:   [cyan]enabled[/]")
    if use_regime_moe:
        console.print("  RegimeMOE:  [cyan]enabled[/]")
    if use_regime_conformal:
        console.print("  RegimeConf: [cyan]enabled[/]")
    if use_sample_uniqueness:
        console.print("  Uniqueness: [cyan]enabled[/]")
    if use_cusum_features:
        console.print("  CUSUM:      [cyan]enabled[/]")
    if use_tail_augmentation:
        console.print("  TailGAN:    [cyan]enabled[/]")
    if use_tft:
        console.print("  TFT:        [cyan]enabled[/]")
    if use_chronos:
        console.print("  Chronos:    [cyan]enabled[/]")
    if use_neural_regime:
        console.print("  NeuralReg:  [cyan]enabled[/]")
    if use_itransformer:
        console.print("  iTransfmr:  [cyan]enabled[/]")
    if use_patch_tst:
        console.print("  PatchTST:   [cyan]enabled[/]")
    if use_mamba:
        console.print("  Mamba:      [cyan]enabled[/]")
    if use_kan:
        console.print("  KAN:        [cyan]enabled[/]")
    if use_wavenet:
        console.print("  WaveNet:    [cyan]enabled[/]")
    if use_diffusion:
        console.print("  Diffusion:  [cyan]enabled[/]")
    if use_transformer_xl:
        console.print("  TXL:        [cyan]enabled[/]")
    if use_fincast:
        console.print("  FinCast:    [cyan]enabled[/]")
    if use_gnn:
        console.print("  GNN:        [cyan]enabled[/]")
    if use_neural_stacker:
        console.print("  NeuStacker: [cyan]enabled[/]")
    if use_pretrain:
        console.print("  Pretrain:   [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker = None
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: uv pip install 'sibyl[mlflow]'[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "crypto", "val_year": str(val_year)},
        )

    trainer = CryptoModelTrainer(data_dir=data_dir, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training crypto model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task, total=total, completed=current, description=f"Processing ({current}/{total})"
            )

        try:
            train_kwargs: dict = dict(
                val_year=val_year,
                progress_cb=progress_cb,
                tune=tune,
                include_fear_greed=include_fg,
                use_boruta=use_boruta,
                use_rfe_stability=use_rfe_stability,
                denoise=denoise,
                compute_pbo=compute_pbo,
                use_target_permutation=use_target_perm,
                use_frac_diff=use_frac_diff,
                use_regime_moe=use_regime_moe,
                use_regime_conformal=use_regime_conformal,
                use_sample_uniqueness=use_sample_uniqueness,
                use_cusum_features=use_cusum_features,
                use_tail_augmentation=use_tail_augmentation,
                use_tft=use_tft,
                use_chronos=use_chronos,
                use_neural_regime=use_neural_regime,
                use_itransformer=use_itransformer,
                use_patch_tst=use_patch_tst,
                use_mamba=use_mamba,
                use_kan=use_kan,
                use_wavenet=use_wavenet,
                use_diffusion=use_diffusion,
                use_transformer_xl=use_transformer_xl,
                use_fincast=use_fincast,
                use_gnn=use_gnn,
                use_neural_stacker=use_neural_stacker,
                use_pretrain=use_pretrain,
                target_mode=target_mode,
                nan_filter=nan_filter,
                use_consensus=use_consensus,
            )
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(**train_kwargs, tracker=tracker)
            else:
                metrics = trainer.train(**train_kwargs)
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e

    console.print()
    table = Table(title="Crypto Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "crypto", metrics)


def _train_mlb(
    seasons: str = "2022,2023,2024",
    val_season: int = 2025,
    output: str | None = None,
    mlflow: bool = False,
    experiment: str = "sibyl-training",
    tune: bool = False,
) -> None:
    """Train MLB XGBoost model."""
    from sibyl.domains.mlb.db import MLBDatabase
    from sibyl.domains.mlb.trainer import MLBModelTrainer

    db = MLBDatabase()
    season_list = [int(s.strip()) for s in seasons.split(",")]
    output_dir = output or "models/mlb_v1"

    console.print("[bold green]Sibyl Train[/] -- MLB domain")
    console.print(f"  Seasons:    [cyan]{season_list}[/]")
    console.print(f"  Validation: [cyan]{val_season}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker = None
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: pip install mlflow[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "mlb", "val_season": str(val_season)},
        )

    trainer = MLBModelTrainer(db=db, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training MLB model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(
                        seasons=season_list,
                        val_season=val_season,
                        progress_cb=progress_cb,
                        tune=tune,
                        min_feature_importance=0.005,
                        tracker=tracker,
                    )
            else:
                metrics = trainer.train(
                    seasons=season_list,
                    val_season=val_season,
                    progress_cb=progress_cb,
                    tune=tune,
                    min_feature_importance=0.005,
                )
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            db.close()

    console.print()
    table = Table(title="MLB Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "mlb", metrics)


def _train_nhl(
    seasons: str = "2023,2024,2025",
    val_season: int = 2026,
    output: str | None = None,
    mlflow: bool = False,
    experiment: str = "sibyl-training",
    tune: bool = False,
) -> None:
    """Train NHL XGBoost model."""
    from sibyl.domains.nhl.db import NHLDatabase
    from sibyl.domains.nhl.trainer import NHLModelTrainer

    db = NHLDatabase()
    season_list = [int(s.strip()) for s in seasons.split(",")]
    output_dir = output or "models/nhl_v1"

    console.print("[bold green]Sibyl Train[/] -- NHL domain")
    console.print(f"  Seasons:    [cyan]{season_list}[/]")
    console.print(f"  Validation: [cyan]{val_season}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker = None
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: pip install mlflow[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "nhl", "val_season": str(val_season)},
        )

    trainer = NHLModelTrainer(db=db, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training NHL model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(
                        seasons=season_list,
                        val_season=val_season,
                        progress_cb=progress_cb,
                        tune=tune,
                        min_feature_importance=0.005,
                        tracker=tracker,
                    )
            else:
                metrics = trainer.train(
                    seasons=season_list,
                    val_season=val_season,
                    progress_cb=progress_cb,
                    tune=tune,
                    min_feature_importance=0.005,
                )
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            db.close()

    console.print()
    table = Table(title="NHL Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "nhl", metrics)


def _train_weather(
    output: str | None = None,
    n_days: int = 90,
    xgboost: bool = False,
    tune: bool = False,
) -> None:
    """Train weather models from historical data.

    Two modes:
      - Default (bias-only): Trains per-city bias corrections. Fast, no ML.
      - --xgboost: Full XGBoost pipeline + bias corrections.
    """
    import asyncio

    if xgboost:
        from sibyl.domains.weather.trainer import WeatherModelTrainer

        output_dir = output or "models/weather_v2"
        n_days = max(n_days, 180)  # XGBoost needs more data

        console.print("[bold green]Sibyl Train[/] -- Weather domain (XGBoost + bias)")
        console.print(f"  Lookback:   [cyan]{n_days} days[/]")
        console.print(f"  Output:     [cyan]{output_dir}[/]")
        console.print(f"  Tune:       [cyan]{tune}[/]")
        console.print()

        trainer = WeatherModelTrainer(output_dir=output_dir)
        try:
            result = asyncio.run(trainer.train_from_api(n_days=n_days, tune=tune))
        except Exception as e:
            console.print(f"[red]XGBoost training failed: {e}[/]")
            raise typer.Exit(1) from e

        console.print()
        table = Table(title="Weather XGBoost Training Results")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", justify="right")
        for key, value in result.items():
            if isinstance(value, float):
                table.add_row(key, f"{value:.4f}")
            else:
                table.add_row(key, str(value))

        console.print(table)
        console.print(f"\n[green]Artifacts saved to {output_dir}[/]")
        _auto_register_model(output_dir, "weather", result)
    else:
        from sibyl.domains.weather.bias_trainer import train_bias

        output_dir = output or "models/weather_v1"

        console.print("[bold green]Sibyl Train[/] -- Weather domain (bias correction)")
        console.print(f"  Lookback:   [cyan]{n_days} days[/]")
        console.print(f"  Output:     [cyan]{output_dir}[/]")
        console.print()

        try:
            result = asyncio.run(
                train_bias(
                    n_days=n_days,
                    output_dir=output_dir,
                )
            )
        except Exception as e:
            console.print(f"[red]Bias training failed: {e}[/]")
            raise typer.Exit(1) from e

        console.print()
        table = Table(title="Weather Bias Training Results")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", justify="right")

        for key, value in result.items():
            if isinstance(value, float):
                table.add_row(key, f"{value:.4f}")
            else:
                table.add_row(key, str(value))

        console.print(table)
        console.print(f"\n[green]Bias corrections saved to {result['output_path']}[/]")


def _train_equities(
    output: str | None = None,
    use_boruta: bool = False,
    v6: bool = False,
    universe_file: str | None = None,
    feature_allowlist_file: str | None = None,
    horizon_days: int = 21,
    model_type: str = "xgboost",
    preset: str = "",
    expanding_window: bool = False,
    use_causal: bool = False,
    multi_horizon: bool = False,
) -> None:
    """Train equities XGBoost model for stock outperformance prediction."""
    from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig

    output_dir = output or "models/equities_v1"

    if preset == "value":
        # Start from value preset, then overlay explicit CLI flags
        overrides: dict = {"output_dir": output_dir, "use_boruta": use_boruta}
        if universe_file:
            overrides["universe_file"] = universe_file
        if feature_allowlist_file:
            overrides["feature_allowlist_file"] = feature_allowlist_file
        if horizon_days != 21:
            overrides["target_horizon_days"] = horizon_days
        if model_type != "xgboost":
            overrides["model_type"] = model_type
        if expanding_window:
            overrides["expanding_window"] = True
        if use_causal:
            overrides["use_causal"] = True
        config = EquitiesTrainerConfig.value_preset(**overrides)
    else:
        # lambdarank requires cross-sectional mode
        mode = "cross_sectional" if (v6 or model_type == "lambdarank") else "binary"
        config = EquitiesTrainerConfig(
            output_dir=output_dir,
            use_boruta=use_boruta,
            mode=mode,
            universe_file=universe_file,
            feature_allowlist_file=feature_allowlist_file,
            target_horizon_days=horizon_days,
            model_type=model_type,
            expanding_window=expanding_window,
            use_causal=use_causal,
        )

    console.print("[bold green]Sibyl Train[/] -- Equities domain")
    if preset:
        console.print(f"  Preset:     [cyan]{preset}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    console.print(f"  Mode:       [cyan]{config.mode}[/]")
    console.print(f"  Horizon:    [cyan]{config.target_horizon_days}d[/]")
    console.print(f"  Ranker:     [cyan]{config.model_type}[/]")
    console.print(f"  Boruta:     [cyan]{config.use_boruta}[/]")
    console.print(f"  Universe:   [cyan]{config.universe_file or 'default'}[/]")
    console.print(f"  Features:   [cyan]{config.feature_allowlist_file or 'default'}[/]")
    console.print()
    trainer = EquitiesModelTrainer(config=config)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training equities model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            metrics = trainer.train(progress_cb=progress_cb)
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e

    console.print()
    table = Table(title="Equities Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    _auto_register_model(output_dir, "equities", metrics)


@app.command()
def backtest(
    domain: str = typer.Argument("crypto", help="Domain to backtest"),
    start_year: int = typer.Option(2022, help="Start year for backtest"),
    end_year: int = typer.Option(2025, help="End year for backtest"),
    data_dir: str = typer.Option("data/crypto", help="Data directory (crypto)"),
    train_start: int = typer.Option(
        2022,
        help="First training season (NFL/MLB/NHL)",
    ),
    cost: int = typer.Option(
        4,
        "--cost",
        help="Round-trip cost in cents (Kalshi=4, Polymarket=2)",
    ),
    model: str = typer.Option(
        "models/equities_v1",
        "--model",
        help="Model directory (equities)",
    ),
    benchmark: str = typer.Option(
        "VTI",
        "--benchmark",
        help="Benchmark ticker (equities, default VTI)",
    ),
    top: int = typer.Option(20, "--top", help="Top N stocks (equities)"),
    rebalance_days: int = typer.Option(
        63,
        "--rebalance-days",
        help="Rebalance frequency in trading days (equities, 63=quarterly)",
    ),
    start_date: str | None = typer.Option(
        None,
        "--start",
        help="Start date YYYY-MM-DD (equities)",
    ),
    end_date: str | None = typer.Option(
        None,
        "--end",
        help="End date YYYY-MM-DD (equities)",
    ),
    conviction: bool = typer.Option(
        False,
        "--conviction",
        help="Score-weighted sizing instead of equal-weight (equities)",
    ),
    use_regime: bool = typer.Option(
        False,
        "--regime",
        help="Regime-conditional exposure: reduce in bear markets (equities)",
    ),
) -> None:
    """Run walk-forward backtests for a domain."""
    if domain == "crypto":
        _backtest_crypto(start_year, end_year, data_dir, cost=cost)
    elif domain == "nfl":
        _backtest_nfl(train_start, start_year, end_year)
    elif domain in ("mlb", "nhl"):
        console.print(f"[yellow]{domain.upper()} backtest requires a trained model and DB.[/]")
        console.print(
            f"[yellow]Create src/sibyl/domains/{domain}/backtest.py (mirror NFL pattern).[/]"
        )
        raise typer.Exit(1)
    elif domain == "economics":
        _backtest_economics()
    elif domain == "equities":
        _backtest_equities(
            model_dir=model,
            benchmark_ticker=benchmark,
            top_n=top,
            rebalance_days=rebalance_days,
            start=start_date or "2024-01-01",
            end=end_date or "2026-03-01",
            cost_bps=cost,
            conviction=conviction,
            use_regime=use_regime,
        )
    else:
        console.print(f"[red]Unknown domain: {domain}[/]")
        raise typer.Exit(1)


def _backtest_crypto(
    start_year: int,
    end_year: int,
    data_dir: str,
    *,
    cost: int = 4,
) -> None:
    """Run crypto walk-forward backtest."""
    from sibyl.domains.crypto.backtest import CryptoBacktester

    console.print("[bold green]Sibyl Backtest[/] — CRYPTO domain")
    console.print(f"  Period:   [cyan]{start_year}-{end_year}[/]")
    console.print(f"  Data dir: [cyan]{data_dir}[/]")
    console.print(f"  Cost:     [cyan]{cost}¢ round-trip[/]")
    console.print()

    backtester = CryptoBacktester(data_dir=data_dir)

    try:
        result = backtester.run(
            start_year=start_year,
            end_year=end_year,
            cost_per_round_trip_cents=cost,
        )
    except Exception as e:
        console.print(f"[red]Backtest failed: {e}[/]")
        raise typer.Exit(1) from e

    # Display aggregate results
    console.print()
    table = Table(title="Backtest Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    table.add_row("Total samples", str(result.n_total))
    table.add_row("ML Accuracy", f"{result.ml_accuracy:.4f}")
    table.add_row("ML AUC", f"{result.ml_auc:.4f}")
    table.add_row("ML Brier", f"{result.ml_brier:.4f}")
    table.add_row("Baseline Accuracy", f"{result.baseline_accuracy:.4f}")
    table.add_row("Baseline Brier", f"{result.baseline_brier:.4f}")
    table.add_row("ML beats baseline", str(result.ml_beats_baseline))

    if result.kelly_roi:
        for frac, roi in sorted(result.kelly_roi.items()):
            table.add_row(f"Kelly {frac:.0%} ROI", f"{roi:.2%}")

    console.print(table)

    # Calibration table
    cal = result.calibration_analysis()
    if cal["bins"]:
        console.print()
        cal_table = Table(title=f"Calibration (ECE = {cal['ece']:.4f})")
        cal_table.add_column("Bin", style="cyan")
        cal_table.add_column("Predicted", justify="right")
        cal_table.add_column("Observed", justify="right")
        cal_table.add_column("Count", justify="right")

        for b in cal["bins"]:
            if b["count"] > 0:
                cal_table.add_row(
                    f"{b['bin_lo']:.1f}-{b['bin_hi']:.1f}",
                    f"{b['predicted']:.3f}",
                    f"{b['observed']:.3f}",
                    str(b["count"]),
                )
        console.print(cal_table)

    # Period breakdown
    if result.periods:
        console.print()
        period_table = Table(title="Period Breakdown")
        period_table.add_column("Period", style="cyan")
        period_table.add_column("Accuracy", justify="right")
        period_table.add_column("Brier", justify="right")
        period_table.add_column("N", justify="right")

        for period in result.periods:
            period_table.add_row(
                f"{period.start:%Y-%m-%d} → {period.end:%Y-%m-%d}",
                f"{period.accuracy:.3f}",
                f"{period.brier:.4f}",
                str(period.n_samples),
            )

        console.print(period_table)


def _backtest_nfl(
    train_start: int,
    start_year: int,
    end_year: int,
) -> None:
    """Run NFL walk-forward backtest."""
    from sibyl.domains.nfl.backtest import NFLBacktester
    from sibyl.domains.nfl.database import NFLDatabase

    console.print("[bold green]Sibyl Backtest[/] — NFL domain")
    console.print(f"  Train start: [cyan]{train_start}[/]")
    console.print(f"  Test range:  [cyan]{start_year}-{end_year}[/]")
    console.print()

    try:
        db = NFLDatabase()
    except Exception as e:
        console.print(f"[red]Cannot connect to NFL database: {e}[/]")
        raise typer.Exit(1) from e

    backtester = NFLBacktester(db=db)
    test_seasons = list(range(start_year, end_year + 1))

    try:
        report = backtester.run(
            train_start=train_start,
            test_seasons=test_seasons,
        )
    except Exception as e:
        console.print(f"[red]Backtest failed: {e}[/]")
        raise typer.Exit(1) from e

    console.print(report.summary())


def _backtest_economics() -> None:
    """Run economics model backtest against historical macro events."""
    from sibyl.domains.economics.backtest import EconomicsBacktester
    from sibyl.domains.economics.model import EconomicsPredictionModel

    console.print("[bold green]Sibyl Backtest[/] — ECONOMICS domain")
    console.print()

    try:
        model = EconomicsPredictionModel()
    except Exception as e:
        console.print(f"[red]Cannot load economics model: {e}[/]")
        raise typer.Exit(1) from e

    backtester = EconomicsBacktester(model=model)

    # Combine all event generators
    events = EconomicsBacktester.generate_fed_events()
    events.extend(EconomicsBacktester.generate_cpi_events())
    events.extend(EconomicsBacktester.generate_gdp_events())
    events.extend(EconomicsBacktester.generate_payrolls_events())

    console.print(f"  Events: [cyan]{len(events)}[/] (Fed + CPI + GDP + Payrolls)")
    console.print()

    result = backtester.run(events)

    # Summary table
    table = Table(title="Economics Backtest Results")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Events", str(result.n_events))
    table.add_row("Accuracy", f"{result.accuracy:.1%}")
    table.add_row("Brier Score", f"{result.brier_score:.4f}")
    table.add_row("Log Loss", f"{result.log_loss:.4f}")
    table.add_row("ECE", f"{result.calibration_error:.4f}")
    table.add_row("Total P&L", f"{result.total_pnl_cents:+d}¢")
    console.print(table)

    # Per-indicator breakdown
    if result.by_indicator:
        console.print()
        ind_table = Table(title="By Indicator")
        ind_table.add_column("Indicator", style="bold")
        ind_table.add_column("N", justify="right")
        ind_table.add_column("Accuracy", justify="right")
        ind_table.add_column("Brier", justify="right")
        ind_table.add_column("P&L", justify="right")
        for ind in sorted(result.by_indicator):
            stats = result.by_indicator[ind]
            ind_table.add_row(
                ind,
                str(stats["n_events"]),
                f"{stats['accuracy']:.1%}",
                f"{stats['brier_score']:.4f}",
                f"{stats['pnl_cents']:+d}¢",
            )
        console.print(ind_table)

    # Calibration bins
    if result.calibration_bins:
        console.print()
        cal_table = Table(title="Calibration Bins")
        cal_table.add_column("Bin", style="bold")
        cal_table.add_column("N", justify="right")
        cal_table.add_column("Mean Pred", justify="right")
        cal_table.add_column("Mean Outcome", justify="right")
        cal_table.add_column("Gap", justify="right")
        for label in sorted(result.calibration_bins):
            n, mp, mo = result.calibration_bins[label]
            cal_table.add_row(
                label,
                str(n),
                f"{mp:.3f}",
                f"{mo:.3f}",
                f"{abs(mp - mo):.3f}",
            )
        console.print(cal_table)


def _backtest_equities(
    model_dir: str = "models/equities_v1",
    benchmark_ticker: str = "VTI",
    top_n: int = 20,
    rebalance_days: int = 63,
    start: str = "2024-01-01",
    end: str = "2026-03-01",
    cost_bps: int = 5,
    conviction: bool = False,
    use_regime: bool = False,
) -> None:
    """Run walk-forward equity backtest vs VTI benchmark."""
    from sibyl.domains.equities.backtest import BacktestConfig, EquityBacktester

    config = BacktestConfig(
        top_n_stocks=top_n,
        rebalance_frequency_days=rebalance_days,
        benchmark_ticker=benchmark_ticker,
        transaction_cost_bps=cost_bps,
        equal_weight=not conviction,
        use_regime=use_regime,
    )

    console.print("[bold green]Sibyl Backtest[/] — EQUITIES domain")
    console.print(f"  Model:      [cyan]{model_dir}[/]")
    console.print(f"  Benchmark:  [cyan]{benchmark_ticker}[/]")
    console.print(f"  Period:     [cyan]{start} to {end}[/]")
    console.print(f"  Rebalance:  [cyan]every {rebalance_days} trading days[/]")
    console.print(f"  Top N:      [cyan]{top_n}[/]")
    console.print(f"  Conviction: [cyan]{conviction}[/]")
    console.print(f"  Regime:     [cyan]{use_regime}[/]")
    console.print(f"  Cost:       [cyan]{cost_bps} bps[/]")
    console.print()

    try:
        bt = EquityBacktester(
            config=config,
            model_dir=model_dir,
            use_value_scorer=True,
        )
    except Exception as e:
        console.print(f"[red]Failed to load model: {e}[/]")
        raise typer.Exit(1) from e

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Running backtest...", total=None)
        try:
            result = bt.run(start=start, end=end)
        except Exception as e:
            console.print(f"[red]Backtest failed: {e}[/]")
            raise typer.Exit(1) from e
        progress.update(task, completed=1, total=1)

    # Results table
    table = Table(title="Equities Backtest Results")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")

    table.add_row("Portfolio Return", f"{result.total_return:+.1%}")
    table.add_row(f"{benchmark_ticker} Return", f"{result.benchmark_return:+.1%}")
    table.add_row("Excess Return", f"{result.excess_return:+.1%}")
    table.add_row("", "")
    table.add_row("Annualized Return", f"{result.annualized_return:+.1%}")
    table.add_row("Annualized Vol", f"{result.annualized_vol:.1%}")
    table.add_row("Sharpe Ratio", f"{result.sharpe_ratio:.2f}")
    table.add_row("Max Drawdown", f"{result.max_drawdown:.1%}")
    table.add_row("", "")
    table.add_row("Information Ratio", f"{result.information_ratio:.2f}")
    table.add_row("Tracking Error", f"{result.tracking_error:.1%}")
    table.add_row(f"Hit Rate (vs {benchmark_ticker})", f"{result.hit_rate:.0%}")
    table.add_row("Avg Turnover/Period", f"{result.turnover:.0%}")
    table.add_row("Rebalance Periods", str(result.n_periods))

    console.print(table)

    # Equity curve
    if result.equity_curve:
        console.print()
        curve_table = Table(title="Equity Curve")
        curve_table.add_column("Date", style="dim")
        curve_table.add_column("Capital ($)", justify="right")
        for date_str, capital in result.equity_curve:
            curve_table.add_row(date_str, f"${capital / 100:,.2f}")
        console.print(curve_table)

    # Holdings at each rebalance
    if result.holdings_history:
        console.print()
        hold_table = Table(title="Holdings per Period")
        hold_table.add_column("Date", style="dim")
        hold_table.add_column("Positions", justify="right")
        hold_table.add_column("Turnover", justify="right")
        if use_regime:
            hold_table.add_column("Regime", justify="center")
            hold_table.add_column("Cash", justify="right")
        hold_table.add_column("Top Holdings")
        for period in result.holdings_history:
            top_3 = sorted(
                period["holdings"].items(),
                key=lambda x: x[1],
                reverse=True,
            )[:3]
            top_str = ", ".join(f"{t} ({w:.0%})" for t, w in top_3)
            row = [
                period["date"],
                str(period["n_positions"]),
                f"{period['turnover']:.0%}",
            ]
            if use_regime:
                regime_labels = {0: "Bull", 1: "Neutral", 2: "Bear", None: "?"}
                row.append(regime_labels.get(period.get("regime"), "?"))
                row.append(f"{period.get('cash_pct', 0):.0f}%")
            row.append(top_str)
            hold_table.add_row(*row)
        console.print(hold_table)

    # Verdict
    console.print()
    if result.excess_return > 0:
        console.print(
            f"[bold green]Portfolio beat {benchmark_ticker} by "
            f"{result.excess_return:+.1%} over the period[/]"
        )
    else:
        console.print(
            f"[bold red]Portfolio underperformed {benchmark_ticker} by "
            f"{result.excess_return:+.1%} over the period[/]"
        )


@app.command()
def rank(
    model_dir: str = typer.Option(
        "models/equities_v1", "--model", help="Path to trained equities model"
    ),
    top: int = typer.Option(20, "--top", help="Number of top stocks to show"),
    min_piotroski: int = typer.Option(5, "--min-piotroski", help="Minimum Piotroski F-score"),
    min_altman_z: float = typer.Option(2.0, "--min-altman-z", help="Minimum Altman Z-score"),
    max_sector_pct: float = typer.Option(0.25, "--max-sector-pct", help="Max sector weight"),
    theme: str = typer.Option("", "--theme", help="Theme boost: semis, defense, energy, pharma"),
    include_adrs: bool = typer.Option(
        False, "--include-adrs", help="Include ADR large-cap tickers"
    ),
) -> None:
    """Rank equities by model score for value investing buy list."""
    import json

    import pandas as pd

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
    from sibyl.domains.equities.value_portfolio import (
        ValuePortfolioBuilder,
        ValuePortfolioConfig,
    )

    model_path = Path(model_dir)
    if not model_path.exists():
        console.print(f"[red]Model not found: {model_dir}[/]")
        console.print("Train first: sibyl train equities --preset value")
        raise typer.Exit(1)

    # Determine model type from metadata
    metadata_path = model_path / "metadata.json"
    model_type = "xgboost"
    if metadata_path.exists():
        with open(metadata_path) as f:
            meta = json.load(f)
        model_type = meta.get("model_type", "xgboost")

    # Load model based on type
    try:
        if model_type == "lambdarank":
            import lightgbm as lgb

            model = lgb.Booster(model_file=str(model_path / "model.json"))
        else:
            import xgboost as xgb

            model = xgb.XGBRegressor()
            model.load_model(str(model_path / "model.json"))
    except Exception as e:
        console.print(f"[red]Failed to load {model_type} model: {e}[/]")
        raise typer.Exit(1) from e

    # Load feature names
    feature_names_path = model_path / "feature_names.json"
    if feature_names_path.exists():
        with open(feature_names_path) as f:
            feature_names = json.load(f)
    else:
        console.print("[red]feature_names.json not found in model directory[/]")
        raise typer.Exit(1)

    store = EquityDataStore()
    universe = EquityUniverse(include_adrs=include_adrs)
    extractor = EquitiesFeatureExtractor()
    tickers = universe.get_tickers()

    console.print(f"[bold green]Sibyl Rank[/] -- Scoring {len(tickers)} tickers")

    from rich.progress import Progress

    scores: dict[str, float] = {}
    quality_data: dict[str, dict] = {}
    ticker_info: dict[str, dict] = {}

    with Progress(console=console) as progress:
        task = progress.add_task("Extracting features...", total=len(tickers))

        for ticker in tickers:
            progress.advance(task)

            prices = store.load_prices(ticker)
            if prices.empty or len(prices) < 30:
                continue

            fundamentals = store.load_fundamentals(ticker)
            fund_dict = None
            fund_history = None
            if not fundamentals.empty:
                fund_sorted = fundamentals.sort_values("date")
                fund_dict = fund_sorted.iloc[-1].to_dict()
                if len(fund_sorted) >= 2:
                    fund_history = fund_sorted.to_dict("records")

            try:
                features = extractor.extract(
                    prices=prices,
                    fundamentals=fund_dict,
                    fundamentals_history=fund_history,
                )
            except Exception:
                continue

            # Build feature vector in model order
            try:
                feature_vec = pd.DataFrame(
                    [{fn: features.get(fn, float("nan")) for fn in feature_names}]
                )
                score = float(model.predict(feature_vec)[0])
                scores[ticker] = score
            except Exception:
                continue

            # Collect quality data for filtering
            qd = {}
            if fund_dict:
                pe = fund_dict.get("pe")
                roic = fund_dict.get("roic")
                fcf = fund_dict.get("fcf_yield")
                if pe is not None:
                    qd["pe"] = pe
                if roic is not None:
                    qd["roic"] = roic
                if fcf is not None:
                    qd["fcf_yield"] = fcf

            # Financial scores
            fs_df = store.load_financial_scores(ticker)
            if not fs_df.empty:
                latest = fs_df.sort_values("date").iloc[-1]
                pf = latest.get("piotroski_f")
                az = latest.get("altman_z")
                if pf is not None:
                    qd["piotroski_f"] = pf
                if az is not None:
                    qd["altman_z"] = az

            quality_data[ticker] = qd
            ticker_info[ticker] = {
                "sector": universe.sector_map.get(ticker, "Unknown"),
                **qd,
            }

    if not scores:
        console.print("[red]No tickers scored. Check data ingestion.[/]")
        raise typer.Exit(1)

    # Theme boost: multiply theme tickers' scores by 1.25
    _THEMES = {
        "semis": [
            "NVDA",
            "AMD",
            "INTC",
            "MU",
            "ASML",
            "TSM",
            "LRCX",
            "KLAC",
            "AMAT",
            "QCOM",
            "AVGO",
            "TXN",
            "MRVL",
            "ON",
        ],
        "defense": ["LMT", "RTX", "NOC", "GD", "BA", "HII", "LHX"],
        "energy": ["XOM", "CVX", "VLO", "MPC", "PSX", "SLB", "EOG"],
        "pharma": ["LLY", "UNH", "JNJ", "MRK", "ABBV", "PFE", "BMY", "AMGN"],
    }
    if theme and theme in _THEMES:
        for t in _THEMES[theme]:
            if t in scores:
                scores[t] *= 1.25

    # Build portfolio
    builder = ValuePortfolioBuilder(
        ValuePortfolioConfig(
            n_positions=top,
            min_piotroski_f=min_piotroski,
            min_altman_z=min_altman_z,
            max_sector_pct=max_sector_pct,
        )
    )
    portfolio = builder.build(
        scores=scores,
        quality_data=quality_data,
        sector_map=universe.sector_map,
    )

    # Display results
    table = Table(title=f"Top {len(portfolio.holdings)} Value Stocks")
    table.add_column("#", style="dim", width=3)
    table.add_column("Ticker", style="cyan bold")
    table.add_column("Sector", style="dim")
    table.add_column("Score", justify="right")
    table.add_column("PE", justify="right")
    table.add_column("ROIC", justify="right")
    table.add_column("FCF Yield", justify="right")
    table.add_column("Piotroski", justify="right")
    table.add_column("Altman Z", justify="right")
    table.add_column("Weight", justify="right")

    ranked_holdings = sorted(
        portfolio.holdings.items(),
        key=lambda x: portfolio.scores.get(x[0], 0),
        reverse=True,
    )
    for i, (ticker, weight) in enumerate(ranked_holdings, 1):
        info = ticker_info.get(ticker, {})
        table.add_row(
            str(i),
            ticker,
            info.get("sector", "?"),
            f"{portfolio.scores.get(ticker, 0):.3f}",
            f"{info.get('pe', float('nan')):.1f}" if info.get("pe") else "-",
            f"{info.get('roic', float('nan')):.1%}" if info.get("roic") else "-",
            f"{info.get('fcf_yield', float('nan')):.1%}" if info.get("fcf_yield") else "-",
            str(int(info.get("piotroski_f", 0))) if info.get("piotroski_f") else "-",
            f"{info.get('altman_z', float('nan')):.1f}" if info.get("altman_z") else "-",
            f"{weight:.1%}",
        )

    console.print()
    console.print(table)
    console.print(
        f"\n[dim]{portfolio.n_candidates} scored, "
        f"{len(portfolio.excluded_quality)} excluded (quality), "
        f"{len(portfolio.excluded_sector)} excluded (sector cap)[/]"
    )


@app.command(name="report-equities")
def report_equities(
    model_dir: str = typer.Option("models/equities_v1", "--model", help="Model directory"),
    top: int = typer.Option(20, "--top", help="Number of positions"),
) -> None:
    """Human-readable equities portfolio report for weekly review."""
    from datetime import UTC, datetime

    import pandas as pd

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    store = EquityDataStore()
    universe = EquityUniverse()
    extractor = EquitiesFeatureExtractor()

    # Load model
    import json

    try:
        import xgboost as xgb

        mdl = xgb.XGBRegressor()
        mdl.load_model(str(Path(model_dir) / "model.json"))
        with open(Path(model_dir) / "feature_names.json") as f:
            feat_names = json.load(f)
    except Exception as e:
        console.print(f"[red]Cannot load model: {e}[/]")
        raise typer.Exit(1) from e

    console.print("[bold green]Equities Portfolio Report[/]")
    console.print(f"  Date: [cyan]{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}[/]")
    console.print()

    # Score universe
    scores: dict[str, float] = {}
    ticker_info: dict[str, dict] = {}
    tickers = universe.get_tickers()

    for ticker in tickers:
        prices = store.load_prices(ticker)
        if prices.empty or len(prices) < 30:
            continue
        fundamentals = store.load_fundamentals(ticker)
        fund_dict = None
        if not fundamentals.empty:
            fund_dict = fundamentals.sort_values("date").iloc[-1].to_dict()
        try:
            features = extractor.extract(prices=prices, fundamentals=fund_dict)
            fv = pd.DataFrame([{fn: features.get(fn, float("nan")) for fn in feat_names}])
            scores[ticker] = float(mdl.predict(fv)[0])
        except Exception:
            continue

        info: dict[str, Any] = {"sector": universe.sector_map.get(ticker, "?")}
        if fund_dict:
            for k in ("pe", "roic", "fcf_yield", "gross_margin", "debt_to_equity"):
                info[k] = fund_dict.get(k)

        # Insider activity
        insider = store.load_insider_txns(ticker)
        if not insider.empty:
            recent = insider[insider["date"] >= (datetime.now(UTC) - pd.Timedelta(days=90))]
            if "transaction_type" in recent.columns:
                buys = recent[recent["transaction_type"] == "buy"]
                info["insider_buys_90d"] = len(buys)
            else:
                info["insider_buys_90d"] = 0

        ticker_info[ticker] = info

    if not scores:
        console.print("[red]No tickers scored[/]")
        raise typer.Exit(1)

    # Top holdings
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:top]

    # Holdings table
    table = Table(title=f"Top {top} Value Holdings")
    table.add_column("#", style="dim", width=3)
    table.add_column("Ticker", style="cyan bold")
    table.add_column("Sector")
    table.add_column("Score", justify="right")
    table.add_column("PE", justify="right")
    table.add_column("ROIC", justify="right")
    table.add_column("FCF Yield", justify="right")
    table.add_column("D/E", justify="right")

    for i, (ticker, score) in enumerate(ranked, 1):
        info = ticker_info.get(ticker, {})
        table.add_row(
            str(i),
            ticker,
            info.get("sector", "?"),
            f"{score:.3f}",
            f"{info['pe']:.1f}" if info.get("pe") else "-",
            f"{info['roic']:.1%}" if info.get("roic") else "-",
            f"{info['fcf_yield']:.1%}" if info.get("fcf_yield") else "-",
            f"{info['debt_to_equity']:.2f}" if info.get("debt_to_equity") else "-",
        )
    console.print(table)

    # Sector allocation
    sector_weight: dict[str, int] = {}
    for ticker, _ in ranked:
        s = ticker_info.get(ticker, {}).get("sector", "?")
        sector_weight[s] = sector_weight.get(s, 0) + 1

    console.print()
    sec_table = Table(title="Sector Allocation")
    sec_table.add_column("Sector", style="bold")
    sec_table.add_column("Count", justify="right")
    sec_table.add_column("Weight", justify="right")
    for s, cnt in sorted(sector_weight.items(), key=lambda x: x[1], reverse=True):
        sec_table.add_row(s, str(cnt), f"{cnt / top:.0%}")
    console.print(sec_table)

    # Benchmark comparison
    console.print()
    vti = store.load_prices("VTI")
    if not vti.empty:
        vti_sorted = vti.sort_values("date")
        ytd_start = vti_sorted[vti_sorted["date"] >= f"{datetime.now(UTC).year}-01-01"]
        if not ytd_start.empty:
            vti_ytd = float(ytd_start.iloc[-1]["close"] / ytd_start.iloc[0]["close"] - 1)
            console.print(f"  VTI YTD: [cyan]{vti_ytd:+.1%}[/]")

    console.print(f"\n[dim]{len(scores)} tickers scored from {len(tickers)} universe[/]")


@app.command(name="freshness")
def freshness() -> None:
    """Check data freshness across all equities data sources."""
    from datetime import UTC, datetime

    data_dir = Path("data/equities")
    universe_size = 445

    table = Table(title="Equities Data Freshness")
    table.add_column("Source", style="bold")
    table.add_column("Files", justify="right")
    table.add_column("Coverage", justify="right")
    table.add_column("Newest", justify="right")
    table.add_column("Age (days)", justify="right")
    table.add_column("Status")

    sources = [
        "prices",
        "fundamentals",
        "earnings",
        "estimates",
        "growth",
        "news",
        "insider",
        "short_interest",
        "peers",
        "price_targets",
        "filings",
        "grades",
        "financial_scores",
        "institutional",
        "congressional",
        "options_flow",
        "transcripts",
        "analyses",
    ]

    now = datetime.now(UTC)
    for source in sources:
        src_dir = data_dir / source
        if not src_dir.exists():
            table.add_row(source, "0", "0%", "-", "-", "[red]MISSING[/]")
            continue

        files = list(src_dir.glob("*.parquet"))
        n_files = len(files)
        coverage = f"{n_files / universe_size:.0%}" if n_files > 0 else "0%"

        if files:
            newest = max(f.stat().st_mtime for f in files)
            newest_dt = datetime.fromtimestamp(newest, tz=UTC)
            age_days = (now - newest_dt).days
            date_str = newest_dt.strftime("%Y-%m-%d")

            if age_days <= 7:
                status = "[green]FRESH[/]"
            elif age_days <= 30:
                status = "[yellow]AGING[/]"
            else:
                status = "[red]STALE[/]"

            table.add_row(source, str(n_files), coverage, date_str, str(age_days), status)
        else:
            table.add_row(source, "0", "0%", "-", "-", "[red]EMPTY[/]")

    console.print(table)

    # Macro data
    macro_dir = data_dir / "macro"
    if macro_dir.exists():
        macro_files = list(macro_dir.glob("*.parquet"))
        console.print(f"\n[dim]Macro series: {len(macro_files)} FRED series ingested[/]")


@app.command()
def paper(
    domain: str = typer.Argument("equities", help="Domain to paper trade"),
) -> None:
    """Start paper trading for a domain with pre-flight checks."""
    import os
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
    console.print("[bold green]Sibyl Paper Trading — Equities Value[/]")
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


@app.command()
def compare(
    asset: str | None = typer.Option(None, help="Filter by asset (BTC, ETH)"),
    min_diff: int = typer.Option(0, help="Minimum price diff in cents to show"),
    output: str | None = typer.Option(None, "-o", "--output", help="Write results to JSON file"),
    demo: bool = typer.Option(True, help="Use Kalshi demo API (default True)"),
) -> None:
    """Compare crypto prices across Kalshi and Polymarket."""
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
            console.print("[bold green]Sibyl Compare[/] — cross-exchange crypto prices")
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
                    diff_str = f"[{color}]{diff:+d}¢[/]"

                table.add_row(
                    c.asset,
                    f"${c.strike:,}",
                    c.expiry_date,
                    c.direction[:2],
                    f"{k_info.price_yes_cents}¢" if k_info else "-",
                    f"{p_info.price_yes_cents}¢" if p_info else "-",
                    diff_str,
                    f"{k_info.spread_cents}¢" if k_info else "-",
                    f"{p_info.spread_cents}¢" if p_info else "-",
                )

            console.print()
            console.print(table)

            # Summary stats
            diffs = [abs(m.price_diff_cents or 0) for m in matched]
            avg_diff = sum(diffs) / len(diffs) if diffs else 0
            console.print(f"\n  Matched:  [cyan]{len(matched)}[/] contracts")
            console.print(f"  Avg diff: [cyan]{avg_diff:.1f}¢[/]")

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


@app.command()
def arb(
    paper: bool = typer.Option(True, help="Paper trading mode"),
    config: str | None = typer.Option(None, help="Path to config file"),
    scan_interval: float = typer.Option(15.0, help="Seconds between arb scans"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip confirmation prompt",
    ),
) -> None:
    """Run cross-exchange arbitrage (Kalshi + Polymarket)."""
    import asyncio

    from sibyl.config.loader import load_config

    cfg = load_config(config)
    mode = "PAPER" if paper or cfg.paper_mode else "LIVE"

    # Override scan interval from CLI
    cfg.strategies.cross_exchange_arb.enabled = True
    cfg.strategies.cross_exchange_arb.scan_interval_seconds = scan_interval

    console.print(f"[bold green]Sibyl Arb[/] starting in [bold]{mode}[/] mode")
    console.print(f"  Scan interval: [cyan]{scan_interval}s[/]")
    console.print(
        f"  Min edge:      [cyan]{cfg.strategies.cross_exchange_arb.min_edge_cents}¢[/]",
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
        console.print("[yellow]No orchestrator created — running single-exchange only.[/]")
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
                f"  Profit: {strat.get('total_profit_cents', 0)}¢"
            )

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


@app.command()
def calibrate(
    domain: str = typer.Argument("crypto", help="Domain to audit"),
    output: str | None = typer.Option(
        None,
        "-o",
        "--output",
        help="Save audit JSON for regime gate loading",
    ),
    bins: int = typer.Option(10, help="Number of calibration bins"),
    data_dir: str = typer.Option("data/crypto", help="Data directory (crypto)"),
    start_year: int = typer.Option(2022, help="Backtest start year"),
    end_year: int = typer.Option(2025, help="Backtest end year"),
) -> None:
    """Run calibration audit on backtest predictions for a domain."""
    from sibyl.monitoring.calibration_audit import CalibrationAuditor

    console.print(f"[bold green]Sibyl Calibration Audit[/] — {domain.upper()} domain")
    console.print()

    auditor = CalibrationAuditor()

    if domain == "crypto":
        _calibrate_crypto(auditor, data_dir, start_year, end_year, bins, output)
    elif domain == "nfl":
        _calibrate_nfl(auditor, start_year, end_year, bins, output)
    else:
        console.print(
            f"[yellow]{domain} calibration not yet supported. "
            f"Run a backtest first to generate predictions.[/]"
        )
        raise typer.Exit(1)


def _calibrate_crypto(
    auditor: Any,
    data_dir: str,
    start_year: int,
    end_year: int,
    bins: int,
    output: str | None,
) -> None:
    """Run crypto calibration audit from backtest predictions."""
    from sibyl.domains.crypto.backtest import CryptoBacktester

    console.print("  Running backtest to collect predictions...")
    backtester = CryptoBacktester(data_dir=data_dir)

    try:
        result = backtester.run(start_year=start_year, end_year=end_year)
    except Exception as e:
        console.print(f"[red]Backtest failed: {e}[/]")
        raise typer.Exit(1) from e

    if not result.all_ml_preds or not result.all_labels:
        console.print("[red]No predictions collected from backtest.[/]")
        raise typer.Exit(1)

    audit = auditor.audit(
        predictions=result.all_ml_preds,
        outcomes=result.all_labels,
        bins=bins,
        domain="crypto",
    )

    console.print(auditor.format_report(audit))

    if output:
        audit.save(output)
        console.print(f"\n[green]Audit saved to {output}[/]")


def _calibrate_nfl(
    auditor: Any,
    start_year: int,
    end_year: int,
    bins: int,
    output: str | None,
) -> None:
    """Run NFL calibration audit from backtest predictions."""
    from sibyl.domains.nfl.backtest import NFLBacktester
    from sibyl.domains.nfl.database import NFLDatabase

    console.print("  Connecting to NFL database...")
    try:
        db = NFLDatabase()
    except Exception as e:
        console.print(f"[red]Cannot connect to NFL database: {e}[/]")
        raise typer.Exit(1) from e

    console.print("  Running backtest to collect predictions...")
    backtester = NFLBacktester(db=db)
    test_seasons = list(range(start_year, end_year + 1))

    try:
        report = backtester.run(train_start=start_year - 2, test_seasons=test_seasons)
    except Exception as e:
        console.print(f"[red]Backtest failed: {e}[/]")
        raise typer.Exit(1) from e

    # Extract predictions and outcomes from season reports
    preds: list[float] = []
    outcomes: list[bool] = []
    for season_report in report.season_reports:
        for pred in season_report.predictions:
            preds.append(pred.predicted_win_prob)
            outcomes.append(pred.home_won)

    if not preds:
        console.print(
            "[yellow]NFL backtest report does not expose per-prediction data. "
            "Calibration audit requires individual predictions and outcomes.[/]"
        )
        raise typer.Exit(1)

    audit = auditor.audit(
        predictions=preds,
        outcomes=outcomes,
        bins=bins,
        domain="nfl",
    )

    console.print(auditor.format_report(audit))

    if output:
        audit.save(output)
        console.print(f"\n[green]Audit saved to {output}[/]")


@app.command()
def markets(
    action: str = typer.Argument(help="Action: scan, event"),
    domain: str = typer.Option("nfl", help="Domain to scan"),
    exchange: str = typer.Option("kalshi", help="Exchange to scan"),
    event_ticker: str | None = typer.Option(
        None,
        "--event",
        help="Event ticker (for 'event' action)",
    ),
    demo: bool = typer.Option(True, help="Use demo API (default True)"),
    output: str | None = typer.Option(None, "-o", "--output", help="Write results to JSON file"),
    show_all: bool = typer.Option(False, "--all", help="Include inactive/settled markets"),
) -> None:
    """Discover prediction markets on an exchange."""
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
                        status=status_filter,
                        include_inactive=show_all,
                    )
                    _display_scan_summary(nfl_summary, output)
                else:
                    console.print(
                        "[red]Usage: sibyl markets scan | sibyl markets event --event KXSB-25[/]",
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
                        status=None if show_all else "open",
                        include_inactive=show_all,
                    )
                    _display_mlb_scan(mlb_summary, output)
                elif action == "event" and event_ticker:
                    console.print(f"[bold green]Scanning event[/] [cyan]{event_ticker}[/]")
                    mlb_results = await mlb_scanner.scan_event(event_ticker)
                    _display_mlb_event(mlb_results)
                else:
                    console.print(
                        "[red]Usage: sibyl markets scan --domain mlb"
                        " | sibyl markets event --domain mlb --event KXMLB-26[/]",
                    )
                    raise typer.Exit(1)
            elif domain == "nhl":
                from sibyl.domains.nhl.market_scanner import NHLMarketScanner

                nhl_scanner = NHLMarketScanner(client)
                if action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for NHL markets...")
                    nhl_summary = await nhl_scanner.scan(
                        status=None if show_all else "open",
                        include_inactive=show_all,
                    )
                    _display_nhl_scan(nhl_summary, output)
                elif action == "event" and event_ticker:
                    console.print(f"[bold green]Scanning event[/] [cyan]{event_ticker}[/]")
                    nhl_results = await nhl_scanner.scan_event(event_ticker)
                    _display_nhl_event(nhl_results)
                else:
                    console.print(
                        "[red]Usage: sibyl markets scan --domain nhl"
                        " | sibyl markets event --domain nhl --event KXNHLGAME-26JAN15BOSTOR[/]",
                    )
                    raise typer.Exit(1)
            elif domain == "economics":
                from sibyl.domains.economics.market_scanner import EconomicsMarketScanner

                econ_scanner = EconomicsMarketScanner(client)
                if action == "scan":
                    console.print("[bold green]Scanning Kalshi[/] for economics markets...")
                    econ_summary = await econ_scanner.scan(
                        status=None if show_all else "open",
                        include_inactive=show_all,
                    )
                    _display_economics_scan(econ_summary, output)
                elif action == "event" and event_ticker:
                    console.print(f"[bold green]Scanning event[/] [cyan]{event_ticker}[/]")
                    econ_results = await econ_scanner.scan_event(event_ticker)
                    _display_economics_event(econ_results)
                else:
                    console.print(
                        "[red]Usage: sibyl markets scan --domain economics"
                        " | sibyl markets event --domain economics --event KXCPI-26MAR[/]",
                    )
                    raise typer.Exit(1)
            elif domain == "equities":
                from sibyl.domains.equities.contract_generator import (
                    generate_equities_contracts,
                )

                data_dir = "data/equities"
                console.print("[bold green]Scanning[/] local equities data store...")
                tickers = generate_equities_contracts(data_dir=data_dir)
                console.print(f"  [cyan]{len(tickers)}[/] prediction-ready tickers")
                for t in tickers:
                    console.print(f"    {t}")
            else:
                console.print(
                    f"[red]Unknown domain: {domain}."
                    " Valid: nfl, crypto, weather, mlb, nhl, economics, equities[/]",
                )
                raise typer.Exit(1)
        finally:
            await client.close()

    try:
        asyncio.run(_run_scan())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


def _display_crypto_scan(summary: Any, output: str | None) -> None:
    """Display crypto scan summary."""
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

        for mkt in sorted(markets, key=lambda m: m.volume, reverse=True):
            table.add_row(
                mkt.ticker,
                mkt.title[:50],
                str(mkt.yes_bid) if mkt.yes_bid else "-",
                str(mkt.yes_ask) if mkt.yes_ask else "-",
                str(mkt.volume) if mkt.volume else "-",
            )
        console.print(table)


def _display_weather_scan(summary: Any, output: str | None) -> None:
    """Display weather scan summary grouped by city."""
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

        for mkt in sorted(markets, key=lambda m: m.volume, reverse=True):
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
        import json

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


def _display_mlb_scan(summary: Any, output: str | None) -> None:
    """Display MLB scan summary grouped by market group."""
    console.print("\n[bold]MLB Scan Results[/]")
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

        for mkt in sorted(markets, key=lambda m: m.volume, reverse=True):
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
        import json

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


def _display_mlb_event(results: list) -> None:
    """Display results from a single MLB event scan."""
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


def _display_nhl_scan(summary: Any, output: str | None) -> None:
    """Display NHL scan summary grouped by market group."""
    console.print("\n[bold]NHL Scan Results[/]")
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

        for mkt in sorted(markets, key=lambda m: m.volume, reverse=True):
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
        import json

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


def _display_nhl_event(results: list) -> None:
    """Display results from a single NHL event scan."""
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
    """Display economics scan summary grouped by indicator."""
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

        for mkt in sorted(markets, key=lambda m: m.volume, reverse=True):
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
        import json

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
    """Display results from a single economics event scan."""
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


def _display_scan_summary(summary: ScanSummary, output: str | None) -> None:
    """Display scan summary with rich tables."""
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

        for mkt in sorted(markets, key=lambda m: m.volume, reverse=True):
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
        _write_scan_json(summary.markets, output)


def _display_scan_results(results: list[ScanResult], output: str | None) -> None:
    """Display a list of ScanResult items."""
    console.print(f"\n[bold]{len(results)} markets found[/]")

    table = Table()
    table.add_column("Ticker", style="cyan", max_width=40)
    table.add_column("Title", max_width=50)
    table.add_column("Bid", justify="right")
    table.add_column("Ask", justify="right")
    table.add_column("Vol", justify="right")
    table.add_column("Type", style="yellow")

    for mkt in sorted(results, key=lambda m: m.volume, reverse=True):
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
        _write_scan_json(results, output)


def _write_scan_json(results: list[ScanResult], path: str) -> None:
    """Write scan results to a JSON file."""
    from dataclasses import asdict

    data = []
    for r in results:
        d = asdict(r)
        # ContractMetadata is not JSON-serializable directly
        if d.get("parsed"):
            d["parsed"] = asdict(d["parsed"])
        data.append(d)

    Path(path).write_text(json.dumps(data, indent=2, default=str))
    console.print(f"\n[green]Results written to {path}[/]")


@app.command()
def report(
    checkpoint: str = typer.Option(
        "data/paper_state.json",
        help="Path to PnL checkpoint file",
    ),
    log: str | None = typer.Option(None, help="Path to JSONL trade log"),
    last_n: int = typer.Option(0, help="Only read last N log entries (0 = all)"),
) -> None:
    """Show performance report from paper trading session."""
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


@app.command()
def soak(
    config: str = typer.Option(..., help="Path to config file"),
    domain: str = typer.Option("crypto", help="Domain plugin to use"),
    duration_hours: float = typer.Option(24, help="Soak test duration in hours"),
    report_interval_hours: float = typer.Option(6, help="Print report every N hours"),
    output: str | None = typer.Option(
        None,
        "-o",
        "--output",
        help="Save final report to file",
    ),
) -> None:
    """Run paper trading for a fixed duration, then auto-report."""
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
                console.print("[dim]No checkpoint yet — waiting...[/]")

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
            console.print("[red]No checkpoint found — no trades executed?[/]")

    try:
        asyncio.run(_run_soak())
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")


@app.command("fetch-data")
def fetch_data(
    assets: str = typer.Option("BTC,ETH", help="Comma-separated assets"),
    start: str = typer.Option("2020-01-01", help="Start date (YYYY-MM-DD)"),
    ohlcv: bool = typer.Option(True, help="Fetch OHLCV price data"),
    derivatives: bool = typer.Option(True, help="Fetch funding rates + open interest"),
    iv: bool = typer.Option(True, help="Fetch implied volatility from Deribit"),
    macro: bool = typer.Option(True, help="Fetch macro indicators from FRED"),
    fear_greed: bool = typer.Option(True, help="Fetch Fear & Greed Index"),
    onchain: bool = typer.Option(
        False, "--onchain", help="Fetch on-chain metrics (Blockchain.com)"
    ),
    defi: bool = typer.Option(False, "--defi", help="Fetch DeFi metrics (DeFi Llama)"),
    options: bool = typer.Option(False, "--options", help="Fetch options chains (Deribit)"),
    network_health: bool = typer.Option(
        False, "--network-health", help="Fetch on-chain network health (Coin Metrics)"
    ),
    exchange_flows: bool = typer.Option(
        False, "--exchange-flows", help="Fetch exchange flow metrics (CryptoQuant)"
    ),
    all_sources: bool = typer.Option(
        False, "--all", help="Fetch all sources incl. on-chain/DeFi/options/network/flows"
    ),
    data_dir: str = typer.Option("data/crypto", help="Output data directory"),
) -> None:
    """Fetch crypto data (OHLCV, derivatives, IV, macro, on-chain, etc.)."""
    if all_sources:
        onchain = defi = options = network_health = exchange_flows = True
    import asyncio
    from datetime import UTC, datetime

    asset_list = [a.strip().upper() for a in assets.split(",")]
    start_dt = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
    end_dt = datetime.now(UTC)

    console.print("[bold green]Sibyl Fetch Data[/]")
    console.print(f"  Assets:      [cyan]{asset_list}[/]")
    console.print(f"  Range:       [cyan]{start} → now[/]")
    console.print(
        f"  Sources:     [cyan]{'OHLCV ' if ohlcv else ''}"
        f"{'Derivatives ' if derivatives else ''}"
        f"{'IV ' if iv else ''}{'Macro ' if macro else ''}"
        f"{'F&G ' if fear_greed else ''}"
        f"{'OnChain ' if onchain else ''}"
        f"{'DeFi ' if defi else ''}"
        f"{'Options ' if options else ''}"
        f"{'NetworkHealth ' if network_health else ''}"
        f"{'ExchangeFlows' if exchange_flows else ''}[/]"
    )
    console.print()

    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)

    async def _fetch() -> None:
        if ohlcv:
            from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher

            fetcher = CryptoDataFetcher()
            for asset in asset_list:
                console.print(f"  Fetching OHLCV for [cyan]{asset}[/]...")
                bars = await fetcher.fetch_klines(asset, "1d", start_dt, end_dt)
                n = store.save(asset, "1d", bars)
                console.print(f"    → {n} bars saved")

        if derivatives:
            from sibyl.domains.crypto.data.derivatives_fetcher import (
                DerivativesFetcher,
            )

            dfetcher = DerivativesFetcher()
            for asset in asset_list:
                console.print(f"  Fetching funding rates for [cyan]{asset}[/]...")
                rates = await dfetcher.fetch_funding_rates(asset, start_dt, end_dt)
                n = store.save_funding_rates(asset, rates)
                console.print(f"    → {n} funding rate records")

                console.print(f"  Fetching open interest for [cyan]{asset}[/]...")
                oi = await dfetcher.fetch_open_interest(asset, start_dt, end_dt)
                n = store.save_open_interest(asset, oi)
                console.print(f"    → {n} OI records")

        if iv:
            from sibyl.domains.crypto.data.iv_fetcher import IVFetcher

            ivf = IVFetcher()
            for asset in asset_list:
                console.print(f"  Fetching historical vol for [cyan]{asset}[/]...")
                vols = await ivf.fetch_historical_vol(asset)
                n = store.save_iv(asset, vols)
                console.print(f"    → {n} vol records")

        if macro:
            from sibyl.domains.crypto.data.macro_fetcher import MacroFetcher

            mf = MacroFetcher()
            console.print("  Fetching macro indicators from FRED...")
            all_macro = await mf.fetch_all(start_dt, end_dt)
            for series_id, points in all_macro.items():
                n = store.save_macro(series_id, points)
                console.print(f"    → {series_id}: {n} records")

        if fear_greed:
            from sibyl.domains.crypto.data.fear_greed_fetcher import FearGreedFetcher

            fgf = FearGreedFetcher()
            console.print("  Fetching Fear & Greed Index...")
            fg_points = await fgf.fetch()
            n = store.save_fear_greed(fg_points)
            console.print(f"    → {n} records")
            await fgf.close()

        if onchain:
            from sibyl.domains.crypto.data.onchain_fetcher import OnChainFetcher

            ocf = OnChainFetcher()
            console.print("  Fetching on-chain metrics (Blockchain.com)...")
            all_onchain = await ocf.fetch_all()
            for metric_name, oc_points in all_onchain.items():
                n = store.save_onchain(metric_name, oc_points)
                console.print(f"    → {metric_name}: {n} records")
            await ocf.close()

        if defi:
            from sibyl.domains.crypto.data.defi_fetcher import DeFiFetcher

            dff = DeFiFetcher()
            console.print("  Fetching stablecoin supply (DeFi Llama)...")
            supply = await dff.fetch_stablecoin_supply()
            n = store.save_stablecoin_supply(supply)
            console.print(f"    → {n} stablecoin supply records")

            console.print("  Fetching TVL (DeFi Llama)...")
            tvl = await dff.fetch_tvl()
            n = store.save_tvl(tvl)
            console.print(f"    → {n} TVL records")
            await dff.close()

        if options:
            from sibyl.domains.crypto.data.options_fetcher import OptionsFetcher

            optf = OptionsFetcher()
            for asset in asset_list:
                console.print(f"  Fetching options chain for [cyan]{asset}[/] (Deribit)...")
                chain = await optf.fetch_options_chain(asset)
                if chain is not None:
                    n = store.save_options_chain(asset, [chain])
                    console.print(f"    → {n} options chain records")
                else:
                    console.print("    → no data available")
            await optf.close()

        if network_health:
            from sibyl.domains.crypto.data.coinmetrics_fetcher import CoinMetricsFetcher

            cmf = CoinMetricsFetcher()
            console.print("  Fetching on-chain network health (Coin Metrics)...")
            all_cm = await cmf.fetch_all(
                assets=[a.lower() for a in asset_list],
                start_time=start,
            )
            for asset_key, metrics in all_cm.items():
                for metric_name, cm_points in metrics.items():
                    n = store.save_coinmetrics(asset_key, metric_name, cm_points)
                    console.print(f"    → {asset_key}/{metric_name}: {n} records")
            await cmf.close()

        if exchange_flows:
            from sibyl.domains.crypto.data.cryptoquant_fetcher import CryptoQuantFetcher

            cqf = CryptoQuantFetcher()
            console.print("  Fetching exchange flow metrics (CryptoQuant)...")
            all_ef = await cqf.fetch_all(
                assets=[a.lower() for a in asset_list],
            )
            for ef_asset, ef_metrics in all_ef.items():
                for metric_name, ef_points in ef_metrics.items():
                    n = store.save_exchange_flow(ef_asset, metric_name, ef_points)
                    console.print(f"    → {ef_asset}/{metric_name}: {n} records")
            await cqf.close()

    try:
        asyncio.run(_fetch())
        console.print("\n[bold green]Done![/]")
    except Exception as e:
        console.print(f"\n[red]Fetch failed: {e}[/]")
        raise typer.Exit(1) from e


@app.command()
def flow(
    name: str = typer.Argument(help="Flow name: crypto-data, crypto-train, crypto-daily"),
    assets: str = typer.Option("BTC,ETH", help="Comma-separated assets"),
    start: str = typer.Option("2020-01-01", help="Start date (YYYY-MM-DD)"),
    val_year: int = typer.Option(2025, help="Validation year (for train flow)"),
    output: str = typer.Option("models/crypto_v6", help="Output dir (for train flow)"),
    data_dir: str = typer.Option("data/crypto", help="Data directory"),
    staleness_days: int = typer.Option(7, help="Model staleness threshold (for daily flow)"),
    model_dir: str = typer.Option("models/crypto_latest", help="Model dir (for daily flow)"),
    tune: bool = typer.Option(False, "--tune", help="Run hyperparameter tuning (train flow)"),
    mlflow_enabled: bool = typer.Option(
        False,
        "--mlflow",
        help="Enable MLflow tracking (train flow)",
    ),
    experiment: str = typer.Option("sibyl-training", help="MLflow experiment name"),
) -> None:
    """Run Prefect-orchestrated workflows."""
    from sibyl.integrations import has_prefect

    if not has_prefect():
        console.print("[red]Prefect not installed. Run: uv pip install 'sibyl[prefect]'[/]")
        raise typer.Exit(1)

    asset_list = [a.strip().upper() for a in assets.split(",")]

    if name == "crypto-data":
        from sibyl.integrations.prefect_flows import crypto_data_flow

        console.print("[bold green]Sibyl Flow[/] — crypto-data")
        console.print(f"  Assets: [cyan]{asset_list}[/]")
        console.print(f"  Start:  [cyan]{start}[/]")
        console.print()
        result = crypto_data_flow(assets=asset_list, data_dir=data_dir, start=start)
        for key, value in sorted(result.items()):
            console.print(f"  {key}: [cyan]{value}[/] records")

    elif name == "crypto-train":
        from sibyl.integrations.prefect_flows import crypto_train_flow

        console.print("[bold green]Sibyl Flow[/] — crypto-train")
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

        console.print("[bold green]Sibyl Flow[/] — crypto-daily")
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


# ---------------------------------------------------------------------------
# Log querying commands
# ---------------------------------------------------------------------------
logs_app = typer.Typer(help="Query structured trade logs (requires duckdb)")
app.add_typer(logs_app, name="logs")


def _get_log_engine(log_dir: str | None = None) -> Any:
    """Create a LogQueryEngine, exit with helpful message if duckdb missing."""
    try:
        from sibyl.monitoring.log_query import LogQueryEngine
    except ImportError:
        console.print("[red]DuckDB required for log querying.[/]")
        console.print("Install: [cyan]uv pip install 'sibyl[duckdb]'[/]")
        raise typer.Exit(1) from None

    # Auto-detect log dir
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


@logs_app.command("signals")
def logs_signals(
    last_n: int = typer.Option(50, "--last", help="Number of recent signals"),
    contract_id: str = typer.Option("", "--contract", help="Filter by contract ID"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show recent trading signals."""
    engine = _get_log_engine(log_dir)
    df = engine.signals(last_n=last_n, contract_id=contract_id)
    if df.empty:
        console.print("[yellow]No signals found.[/]")
        return
    console.print(f"[bold]Signals[/] ({len(df)} rows)")
    console.print(df.to_string(index=False))


@logs_app.command("fills")
def logs_fills(
    since: str = typer.Option("", "--since", help="Filter fills since date (YYYY-MM-DD)"),
    contract_id: str = typer.Option("", "--contract", help="Filter by contract ID"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show trade fills."""
    engine = _get_log_engine(log_dir)
    df = engine.fills(since=since, contract_id=contract_id)
    if df.empty:
        console.print("[yellow]No fills found.[/]")
        return
    console.print(f"[bold]Fills[/] ({len(df)} rows)")
    console.print(df.to_string(index=False))


@logs_app.command("trace")
def logs_trace(
    trace_id: str = typer.Argument(help="Trace ID to follow"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show full lifecycle of a traced signal."""
    engine = _get_log_engine(log_dir)
    df = engine.trace(trace_id)
    if df.empty:
        console.print(f"[yellow]No events found for trace_id={trace_id}[/]")
        return
    console.print(f"[bold]Trace[/] {trace_id} ({len(df)} events)")
    console.print(df.to_string(index=False))


@logs_app.command("latency")
def logs_latency(
    since: str = typer.Option("", "--since", help="Filter since date (YYYY-MM-DD)"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Show signal-to-fill latency statistics."""
    engine = _get_log_engine(log_dir)
    df = engine.latency_stats(since=since)
    if df.empty:
        console.print("[yellow]No latency data found.[/]")
        return
    console.print("[bold]Latency Stats[/]")
    console.print(df.to_string(index=False))


@logs_app.command("query")
def logs_query(
    sql: str = typer.Argument(help="SQL query over trade log JSONL"),
    log_dir: str | None = typer.Option(None, "--log-dir", help="Trade log directory"),
) -> None:
    """Run raw SQL over JSONL trade logs."""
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


# ---------------------------------------------------------------------------
# Research registry commands
# ---------------------------------------------------------------------------
research_app = typer.Typer(help="Research registry: list, show, roadmap, status, benchmark")
app.add_typer(research_app, name="research")


@research_app.command("list")
def research_list(
    status: str | None = typer.Option(None, help="Filter by status"),
    category: str | None = typer.Option(None, help="Filter by category"),
    domain: str | None = typer.Option(None, help="Filter by domain"),
    priority: int | None = typer.Option(None, help="Filter by priority (1-5)"),
    phase: str | None = typer.Option(None, "--phase", help="Filter by phase (p1_p4, p5)"),
) -> None:
    """List all research items."""
    from sibyl.research.registry import ResearchRegistry

    # Translate phase shorthand to priority filter
    if phase and priority is None:
        if phase == "p5":
            priority = 5

    registry = ResearchRegistry()
    entries = registry.list_items(
        status=status,
        category=category,
        domain=domain,
        priority=priority,
    )

    # Post-filter for p1_p4 (priorities 1-4)
    if phase == "p1_p4":
        entries = [e for e in entries if e.priority <= 4]

    if not entries:
        console.print("[yellow]No research items found.[/]")
        return

    table = Table(title="Research Registry")
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("Cat")
    table.add_column("P", justify="right")
    table.add_column("Effort")
    table.add_column("EV")
    table.add_column("Domains")
    table.add_column("Status", style="bold")

    status_styles = {
        "proposed": "[dim]proposed[/]",
        "evaluating": "[yellow]evaluating[/]",
        "implementing": "[blue]implementing[/]",
        "implemented": "[green]implemented[/]",
        "rejected": "[red]rejected[/]",
        "deferred": "[dim italic]deferred[/]",
    }

    for e in entries:
        table.add_row(
            e.item_id,
            e.title,
            e.category,
            str(e.priority),
            e.effort,
            e.ev_impact,
            ", ".join(e.domains),
            status_styles.get(e.status, e.status),
        )

    console.print(table)


@research_app.command("show")
def research_show(
    item_id: str = typer.Argument(help="Research item ID"),
) -> None:
    """Show full details for a research item."""
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    entry = registry.get(item_id)

    if entry is None:
        console.print(f"[red]Research item '{item_id}' not found.[/]")
        raise typer.Exit(1)

    console.print(f"\n[bold]{entry.item_id}[/] — {entry.title}")
    console.print(f"  Category: {entry.category}")
    console.print(f"  Status:   {entry.status}")
    console.print(f"  Priority: {entry.priority}")
    console.print(f"  Effort:   {entry.effort}")
    console.print(f"  EV:       {entry.ev_impact}")
    console.print(f"  Domains:  {', '.join(entry.domains)}")

    if entry.depends_on:
        console.print(f"  Depends:  {', '.join(entry.depends_on)}")
    if entry.blocks:
        console.print(f"  Blocks:   {', '.join(entry.blocks)}")
    if entry.new_deps:
        console.print(f"  New deps: {', '.join(entry.new_deps)}")
    if entry.notes_file:
        console.print(f"  Notes:    {entry.notes_file}")

    if entry.papers:
        console.print("\n[bold]Papers[/]")
        for p in entry.papers:
            title = p.get("title", "?")
            authors = p.get("authors", "?")
            year = p.get("year", "?")
            console.print(f"  - {title} ({authors}, {year})")
            if p.get("url"):
                console.print(f"    {p['url']}")

    if entry.code_targets:
        console.print("\n[bold]Code Targets[/]")
        ct_table = Table(show_header=True, box=None, padding=(0, 2))
        ct_table.add_column("File", style="cyan")
        ct_table.add_column("Symbol")
        ct_table.add_column("Action")
        ct_table.add_column("Notes")
        for ct in entry.code_targets:
            ct_table.add_row(
                ct.get("file", ""),
                ct.get("symbol", ""),
                ct.get("action", ""),
                ct.get("notes", ""),
            )
        console.print(ct_table)

    if entry.benchmark:
        console.print("\n[bold]Benchmark[/]")
        bm_table = Table(show_header=False, box=None, padding=(0, 2))
        bm_table.add_column("Metric", style="cyan")
        bm_table.add_column("Value", justify="right")
        for k, v in entry.benchmark.items():
            bm_table.add_row(k, f"{v:.4f}" if isinstance(v, float) else str(v))
        console.print(bm_table)

    console.print(f"\n  Proposed:    {entry.proposed_at}")
    if entry.evaluated_at:
        console.print(f"  Evaluated:   {entry.evaluated_at}")
    if entry.implemented_at:
        sess = entry.implemented_in_session
        console.print(f"  Implemented: {entry.implemented_at} (session {sess})")


@research_app.command("roadmap")
def research_roadmap() -> None:
    """Show research roadmap grouped by priority phase."""
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    roadmap = registry.get_roadmap()

    if not roadmap:
        console.print("[yellow]No research items found.[/]")
        return

    phase_names = {
        1: "Quick Wins",
        2: "Calibration Upgrade",
        3: "Stacking & Regime Detection",
        4: "Advanced",
        5: "Deep Learning, Microstructure & LLM Signals",
    }

    status_icons = {
        "proposed": "[dim]\u25cb[/]",
        "evaluating": "[yellow]\u25d4[/]",
        "implementing": "[blue]\u25d1[/]",
        "implemented": "[green]\u25cf[/]",
        "superseded": "[dim strikethrough]\u25cf[/]",
    }

    for priority, items in roadmap.items():
        name = phase_names.get(priority, f"Phase {priority}")
        console.print(f"\n[bold]Phase {priority}: {name}[/]")
        for e in items:
            icon = status_icons.get(e.status, "\u25cb")
            deps = ""
            if e.depends_on:
                deps = f" [dim]\u2190 {', '.join(e.depends_on)}[/]"
            console.print(f"  {icon} {e.item_id} ({e.effort}/{e.ev_impact}){deps}")


@research_app.command("status")
def research_status(
    item_id: str = typer.Argument(help="Research item ID"),
    new_status: str = typer.Argument(help="New status"),
    session: int | None = typer.Option(None, help="Session number (for implemented)"),
) -> None:
    """Update the status of a research item."""
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()

    entry = registry.get(item_id)
    if entry is None:
        console.print(f"[red]Research item '{item_id}' not found.[/]")
        raise typer.Exit(1)

    old_status = entry.status
    kwargs: dict = {}
    if session is not None:
        kwargs["session"] = session
    registry.update_status(item_id, new_status, **kwargs)
    console.print(f"[cyan]{item_id}[/]: {old_status} \u2192 [bold]{new_status}[/]")


@research_app.command("benchmark")
def research_benchmark(
    item_id: str = typer.Argument(help="Research item ID"),
    metrics: list[str] = typer.Argument(help="Metrics as key=value pairs"),
) -> None:
    """Record benchmark results for a research item."""
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()

    entry = registry.get(item_id)
    if entry is None:
        console.print(f"[red]Research item '{item_id}' not found.[/]")
        raise typer.Exit(1)

    benchmark: dict = {}
    for kv in metrics:
        if "=" not in kv:
            console.print(f"[red]Invalid metric format: '{kv}'. Use key=value.[/]")
            raise typer.Exit(1)
        k, _, v = kv.partition("=")
        try:
            benchmark[k] = float(v)
        except ValueError:
            benchmark[k] = v

    registry.add_benchmark(item_id, benchmark)
    console.print(f"[green]Benchmark recorded for {item_id}:[/]")
    for k, v in benchmark.items():
        console.print(f"  {k}: {v}")


@research_app.command("categories")
def research_categories() -> None:
    """Show category summary with item counts by status."""
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    stats = registry.get_category_stats()

    if not stats:
        console.print("[yellow]No research items found.[/]")
        return

    table = Table(title="Research Categories")
    table.add_column("Category", style="cyan")
    table.add_column("Total", justify="right")
    table.add_column("Implemented", justify="right", style="green")
    table.add_column("Proposed", justify="right", style="dim")
    table.add_column("Other", justify="right")

    for cat, counts in stats.items():
        total = sum(counts.values())
        impl = counts.get("implemented", 0)
        prop = counts.get("proposed", 0)
        other = total - impl - prop
        table.add_row(cat, str(total), str(impl), str(prop), str(other) if other else "")

    console.print(table)


@research_app.command("scout")
def research_scout(
    run: bool = typer.Option(False, "--run", help="Execute a sweep of due sources"),
    status: bool = typer.Option(False, "--status", help="Show last sweep timestamps"),
    sources: bool = typer.Option(False, "--sources", help="List configured sources"),
) -> None:
    """Research source scout — discover new research URLs."""
    from sibyl.research.scout import ResearchScout

    scout = ResearchScout()

    if sources:
        if not scout.sources:
            console.print("[yellow]No sources configured.[/]")
            return
        table = Table(title="Configured Sources")
        table.add_column("Name", style="cyan")
        table.add_column("Type")
        table.add_column("Access")
        table.add_column("Interval (d)", justify="right")
        table.add_column("Domains")
        for s in scout.sources:
            table.add_row(
                s.name,
                s.type,
                s.access_method,
                str(s.check_interval_days),
                ", ".join(s.domain_focus),
            )
        console.print(table)
        return

    if status:
        if not scout._state:
            console.print("[yellow]No sweep history found.[/]")
            return
        table = Table(title="Scout Sweep History")
        table.add_column("Source", style="cyan")
        table.add_column("Last Checked")
        for name, ts in sorted(scout._state.items()):
            table.add_row(name, ts)
        console.print(table)
        return

    if run:
        due = scout.sources_due()
        if not due:
            console.print("[green]All sources are up to date.[/]")
            return
        console.print(f"[bold]Scanning {len(due)} due source(s)...[/]")
        results = scout.run_sweep()
        out = scout.write_pending(results)
        # Summary table
        table = Table(title="Scout Sweep Results")
        table.add_column("Source", style="cyan")
        table.add_column("URLs", justify="right")
        table.add_column("Domains")
        table.add_column("Status")
        for r in results:
            if r.error:
                table.add_row(r.source, "0", "", f"[red]{r.error}[/]")
            else:
                table.add_row(
                    r.source,
                    str(len(r.urls)),
                    ", ".join(r.domain_focus),
                    "[green]OK[/]",
                )
        console.print(table)
        console.print(f"\n[dim]Results written to {out}[/]")
        return

    # Default: show help
    console.print("[yellow]Use --run, --status, or --sources. See --help.[/]")


# ---------------------------------------------------------------------------
# Model registry commands
# ---------------------------------------------------------------------------
model_app = typer.Typer(help="Model registry: list, show, compare, promote, scan")
app.add_typer(model_app, name="model")


@model_app.command("list")
def model_list(
    domain: str | None = typer.Option(None, help="Filter by domain (nfl, crypto)"),
    status: str | None = typer.Option(None, help="Filter by status"),
) -> None:
    """List all registered models."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entries = registry.list_all(domain=domain, status=status)

    if not entries:
        console.print("[yellow]No models registered.[/] Run [cyan]sibyl model scan[/] first.")
        return

    table = Table(title="Registered Models")
    table.add_column("Model", style="cyan")
    table.add_column("Domain")
    table.add_column("Features", justify="right")
    table.add_column("Accuracy", justify="right")
    table.add_column("AUC", justify="right")
    table.add_column("Brier", justify="right")
    table.add_column("Status", style="bold")

    for e in entries:
        acc = e.metrics.get("accuracy") or e.metrics.get("win_accuracy")
        auc = e.metrics.get("auc") or e.metrics.get("win_auc")
        brier = e.metrics.get("brier") or e.metrics.get("win_brier")

        status_style = {
            "production": "[green]production[/]",
            "staging": "[yellow]staging[/]",
            "deprecated": "[dim]deprecated[/]",
            "experimental": "[blue]experimental[/]",
        }.get(e.status, e.status)

        table.add_row(
            e.model_id,
            e.domain,
            str(e.n_features),
            f"{acc:.4f}" if acc else "-",
            f"{auc:.4f}" if auc else "-",
            f"{brier:.4f}" if brier else "-",
            status_style,
        )

    console.print(table)


@model_app.command("show")
def model_show(
    model_id: str = typer.Argument(help="Model ID (e.g. crypto_v5)"),
) -> None:
    """Show full details for a model."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    entry = registry.get(model_id)

    if entry is None:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1)

    console.print(f"\n[bold]{entry.model_id}[/] ({entry.domain} v{entry.version})")
    console.print(f"  Status:  {entry.status}")
    console.print(f"  Path:    {entry.path}")
    console.print(f"  Trained: {entry.trained_at}")
    if entry.description:
        console.print(f"  Notes:   {entry.description}")
    if entry.parent_version:
        console.print(f"  Parent:  {entry.parent_version}")

    # Training info
    console.print("\n[bold]Training[/]")
    console.print(f"  Features:   {entry.n_features}", end="")
    if entry.n_features_original:
        console.print(f" (pruned from {entry.n_features_original})")
    else:
        console.print()
    if entry.assets:
        console.print(f"  Assets:     {', '.join(entry.assets)}")
    if entry.val_year:
        console.print(f"  Val year:   {entry.val_year}")
    if entry.n_train:
        console.print(f"  N train:    {entry.n_train:,}")
    if entry.n_val:
        console.print(f"  N val:      {entry.n_val:,}")
    console.print(f"  Model size: {entry.model_size_bytes:,} bytes")

    # Metrics
    if entry.metrics:
        console.print("\n[bold]Metrics[/]")
        metrics_table = Table(show_header=False, box=None, padding=(0, 2))
        metrics_table.add_column("Metric", style="cyan")
        metrics_table.add_column("Value", justify="right")
        for k, v in entry.metrics.items():
            metrics_table.add_row(k, f"{v:.4f}" if isinstance(v, float) else str(v))
        console.print(metrics_table)

    # Hyperparameters
    if entry.hyperparams:
        console.print("\n[bold]Hyperparameters[/]")
        hp_table = Table(show_header=False, box=None, padding=(0, 2))
        hp_table.add_column("Param", style="cyan")
        hp_table.add_column("Value", justify="right")
        for k, v in entry.hyperparams.items():
            hp_table.add_row(k, str(v))
        console.print(hp_table)

    # Platt calibration
    if entry.platt:
        console.print("\n[bold]Platt Calibration[/]")
        console.print(f"  coef:      {entry.platt['coef']:.6f}")
        console.print(f"  intercept: {entry.platt['intercept']:.6f}")

    # Top feature importance
    if entry.feature_importance:
        console.print("\n[bold]Feature Importance[/] (top 10)")
        imp_sorted = sorted(entry.feature_importance.items(), key=lambda x: x[1], reverse=True)
        imp_table = Table(show_header=False, box=None, padding=(0, 2))
        imp_table.add_column("Feature", style="cyan")
        imp_table.add_column("Importance", justify="right")
        for name, imp in imp_sorted[:10]:
            imp_table.add_row(name, f"{imp:.4f}")
        console.print(imp_table)


@model_app.command("compare")
def model_compare(
    model_ids: list[str] = typer.Argument(help="Model IDs to compare"),
) -> None:
    """Compare metrics across models side by side."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    comparison = registry.compare(*model_ids)

    if not comparison:
        console.print("[red]No matching models found.[/]")
        raise typer.Exit(1)

    # Collect all metric keys across models
    all_keys: list[str] = []
    for row in comparison.values():
        for k in row:
            if k not in all_keys:
                all_keys.append(k)

    table = Table(title="Model Comparison")
    table.add_column("Metric", style="cyan")
    for mid in comparison:
        table.add_column(mid, justify="right")

    # Add delta column if exactly 2 models
    show_delta = len(comparison) == 2
    if show_delta:
        table.add_column("delta", justify="right")

    model_ids_list = list(comparison.keys())

    # Metrics where lower is better
    lower_is_better = {
        "brier",
        "log_loss",
        "spread_mae",
        "spread_rmse",
        "total_mae",
        "total_rmse",
        "win_brier",
    }

    for key in all_keys:
        row_values = []
        raw_values: list[float | None] = []
        for mid in model_ids_list:
            val = comparison[mid].get(key)
            if isinstance(val, float):
                row_values.append(f"{val:.4f}")
                raw_values.append(val)
            elif val is not None:
                row_values.append(str(val))
                raw_values.append(None)
            else:
                row_values.append("-")
                raw_values.append(None)

        if show_delta and len(raw_values) == 2 and all(isinstance(v, float) for v in raw_values):
            v1, v0 = raw_values[1], raw_values[0]
            assert isinstance(v1, float) and isinstance(v0, float)
            delta = v1 - v0
            # Determine if delta is good or bad
            is_improvement = (delta < 0) if key in lower_is_better else (delta > 0)
            color = "green" if is_improvement else "red"
            row_values.append(f"[{color}]{delta:+.4f}[/]")
        elif show_delta:
            row_values.append("")

        table.add_row(key, *row_values)

    console.print(table)


@model_app.command("promote")
def model_promote(
    model_id: str = typer.Argument(help="Model ID to promote"),
    to_status: str = typer.Option("production", help="Target status"),
) -> None:
    """Promote a model (default: to production)."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()

    entry = registry.get(model_id)
    if entry is None:
        console.print(f"[red]Model '{model_id}' not found.[/]")
        raise typer.Exit(1)

    old_prod = registry.get_production(entry.domain)
    registry.promote(model_id, to_status)

    console.print(f"[green]{model_id}[/] → [bold]{to_status}[/]")
    if old_prod and old_prod.model_id != model_id and to_status == "production":
        console.print(f"[dim]{old_prod.model_id} → deprecated[/]")


@model_app.command("scan")
def model_scan(
    models_dir: str = typer.Option("models", help="Models directory to scan"),
) -> None:
    """Scan models directory and register any new models."""
    from sibyl.models.registry import ModelRegistry

    console.print(f"[bold green]Scanning[/] {models_dir}/")
    registry = ModelRegistry.scan_models_dir(models_dir)
    entries = registry.list_all()

    console.print(f"  Found [cyan]{len(entries)}[/] models")
    for e in entries:
        console.print(f"    {e.model_id} ({e.domain}) — {e.status}")

    console.print(f"\n[green]Registry saved to {registry._path}[/]")


@app.command()
def prices(
    contract: str = typer.Option(..., "--contract", help="Contract ID to track"),
    config_path: str = typer.Option(
        "configs/paper_crypto.toml",
        "--config",
        help="Path to config file",
    ),
    exchange: str = typer.Option("kalshi", help="Exchange: kalshi or polymarket"),
    paper: bool = typer.Option(True, help="Use paper client (no auth needed)"),
    polls: int = typer.Option(20, "--polls", help="Number of price polls"),
    interval: float = typer.Option(1.0, "--interval", help="Seconds between polls"),
) -> None:
    """Show live price stats for a contract (polls exchange N times)."""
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


@app.command("execution-report")
def execution_report(
    shortfall_path: str = typer.Option(
        "data/shortfall.json",
        "--shortfall",
        help="Path to shortfall history JSON file",
    ),
) -> None:
    """Show implementation shortfall report (execution quality)."""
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


@app.command("train-ppo")
def train_ppo(
    log_dir: str = typer.Option("logs/trading", help="JSONL trade log directory"),
    output: str = typer.Option("models/ppo_tuner.zip", help="Output model path"),
    timesteps: int = typer.Option(10_000, help="Training timesteps"),
) -> None:
    """Train PPO strategy tuner offline from trade logs."""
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


_DASHBOARD_PID = Path("/tmp/sibyl-dashboard.pid")


@app.command()
def dashboard(
    port: int = typer.Option(8271, help="Server port"),
    host: str = typer.Option("127.0.0.1", help="Bind address"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open browser on launch"),
    background: bool = typer.Option(False, "--bg/--fg", help="Run in background"),
    stop: bool = typer.Option(False, "--stop", help="Stop background dashboard"),
    status: bool = typer.Option(False, "--status", help="Check if dashboard is running"),
) -> None:
    """Launch the ops dashboard web UI.

    Start: sibyl dashboard
    Background: sibyl dashboard --bg
    Stop: sibyl dashboard --stop
    Status: sibyl dashboard --status
    """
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
        console.print(f"[yellow]Dashboard already running (PID {pid}) → http://{host}:{port}")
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
    console.print(f"[green]◈ Sibyl Dashboard → http://{host}:{port}")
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
    console.print(f"[green]◈ Sibyl Dashboard started (PID {proc.pid}) → http://{host}:{port}")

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


@app.command()
def allocate(
    total_bankroll: int = typer.Option(2_000_000, help="Total bankroll in cents"),
    log_path: str = typer.Option("data/trades.jsonl", help="Trade log JSONL path"),
    output: str = typer.Option("data/allocation.json", help="Output allocation JSON"),
    domains: str = typer.Option(
        "crypto,nfl,economics,mlb,nhl,weather",
        help="Comma-separated domain list",
    ),
    entropy_views: bool = typer.Option(False, help="Apply entropy pooling views"),
    checkpoint_dir: str | None = typer.Option(
        None,
        help="Read returns from paper checkpoint JSONs in this directory",
    ),
) -> None:
    """Compute cross-domain portfolio allocation using HRP."""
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
    )
    orch = PortfolioOrchestrator(config)

    if checkpoint_dir is not None:
        # Auto-discover checkpoint files from directory
        from pathlib import Path

        ckpt_dir = Path(checkpoint_dir)
        checkpoint_paths = _discover_checkpoints(ckpt_dir, domain_list)

        if checkpoint_paths:
            console.print(f"[bold]Extracting returns from checkpoints in[/] {checkpoint_dir}")
            for domain, path in sorted(checkpoint_paths.items()):
                console.print(f"  {domain}: [cyan]{path}[/]")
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
    """Auto-discover paper trading checkpoint files in a directory.

    Matches patterns: paper_state_{domain}.json, paper_{domain}_state.json,
    paper_{domain}_state.json, paper_state_{model_name}.json
    """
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


# ── Supervisor subcommands ──────────────────────────────────────────
supervisor_app = typer.Typer(help="Autonomous supervisor: watch, retrain, digest, status.")
app.add_typer(supervisor_app, name="supervisor")


def _load_supervisor_config() -> Any:
    """Load supervisor config from configs/supervisor.toml."""
    from sibyl.supervisor.config import RemoteTrainingConfig, SupervisorConfig

    toml_path = Path("configs/supervisor.toml")
    if not toml_path.exists():
        return SupervisorConfig()

    try:
        import tomli
    except ImportError:
        import tomllib as tomli  # type: ignore[no-redef]

    data = tomli.loads(toml_path.read_text())
    section = data.get("supervisor", {})

    # Handle nested sub-dicts
    cooldown = section.pop("domain_cooldown_hours", None)
    remote_raw = section.pop("remote_training", None)

    cfg = SupervisorConfig(**{k: v for k, v in section.items() if hasattr(SupervisorConfig, k)})
    if cooldown:
        cfg.domain_cooldown_hours = cooldown
    if remote_raw:
        cfg.remote_training = RemoteTrainingConfig(**remote_raw)
    return cfg


@supervisor_app.command()
def watch(
    dry_run: bool = typer.Option(False, "--dry-run", help="Override dry_run=true"),
) -> None:
    """Run one watcher scan cycle (systemd timer target)."""
    from sibyl.supervisor.watcher import SupervisorWatcher

    config = _load_supervisor_config()
    if dry_run:
        config.dry_run = True
    watcher = SupervisorWatcher(config=config)
    summary = watcher.run_cycle()

    console.print(f"\n[bold]Supervisor Watch[/] @ {summary['timestamp']}")
    console.print(f"  Domains scanned: {', '.join(summary['domains_scanned']) or 'none'}")
    if summary["new_refits"]:
        console.print(f"  [yellow]New refits queued: {', '.join(summary['new_refits'])}[/]")
    if summary["emergencies"]:
        console.print(f"  [red]Emergencies: {', '.join(summary['emergencies'])}[/]")
    console.print(f"  Pending refits: {summary['pending_refits']}")

    # Show per-domain metrics
    metrics = summary.get("domain_metrics", {})
    if metrics:
        table = Table(title="Domain Metrics")
        table.add_column("Domain", style="cyan")
        table.add_column("Equity")
        table.add_column("Drawdown")
        table.add_column("Trades")
        table.add_column("Win Rate")
        for domain, m in sorted(metrics.items()):
            table.add_row(
                domain,
                f"${m['equity_cents'] / 100:.0f}",
                f"{m['drawdown_pct']:.1%}",
                str(m["trade_count"]),
                f"{m['win_rate']:.1%}" if m["trade_count"] > 0 else "N/A",
            )
        console.print(table)


@supervisor_app.command("status")
def supervisor_status() -> None:
    """Show supervisor state: pending refits, cooldowns, last actions."""
    from sibyl.supervisor.intervention_tracker import InterventionTracker
    from sibyl.supervisor.state import SupervisorState

    config = _load_supervisor_config()
    state = SupervisorState.load(config.state_path)

    console.print("\n[bold]Supervisor Status[/]")
    console.print(f"  Last watch: {state.last_watch_cycle or 'never'}")
    console.print(f"  Last analysis: {state.last_analysis or 'never'}")

    # Pending refits
    if state.pending_refits:
        table = Table(title="Pending Refits")
        table.add_column("Domain", style="cyan")
        table.add_column("Reason")
        table.add_column("Confidence")
        table.add_column("Posterior")
        table.add_column("Obs")
        table.add_column("Queued")
        for r in state.pending_refits:
            table.add_row(
                r.domain,
                r.reason,
                f"{r.confidence:.2f}",
                f"{r.accuracy_posterior:.3f}",
                str(r.n_observations),
                r.queued_at[:19],
            )
        console.print(table)
    else:
        console.print("  [green]No pending refits[/]")

    # Active retraining
    if state.active_retraining:
        console.print(
            f"  [yellow]Active retrain: {state.active_retraining.get('domain')} "
            f"(started {state.active_retraining.get('started_at', '?')[:19]})[/]",
        )

    # Cooldowns
    active_cooldowns = {
        d: t for d, t in state.domain_cooldowns.items() if state.is_cooldown_active(d)
    }
    if active_cooldowns:
        console.print("\n  [dim]Active cooldowns:[/]")
        for domain, until in sorted(active_cooldowns.items()):
            console.print(f"    {domain}: until {until[:19]}")

    # Recent refits
    recent = state.refit_history[-5:]
    if recent:
        table = Table(title="Recent Refits (last 5)")
        table.add_column("Domain", style="cyan")
        table.add_column("Status")
        table.add_column("Completed")
        for h in recent:
            table.add_row(
                h.get("domain", "?"),
                h.get("status", "?"),
                h.get("completed_at", "?")[:19],
            )
        console.print(table)

    # Intervention track record
    track = InterventionTracker.summarize_track_record(state.interventions)
    if track:
        table = Table(title="Intervention Track Record")
        table.add_column("Trigger", style="cyan")
        table.add_column("Improved", style="green")
        table.add_column("Worsened", style="red")
        table.add_column("Neutral")
        table.add_column("Pending", style="dim")
        for trigger, counts in sorted(track.items()):
            table.add_row(
                trigger,
                str(counts.get("improved", 0)),
                str(counts.get("worsened", 0)),
                str(counts.get("neutral", 0)),
                str(counts.get("pending", 0)),
            )
        console.print(table)


@supervisor_app.command()
def retrain(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would happen"),
) -> None:
    """Process the pending refit queue (train → validate → deploy)."""
    from sibyl.supervisor.retrainer import SupervisorRetrainer

    config = _load_supervisor_config()
    if dry_run:
        config.dry_run = True
    retrainer = SupervisorRetrainer(config=config)
    result = retrainer.process_queue()

    status_str = result.get("status", "unknown")
    if status_str == "deployed":
        console.print(
            f"[green]Deployed new model for {result['domain']}[/]",
        )
    elif status_str == "dry_run":
        console.print(
            f"[yellow]DRY RUN: would retrain {result['domain']}[/]\n"
            f"  Reason: {result.get('reason')}\n"
            f"  Command: {result.get('command')}",
        )
    elif status_str == "empty":
        console.print("[dim]No pending refits to process[/]")
    elif status_str == "busy":
        console.print(f"[yellow]{result.get('detail')}[/]")
    else:
        console.print(f"[red]Retrain {status_str}: {result.get('detail', '')}[/]")


@supervisor_app.command()
def digest() -> None:
    """Generate daily diagnostic digest (Claude Haiku)."""
    from sibyl.llm_budget import LLMBudgetTracker
    from sibyl.supervisor.analyst import SupervisorAnalyst

    config = _load_supervisor_config()
    budget = LLMBudgetTracker()
    analyst = SupervisorAnalyst(config=config, budget=budget)
    result = analyst.generate_digest()

    console.print(f"\n[bold]Supervisor Digest[/] ({result.get('generated_at', '')[:19]})")
    console.print(f"  LLM: {'yes' if result.get('used_llm') else 'no (heuristic)'}")

    if result.get("daily_summary"):
        console.print(f"\n  {result['daily_summary']}")

    diag = result.get("diagnosis", [])
    if diag:
        console.print("\n  [bold]Diagnosis:[/]")
        for d in diag:
            console.print(
                f"    [{d.get('domain')}] {d.get('issue')} "
                f"(cause: {d.get('likely_cause')}, conf={d.get('confidence', 0):.1f})",
            )

    recs = result.get("recommendations", [])
    if recs:
        console.print("\n  [bold]Recommendations:[/]")
        for r in recs:
            console.print(
                f"    [{r.get('priority', '?')}] {r.get('action')} "
                f"{r.get('domain')}: {r.get('reasoning')}",
            )

    if result.get("meta_observations"):
        console.print(f"\n  [dim]Meta: {result['meta_observations']}[/]")


@supervisor_app.command()
def approve(
    domain: str = typer.Argument(help="Domain to approve staged model for"),
) -> None:
    """Manually approve a staged model for production."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    staged = registry.list_all(domain=domain, status="staging")
    if not staged:
        console.print(f"[red]No staged models found for {domain}[/]")
        raise typer.Exit(1)

    model = staged[-1]  # Most recent
    registry.promote(model.model_id, to_status="production")
    console.print(f"[green]Promoted {model.model_id} to production[/]")


@supervisor_app.command()
def rollback(
    domain: str = typer.Argument(help="Domain to rollback"),
) -> None:
    """Revert to previous production model."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    deprecated = registry.list_all(domain=domain, status="deprecated")
    if not deprecated:
        console.print(f"[red]No deprecated models found for {domain}[/]")
        raise typer.Exit(1)

    # Find most recently deprecated (was previously production)
    prev = deprecated[-1]
    registry.promote(prev.model_id, to_status="production")
    console.print(f"[green]Rolled back to {prev.model_id}[/]")


@app.command()
def architect(
    action: str = typer.Argument(
        "start",
        help="Action: start (run daemon), status (show state), reason (manual query)",
    ),
    once: bool = typer.Option(False, "--once", help="Single tick, print advice, exit"),
    dry_run: bool = typer.Option(True, "--dry-run/--live", help="Dry run (no real actions)"),
    config_path: str = typer.Option(
        "configs/architect.toml",
        "--config",
        help="TOML config file",
    ),
    query: str = typer.Option("", "--query", "-q", help="Query for 'reason' action"),
) -> None:
    """Architect daemon — autonomous supervisory intelligence.

    \b
    Actions:
      start   Run the daemon (continuous or --once for single tick)
      status  Show current architect state from knowledge graph
      reason  Manual LLM reasoning query (requires --query)

    \b
    Examples:
      sibyl architect start --once --dry-run     # Single tick, no actions
      sibyl architect start                      # Continuous daemon
      sibyl architect start --live               # Continuous with real actions
      sibyl architect status                     # Show current state
      sibyl architect reason -q "explain crypto drawdown"
    """
    import asyncio

    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]

    from sibyl.architect.config import ArchitectConfig
    from sibyl.architect.daemon import ArchitectDaemon

    # Load config
    cfg = ArchitectConfig()
    config_file = Path(config_path)
    if config_file.exists():
        with config_file.open("rb") as f:
            toml_data = tomllib.load(f)
        arch_section = toml_data.get("architect", {})
        if arch_section:
            cfg = ArchitectConfig.from_dict(dict(arch_section))

    if action == "start":
        daemon = ArchitectDaemon(config=cfg, once=once, dry_run=dry_run)

        # Wire existing supervisor watcher
        from sibyl.supervisor.config import SupervisorConfig
        from sibyl.supervisor.watcher import SupervisorWatcher

        watcher = SupervisorWatcher(config=SupervisorConfig(), data_dir=cfg.data_dir)
        daemon.wire_watcher(watcher)

        # Wire cross-domain correlator
        from sibyl.architect.cross_domain import CrossDomainCorrelator

        daemon.wire_cross_domain(
            CrossDomainCorrelator(
                pnl_correlation_threshold=cfg.cross_domain.pnl_correlation_threshold,
                regime_alignment_window_days=cfg.cross_domain.regime_alignment_window_days,
            )
        )

        # Wire decision engine
        from sibyl.architect.decision_engine import DecisionEngine

        daemon.wire_decision_engine(DecisionEngine())

        # Wire reasoning engine
        from sibyl.architect.reasoning import ReasoningEngine

        budget = None
        try:
            from sibyl.llm_budget import LLMBudgetTracker

            budget = LLMBudgetTracker()
        except Exception:
            pass
        daemon.wire_reasoning(ReasoningEngine(config=cfg.llm, budget=budget))

        # Wire feedback loop
        from sibyl.architect.feedback import FeedbackLoop

        daemon.wire_feedback(
            FeedbackLoop(
                confounder_window_days=cfg.feedback.confounder_window_days,
                causal_confidence_threshold=cfg.feedback.causal_confidence_threshold,
            )
        )

        # Wire actions
        from sibyl.architect.actions import ActionCatalog

        daemon.wire_actions(ActionCatalog(guardrails=cfg.guardrails, dry_run=dry_run))

        async def _run() -> None:
            await daemon.start()
            try:
                await daemon.run()
            finally:
                await daemon.stop()

        console.print(
            f"[bold]Architect daemon[/] "
            f"({'single tick' if once else 'continuous'}, "
            f"{'dry run' if dry_run else '[red]LIVE[/]'})"
        )
        asyncio.run(_run())

    elif action == "status":
        from sibyl.architect.knowledge_graph import KnowledgeGraph

        kg = KnowledgeGraph(db_path=cfg.db_path)
        table = Table(title="Architect Status")
        table.add_column("Metric", style="bold")
        table.add_column("Value", justify="right")
        table.add_row("Snapshots stored", str(kg.snapshot_count()))
        table.add_row("Decisions logged", str(kg.decision_count()))

        # Recent decisions
        decisions = kg.recent_decisions(limit=5)
        table.add_row("Recent decisions", str(len(decisions)))
        console.print(table)

        if decisions:
            dt = Table(title="Recent Decisions")
            dt.add_column("Time")
            dt.add_column("Category")
            dt.add_column("Domain")
            dt.add_column("Action")
            dt.add_column("LLM")
            for d in decisions:
                dt.add_row(
                    d["ts"][:19],
                    d["category"],
                    d.get("domain") or "-",
                    d.get("action_taken") or "-",
                    "yes" if d.get("llm_used") else "no",
                )
            console.print(dt)

        # Cross-domain correlations
        corrs = kg.cross_correlations()
        if corrs:
            ct = Table(title="Cross-Domain Correlations")
            ct.add_column("Domain A")
            ct.add_column("Domain B")
            ct.add_column("PnL Corr", justify="right")
            for c in corrs:
                ct.add_row(
                    c["domain_a"],
                    c["domain_b"],
                    f"{c['pnl_correlation']:.3f}",
                )
            console.print(ct)

        kg.close()

    elif action == "reason":
        if not query:
            console.print("[red]--query required for 'reason' action[/]")
            raise typer.Exit(1)

        from sibyl.architect.knowledge_graph import KnowledgeGraph
        from sibyl.architect.reasoning import ReasoningEngine
        from sibyl.architect.state_collector import StateCollector

        collector = StateCollector(data_dir=cfg.data_dir)
        snapshot = collector.collect()
        kg = KnowledgeGraph(db_path=cfg.db_path)

        budget = None
        try:
            from sibyl.llm_budget import LLMBudgetTracker

            budget = LLMBudgetTracker()
        except Exception:
            pass

        engine = ReasoningEngine(config=cfg.llm, budget=budget)
        result = engine.reason_manual(query, snapshot, kg)

        if result.get("llm_used"):
            console.print(f"\n[bold]Model:[/] {result.get('llm_model', '?')}")
            if result.get("diagnosis"):
                console.print(f"\n[bold]Diagnosis:[/]\n{result['diagnosis']}")
            if result.get("summary"):
                console.print(f"\n[bold]Summary:[/]\n{result['summary']}")
            actions = result.get("actions", [])
            if actions:
                console.print(f"\n[bold]Recommended actions ({len(actions)}):[/]")
                for a in actions:
                    conf = a.get("confidence", 0)
                    console.print(
                        f"  [{conf:.0%}] {a.get('type', '?')} → "
                        f"{a.get('domain', '?')}: {a.get('reasoning', '')}"
                    )
            confounders = result.get("confounders", [])
            if confounders:
                console.print("\n[bold]Confounders:[/]")
                for c in confounders:
                    console.print(f"  • {c}")
            if result.get("follow_up_in_hours"):
                console.print(f"\n[dim]Suggested re-check: {result['follow_up_in_hours']}h[/]")
        else:
            console.print("\n[bold]Reasoning result (heuristic):[/]")
            console.print(json.dumps(result, indent=2, default=str))
        kg.close()

    else:
        console.print(f"[red]Unknown action: {action}[/]")
        console.print("Valid actions: start, status, reason")
        raise typer.Exit(1)


# ── Copy trader subcommands ──────────────────────────────────────────

copy_app = typer.Typer(help="Copy trader: monitor top Polymarket wallets and mirror trades.")
app.add_typer(copy_app, name="copy")


@copy_app.command("profile")
def copy_profile(
    top_n: int = typer.Option(200, "--top-n", help="Profile top N wallets from leaderboard"),
    max_trades: int = typer.Option(5000, "--max-trades", help="Max trades to fetch per wallet"),
    output: str = typer.Option(
        "data/wallet_profiles.parquet", "--output", help="Output parquet path"
    ),
) -> None:
    """Batch-profile wallets from Polymarket leaderboard."""
    import asyncio as _asyncio

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )
    from sibyl.execution.wallet_profiler import WalletProfileConfig, WalletProfiler

    async def _run() -> None:
        console.print(f"[bold green]Sibyl Copy Profile[/] -- Profiling top {top_n} wallets")

        # Fetch wallet list from leaderboard
        monitor = PolymarketWalletMonitor(
            config=WalletMonitorConfig(track_top_n=top_n),
        )
        n = await monitor.refresh_leaderboard()
        wallets = list(monitor.leaders.keys())
        console.print(f"  Leaderboard: {n} leaders loaded, profiling {len(wallets)}")

        # Profile
        profiler = WalletProfiler(
            config=WalletProfileConfig(
                max_trades_per_wallet=max_trades,
                data_path=Path(output),
            ),
        )
        try:
            from rich.progress import Progress

            with Progress(console=console) as progress:
                task = progress.add_task("Profiling wallets...", total=len(wallets))
                profiles = {}
                for w in wallets:
                    p = await profiler.profile_wallet(w)
                    if p is not None:
                        profiles[w] = p
                    progress.advance(task)

            profiler.save(profiles)
            console.print(f"\n[green]Profiled {len(profiles)} wallets → {output}[/]")

            # Summary table
            table = Table(title="Top 10 Profiled Wallets (by win rate)")
            table.add_column("Wallet", style="dim", width=12)
            table.add_column("Trades", justify="right")
            table.add_column("Win Rate", justify="right")
            table.add_column("Freq/day", justify="right")
            table.add_column("Avg Size", justify="right")
            table.add_column("HHI", justify="right")
            table.add_column("Hold (hrs)", justify="right")

            sorted_p = sorted(profiles.values(), key=lambda p: p.win_rate, reverse=True)
            for p in sorted_p[:10]:
                table.add_row(
                    p.wallet[:12],
                    str(p.total_trades),
                    f"{p.win_rate:.1%}",
                    f"{p.trade_frequency_per_day:.1f}",
                    f"${p.avg_trade_size_usd:,.0f}",
                    f"{p.domain_concentration:.2f}",
                    f"{p.avg_holding_period_hours:.0f}",
                )
            console.print(table)
        finally:
            await profiler.close()

    _asyncio.run(_run())


@copy_app.command("clusters")
def copy_clusters(
    profiles_path: str = typer.Option(
        "data/wallet_profiles.parquet", "--profiles", help="Profiles parquet path"
    ),
    n_clusters: int = typer.Option(8, "--n-clusters", help="Number of clusters"),
    output: str = typer.Option(
        "data/wallet_clusters.parquet", "--output", help="Output parquet path"
    ),
) -> None:
    """Cluster profiled wallets by behavioral similarity."""
    from sibyl.execution.wallet_cluster import WalletClusterConfig, WalletClusterer
    from sibyl.execution.wallet_profiler import WalletProfileConfig, WalletProfiler

    console.print("[bold green]Sibyl Copy Clusters[/] -- Clustering wallets")

    profiler = WalletProfiler(config=WalletProfileConfig(data_path=Path(profiles_path)))
    profiles = profiler.load()
    if not profiles:
        console.print(f"[red]No profiles found at {profiles_path}[/]")
        console.print("Run first: sibyl copy profile")
        raise typer.Exit(1)

    console.print(f"  Loaded {len(profiles)} profiles")

    clusterer = WalletClusterer(
        config=WalletClusterConfig(n_clusters=n_clusters, data_path=Path(output)),
    )
    results, centroids = clusterer.fit(profiles)
    clusterer.save(results, centroids)

    console.print(f"\n[green]{len(results)} wallets → {len(centroids)} clusters → {output}[/]")

    # Cluster summary table
    table = Table(title="Cluster Summary")
    table.add_column("Cluster", justify="right")
    table.add_column("Members", justify="right")
    table.add_column("Win Rate", justify="right")
    table.add_column("Trade Size", justify="right")
    table.add_column("Freq/day", justify="right")
    table.add_column("HHI", justify="right")
    table.add_column("Hold (hrs)", justify="right")

    for c in sorted(centroids, key=lambda x: x.n_members, reverse=True):
        table.add_row(
            str(c.cluster_id),
            str(c.n_members),
            f"{c.centroid.get('win_rate', 0):.1%}",
            f"${c.centroid.get('avg_trade_size_usd', 0):,.0f}",
            f"{c.centroid.get('trade_frequency_per_day', 0):.1f}",
            f"{c.centroid.get('domain_concentration', 0):.2f}",
            f"{c.centroid.get('avg_holding_period_hours', 0):.0f}",
        )
    console.print(table)


@copy_app.command()
def monitor(
    top_n: int = typer.Option(200, help="Track top N wallets"),
    poll: float = typer.Option(30.0, help="Poll interval in seconds"),
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Run wallet monitor — polls Polymarket, writes IPC signals."""
    import asyncio as _asyncio

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )

    cfg = WalletMonitorConfig(
        track_top_n=top_n,
        poll_interval_s=poll,
        ipc_dir=ipc_dir,
    )
    mon = PolymarketWalletMonitor(config=cfg)
    console.print(f"[green]Starting copy trader monitor[/] — tracking top {top_n}")
    try:
        _asyncio.run(mon.run())
    except KeyboardInterrupt:
        console.print("[yellow]Monitor stopped.[/]")


@copy_app.command()
def leaders(
    top_n: int = typer.Option(200, help="Track top N wallets"),
) -> None:
    """Show tracked leaders and their stats."""
    import asyncio as _asyncio

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )

    async def _fetch() -> PolymarketWalletMonitor:
        cfg = WalletMonitorConfig(track_top_n=top_n)
        mon = PolymarketWalletMonitor(config=cfg)
        await mon.refresh_leaderboard()
        return mon

    mon = _asyncio.run(_fetch())

    tbl = Table(title=f"Top {len(mon.leaders)} Polymarket Leaders")
    tbl.add_column("Rank", justify="right")
    tbl.add_column("Name")
    tbl.add_column("PnL", justify="right")
    tbl.add_column("ROI", justify="right")
    tbl.add_column("Bucket")
    tbl.add_column("Wallet")

    for profile in sorted(mon.leaders.values(), key=lambda p: p.rank):
        tbl.add_row(
            str(profile.rank),
            profile.name,
            f"${profile.pnl:,.0f}",
            f"{profile.roi:.1%}",
            profile.bucket,
            profile.wallet[:10] + "...",
        )

    console.print(tbl)


@copy_app.command()
def signals(
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Show current leader signals from IPC."""
    ipc_path = Path(ipc_dir) / "leader_signals.json"
    if not ipc_path.exists():
        console.print("[yellow]No leader signals file found.[/]")
        raise typer.Exit(0)

    data = json.loads(ipc_path.read_text())
    sigs = data.get("signals", [])
    exits = data.get("exits", [])

    console.print(
        f"[bold]Cycle {data.get('scan_cycle', '?')}[/] — "
        f"{data.get('leaders_tracked', '?')} tracked, "
        f"{data.get('leaders_active', '?')} active"
    )

    if sigs:
        tbl = Table(title=f"{len(sigs)} Leader Signals")
        tbl.add_column("Leader")
        tbl.add_column("Bucket")
        tbl.add_column("Side")
        tbl.add_column("Price", justify="right")
        tbl.add_column("Conv", justify="right")
        tbl.add_column("Market")
        for s in sigs:
            tbl.add_row(
                s.get("leader_name", "?"),
                s.get("leader_bucket", "?"),
                s.get("side", "?"),
                f"{s.get('leader_price_cents', 0)}¢",
                str(s.get("convergence_count", 0)),
                s.get("market_title", "")[:50],
            )
        console.print(tbl)
    else:
        console.print("[dim]No entry signals.[/]")

    if exits:
        tbl2 = Table(title=f"{len(exits)} Leader Exits")
        tbl2.add_column("Leader")
        tbl2.add_column("Side")
        tbl2.add_column("Price", justify="right")
        tbl2.add_column("Conv Exit", justify="right")
        tbl2.add_column("Token")
        for e in exits:
            tbl2.add_row(
                e.get("leader_name", "?"),
                e.get("exit_side", "?"),
                f"{e.get('exit_price_cents', 0)}¢",
                str(e.get("convergence_exit_count", 0)),
                e.get("token_id", "")[:20],
            )
        console.print(tbl2)


@copy_app.command("run")
def copy_run(
    config: str = typer.Option("", help="TOML config path"),
    bankroll: int = typer.Option(10_000, help="Bankroll in cents"),
    kelly_cap: float = typer.Option(0.12, help="Kelly fraction cap"),
    min_convergence: int = typer.Option(2, help="Min leader convergence"),
    top_n: int = typer.Option(200, help="Track top N wallets"),
    poll: float = typer.Option(5.0, help="Executor poll interval seconds"),
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
    live: bool = typer.Option(False, help="Live execution (default: dry run)"),
) -> None:
    """Run copy trader: monitor + executor + exit management in one loop."""
    import asyncio as _asyncio
    import signal as _signal

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )
    from sibyl.execution.copy_trade_executor import (
        CopyExecutorConfig,
        CopyTradeExecutor,
    )
    from sibyl.execution.leader_scorer import LeaderScorer

    # Load TOML config if provided, otherwise use CLI flags
    exec_kwargs: dict[str, Any] = {
        "bankroll_cents": bankroll,
        "kelly_fraction_cap": kelly_cap,
        "min_convergence": min_convergence,
        "ipc_dir": ipc_dir,
        "dry_run": not live,
        "enable_jitter": True,
        "enable_bayesian_scaling": True,
        "enable_adversarial_checks": True,
    }
    mon_kwargs: dict[str, Any] = {
        "track_top_n": top_n,
        "ipc_dir": ipc_dir,
    }
    if config:
        import tomllib

        with open(config, "rb") as f:
            toml = tomllib.load(f)
        # Map TOML sections to config objects
        if "executor" in toml:
            exec_kwargs.update(toml["executor"])
        if "monitor" in toml:
            mon_kwargs.update(toml["monitor"])
        # Override dry_run from CLI --live flag
        if live:
            exec_kwargs["dry_run"] = False

    exec_cfg = CopyExecutorConfig(**exec_kwargs)
    mon_cfg = WalletMonitorConfig(**mon_kwargs)

    scorer = LeaderScorer(data_path=Path("data/leader_trades.parquet"))
    executor = CopyTradeExecutor(config=exec_cfg, scorer=scorer)
    mon = PolymarketWalletMonitor(config=mon_cfg)

    mode_str = "[red]LIVE[/]" if live else "[green]DRY RUN[/]"
    console.print(
        f"[bold]Copy trader {mode_str}[/] — "
        f"bankroll={bankroll}¢, kelly={kelly_cap}, "
        f"convergence>={min_convergence}, top-{top_n}"
    )

    async def _run() -> None:
        import structlog

        log = structlog.get_logger("copy_trader")
        shutdown = _asyncio.Event()
        # Paper P&L tracking
        paper_realized_cents: list[int] = [0]  # mutable container
        paper_trades: list[int] = [0]
        paper_wins: list[int] = [0]

        def _handle_signal(*_: Any) -> None:
            log.info("Shutdown signal received")
            shutdown.set()

        loop = _asyncio.get_running_loop()
        for sig in (_signal.SIGTERM, _signal.SIGINT):
            loop.add_signal_handler(sig, _handle_signal)

        stats_interval = 60.0
        last_stats = 0.0
        import time as _time

        async def _monitor_task() -> None:
            """Run wallet monitor until shutdown."""
            while not shutdown.is_set():
                try:
                    await mon.run_once()
                except Exception:
                    log.exception("Monitor cycle failed")
                try:
                    await _asyncio.wait_for(
                        shutdown.wait(),
                        timeout=mon_cfg.priority_poll_interval_s,
                    )
                    return  # shutdown signaled
                except TimeoutError:
                    pass

        async def _executor_task() -> None:
            """Read signals from monitor, execute, check exits."""
            nonlocal last_stats
            # Wait for monitor to do first scan
            await _asyncio.sleep(mon_cfg.priority_poll_interval_s + 1)

            while not shutdown.is_set():
                try:
                    # Read IPC signals written by monitor
                    ipc_path = Path(ipc_dir) / "leader_signals.json"
                    if ipc_path.exists():
                        data = json.loads(ipc_path.read_text())
                        raw_signals = data.get("signals", [])

                        if raw_signals:
                            from sibyl.domains.crypto.polymarket_wallet_monitor import (
                                LeaderSignal,
                            )

                            parsed = []
                            for s in raw_signals:
                                try:
                                    parsed.append(
                                        LeaderSignal(
                                            leader_wallet=s["leader_wallet"],
                                            leader_name=s["leader_name"],
                                            leader_rank=s["leader_rank"],
                                            leader_roi=s["leader_roi"],
                                            leader_bucket=s["leader_bucket"],
                                            token_id=s["token_id"],
                                            market_title=s["market_title"],
                                            side=s["side"],
                                            leader_price_cents=s["leader_price_cents"],
                                            leader_size=s["leader_size"],
                                            current_yes_bid=s["current_yes_bid"],
                                            current_yes_ask=s["current_yes_ask"],
                                            leader_confidence=s["leader_confidence"],
                                            convergence_count=s["convergence_count"],
                                            time_to_resolution_hours=s.get(
                                                "time_to_resolution_hours", 480.0
                                            ),
                                            detected_at=s.get("detected_at", ""),
                                            domain=s.get("domain", "general"),
                                            source_exchange=s.get("source_exchange", "polymarket"),
                                        )
                                    )
                                except (KeyError, TypeError):
                                    continue

                            if parsed:
                                fills = await executor.execute_batch(parsed)
                                if fills:
                                    executor.write_fills_ipc(fills)
                                    log.info(
                                        "Executed %d/%d signals",
                                        len(fills),
                                        len(parsed),
                                    )

                    # Check exits on all positions
                    if exec_cfg.enable_exit_management:
                        for token_id in list(executor._positions.keys()):
                            qty = executor._positions.get(token_id, 0)
                            if qty <= 0:
                                continue
                            entry = executor._position_entries.get(token_id)
                            if entry is None:
                                continue
                            entry_price, _, side = entry
                            # Use mid price as proxy
                            current = entry_price  # fallback
                            ttr = 480.0  # fallback
                            # Try reading from IPC signal data
                            if ipc_path.exists():
                                for s in raw_signals:
                                    if s.get("token_id") == token_id:
                                        current = (
                                            s.get("current_yes_bid", entry_price)
                                            + s.get("current_yes_ask", entry_price)
                                        ) // 2
                                        raw_ttr = s.get("time_to_resolution_hours", 480.0)
                                        # Only use positive TTR; negative = unknown
                                        if raw_ttr > 0:
                                            ttr = raw_ttr
                                        break
                            exit_info = executor.should_exit_position(token_id, current, ttr)
                            if exit_info:
                                # Calculate realized P&L
                                exit_qty = exit_info["quantity"]
                                exit_price = exit_info["exit_price_cents"]
                                if side == "BUY":
                                    pnl = (exit_price - entry_price) * exit_qty
                                else:
                                    pnl = (entry_price - exit_price) * exit_qty
                                paper_realized_cents[0] += pnl
                                paper_trades[0] += 1
                                if pnl > 0:
                                    paper_wins[0] += 1
                                log.info(
                                    "EXIT %s: %s qty=%d entry=%d¢ exit=%d¢ pnl=%+d¢",
                                    exit_info["reason"],
                                    token_id[:10],
                                    exit_qty,
                                    entry_price,
                                    exit_price,
                                    pnl,
                                )
                                # Clear position on exit
                                executor._positions.pop(token_id, None)
                                executor._position_entries.pop(token_id, None)
                                executor._active_leaders.pop(token_id, None)

                    # Periodic stats + paper P&L
                    now = _time.monotonic()
                    if now - last_stats > stats_interval:
                        last_stats = now
                        st = executor.stats
                        # Compute unrealized P&L across all positions
                        unrealized = 0
                        for tid, qty in executor._positions.items():
                            if qty <= 0:
                                continue
                            ent = executor._position_entries.get(tid)
                            if ent is None:
                                continue
                            ep, _, sd = ent
                            # Use entry price as current (no live feed in dry run)
                            # but check IPC for any matching signal prices
                            cp = ep
                            if ipc_path.exists():
                                for s in raw_signals:
                                    if s.get("token_id") == tid:
                                        cp = (
                                            s.get("current_yes_bid", ep)
                                            + s.get("current_yes_ask", ep)
                                        ) // 2
                                        break
                            if sd == "BUY":
                                unrealized += (cp - ep) * qty
                            else:
                                unrealized += (ep - cp) * qty
                        total_pnl = paper_realized_cents[0] + unrealized
                        wr = (
                            f"{paper_wins[0] / paper_trades[0] * 100:.0f}%"
                            if paper_trades[0] > 0
                            else "n/a"
                        )
                        log.info(
                            "Stats: positions=%d orders=%d "
                            "realized=%+d¢ unrealized=%+d¢ net=%+d¢ "
                            "trades=%d wins=%s",
                            st["active_positions"],
                            st["orders_placed"],
                            paper_realized_cents[0],
                            unrealized,
                            total_pnl,
                            paper_trades[0],
                            wr,
                        )
                        # Write paper state file for dashboard
                        from datetime import UTC, datetime

                        state = {
                            "initial_equity_cents": bankroll,
                            "realized_pnl_cents": paper_realized_cents[0],
                            "unrealized_pnl_cents": unrealized,
                            "trade_count": st["orders_placed"],
                            "winning_trades": paper_wins[0],
                            "closed_trades": paper_trades[0],
                            "positions": {t: q for t, q in executor._positions.items() if q > 0},
                            "start_time": datetime.now(UTC).isoformat(),
                            "kill_switch_active": st["kill_switch_active"],
                        }
                        state_path = (
                            Path("/opt/sibyl/shared/state") / "paper_copy_trader_state.json"
                        )
                        try:
                            state_path.parent.mkdir(parents=True, exist_ok=True)
                            state_path.write_text(json.dumps(state, indent=2))
                        except Exception:
                            pass
                        # Keep fills IPC file current for health checks
                        try:
                            fills_path = Path(ipc_dir) / "copy_fills.json"
                            fills_path.write_text(
                                json.dumps(
                                    {
                                        "fills": [],
                                        "updated_at": datetime.now(UTC).isoformat(),
                                        "positions": {
                                            t: q for t, q in executor._positions.items() if q > 0
                                        },
                                        "orders_placed": st["orders_placed"],
                                        "orders_filled": st.get("orders_filled", 0),
                                    },
                                    indent=2,
                                )
                            )
                        except Exception:
                            pass

                except Exception:
                    log.exception("Executor cycle failed")

                try:
                    await _asyncio.wait_for(shutdown.wait(), timeout=poll)
                    return
                except TimeoutError:
                    pass

        async with _asyncio.TaskGroup() as tg:
            tg.create_task(_monitor_task())
            tg.create_task(_executor_task())

        # Shutdown: save scorer state
        scorer.save()
        log.info("Copy trader stopped. Final stats: %s", executor.stats)

    _asyncio.run(_run())


# ── KOL monitor subcommands ─────────────────────────────────────────────

kol_app = typer.Typer(help="KOL monitor: track Twitter influencer sentiment.")
app.add_typer(kol_app, name="kol")


@kol_app.command()
def kol_monitor(
    poll: float = typer.Option(900.0, help="Poll interval in seconds"),
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Run KOL sentiment monitor."""
    import asyncio as _asyncio

    from sibyl.monitoring.twitter_kol_monitor import KOLMonitorConfig, TwitterKOLMonitor

    config = KOLMonitorConfig(poll_interval_s=poll, ipc_dir=ipc_dir)
    monitor = TwitterKOLMonitor(config=config)
    console.print(f"[green]Starting KOL monitor (poll={poll}s)[/green]")
    try:
        _asyncio.run(monitor.run())
    except KeyboardInterrupt:
        console.print("[yellow]KOL monitor stopped.[/]")


@kol_app.command()
def kol_status(
    ipc_dir: str = typer.Option(IPC_BASE_DIR, help="IPC directory"),
) -> None:
    """Show latest KOL signals from IPC."""
    path = Path(ipc_dir) / "kol_signals.json"
    if not path.exists():
        console.print("[yellow]No KOL signals found[/yellow]")
        return
    data = json.loads(path.read_text())
    console.print_json(json.dumps(data, indent=2))


@app.command()
def version() -> None:
    """Show version information."""
    from sibyl import __version__

    console.print(f"sibyl {__version__}")


if __name__ == "__main__":
    app()
