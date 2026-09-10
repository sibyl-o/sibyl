"""Dispatch sub-app command implementations (`sibyl dispatch ...`).

Backs the multi-agent task fan-out queue (migration 019). Same shape
as :mod:`sibyl.cli.research_cli` for the queue_* commands.
"""

from __future__ import annotations

import json
from dataclasses import asdict

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def _default_parent_session() -> str:
    """Stable parent_session id for CLI invocations.

    Matches the worker-id convention: ``<host>:<pid>:<routine_or_user>``.
    """
    import os
    import socket

    host = socket.gethostname()
    pid = os.getpid()
    actor = os.environ.get("ROUTINE") or os.environ.get("USER") or "cli"
    return f"{host}:{pid}:{actor}"


def dispatch_enqueue_impl(
    brief: str,
    payload_json: str | None,
    priority: int,
    parent_session: str | None,
) -> None:
    """sibyl dispatch enqueue --brief "..." [--payload JSON] [--priority N]."""
    from sibyl.dispatch.queue import DispatchQueue

    payload: dict | None = None
    if payload_json:
        try:
            payload = json.loads(payload_json)
        except json.JSONDecodeError as e:
            console.print(f"[red]invalid JSON payload:[/] {e}")
            raise typer.Exit(2)
        if not isinstance(payload, dict):
            console.print("[red]payload must be a JSON object[/]")
            raise typer.Exit(2)

    parent = parent_session or _default_parent_session()
    dispatch_id = DispatchQueue().enqueue(
        parent_session=parent,
        subtask_brief=brief,
        payload=payload,
        priority=priority,
    )
    console.print(f"[green]enqueued dispatch {dispatch_id}[/] parent={parent} priority={priority}")


def dispatch_claim_impl(json_out: bool) -> None:
    """sibyl dispatch claim [--json].

    Exits 0 with claimed-task JSON on stdout. Exits 99 (no-content) when
    the queue is empty — shell scripts use this to short-circuit cleanly.
    """
    from sibyl.dispatch.queue import DispatchQueue

    task = DispatchQueue().claim_next()
    if task is None:
        if json_out:
            print(json.dumps({"empty": True}))
        else:
            console.print("[yellow]no queued dispatch tasks[/]")
        raise typer.Exit(99)
    payload = asdict(task)
    for k in ("created_at", "claimed_at", "completed_at"):
        if payload.get(k) is not None:
            payload[k] = payload[k].isoformat()
    if json_out:
        print(json.dumps(payload, default=str))
    else:
        console.print(f"[green]claimed dispatch {task.dispatch_id}[/] parent={task.parent_session}")
        console.print(f"  brief:  {task.subtask_brief}")
        console.print(f"  worker: {task.worker_session}")


def dispatch_complete_impl(
    dispatch_id: int,
    outcome_json: str,
    pr_url: str | None,
    evidence_uri: str | None,
) -> None:
    """sibyl dispatch complete <id> --outcome JSON [--pr-url URL] [--evidence URI]."""
    from sibyl.dispatch.queue import DispatchQueue

    try:
        outcome = json.loads(outcome_json)
    except json.JSONDecodeError as e:
        console.print(f"[red]invalid JSON outcome:[/] {e}")
        raise typer.Exit(2)
    if not isinstance(outcome, dict):
        console.print("[red]outcome must be a JSON object[/]")
        raise typer.Exit(2)
    DispatchQueue().complete(dispatch_id, outcome=outcome, pr_url=pr_url, evidence_uri=evidence_uri)
    console.print(f"[green]completed dispatch {dispatch_id}[/]")


def dispatch_fail_impl(dispatch_id: int, error_message: str, retry: bool) -> None:
    """sibyl dispatch fail <id> --error MSG [--retry]."""
    from sibyl.dispatch.queue import DispatchQueue

    DispatchQueue().fail(dispatch_id, error_message, retry=retry)
    label = "retried" if retry else "failed"
    console.print(f"[yellow]{label} dispatch {dispatch_id}[/]: {error_message}")


