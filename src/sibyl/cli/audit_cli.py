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


@audit_app.command("notify-warns")
def notify_warns(
    report: Path | None = typer.Option(
        None,
        "--report",
        help="Audit JSON report to read (default: newest reports/audit/*.json). The "
        "weekly routine passes $REPORT so this reads the exact run it just produced.",
    ),
    alert: bool = typer.Option(
        True,
        "--alert/--no-alert",
        help="Post the new-WARN summary to the webhook channel. --no-alert = dry-run.",
    ),
    seen_path: Path | None = typer.Option(
        None,
        "--seen-path",
        help="Sidecar of last-seen WARN signatures "
        "(default: $SIBYL_AUDIT_WARN_SEEN or data/audit_warn_seen.json).",
    ),
    cap: int = typer.Option(10, "--cap", help="Max findings listed in the alert body."),
) -> None:
    """Alert on NEW pipeline-audit WARN findings (delta vs the last run).

    The audit's WARN findings already land in the lessons store, but nothing pings the
    operator — only ``block_deploy`` does. This posts the *new* WARNs (those absent from
    the last run's baseline) to the Slack ops channel via the canonical
    ``WebhookNotifier.from_env()`` path, then advances the baseline. Fail-open: any error
    is printed and the command still exits 0 so it can never wedge the weekly routine.
    """
    from sibyl.auditing import warn_delta

    try:
        project_root = _project_root()
        rep_path = report if report is not None else warn_delta.latest_report_path(project_root)
        if rep_path is None:
            console.print("audit notify-warns: no audit report found; nothing to do", markup=False)
            return
        rep = warn_delta.load_report(rep_path)
        if rep is None:
            console.print(
                f"audit notify-warns: could not read report {rep_path}; skipping", markup=False
            )
            return

        current = warn_delta.warn_signatures(rep)
        sp = warn_delta.seen_path(project_root, seen_path)
        prior = warn_delta.load_seen(sp)
        bootstrap = prior is None
        if bootstrap and sp.is_file():
            # File present but unparseable — distinguish from a clean first run so a
            # corrupted baseline that silently re-bootstraps leaves a greppable trace.
            console.print(
                f"audit notify-warns: baseline {sp} unreadable — re-bootstrapping (no alert)",
                markup=False,
            )
        # On bootstrap there is no baseline to diff against, so nothing is "new".
        new = set() if bootstrap else warn_delta.compute_new(current, prior or set())

        if not alert:
            # Dry-run: READ-ONLY. Report what would alert; never touch the baseline
            # (a preview that suppresses real WARNs is not a dry-run).
            console.print(
                f"audit notify-warns: dry-run — would alert {len(new)} new WARN "
                "(baseline untouched)",
                markup=False,
            )
            if new:
                console.print(warn_delta.format_warn_message(rep, new, cap=cap), markup=False)
            return

        if bootstrap:
            warn_delta.save_seen(sp, current)
            console.print(
                f"audit notify-warns: bootstrap — baseline written with {len(current)} "
                "WARN sig(s), no alert",
                markup=False,
            )
            return

        if not new:
            # Advance the baseline (drops resolved WARNs); nothing to deliver.
            warn_delta.save_seen(sp, current)
            console.print(
                f"audit notify-warns: 0 new WARN (current={len(current)}, "
                f"prior={len(prior or set())})",
                markup=False,
            )
            return

        msg = warn_delta.format_warn_message(rep, new, cap=cap)
        console.print(f"audit notify-warns: {len(new)} NEW WARN", markup=False)
        console.print(msg, markup=False)
        delivered = _post_warn_alert(
            msg, new=new, current=current, report_path=rep_path, report=rep
        )
        if delivered:
            warn_delta.save_seen(sp, current)  # confirmed delivered → mark seen
        else:
            # Delivery failed or no channel configured: RETAIN the undelivered new
            # WARNs (advance only the standing/resolved set) so they re-alert next run
            # rather than being silently marked seen and lost forever.
            warn_delta.save_seen(sp, current - new)
            console.print(
                f"audit notify-warns: {len(new)} new WARN NOT delivered — retained for retry",
                markup=False,
            )
    except Exception as exc:  # noqa: BLE001 — fail-open monitor; never wedge the routine
        console.print(f"audit notify-warns: skipped ({exc})", markup=False)


def _post_warn_alert(
    msg: str, *, new: set[str], current: set[str], report_path: Path, report: dict
) -> bool:
    """Post the new-WARN summary to the webhook channel.

    Returns True ONLY if the alert was actually delivered to a configured channel. A
    dark no-op (no SLACK_WEBHOOK_URL/SIBYL_WEBHOOK_URLS) or a failed/raised POST returns
    False, so the caller retains the undelivered WARNs for retry instead of marking
    them seen — the whole point of this monitor is that WARNs don't vanish silently.
    Never raises.
    """
    try:
        from sibyl.monitoring.webhooks import EVENT_SYSTEM, WebhookNotifier

        notifier = WebhookNotifier.from_env()
        if not notifier.config.urls:
            console.print(
                "audit notify-warns: NO WEBHOOK CONFIGURED "
                f"(set SLACK_WEBHOOK_URL or SIBYL_WEBHOOK_URLS) — {len(new)} new WARN "
                "not delivered",
                markup=False,
            )
            return False
        # Sync CLI context → notify_sync runs the POST synchronously, so its bool
        # reflects real delivery (True=delivered, False=all sends failed).
        return bool(
            notifier.notify_sync(
                EVENT_SYSTEM,
                msg,
                details={
                    "n_new": len(new),
                    "n_warn_total": len(current),
                    "report_path": str(report_path),
                    "git_sha": report.get("git_sha", ""),
                },
                severity="warning",
            )
        )
    except Exception as exc:  # noqa: BLE001 — never let the alert path wedge the monitor
        console.print(f"audit notify-warns: webhook notify failed ({exc})", markup=False)
        return False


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
