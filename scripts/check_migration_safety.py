#!/usr/bin/env python3
"""Alembic destructive-migration lint (A12, v1.0 GA).

Catches future PRs that drop a table / column / index without an explicit
``# SAFETY: ...`` justification. Also flags multi-head chains (linearization
regression — PR #158 fixed one such recurrence).

Patterns it flags
=================
* ``op.drop_table(...)``
* ``op.drop_column(...)``
* ``op.drop_index(...)``
* ``op.drop_constraint(...)``
* ``op.alter_column(...)`` calls that pass ``nullable=False`` (an existing-
  data-killer if the column has NULLs).
* Multiple heads — `alembic heads` returning >1 revision.

The lint is intentionally **AST-based**, not regex, so it doesn't fire on
``# op.drop_table()`` commented-out lines or on string literals.

A migration with one of these ops passes lint iff a line within 5 lines
**above** the call carries a ``SAFETY:`` justification comment. Example::

    # SAFETY: column `legacy_field` was added in 008 and never populated.
    #         Verified via psql: SELECT COUNT(*) WHERE legacy_field IS NOT NULL = 0.
    op.drop_column('positions', 'legacy_field')

Run::

    uv run python scripts/check_migration_safety.py

CI integration: add as a step in ``ci.yml`` next to the other linters.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSIONS_DIR = REPO_ROOT / "migrations" / "versions"

# (call_name, optional kwarg-name to additionally require) — None means the
# bare call always needs SAFETY; ``("nullable", False)`` means only flag if
# kwarg=value matches.
DESTRUCTIVE_CALLS: dict[str, tuple[str, object] | None] = {
    "drop_table": None,
    "drop_column": None,
    "drop_index": None,
    "drop_constraint": None,
    "alter_column": ("nullable", False),
}

SAFETY_TOKEN = "SAFETY:"
# How many comment lines above a destructive call we accept as the
# justification. 5 is the line count called out in scripts/check_migration_safety.py
# docstring and the related plan.
SAFETY_LOOKBACK = 5


def _comment_lines_above(source_lines: list[str], lineno: int, lookback: int) -> list[str]:
    """Return up to ``lookback`` lines above ``lineno`` (1-indexed) that are
    comment-only (after stripping)."""
    start = max(0, lineno - 1 - lookback)
    above = source_lines[start : lineno - 1]
    return [line for line in above if line.strip().startswith("#")]


def _kwarg_matches(call: ast.Call, name: str, expected: object) -> bool:
    for kw in call.keywords:
        if kw.arg == name:
            try:
                value = ast.literal_eval(kw.value)
            except (ValueError, SyntaxError):
                return False
            return value == expected
    return False


def scan_file(path: Path) -> list[str]:
    """Return human-readable findings for the file."""
    source = path.read_text()
    source_lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return [f"{path.name}:{exc.lineno}: SyntaxError — cannot parse"]

    findings: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        # Must be `op.<something>(...)` or `<something>(op, ...)` — keep it
        # simple: only match attribute access on a Name=='op'.
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if not isinstance(func.value, ast.Name) or func.value.id != "op":
            continue
        call_name = func.attr
        if call_name not in DESTRUCTIVE_CALLS:
            continue
        kwarg_filter = DESTRUCTIVE_CALLS[call_name]
        if kwarg_filter is not None and not _kwarg_matches(node, *kwarg_filter):
            continue

        comments = _comment_lines_above(source_lines, node.lineno, SAFETY_LOOKBACK)
        has_safety = any(SAFETY_TOKEN in line for line in comments)
        if not has_safety:
            findings.append(
                f"{path.name}:{node.lineno}: op.{call_name}(...) lacks a "
                f"`# SAFETY: ...` justification within the previous "
                f"{SAFETY_LOOKBACK} lines"
            )
    return findings


def check_heads() -> list[str]:
    """Return findings if `alembic heads` reports more than one revision."""
    try:
        result = subprocess.run(
            ["uv", "run", "alembic", "heads"],
            cwd=REPO_ROOT / "migrations",
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return [
            f"Could not invoke `alembic heads` ({type(exc).__name__}: {exc}); "
            f"skipping multi-head detection. CI should ensure alembic + uv "
            f"are installed."
        ]
    if result.returncode != 0:
        return [
            f"`alembic heads` exited {result.returncode}; stderr:\n{result.stderr}"
        ]
    # One head per line, possibly with annotations like "(head)".
    head_lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
    if len(head_lines) > 1:
        return [
            "Multiple alembic heads detected — linearization regression (PR #158):\n"
            + "\n".join(f"    {line}" for line in head_lines)
        ]
    return []


def main(argv: list[str] | None = None) -> int:
    if not VERSIONS_DIR.is_dir():
        print(f"ERROR: {VERSIONS_DIR} does not exist", file=sys.stderr)
        return 2

    all_findings: list[str] = []
    files = sorted(VERSIONS_DIR.glob("*.py"))
    for path in files:
        all_findings.extend(scan_file(path))

    # `--no-heads` skips the alembic heads call (useful in environments where
    # alembic isn't installed; the AST-only check still runs).
    if not (argv and "--no-heads" in argv):
        all_findings.extend(check_heads())

    if all_findings:
        print(f"Migration-safety lint: {len(all_findings)} finding(s)", file=sys.stderr)
        for finding in all_findings:
            print(f"  {finding}", file=sys.stderr)
        print(
            "\nFix: add a `# SAFETY: <justification>` comment within "
            f"{SAFETY_LOOKBACK} lines above each destructive op explaining "
            "why the data loss is intentional.",
            file=sys.stderr,
        )
        return 1

    print(f"Migration-safety lint: {len(files)} migration(s) scanned, all clean ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
