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

from sibyl.doctor import all_probes, get_probe
from sibyl.doctor.probe import ProbeResult, Severity, run_probes

doctor_app = typer.Typer(help="Read-only health interrogation of the live system.")

# Exit codes so this can gate a cron job or a deploy step.
#
# DEFAULT: only CRITICAL (the system is on fire) and ERROR (the instrument broke)
# fail the process. A WARN exits 0 unless `--strict`.
#
# That is deliberate and it is the incident-bot lesson applied to ourselves. On a
# dev laptop the `capacity` probe WARNs simply because the data files are absent;
# a cron that goes red on every run gets muted, and a muted check is worse than
# no check because it reads as coverage. The flood that hid a dead dx engine for
# five days started exactly this way — real signal at the same visual weight as
# routine noise. So the unattended default pages only for things that mean
# something, and `--strict` is there when a deploy gate wants every WARN.
_EXIT_FOR = {
    Severity.OK: 0,
    Severity.NOTE: 0,
    Severity.WARN: 1,
    Severity.CRITICAL: 2,
    Severity.ERROR: 3,
}
_UNATTENDED_FAIL_FROM = Severity.CRITICAL

_MARK = {
    Severity.OK: "[green]ok[/green]",
    Severity.NOTE: "[cyan]note[/cyan]",
    Severity.WARN: "[yellow]WARN[/yellow]",
    Severity.CRITICAL: "[red]CRITICAL[/red]",
    # A crashed probe is the INSTRUMENT failing, not the system — rendered
    # distinctly so it cannot be read as a finding about the fleet.
    Severity.ERROR: "[magenta]ERROR[/magenta]",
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
    for probe in all_probes():
        console.print(f"[bold]{probe.name}[/bold]  {probe.summary}")


@doctor_app.command("run")
def run(
    probe: list[str] = typer.Option(  # noqa: B008 - typer idiom
        None, "--probe", "-p", help="Run only these probes (repeatable). Default: all."
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero on a WARN too. Default fails only on CRITICAL/ERROR, "
        "so an unattended run does not go permanently red and get muted.",
    ),
) -> None:
    """Run the probes and report what is measurably true right now."""
    selected = [get_probe(n) for n in probe] if probe else list(all_probes())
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
    if not strict and worst < _UNATTENDED_FAIL_FROM:
        # The severity is still rendered and still in --json; only the process
        # exit code is softened, so nothing is hidden — a human or a log reader
        # sees the WARN either way.
        raise typer.Exit(0)
    raise typer.Exit(_EXIT_FOR[worst])


# `sibyl doctor state` — the live-state ORACLE, distinct from `run`.
#
# `run` renders verdicts and its exit code pages. `state` renders facts (which
# SIBYL_* flags are present, which units are enabled/active, which model is
# production, what the ledger holds per domain, what today's date is in three
# zones) so a session can QUOTE them instead of re-deriving them from a cheaper
# proxy — the failure the 2026-09-08/09 transcript forensics measured in 8 of 12
# wrong claims. Exit 0 whenever the read completed, even if a section came back
# UNMEASURABLE (that is a fact about where you ran it, rendered as such); exit 1
# only if the probe itself crashed, because then there is nothing to quote.
_STATE_EXIT_OK = 0
_STATE_EXIT_CRASHED = 1


@doctor_app.command("state")
def state(
    section: list[str] = typer.Option(  # noqa: B008 - typer idiom
        None,
        "--section",
        "-s",
        help="Only these sections (repeatable): flags, units, registry, ledger, calendar.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Full tables, machine-readable."),
    brief: bool = typer.Option(
        False,
        "--brief",
        help="The <=8 KB injectable text form (stable ordering, content sha256 footer).",
    ),
) -> None:
    """Live-state oracle: what is measurably true on this host right now (values redacted)."""
    from sibyl.doctor import StateProbe
    from sibyl.doctor.probes.state import SECTIONS
    from sibyl.doctor.state_brief import render_brief

    wanted = list(section) if section else list(SECTIONS)
    unknown = sorted(set(wanted) - set(SECTIONS))
    if unknown:
        raise typer.BadParameter(f"unknown section(s) {unknown}; valid: {', '.join(SECTIONS)}")

    probe = StateProbe(sections=wanted)
    (result,) = run_probes([probe])
    # Stamped AFTER the read, not before: `measured=` is when the facts were
    # taken, and a slow probe would otherwise back-date its own answer.
    measured_at = _utc_now_iso()

    if result.error:
        # The instrument broke. Say so on stderr in every mode and exit 1 — an
        # injected brief that silently omitted the crash would read as "nothing
        # to report", which is the exact failure this command exists to end.
        typer.echo(f"sibyl doctor state: probe crashed — {result.error}", err=True)
        if as_json:
            typer.echo(_json.dumps({"probe": "state", "error": result.error}, indent=2))
        elif brief:
            # NOT `LIVE STATE host=`. The injection script validates on exactly
            # that prefix, and a fallback that shares it with a real brief can be
            # cited as if it were a measured fact row.
            typer.echo(
                f"LIVE STATE UNAVAILABLE: probe crashed ({result.error}) "
                f"host={probe.hostname} measured={measured_at}"
            )
        raise typer.Exit(_STATE_EXIT_CRASHED)

    text = render_brief(result.findings, host=probe.hostname, measured_at=measured_at)
    if brief:
        typer.echo(text, nl=False)
    elif as_json:
        typer.echo(
            _json.dumps(
                {
                    "probe": "state",
                    "host": probe.hostname,
                    "measured_at": measured_at,
                    "content_sha256": text.rstrip().rsplit("sha256=", 1)[-1],
                    "brief_bytes": len(text.encode("utf-8")),
                    "findings": [
                        {
                            "section": f.measured.get("section"),
                            "severity": f.severity.label,
                            "headline": f.headline,
                            "measured": f.measured,
                            "inferred": f.inferred,
                        }
                        for f in result.findings
                    ],
                },
                indent=2,
                default=str,
            )
        )
    else:
        _render_state(result.findings, text)
    raise typer.Exit(_STATE_EXIT_OK)


def _utc_now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat(timespec="seconds")


def _render_state(findings: list, brief: str) -> None:
    """Human view: every section in full, severity-marked, and the BRIEF's own footer.

    ``brief`` is the exact text ``--brief`` would inject. The human view used to
    print a sha of a full-budget rendering nobody had seen — two different hashes
    for one run, and the one a reader could quote was the one not displayed.
    There is exactly one hash, and it is the injectable form's.
    """
    from rich.console import Console

    from sibyl.doctor.state_brief import section_text

    console = Console()
    console.print(f"[bold]— state[/bold]  {brief.splitlines()[0]}")
    for f in findings:
        text = section_text(f)
        console.print(f"\n  {_MARK[f.severity]}  {f.headline}", highlight=False)
        for line in text.lines:
            console.print(f"      {line}", highlight=False, markup=False)
        if f.inferred:
            console.print(f"      [dim]inferred[/dim]  {f.inferred}", highlight=False)
    console.print(
        f"\n  {brief.rstrip().splitlines()[-1]}  [dim](of the --brief form)[/dim]",
        highlight=False,
    )
