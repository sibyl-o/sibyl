"""Festina operating mode CLI (ADR-002).

Weekly cadence commands for the conviction-composite-driven equity workflow.
Current scaffold covers:

    sibyl festina weights              # Show the configured signal weights
    sibyl festina demo                 # Run the composite on synthetic data
    sibyl festina briefing             # Print last run's briefing (placeholder)

The full weekly pipeline (source fetchers -> composite -> shadow portfolio ->
HOLD/WATCH/TRIM/EXIT gate) is being built out over multiple sessions; the
source-plumbing is not here yet. This module satisfies ADR-002's verification
check that `sibyl festina --help` resolves and the module is reachable.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import typer
from rich.console import Console
from rich.table import Table

from sibyl.trading.festina import (
    ConvictionComposite,
    SignalValue,
    verdict_from_score,
)

logger = logging.getLogger(__name__)
console = Console()

festina_app = typer.Typer(
    help=(
        "Festina operating mode (ADR-002): weekly disciplined equity workflow. "
        "Conviction composite + HOLD/WATCH/TRIM/EXIT gate + shadow portfolio."
    ),
    no_args_is_help=True,
)


@festina_app.command()
def weights() -> None:
    """Show the configured Festina signal weights (post-normalization)."""
    composite = ConvictionComposite()
    table = Table(title="Festina signal weights")
    table.add_column("source", style="cyan")
    table.add_column("weight", justify="right")
    for source, weight in sorted(composite.weights.items(), key=lambda kv: -kv[1]):
        table.add_row(source, f"{weight:.4f}")
    console.print(table)
    console.print(
        f"[dim]min_sources={composite.config.min_sources}  "
        f"policy={composite.config.missing_source_policy}  "
        f"halflife_days={composite.config.decay_halflife_days}[/]"
    )


@festina_app.command()
def demo(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show per-source contributions"),
) -> None:
    """Run the conviction composite on synthetic data to validate wiring.

    Real source adapters land in a subsequent session. This command exists
    today so the CLI surface works, the import path is exercised, and the
    ADR-002 verification check passes.
    """
    now = datetime.now(UTC)
    # (decay, {ticker: (magnitude, acceleration)}) per source. Tickers
    # omitted from a source's dict are deliberately missing so the
    # redistribute policy is visible in the output.
    synthetic_spec: dict[str, tuple[float, dict[str, tuple[float, float]]]] = {
        "equities_v7": (1.0, {"AAPL": (0.8, 1.2), "MSFT": (0.3, -0.5), "XOM": (-0.4, -1.3)}),
        "accumulation": (0.9, {"AAPL": (0.5, 0.8), "MSFT": (0.1, -0.2), "XOM": (-0.6, -1.1)}),
        "dark_pool": (0.85, {"AAPL": (0.6, 1.5), "MSFT": (-0.1, -0.8)}),  # XOM missing on purpose
        "analyst": (1.0, {"AAPL": (0.4, 0.3), "MSFT": (0.2, 0.1), "XOM": (-0.2, -0.4)}),
        "options_flow": (0.95, {"AAPL": (0.7, 1.8), "MSFT": (0.0, 0.0), "XOM": (-0.5, -1.4)}),
        "fundamentals": (0.7, {"AAPL": (0.5, 0.4), "MSFT": (0.6, 0.3), "XOM": (0.3, 0.1)}),
        "insider": (0.8, {"AAPL": (0.2, 0.5), "MSFT": (-0.3, -0.6), "XOM": (-0.1, -0.2)}),
    }
    synthetic: dict[str, dict[str, SignalValue]] = {
        source: {
            ticker: SignalValue(
                magnitude=mag,
                decay=decay,
                acceleration=accel,
                source=source,
                observed_at=now,
            )
            for ticker, (mag, accel) in readings.items()
        }
        for source, (decay, readings) in synthetic_spec.items()
    }

    composite = ConvictionComposite()
    scores = composite.score(synthetic, now=now)

    table = Table(title="Festina demo briefing (synthetic data)")
    table.add_column("ticker", style="cyan")
    table.add_column("verdict", style="bold")
    table.add_column("composite", justify="right")
    table.add_column("accel", justify="right")
    table.add_column("n", justify="right")
    table.add_column("missing", style="dim")

    verdict_color = {"HOLD": "green", "WATCH": "yellow", "TRIM": "magenta", "EXIT": "red"}

    for ticker in sorted(scores, key=lambda t: -scores[t].composite):
        s = scores[ticker]
        v = verdict_from_score(s)
        table.add_row(
            ticker,
            f"[{verdict_color.get(v, 'white')}]{v}[/]",
            f"{s.composite:+.3f}",
            f"{s.acceleration:+.2f}",
            str(s.n_sources),
            ",".join(s.missing_sources) or "-",
        )
    console.print(table)

    if verbose:
        for ticker in sorted(scores):
            s = scores[ticker]
            console.print(f"\n[bold cyan]{ticker}[/] contributions:")
            for source, contribution in sorted(s.by_source.items(), key=lambda kv: -abs(kv[1])):
                console.print(f"  {source:>14s}: {contribution:+.4f}")


@festina_app.command()
def briefing() -> None:
    """Print the most recent weekly briefing.

    Placeholder — once `festina run` persists to `festina_runs`, this reads
    the latest row and renders it.
    """
    console.print(
        "[yellow]Not implemented yet.[/] "
        "The run-stored pattern (ADR-002 section 3, bullet 5) lands in a "
        "subsequent session along with the source fetchers."
    )
    raise typer.Exit(code=1)
