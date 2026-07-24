"""Config sub-app command implementations."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def config_show_impl(config: str | None) -> None:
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


def config_validate_impl(config: str | None, strict: bool) -> None:
    """Validate configuration and report issues."""
    from sibyl.config.loader import config_sources, load_config

    warnings: list[str] = []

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

    try:
        cfg = load_config(config, strict=strict)
    except ValueError as exc:
        console.print(f"[red]Strict validation error:[/] {exc}")
        raise typer.Exit(1)

    console.print("[bold green]Exchange Credentials[/]")
    exchange_table = Table()
    exchange_table.add_column("Exchange", style="cyan")
    exchange_table.add_column("Status")

    kalshi_ok = bool(cfg.exchange_kalshi.api_key)
    exchange_table.add_row(
        "Kalshi",
        "[green]configured[/]" if kalshi_ok else "[yellow]not configured[/]",
    )
    if not kalshi_ok:
        warnings.append("Kalshi API key is empty")

    poly_ok = bool(cfg.exchange_polymarket.api_key)
    exchange_table.add_row(
        "Polymarket",
        "[green]configured[/]" if poly_ok else "[yellow]not configured[/]",
    )
    if not poly_ok:
        warnings.append("Polymarket API key is empty")

    kraken_ok = bool(cfg.exchange_kraken.api_key)
    exchange_table.add_row(
        "Kraken",
        "[green]configured[/]" if kraken_ok else "[yellow]not configured[/]",
    )
    if not kraken_ok:
        warnings.append("Kraken API key is empty")

    ibkr_info = f"{cfg.exchange_ibkr.host}:{cfg.exchange_ibkr.port}"
    ibkr_label = f"[green]{ibkr_info}[/]"
    if cfg.exchange_ibkr.paper:
        ibkr_label += " [dim](paper)[/]"
    exchange_table.add_row("IBKR", ibkr_label)

    alpaca_ok = bool(cfg.exchange_alpaca.api_key)
    exchange_table.add_row(
        "Alpaca",
        "[green]configured[/]" if alpaca_ok else "[yellow]not configured[/]",
    )
    if not alpaca_ok:
        warnings.append("Alpaca API key is empty")

    public_ok = bool(cfg.exchange_public.api_secret)
    exchange_table.add_row(
        "Public.com",
        "[green]configured[/]" if public_ok else "[yellow]not configured[/]",
    )
    if not public_ok:
        warnings.append("Public.com API secret is empty")

    console.print(exchange_table)
    console.print()

    if cfg.domains:
        console.print("[bold green]Domain Model Paths[/]")
        domain_table = Table()
        domain_table.add_column("Domain", style="cyan")
        domain_table.add_column("Enabled")
        domain_table.add_column("model_dir")
        domain_table.add_column("Status")

        # Registry sentinels resolve at boot, not to a path — the existence
        # check is meaningless for them (it warned "'@production' does not
        # exist" on every registry-following paper config).
        from sibyl.cli.factory import _REGISTRY_MODEL_DIR_SENTINELS

        for name, dcfg in cfg.domains.items():
            enabled_str = "[green]yes[/]" if dcfg.enabled else "[dim]no[/]"
            if dcfg.enabled and dcfg.model_dir in _REGISTRY_MODEL_DIR_SENTINELS:
                status = "[cyan]registry[/]"
            elif dcfg.enabled and dcfg.model_dir:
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

    if warnings:
        console.print(f"[yellow]Config has {len(warnings)} warning(s):[/]")
        for w in warnings:
            console.print(f"  [yellow]- {w}[/]")
    else:
        console.print("[green]Config valid[/]")