def dispatch_cancel_impl(dispatch_id: int) -> None:
    """sibyl dispatch cancel <id>."""
    from sibyl.dispatch.queue import DispatchQueue

    DispatchQueue().cancel(dispatch_id)
    console.print(f"[yellow]cancelled dispatch {dispatch_id}[/]")


def dispatch_list_impl(
    status: str | None,
    parent_session: str | None,
    limit: int,
    json_out: bool,
) -> None:
    """sibyl dispatch list [--status S] [--parent-session ID] [--limit N] [--json]."""
    from sibyl.dispatch.queue import DispatchQueue

    tasks = DispatchQueue().list_tasks(status=status, parent_session=parent_session, limit=limit)
    if json_out:
        rows = []
        for t in tasks:
            r = asdict(t)
            for k in ("created_at", "claimed_at", "completed_at"):
                if r.get(k) is not None:
                    r[k] = r[k].isoformat()
            rows.append(r)
        print(json.dumps(rows, default=str))
        return
    if not tasks:
        console.print(
            f"[yellow]no dispatch tasks matching status={status} parent={parent_session}[/]"
        )
        return
    table = Table(title=f"Dispatch Tasks (last {len(tasks)})")
    table.add_column("ID", justify="right", style="cyan")
    table.add_column("Parent")
    table.add_column("Status", style="bold")
    table.add_column("Priority", justify="right")
    table.add_column("Created")
    table.add_column("PR URL")
    for t in tasks:
        table.add_row(
            str(t.dispatch_id),
            (t.parent_session or "-")[:24],
            t.status,
            str(t.priority),
            t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
            (t.pr_url or "-")[:48],
        )
    console.print(table)


def dispatch_stats_impl(window_hours: int, json_out: bool) -> None:
    """sibyl dispatch stats [--window-hours N]."""
    from sibyl.dispatch.queue import DispatchQueue

    s = DispatchQueue().stats(window_hours=window_hours)
    if json_out:
        print(json.dumps(s))
        return
    if not s:
        console.print(f"[yellow]no dispatch tasks in last {window_hours}h[/]")
        return
    table = Table(title=f"Dispatch Stats — last {window_hours}h")
    table.add_column("Status", style="cyan")
    table.add_column("Count", justify="right")
    for status, count in sorted(s.items()):
        table.add_row(status, str(count))
    console.print(table)


def dispatch_ack_impl(dispatch_id: int) -> None:
    """sibyl dispatch ack <id>.

    Stamps ``payload.acked_at = now`` so a row older than
    ``SIBYL_AUTODEV_MAX_TASK_AGE_DAYS`` becomes claimable again. Exit 1 when
    no non-terminal row has that id.
    """
    from sibyl.dispatch.queue import DispatchQueue

    if not DispatchQueue().ack(dispatch_id):
        console.print(f"[red]no non-terminal dispatch {dispatch_id} to ack[/]")
        raise typer.Exit(1)
    console.print(f"[green]acked dispatch {dispatch_id}[/] (re-acknowledgement clock reset)")


