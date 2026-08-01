"""``sibyl doctor`` — ask the live system what is actually true.

Sibyl has a great deal of GENERATIVE machinery (models, strategies, a research
loop, a challenger tournament) and almost no INTERROGATIVE machinery. That
asymmetry is expensive in a specific way: on 2026-07-31, root-causing a 13 GB
memory incident required hand-building five throwaway instruments — a gdb-injected
gc census, a tracemalloc trap, an smaps reader, a ledger polarity recompute, a
flake-rate harness. Each took ~20 minutes to write and none of them survived the
session. The investigation cost hours, and most of that was spent on plausible
intuitions that a 30-second check would have killed.

This command exists to make the check cheaper than the intuition. Each probe is
a question that previously required building an instrument.

Output deliberately separates MEASURED from INFERRED. That is not a formatting
preference — it is the lesson of that incident encoded in the interface. See
``sibyl.doctor.probe`` for why.
"""

from __future__ import annotations

import json as _json

import typer

from sibyl.doctor import PROBES, get_probe
from sibyl.doctor.probe import ProbeResult, Severity, run_probes

doctor_app = typer.Typer(help="Read-only health interrogation of the live system.")

# Exit codes are meaningful so this can gate a cron job or a deploy step:
# 0 = nothing above NOTE, 1 = at least one WARN, 2 = at least one CRITICAL.
_EXIT_FOR = {Severity.OK: 0, Severity.NOTE: 0, Severity.WARN: 1, Severity.CRITICAL: 2}

_MARK = {
    Severity.OK: "[green]ok[/green]",
    Severity.NOTE: "[cyan]note[/cyan]",
    Severity.WARN: "[yellow]WARN[/yellow]",
    Severity.CRITICAL: "[red]CRITICAL[/red]",
}


def _render(results: list[ProbeResult]) -> None:
    from rich.console import Console

    console = Console()
    for result in results:
        if result.skipped:
            # Skipped is NOT a pass. Saying nothing here would read as
            # "checked, all clear" — which is how a dead detector looks.
            console.print(f"\n[dim]— {result.probe}: skipped ({result.skipped})[/dim]")
            continue
        if result.error:
            console.print(f"\n[red]— {result.probe}: FAILED[/red] {result.error}")
            continue
        if not result.findings:
            console.print(f"\n[green]— {result.probe}: no findings[/green]")
            continue

        console.print(f"\n[bold]— {result.probe}[/bold]")
        for f in result.findings:
            console.print(f"  {_MARK[f.severity]}  {f.headline}")
            # Raw inputs first, and always. A reader must be able to recompute
            # any conclusion below from these numbers alone.
            for key, value in f.measured.items():
                console.print(f"      [dim]measured[/dim]  {key} = {value}")
            if f.inferred:
                console.print(f"      [dim]inferred[/dim]  {f.inferred}")
            if f.remedy:
                console.print(f"      [dim]remedy[/dim]    {f.remedy}")


@doctor_app.command("list")
def list_probes() -> None:
    """Show every probe and the question it answers."""
    from rich.console import Console

    console = Console()
    for probe in PROBES:
        console.print(f"[bold]{probe.name}[/bold]  {probe.summary}")


@doctor_app.command("run")
def run(
    probe: list[str] = typer.Option(  # noqa: B008 - typer idiom
        None, "--probe", "-p", help="Run only these probes (repeatable). Default: all."
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Run the probes and report what is measurably true right now."""
    selected = [get_probe(n) for n in probe] if probe else list(PROBES)
    results = run_probes(selected)

    if as_json:
        payload = [
            {
                "probe": r.probe,
                "severity": r.severity.label,
                "skipped": r.skipped,
                "error": r.error,
                "findings": [
                    {
                        "severity": f.severity.label,
                        "headline": f.headline,
                        "measured": f.measured,
                        "inferred": f.inferred,
                        "remedy": f.remedy,
                    }
                    for f in r.findings
                ],
            }
            for r in results
        ]
        typer.echo(_json.dumps(payload, indent=2, default=str))
    else:
        _render(results)

    worst = max((r.severity for r in results), default=Severity.OK)
    raise typer.Exit(_EXIT_FOR[worst])
