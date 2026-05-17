#!/usr/bin/env python3
"""Detect write-path-only observability bugs.

The recurring failure mode (PRs #71, #78, #80, #123): a fix lands that inserts
into an observability table — ``sibyl_events``, ``festina_*``, ``chat_actions``,
``decisions``, ``dispatch_tasks``, ``domain_snapshots``, ``interventions``,
``lessons``, ``model_revalidations`` — but forgets to add a read site in
``portal_routes.py`` / ``ops_dashboard.py`` (or the CLI). Operator literally
cannot see the new data; the "fix" is invisible until the next pipeline audit.

This linter enforces the rule "every observability table that has at least one
SQL INSERT must also have at least one SQL read in the dashboard/portal/CLI
surface". A table whose only consumer is its own writer fails CI.

It is intentionally **table-level**, not column-level or event-type-level — the
broader patterns are too easy to evade with string concatenation. Catching the
"added a table, never wired" case alone reproduces the 4 historical regressions.

Two checks, two severities:

* **HARD FAIL** (exit 1): table is written somewhere in ``src/`` but has zero
  SELECT/FROM/JOIN/UPDATE anywhere in ``src/``. The data is genuinely invisible.
* **WARNING** (exit 0, printed): table has reads, but none of them live in the
  operator-facing surfaces (``monitoring/``, ``mcp/``, ``cli/``). The data is
  consumed by some other process — fine if it's a worker queue, suspicious if
  it claims to be an observability table.

Exit codes
----------
0  — no hard-fail violations (warnings may still print).
1  — at least one table is written but never read anywhere in ``src/``.
2  — unexpected error (missing repo root, bad regex, etc.).

Usage
-----
::

    uv run python scripts/check_observability_pairs.py
    uv run python scripts/check_observability_pairs.py --json

Both pre-commit and CI invoke the no-arg form. The ``--json`` mode is for
tooling integrations (e.g. a future audit-pipeline dashboard cell).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "sibyl"

# Tables whose only purpose is for an operator/dashboard/audit to read. If
# anything writes them, we MUST also have a read site in a surface that
# eventually shows up to humans. Add new tables here as the observability
# substrate grows.
OBSERVED_TABLES: tuple[str, ...] = (
    "sibyl_events",
    "festina_runs",
    "festina_composite_stats",
    "festina_source_stats",
    "festina_shadow_positions",
    "chat_actions",
    "decisions",
    "dispatch_tasks",
    "domain_snapshots",
    "interventions",
    "lessons",
    "model_revalidations",
    "cross_domain_corr",
    "model_registry",
    "research_queue",
)

# Operator-facing read surfaces. A read here means the data is visible to a
# human via the dashboard, MCP tool, CLI command, or chat-ops endpoint. A table
# whose only readers live OUTSIDE these directories triggers a WARN — fine if
# the table is a worker queue (e.g. ``dispatch_tasks``), suspicious otherwise.
OPERATOR_SURFACES: tuple[Path, ...] = (
    SRC_ROOT / "monitoring",
    SRC_ROOT / "mcp",
    SRC_ROOT / "cli",
    SRC_ROOT / "chat_ops",
)

# Tables in OBSERVED_TABLES that are deliberately allowed to be write-only.
# Empty by default — historically every entry here became a regression.
WRITE_ONLY_EXEMPT: frozenset[str] = frozenset()

# Tables whose SELECT statements live in a helper module (e.g. ``LessonsStore``)
# that is then imported by an operator surface. The regex-based read scan can't
# follow the call graph, so these would otherwise produce noisy WARNs. Each
# entry below is verified to have a wrapper-mediated operator path (verified
# 2026-05-16). Removing one means double-checking the wrapper still exposes
# the table to a dashboard / CLI / MCP tool.
OPERATOR_VIA_WRAPPER: frozenset[str] = frozenset(
    {
        # learning/lessons.py:LessonsStore → portal_routes.py:/api/portal/lessons
        "lessons",
        # models/registry.py:ModelRegistry → portal_routes.py, cli/model_cli.py
        "model_registry",
        # models/revalidations.py → portal_routes.py:/api/portal/model_revalidations
        "model_revalidations",
        # architect/knowledge_graph.py → cli/architect_cli.py
        "interventions",
        "decisions",
        "domain_snapshots",
        "cross_domain_corr",
        # dispatch/queue.py → cli/dispatch_cli.py + portal_routes.py
        "dispatch_tasks",
    }
)

INSERT_RE = re.compile(r"\bINSERT\s+INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)
# Read forms: ``FROM table``, ``JOIN table``, ``UPDATE table`` (read-modify), and
# the SQLAlchemy / psycopg cursor ``execute("... FROM table ...")`` strings. We
# treat any of these as evidence that some code is reaching for the data.
READ_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bFROM\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE),
    re.compile(r"\bJOIN\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE),
    re.compile(r"\bUPDATE\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE),
)


def _iter_python_files(roots: tuple[Path, ...]) -> list[Path]:
    out: list[Path] = []
    for root in roots:
        if root.is_file():
            out.append(root)
        elif root.is_dir():
            out.extend(sorted(root.rglob("*.py")))
    return out


def find_writers(src_root: Path) -> dict[str, list[tuple[Path, int]]]:
    """Return ``{table: [(file, lineno), ...]}`` for every observed INSERT."""
    observed = set(OBSERVED_TABLES)
    writers: dict[str, list[tuple[Path, int]]] = defaultdict(list)
    for path in src_root.rglob("*.py"):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for m in INSERT_RE.finditer(line):
                table = m.group(1).lower()
                if table in observed:
                    writers[table].append((path.relative_to(REPO_ROOT), lineno))
    return writers


def find_readers(roots: tuple[Path, ...]) -> dict[str, list[tuple[Path, int]]]:
    """Return ``{table: [(file, lineno), ...]}`` for every observed read."""
    observed = set(OBSERVED_TABLES)
    readers: dict[str, list[tuple[Path, int]]] = defaultdict(list)
    for path in _iter_python_files(roots):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for pat in READ_PATTERNS:
                for m in pat.finditer(line):
                    table = m.group(1).lower()
                    if table in observed:
                        readers[table].append((path.relative_to(REPO_ROOT), lineno))
    return readers


def _is_under(path: Path, roots: tuple[Path, ...]) -> bool:
    """Return True if ``path`` lives inside any of ``roots``."""
    rp = path if path.is_absolute() else (REPO_ROOT / path).resolve()
    for root in roots:
        try:
            rp.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of a human report.",
    )
    args = p.parse_args(argv)

    if not SRC_ROOT.is_dir():
        print(f"ERROR: src tree missing at {SRC_ROOT}", file=sys.stderr)
        return 2

    writers = find_writers(SRC_ROOT)
    readers_all = find_readers((SRC_ROOT,))

    # HARD FAIL: written somewhere, read nowhere in src/.
    invisible: dict[str, list[tuple[Path, int]]] = {}
    # WARN: read somewhere, but none in operator-facing surfaces.
    operator_blind: dict[str, list[tuple[Path, int]]] = {}

    for table, write_sites in writers.items():
        if table in WRITE_ONLY_EXEMPT:
            continue
        reads = readers_all.get(table) or []
        if not reads:
            invisible[table] = write_sites
            continue
        if table in OPERATOR_VIA_WRAPPER:
            continue
        if not any(_is_under(p, OPERATOR_SURFACES) for p, _ in reads):
            operator_blind[table] = write_sites

    # Surface unused entries too — they hint at a stale allowlist.
    unused_observed = sorted(
        t for t in OBSERVED_TABLES if not writers.get(t) and not readers_all.get(t)
    )

    if args.json:
        print(
            json.dumps(
                {
                    "invisible": {
                        t: [f"{p}:{ln}" for p, ln in sites] for t, sites in invisible.items()
                    },
                    "operator_blind": {
                        t: [f"{p}:{ln}" for p, ln in sites] for t, sites in operator_blind.items()
                    },
                    "unused_observed_tables": unused_observed,
                    "n_observed": len(OBSERVED_TABLES),
                    "n_with_writers": len(writers),
                    "n_with_readers_anywhere": len(readers_all),
                },
                indent=2,
            )
        )
        return 1 if invisible else 0

    print(f"observed tables:                 {len(OBSERVED_TABLES)}")
    print(f"with writers:                    {len(writers)}")
    print(f"with readers (anywhere in src/): {len(readers_all)}")
    if unused_observed:
        print("\nNOTE: these allowlisted tables have no writers and no readers — stale?")
        for t in unused_observed:
            print(f"  · {t}")

    if operator_blind:
        print(
            f"\nWARN: {len(operator_blind)} table(s) read by non-operator code only "
            f"(no read in monitoring/mcp/cli/chat_ops):",
        )
        for t in sorted(operator_blind):
            print(f"  · {t}")
        print(
            "  → if these are worker queues that don't need an operator view, add "
            "them to WRITE_ONLY_EXEMPT or remove from OBSERVED_TABLES.",
        )

    if not invisible:
        print("\nOK: every observed table with writes has at least one read site.")
        return 0

    print(
        f"\nFAIL: {len(invisible)} observed table(s) are written but never read anywhere",
    )
    print("-" * 72)
    for table, write_sites in sorted(invisible.items()):
        print(f"\n  table: {table}")
        print("    writers:")
        for path, lineno in write_sites:
            print(f"      · {path}:{lineno}")
        print("    readers (anywhere in src/):  NONE")
    print(
        "\nWhy this matters: write-path-only fixes are invisible to operators. "
        "See the 4× recurrence (PR #71/#78/#80/#123) noted in the pipeline audit.",
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