def dispatch_seed_impl(
    plan: str,
    task_class: str,
    priority: int,
    dry_run: bool,
    json_out: bool,
) -> None:
    """sibyl dispatch seed --plan <path> --class <docs|tests|lint|code> [--dry-run].

    Exit 2 on refusal: not a plan path, untracked, or uncommitted changes —
    input comes from committed artifacts, not a working tree.
    """
    from pathlib import Path

    from sibyl.dispatch.plan_seed import PILOT_CLASS_CHOICES, NotCommittedError, seed_plan_file
    from sibyl.dispatch.queue import DispatchQueue

    if task_class not in PILOT_CLASS_CHOICES:
        console.print(f"[red]--class must be one of {', '.join(PILOT_CLASS_CHOICES)}[/]")
        raise typer.Exit(2)
    try:
        result = seed_plan_file(
            Path(plan),
            task_class=task_class,
            queue=DispatchQueue(),
            priority=priority,
            dry_run=dry_run,
        )
    except (NotCommittedError, ValueError) as exc:
        console.print(f"[red]refused:[/] {exc}")
        raise typer.Exit(2)
    if json_out:
        print(json.dumps(result.as_dict()))
        return
    tag = " (dry-run — nothing written)" if dry_run else ""
    # soft_wrap: the summary is grep/assert material; never let the terminal
    # width split "5 enqueued" across two lines.
    console.print(
        f"[green]seed {result.source}@{result.source_sha[:12]}[/] class={result.task_class}: "
        f"{result.n_tasks} task(s) → {len(result.enqueued)} enqueued, "
        f"{len(result.skipped_existing)} already present, "
        f"{len(result.superseded)} superseded, "
        f"{len(result.in_flight)} in flight{tag}",
        soft_wrap=True,
    )
    if result.superseded:
        console.print(f"  cancelled (plan_superseded): {result.superseded}", soft_wrap=True)
    if result.in_flight:
        console.print(
            f"  [yellow]in flight under a superseded plan (NOT cancelled — a running "
            f"worker has no cancellation channel): {result.in_flight}[/]",
            soft_wrap=True,
        )


def dispatch_batch_report_impl(since_hours: float, json_out: bool, post: bool) -> None:
    """sibyl dispatch batch-report [--since-hours 24] [--json] [--post].

    Never merges. Exit 1 if the PR listing failed or a requested ``--post``
    was not confirmed delivered — both must be visible, not a quiet zero.
    """
    from sibyl.dispatch.batch_report import build_report, post_report, render_markdown
    from sibyl.dispatch.queue import DispatchQueue
    from sibyl.dispatch.reconcile import _default_gh_runner

    tasks = None
    try:
        tasks = DispatchQueue().list_tasks(limit=300)
    except Exception as exc:  # noqa: BLE001 — the report still stands without the join
        console.print(f"[yellow]queue unavailable ({exc}); task mapping omitted[/]")
    report = build_report(gh_runner=_default_gh_runner(), tasks=tasks, since_hours=since_hours)
    if report is None:
        console.print("[red]gh pr list failed — no report[/]")
        raise typer.Exit(1)
    if json_out:
        print(json.dumps(report.as_dict()))
    else:
        print(render_markdown(report))
    if post:
        if not post_report(report):
            console.print("[red]telegram delivery not confirmed[/]")
            raise typer.Exit(1)
        console.print("[green]posted to Telegram[/]")


def dispatch_sweep_drafts_impl(stale_hours: float | None, no_comment: bool, json_out: bool) -> None:
    """sibyl dispatch sweep-drafts [--stale-hours N] [--no-comment] [--json].

    Observe-and-escalate only (ADR-005 asymmetry): never readies, merges, or
    closes a draft. Exit 0 even on gh failure — a flapping timer unit would
    just add noise to the noise this exists to remove.
    """
    from sibyl.dispatch.draft_sweep import sweep_drafts

    record = sweep_drafts(
        stale_hours=stale_hours,
        comment_enabled=False if no_comment else None,
    )
    if json_out:
        print(json.dumps(record))
        return
    if "error" in record:
        console.print(f"[yellow]draft sweep skipped: {record['error']}[/]")
        return
    n_open = len(record.get("open_dispatch_drafts", []))
    n_stale = len(record.get("stale", []))
    n_overlap = len(record.get("overlaps", []))
    style = "red" if (n_stale or n_overlap) else "green"
    console.print(
        f"[{style}]{n_open} open dispatch draft(s): {n_stale} stale, "
        f"{n_overlap} scope overlap(s); commented on "
        f"{len(record.get('commented', []))}[/]"
    )
