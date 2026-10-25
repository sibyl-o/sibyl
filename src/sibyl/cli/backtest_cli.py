"""Backtest commands and all domain-specific backtest helpers."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def backtest_impl(
    domain: str,
    start_year: int,
    end_year: int,
    data_dir: str,
    train_start: int,
    cost: int,
    model: str,
    benchmark: str,
    top: int,
    rebalance_days: int,
    start_date: str | None,
    end_date: str | None,
    conviction: bool,
    use_regime: bool,
) -> None:
    """Implementation of the 'backtest' command."""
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

    console.print("[bold green]Sibyl Backtest[/] -- CRYPTO domain")
    console.print(f"  Period:   [cyan]{start_year}-{end_year}[/]")
    console.print(f"  Data dir: [cyan]{data_dir}[/]")
    console.print(f"  Cost:     [cyan]{cost}c round-trip[/]")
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
                f"{period.start:%Y-%m-%d} -> {period.end:%Y-%m-%d}",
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
    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

    console.print("[bold green]Sibyl Backtest[/] -- NFL domain")
    console.print(f"  Train start: [cyan]{train_start}[/]")
    console.print(f"  Test range:  [cyan]{start_year}-{end_year}[/]")
    console.print()

    try:
        db = NFLDatabase(NFLDatabaseConfig.from_env())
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

    console.print("[bold green]Sibyl Backtest[/] -- ECONOMICS domain")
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
    table.add_row("Total P&L", f"{result.total_pnl_cents:+d}c")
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
                f"{stats['pnl_cents']:+d}c",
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


def walk_forward_impl(
    domain: str,
    model_dir: str,
    start: str,
    end: str,
    capital: int,
    cost: int,
    data_dir: str,
    min_edge: int,
    kelly_cap: float,
    rebalance_days: int,
) -> None:
    """Run walk-forward backtest using the production trading pipeline."""
    import asyncio

    from sibyl.backtesting.walk_forward_live import (
        _PG_BACKED_DOMAINS,
        LiveBacktestConfig,
        WalkForwardLiveBacktester,
    )
    from sibyl.execution.trade_executor import CostModel

    # WalkForwardLiveBacktester is parquet-only. PG-backed domains (nfl/mlb/nhl/
    # economics) keep their history in PostgreSQL — there's no parquet to glob, so
    # this command would otherwise silently produce a zeroed result. Send the
    # operator to the domain-aware `sibyl backtest`, which dispatches to the real
    # PG/event backtester. An explicit --data-dir overrides (forces the parquet path).
    if domain in _PG_BACKED_DOMAINS and not data_dir:
        console.print(
            f"[red]Domain {domain!r} is PostgreSQL-backed and unsupported by "
            f"`walk-forward` (parquet-only).[/] Use [bold]sibyl backtest {domain}[/] "
            f"instead — it routes to {_PG_BACKED_DOMAINS[domain]}. To force the parquet "
            f"path anyway, pass --data-dir with pre-materialized snapshots."
        )
        raise typer.Exit(2)

    config = LiveBacktestConfig(
        start_date=start,
        end_date=end,
        initial_capital_cents=capital,
        domain=domain,
        model_dir=model_dir,
        rebalance_interval_days=rebalance_days,
        cost_model=CostModel(slippage_cents=cost),
        min_edge_cents=min_edge,
        kelly_fraction_cap=kelly_cap,
        data_dir=data_dir,
    )

    console.print("[bold green]Sibyl Walk-Forward Live Backtest[/]")
    console.print(f"  Domain:     [cyan]{domain}[/]")
    console.print(f"  Model:      [cyan]{model_dir}[/]")
    console.print(f"  Period:     [cyan]{start} to {end}[/]")
    console.print(f"  Capital:    [cyan]{capital}c (${capital / 100:.2f})[/]")
    console.print(f"  Cost:       [cyan]{cost}c slippage per side[/]")
    console.print(f"  Min edge:   [cyan]{min_edge}c[/]")
    console.print(f"  Kelly cap:  [cyan]{kelly_cap:.0%}[/]")
    console.print(f"  Rebalance:  [cyan]every {rebalance_days} days[/]")
    if data_dir:
        console.print(f"  Data dir:   [cyan]{data_dir}[/]")
    console.print()

    backtester = WalkForwardLiveBacktester(config)

    try:
        result = asyncio.run(backtester.run())
    except Exception as e:
        console.print(f"[red]Walk-forward backtest failed: {e}[/]")
        raise typer.Exit(1) from e

    # Results table
    table = Table(title="Walk-Forward Live Backtest Results")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")

    table.add_row("Days Traded", str(result.days_traded))
    table.add_row("Initial Capital", f"${result.initial_capital_cents / 100:.2f}")
    table.add_row("Final Equity", f"${result.final_equity_cents / 100:.2f}")
    table.add_row("Total Return", f"{result.total_return_pct:+.2f}%")
    table.add_row("Annualized Return", f"{result.annualized_return_pct:+.2f}%")
    table.add_row("Sharpe Ratio", f"{result.sharpe_ratio:.4f}")
    table.add_row("Max Drawdown", f"{result.max_drawdown_pct:.2f}%")
    table.add_row("", "")
    table.add_row("Total Trades", str(result.total_trades))
    table.add_row("Win Rate", f"{result.win_rate:.1%}")
    table.add_row("Signals Generated", str(result.signals_generated))
    table.add_row("Signals Approved", str(result.signals_approved))
    table.add_row("Signals Blocked", str(result.signals_blocked))

    console.print(table)

    # Equity curve (sample every 7 days to keep output compact)
    if result.equity_curve:
        console.print()
        step = max(1, len(result.equity_curve) // 20)
        curve_table = Table(title="Equity Curve (sampled)")
        curve_table.add_column("Date", style="dim")
        curve_table.add_column("Equity ($)", justify="right")
        for i, (date_str, equity) in enumerate(result.equity_curve):
            if i % step == 0 or i == len(result.equity_curve) - 1:
                curve_table.add_row(date_str, f"${equity / 100:.2f}")
        console.print(curve_table)

    # Verdict
    console.print()
    if result.total_return_pct > 0:
        console.print(
            f"[bold green]Profitable: {result.total_return_pct:+.2f}% return "
            f"({result.total_trades} trades, {result.win_rate:.0%} win rate)[/]"
        )
    elif result.total_trades == 0:
        console.print("[bold yellow]No trades executed. Check model, data, or edge threshold.[/]")
    else:
        console.print(
            f"[bold red]Unprofitable: {result.total_return_pct:+.2f}% return "
            f"({result.total_trades} trades, {result.win_rate:.0%} win rate)[/]"
        )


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

    console.print("[bold green]Sibyl Backtest[/] -- EQUITIES domain")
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
