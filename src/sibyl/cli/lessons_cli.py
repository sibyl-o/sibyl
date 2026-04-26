"""CLI command implementations for `sibyl lessons` subcommands.

Used by:
* the gmk-side `_lib_lessons.sh` helper (sourced by every claude-routine
  to emit a structured outcome row at completion)
* operators who want to read the cross-side store from the shell
* the Mac-side session-debrief hook (Phase 2, also via the portal write)

Designed for fast invocation — no LLM calls, no heavy imports beyond
`sibyl.db` + `sibyl.learning.lessons`. Each subcommand is a thin shell
over `LessonsStore`.
"""

from __future__ import annotations

import json
import sys

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def emit_lesson_impl(
    *,
    source: str,
    kind: str,
    summary: str,
    detail: str,
    domain: str | None,
    links: str | None,
    confidence: float | None,
) -> None:
    """`sibyl lessons emit` — write one row to the lessons table.

    Detail and links must be JSON-encoded strings (the bash helper
    constructs them via `jq -nc`). Prints the new lesson_id on stdout
    so the caller can capture it.
    """
    from sibyl.learning.lessons import LessonsStore

    try:
        detail_obj = json.loads(detail)
    except json.JSONDecodeError as exc:
        console.print(f"[red]invalid --detail JSON: {exc}[/]")
        raise typer.Exit(2) from exc
    if not isinstance(detail_obj, dict):
        console.print("[red]--detail must be a JSON object[/]")
        raise typer.Exit(2)

    links_obj: dict | None = None
    if links:
        try:
            links_obj = json.loads(links)
        except json.JSONDecodeError as exc:
            console.print(f"[red]invalid --links JSON: {exc}[/]")
            raise typer.Exit(2) from exc
        if not isinstance(links_obj, dict):
            console.print("[red]--links must be a JSON object[/]")
            raise typer.Exit(2)

    try:
        lesson_id = LessonsStore().write(
            source=source,
            kind=kind,
            summary=summary,
            detail=detail_obj,
            domain=domain,
            links=links_obj,
            confidence=confidence,
        )
    except Exception as exc:  # noqa: BLE001
        # Cron callers never want a non-zero exit on lesson failures;
        # the lesson is best-effort. Log + continue.
        console.print(f"[yellow]lesson emit failed (non-fatal): {exc}[/]")
        # Print 0 so downstream `$(sibyl lessons emit ...)` doesn't break.
        print(0)
        return
    # Single line on stdout for shell capture.
    print(lesson_id)


def status_lessons_impl(
    *,
    days: int,
    kind: str | None,
    source: str | None,
    domain: str | None,
    limit: int,
    json_out: bool,
) -> None:
    """`sibyl status lessons` — read recent rows from the lessons table.

    Default: human-readable table. ``--json`` emits one JSON row per
    line (jq-friendly).
    """
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    kinds = [kind] if kind else None
    sources = [source] if source else None
    lessons = store.list_recent(
        kinds=kinds,
        sources=sources,
        domain=domain,
        days=days,
        limit=limit,
    )

    if json_out:
        for lesson in lessons:
            print(json.dumps(lesson.to_dict(), default=str))
        return

    if not lessons:
        console.print(f"[dim]no lessons in the last {days}d matching filters[/]")
        return

    table = Table(title=f"Lessons — last {days}d ({len(lessons)} rows)")
    table.add_column("ts", style="dim")
    table.add_column("source", style="cyan")
    table.add_column("kind", style="magenta")
    table.add_column("domain")
    table.add_column("summary")
    for lesson in lessons:
        table.add_row(
            lesson.created_at.strftime("%m-%d %H:%MZ") if lesson.created_at else "—",
            lesson.source,
            lesson.kind,
            lesson.domain or "—",
            lesson.summary[:80] + ("…" if len(lesson.summary) > 80 else ""),
        )
    console.print(table)


def main() -> None:
    """Entry point for ``sibyl-emit-lesson`` console script (used by bash helper).

    Reads CLI args matching the `lessons emit` shape and exits 0 always
    (failures print to stderr — bash callers should check $? for the
    parsed lesson_id, not the exit code).
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="Emit one lesson row to the cross-side lessons table"
    )
    parser.add_argument("--source", required=True)
    parser.add_argument("--kind", required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--detail", default="{}")
    parser.add_argument("--domain", default=None)
    parser.add_argument("--links", default=None)
    parser.add_argument("--confidence", type=float, default=None)
    args = parser.parse_args()
    try:
        emit_lesson_impl(
            source=args.source,
            kind=args.kind,
            summary=args.summary,
            detail=args.detail,
            domain=args.domain,
            links=args.links,
            confidence=args.confidence,
        )
    except typer.Exit as e:
        sys.exit(e.exit_code)


if __name__ == "__main__":
    main()
