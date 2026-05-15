#!/usr/bin/env python3
"""Check that JSON and PG model registries agree on per-model status.

Wraps :mod:`sibyl.models.registry_diff`. Operator-runnable on gmk
where both backends exist; on the Mac side the script degrades to a
JSON-only summary because the PG host isn't reachable.

Usage::

    uv run python scripts/check_registry_consistency.py
    uv run python scripts/check_registry_consistency.py --domain economics
    uv run python scripts/check_registry_consistency.py --json
    uv run python scripts/check_registry_consistency.py \
        --severity-floor warn

Exit codes:

* ``0`` — no drift (or PG unavailable, which is INFO-OK in this context)
* ``1`` — drift detected at or above ``--severity-floor``
* ``2`` — argument error / file unreadable
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from sibyl.models.registry_diff import (
    LIVE_STATUSES,
    RegistryDiff,
    active_backend,
    compare_backends,
)


def _format_table(diff: RegistryDiff) -> Table:
    table = Table(title="Model Registry JSON↔PG Drift", show_lines=False)
    table.add_column("model_id", style="cyan")
    table.add_column("domain")
    table.add_column("json")
    table.add_column("pg")
    table.add_column("kind")
    table.add_column("severity")

    for d in diff.drifts:
        severity = "block_deploy" if d.involves_live else "warn"
        severity_style = "bold red" if d.involves_live else "yellow"
        table.add_row(
            d.model_id,
            d.domain or "—",
            str(d.json_status) if d.json_status is not None else "(absent)",
            str(d.pg_status) if d.pg_status is not None else "(absent)",
            d.kind,
            f"[{severity_style}]{severity}[/{severity_style}]",
        )
    return table


def _exit_code(diff: RegistryDiff, *, severity_floor: str) -> int:
    if not diff.pg_available:
        return 0
    if severity_floor == "block_deploy":
        return 1 if diff.has_block_deploy() else 0
    return 1 if diff.has_any_drift() else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Diff JSON and PG model registries.",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=Path("models/registry.json"),
        help="Path to JSON registry (default: models/registry.json)",
    )
    parser.add_argument(
        "--domain",
        type=str,
        default=None,
        help="Filter to a single domain (e.g. economics)",
    )
    parser.add_argument(
        "--json",
        dest="emit_json",
        action="store_true",
        help="Emit machine-readable JSON report instead of a rich table",
    )
    parser.add_argument(
        "--severity-floor",
        choices=("warn", "block_deploy"),
        default="warn",
        help=(
            "Exit non-zero when drift at or above this severity. "
            "block_deploy = only fail when production/shadow_production "
            "status differs (default: warn)"
        ),
    )
    args = parser.parse_args()

    if not args.registry.is_file():
        print(f"ERROR: {args.registry} not found", file=sys.stderr)
        sys.exit(2)

    diff = compare_backends(json_path=args.registry)
    diff = diff.filter(domain=args.domain)

    if args.emit_json:
        report = {
            "pg_available": diff.pg_available,
            "pg_error": diff.pg_error,
            "active_backend": active_backend(),
            "json_count": diff.json_count,
            "pg_count": diff.pg_count,
            "live_statuses": sorted(LIVE_STATUSES),
            "drift_count": len(diff.drifts),
            "live_drift_count": len(diff.live_drifts()),
            "drifts": [
                {
                    "model_id": d.model_id,
                    "domain": d.domain,
                    "json_status": d.json_status,
                    "pg_status": d.pg_status,
                    "kind": d.kind,
                    "involves_live": d.involves_live,
                }
                for d in diff.drifts
            ],
        }
        print(json.dumps(report, indent=2))
        sys.exit(_exit_code(diff, severity_floor=args.severity_floor))

    console = Console()
    console.print(
        f"[bold]Model Registry Consistency[/bold] · "
        f"backend={active_backend()} · "
        f"json={diff.json_count} pg={diff.pg_count}"
    )

    if not diff.pg_available:
        console.print(
            f"[yellow]PG backend unavailable[/yellow]: {diff.pg_error or 'no driver/host'}\n"
            "[dim]This is expected off-host (Mac side). Re-run on gmk to actually diff.[/dim]"
        )
        sys.exit(0)

    if not diff.drifts:
        console.print("[bold green]OK[/bold green] — JSON and PG agree on every model_id's status.")
        sys.exit(0)

    console.print(_format_table(diff))
    live = diff.live_drifts()
    if live:
        console.print(
            f"\n[bold red]BLOCK_DEPLOY[/bold red]: {len(live)} drift(s) touch "
            "production/shadow_production. Either run "
            "`scripts/migrate_json_to_pg.py --reverse` to refresh JSON from PG, "
            "or correct the divergent row with `sibyl model promote/deprecate`."
        )
    else:
        console.print(
            f"\n[yellow]WARN[/yellow]: {len(diff.drifts)} non-live drift(s). "
            "Refresh JSON from PG when convenient."
        )

    sys.exit(_exit_code(diff, severity_floor=args.severity_floor))


if __name__ == "__main__":
    main()
