#!/usr/bin/env python3
"""Run economics model backtest against historical macro events.

Generates FOMC, CPI, GDP, and Payrolls events and evaluates the
EconomicsPredictionModel against known outcomes.

Usage:
    uv run python scripts/run_economics_backtest.py
    uv run python scripts/run_economics_backtest.py --min-edge 5
"""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console
from rich.table import Table

from sibyl.domains.economics.backtest import EconomicsBacktester
from sibyl.domains.economics.model import EconomicsPredictionModel

console = Console()


def main() -> None:
    parser = argparse.ArgumentParser(description="Economics model backtest")
    parser.add_argument(
        "--min-edge", type=float, default=3.0, help="Minimum edge in cents for simulated trades"
    )
    parser.add_argument(
        "--save", action="store_true", help="Save results to reports/economics_backtest/"
    )
    args = parser.parse_args()

    console.print("[bold green]Economics Model Backtest[/]")
    console.print()

    # Load model
    try:
        model = EconomicsPredictionModel()
        console.print("[green]Model loaded[/]")
    except Exception as e:
        console.print(f"[red]Cannot load model: {e}[/]")
        sys.exit(1)

    backtester = EconomicsBacktester(model=model, min_edge_cents=args.min_edge)

    # Generate all events
    fed_events = EconomicsBacktester.generate_fed_events()
    cpi_events = EconomicsBacktester.generate_cpi_events()
    gdp_events = EconomicsBacktester.generate_gdp_events()
    payrolls_events = EconomicsBacktester.generate_payrolls_events()

    all_events = fed_events + cpi_events + gdp_events + payrolls_events
    console.print(f"  Fed events:      [cyan]{len(fed_events)}[/]")
    console.print(f"  CPI events:      [cyan]{len(cpi_events)}[/]")
    console.print(f"  GDP events:      [cyan]{len(gdp_events)}[/]")
    console.print(f"  Payrolls events: [cyan]{len(payrolls_events)}[/]")
    console.print(f"  Total:           [bold cyan]{len(all_events)}[/]")
    console.print()

    # Run backtest
    result = backtester.run(all_events)

    # Summary table
    table = Table(title="Overall Results")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Events Evaluated", str(result.n_events))
    table.add_row("Accuracy", f"{result.accuracy:.1%}")
    table.add_row("Brier Score", f"{result.brier_score:.4f}")
    table.add_row("Log Loss", f"{result.log_loss:.4f}")
    table.add_row("ECE", f"{result.calibration_error:.4f}")
    table.add_row(
        "Total P&L", f"{result.total_pnl_cents:+d}¢ (${result.total_pnl_cents / 100:+,.2f})"
    )
    table.add_row("Min Edge", f"{args.min_edge}¢")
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
            pnl = stats["pnl_cents"]
            ind_table.add_row(
                ind,
                str(stats["n_events"]),
                f"{stats['accuracy']:.1%}",
                f"{stats['brier_score']:.4f}",
                f"{pnl:+d}¢",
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
            gap = abs(mp - mo)
            style = "green" if gap < 0.1 else ("yellow" if gap < 0.2 else "red")
            cal_table.add_row(
                label,
                str(n),
                f"{mp:.3f}",
                f"{mo:.3f}",
                f"[{style}]{gap:.3f}[/{style}]",
            )
        console.print(cal_table)

    # Save results
    if args.save:
        out_dir = Path("reports/economics_backtest")
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        out_path = out_dir / f"run_{ts}.json"

        report = {
            "timestamp": ts,
            "n_events": result.n_events,
            "accuracy": result.accuracy,
            "brier_score": result.brier_score,
            "log_loss": result.log_loss,
            "calibration_error": result.calibration_error,
            "total_pnl_cents": result.total_pnl_cents,
            "min_edge_cents": args.min_edge,
            "by_indicator": result.by_indicator,
            "calibration_bins": {
                k: {"n": v[0], "mean_pred": v[1], "mean_outcome": v[2]}
                for k, v in result.calibration_bins.items()
            },
            "trades": [
                {
                    "contract_id": t.contract_id,
                    "indicator": t.indicator,
                    "model_prob": round(t.model_prob, 4),
                    "market_prob": round(t.market_prob, 4),
                    "outcome": t.outcome,
                    "edge_cents": round(t.edge_cents, 1),
                    "pnl_cents": round(t.pnl_cents),
                }
                for t in result.trades
            ],
        }
        out_path.write_text(json.dumps(report, indent=2) + "\n")
        console.print(f"\n[green]Results saved to {out_path}[/]")


if __name__ == "__main__":
    main()
