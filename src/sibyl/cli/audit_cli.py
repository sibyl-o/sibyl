"""``sibyl audit`` Typer sub-app.

Subcommands:
- ``sibyl audit pipeline``  — run the pipeline audit, dump JSON + lessons.
- ``sibyl audit dashboard`` — Phase B (deferred to next session).

Designed to be safe under cron: any internal exception → printed to
stderr + exit 1, never tracebacks to Telegram. The runner itself
catches per-check exceptions (see :class:`AuditRunner`).
"""

from __future__ import annotations

import json as json_mod
import subprocess
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from sibyl.auditing import AuditRunner
from sibyl.auditing.persistence import write_json_report, write_lessons

console = Console()
audit_app = typer.Typer(help="Pipeline + dashboard audits.", no_args_is_help=True)


def _git_sha() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _project_root() -> Path:
    """Walk upward from CWD until we find pyproject.toml; fall back to CWD."""
    start = Path.cwd()
    for p in [start, *start.parents]:
        if (p / "pyproject.toml").is_file():
            return p
    return start


@audit_app.command("pipeline")
def audit_pipeline(
    surface: str | None = typer.Option(
        None,
        "--surface",
        help="Run only checks under this surface prefix (e.g. 'cron/' or 'config/').",
    ),
    write_lessons_flag: bool = typer.Option(
        True,
        "--write-lessons/--no-write-lessons",
        help="Write findings to the lessons store. Off for local dev.",
    ),
    json_only: bool = typer.Option(
        False,
        "--json",
        help="Print JSON to stdout instead of the rich table.",
    ),
    fail_on_block_deploy: bool = typer.Option(
        True,
        "--fail-on-block-deploy/--no-fail-on-block-deploy",
        help="Exit non-zero if any block_deploy finding fires.",
    ),
) -> None:
    """Run the sibyl × openclaw pipeline audit."""
    # Side-effect: registers checks via decorators.
    import sibyl.auditing.checks  # noqa: F401  pylint: disable=unused-import

    runner = AuditRunner(surface_filter=surface)
    findings = runner.run()
    report = runner.to_report(git_sha=_git_sha())

    project_root = _project_root()
    json_path = write_json_report(report, project_root=project_root)

    persistence_result = None
    if write_lessons_flag:
        persistence_result = write_lessons(
            findings,
            audit_run_id=runner.run_id,
            git_sha=_git_sha(),
            json_report_path=json_path,
            totals=runner.totals(),
        )

    if json_only:
        print(json_mod.dumps(report, indent=2, default=str))
    else:
        _render_table(runner, json_path, persistence_result)

    if fail_on_block_deploy and runner.block_deploy_count() > 0:
        sys.exit(1)


def _render_table(runner: AuditRunner, json_path: Path, persistence_result) -> None:
    """Pretty-print the findings as a rich Table."""
    sev_color = {"block_deploy": "red", "warn": "yellow", "info": "dim"}

    table = Table(title=f"audit run {runner.run_id[:8]}")
    table.add_column("status", justify="center")
    table.add_column("severity", justify="center")
    table.add_column("surface", style="cyan")
    table.add_column("check_id")
    table.add_column("summary", overflow="fold")

    for f in sorted(
        runner.findings,
        key=lambda x: (
            x.ok,
            -__import__("sibyl.auditing.framework", fromlist=["SEVERITY_RANK"]).SEVERITY_RANK.get(
                x.severity, 0
            ),
        ),
    ):
        status = "[green]✓[/green]" if f.ok else "[red]✗[/red]"
        sev = f"[{sev_color.get(f.severity, 'white')}]{f.severity}[/]"
        table.add_row(status, sev, f.surface, f.check_id, f.summary)

    console.print(table)
    totals = runner.totals()
    console.print(
        f"\n[bold]totals[/bold]: "
        f"{totals.get('ok', 0)} ok / "
        f"{totals.get('info', 0)} info / "
        f"[yellow]{totals.get('warn', 0)} warn[/] / "
        f"[red]{totals.get('block_deploy', 0)} block_deploy[/]"
    )
    console.print(f"[dim]report: {json_path}[/dim]")
    if persistence_result and persistence_result.summary_lesson_id:
        console.print(
            f"[dim]lessons: summary_id={persistence_result.summary_lesson_id}, "
            f"findings={len(persistence_result.finding_lesson_ids)} written[/dim]"
        )


@audit_app.command("dashboard")
def audit_dashboard(
    write_lessons_flag: bool = typer.Option(
        True,
        "--write-lessons/--no-write-lessons",
        help="Write findings to the lessons store. Off for local dev.",
    ),
    json_only: bool = typer.Option(
        False,
        "--json",
        help="Print JSON to stdout instead of the rich table.",
    ),
    fail_on_block_deploy: bool = typer.Option(
        True,
        "--fail-on-block-deploy/--no-fail-on-block-deploy",
        help="Exit non-zero if any block_deploy finding fires.",
    ),
) -> None:
    """Run the dashboard pane audit (Phase B).

    For each pane in configs/dashboard_panes.yml:
      - probe the backing /api/* endpoint for HTTP 200
      - resolve the declared field_path in the response (catches the
        unbound-reader / silent-empty-data class)
      - cross-reference feeds_from_surfaces against the last 7 days of
        pipeline-audit findings (auto:pipeline_audit lessons)

    Findings persist to the same lessons store + JSON report path the
    pipeline audit uses, so the Synthesis page can surface them in one
    feed.
    """
    import sibyl.auditing.checks.dashboard  # noqa: F401  pylint: disable=unused-import

    runner = AuditRunner(surface_filter="dashboard/")
    findings = runner.run()
    report = runner.to_report(git_sha=_git_sha())

    project_root = _project_root()
    json_path = write_json_report(report, project_root=project_root)

    persistence_result = None
    if write_lessons_flag:
        persistence_result = write_lessons(
            findings,
            audit_run_id=runner.run_id,
            git_sha=_git_sha(),
            json_report_path=json_path,
            totals=runner.totals(),
        )

    if json_only:
        print(json_mod.dumps(report, indent=2, default=str))
    else:
        _render_table(runner, json_path, persistence_result)

    if fail_on_block_deploy and runner.block_deploy_count() > 0:
        sys.exit(1)
