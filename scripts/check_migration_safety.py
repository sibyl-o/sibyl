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
* A non-``CONCURRENTLY`` index build on a table in ``CONCURRENT_INDEX_TABLES``
  (and the ``op.create_index`` twin without ``postgresql_concurrently=True``).
  This one is about AVAILABILITY, not destructiveness — a plain ``CREATE INDEX``
  holds a SHARE lock for the whole build, so on a table a live trading path
  writes it blocks that path for the length of a full heap scan. Same file
  because "what may a migration do to production" is one question with two
  failure modes. Exempt when the same migration creates the table.
* ``CREATE``/``DROP INDEX CONCURRENTLY`` without an ``autocommit_block`` — that
  aborts at runtime rather than merely blocking, since alembic wraps migrations
  in a transaction.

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
import re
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

# Destructive SQL keywords flagged inside ``op.execute("...")`` (and the
# ``op.execute(sa.text("..."))`` wrapper). Case-insensitive word-boundary
# match — ``CREATE INDEX``/``ALTER ... ADD`` are intentionally absent.
# Each entry pairs the keyword with a human-readable label for diagnostics.
DESTRUCTIVE_SQL_PATTERNS: list[tuple[str, str]] = [
    (r"\bdrop\s+table\b", "DROP TABLE"),
    (r"\bdrop\s+column\b", "DROP COLUMN"),
    (r"\bdrop\s+index\b", "DROP INDEX"),
    (r"\bdrop\s+constraint\b", "DROP CONSTRAINT"),
    (r"\bdrop\s+schema\b", "DROP SCHEMA"),
    (r"\bdrop\s+view\b", "DROP VIEW"),
    (r"\bdrop\s+materialized\s+view\b", "DROP MATERIALIZED VIEW"),
    (r"\btruncate\b", "TRUNCATE"),
    (r"\balter\s+table\s+\S+\s+drop\b", "ALTER TABLE ... DROP"),
    (r"\bdelete\s+from\b", "DELETE FROM"),
]

#: Tables written on a LIVE path, where a plain (non-CONCURRENT) ``CREATE INDEX``
#: holds a SHARE lock for a full heap scan and blocks production writes for its
#: duration. Value is the evidence — a table earns a place here by measurement,
#: not by suspicion.
#:
#: Exempt when the SAME migration creates the table (migration 039 creates
#: alpha_event_ledger and indexes it four lines later): a table that does not
#: exist yet has no concurrent writers to block, and CONCURRENTLY there would be
#: strictly slower for no benefit. The exemption is mechanical — derived from the
#: file's own CREATE TABLE — rather than a prose waiver, so it cannot rot.
CONCURRENT_INDEX_TABLES: dict[str, str] = {
    "alpha_event_ledger": (
        "written on the live settle path; 1,011,110 rows measured on gmk "
        "2026-07-31 (migration 060), crypto partition ~1.8M since"
    ),
}

#: ``CREATE [UNIQUE] INDEX [CONCURRENTLY] [IF NOT EXISTS] [<name>] ON [ONLY] <table>``
#:
#: The index NAME is optional in this pattern even though SQL requires it, because
#: the scanner routinely sees it MISSING: migrations 060 and 066 both build the
#: statement as an f-string (``CREATE INDEX ... {_INDEX} ... ON <table>``) and
#: constant resolution keeps only the literal parts, dropping the placeholder.
#: Requiring ``\S+`` there made this rule silently no-op on the exact two
#: migrations it exists for — caught by mutation-testing it, not by reading it.
_CREATE_INDEX_RE = re.compile(
    r"\bcreate\s+(?:unique\s+)?index\s+(?P<conc>concurrently\s+)?"
    r"(?:if\s+not\s+exists\s+)?(?:\S+\s+)?on\s+(?:only\s+)?(?P<table>[\w.\"]+)",
    re.IGNORECASE,
)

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
            return bool(value == expected)
    return False


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "<sql>"`` assignments, as a name -> string map.

    Migrations routinely hoist a long statement into a module constant and call
    ``op.execute(_CREATE)`` (migrations 060 and 066 both do). Without this, every
    such call reaches the scanner as a bare ``ast.Name``, is skipped as "dynamic",
    and the file passes vacuously — so moving SQL into a constant would silently
    switch the lint off. A check that is bypassed by an ordinary refactor is not a
    check.

    Literal-parts-only for f-strings, matching ``_extract_string_arg``: the
    placeholders are usually the index NAME, never the verb or the table.
    """
    consts: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        value = node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            consts[target.id] = value.value
        elif isinstance(value, ast.JoinedStr):
            parts = [
                piece.value
                for piece in value.values
                if isinstance(piece, ast.Constant) and isinstance(piece.value, str)
            ]
            if parts:
                consts[target.id] = "".join(parts)
    return consts


def _extract_string_arg(call: ast.Call, consts: dict[str, str] | None = None) -> str | None:
    """If ``call``'s first positional arg is a string literal (or
    ``sa.text("...")``/``text("...")`` wrapper around one), return the string.

    Returns None when the arg is dynamic (f-string with non-constant parts,
    variable reference, expression) — in that case we can't statically prove
    destructiveness and conservatively skip rather than false-positive.
    Concatenated literals (``"DROP " "TABLE foo"``) collapse to a single
    str at parse time so they Just Work.

    ``consts`` resolves a module-level constant reference (see
    :func:`_module_string_constants`).
    """
    if not call.args:
        return None
    arg = call.args[0]
    # A module-level constant holding the statement — the 060/066 idiom.
    if isinstance(arg, ast.Name) and consts is not None and arg.id in consts:
        return consts[arg.id]
    # sa.text("...") / text("...") unwrap to the inner str literal
    if isinstance(arg, ast.Call):
        inner_fn = arg.func
        is_text = (isinstance(inner_fn, ast.Name) and inner_fn.id == "text") or (
            isinstance(inner_fn, ast.Attribute) and inner_fn.attr == "text"
        )
        if is_text and arg.args:
            arg = arg.args[0]
    # Plain string literal (Constant in modern Python AST)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    # f-string — best-effort: concatenate FormattedValue placeholders out and
    # scan only the literal portions. Catches `op.execute(f"DROP TABLE {n}")`.
    if isinstance(arg, ast.JoinedStr):
        parts: list[str] = []
        for piece in arg.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                parts.append(piece.value)
            # Skip FormattedValue (the {n}) — we can't see its content.
        return "".join(parts) if parts else None
    return None


def _destructive_sql_match(sql: str) -> str | None:
    """Return the human-readable label of the first destructive SQL keyword
    matched in ``sql`` (case-insensitive), or None if clean.
    """
    # Strip SQL line+block comments so `-- DROP TABLE foo` in a comment
    # doesn't false-positive. Crude but adequate for migration SQL.
    sql_stripped = re.sub(r"--[^\n]*", "", sql)
    sql_stripped = re.sub(r"/\*.*?\*/", "", sql_stripped, flags=re.DOTALL)
    for pattern, label in DESTRUCTIVE_SQL_PATTERNS:
        if re.search(pattern, sql_stripped, flags=re.IGNORECASE):
            return label
    return None


_CREATE_TABLE_RE = re.compile(
    r"\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?(?P<table>[\w.\"]+)", re.IGNORECASE
)


def _tables_created_in(tree: ast.Module, source: str) -> set[str]:
    """Tables this migration itself creates — via ``op.create_table("x")`` or SQL.

    Used to exempt the index builds that immediately follow, which have no
    concurrent writers to block.
    """
    created: set[str] = set()
    for match in _CREATE_TABLE_RE.finditer(source):
        created.add(match.group("table").strip('"').split(".")[-1].strip('"'))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "create_table"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            created.add(node.args[0].value)
    return created


def _blocking_index_build(sql: str) -> str | None:
    """Return the hot table this SQL builds a NON-concurrent index on, else None.

    A plain ``CREATE INDEX`` holds a SHARE lock on the table for the entire build
    — reads continue, every INSERT/UPDATE blocks. On a table written by a live
    trading path that is an outage for the length of a full heap scan, and a
    PARTIAL index does not shorten it: the predicate has to be evaluated per row.
    ``CONCURRENTLY`` takes only SHARE UPDATE EXCLUSIVE and does not block DML.
    """
    normalized = " ".join(re.sub(r"--[^\n]*", "", sql).split())
    for match in _CREATE_INDEX_RE.finditer(normalized):
        if match.group("conc"):
            continue
        table = match.group("table").strip('"').split(".")[-1].strip('"')
        if table in CONCURRENT_INDEX_TABLES:
            return table
    return None


def _enclosing_func_name(node: ast.AST, func_map: dict[int, str]) -> str | None:
    """Look up the enclosing function name from the precomputed ``func_map``
    (line → function name). Returns None when ``node`` is at module level.
    """
    # ast.AST is the base class; ast.Call (the only caller) carries lineno
    # via _attributes, but mypy doesn't see it on the base. Cast through int.
    lineno: int = getattr(node, "lineno", 0)
    return func_map.get(lineno)


def _build_func_map(tree: ast.Module) -> dict[int, str]:
    """Map every line inside a top-level function body to that function's
    name. Used to scope destructive-op flagging to ``upgrade()`` only —
    ``downgrade()`` is destructive by design and gets a pass.
    """
    out: dict[int, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            end = node.end_lineno or node.lineno
            for ln in range(node.lineno, end + 1):
                out[ln] = node.name
    return out


def scan_file(path: Path) -> list[str]:
    """Return human-readable findings for the file.

    Two passes:
      1. ``op.<destructive_call>(...)`` AST forms (drop_table, drop_column,
         drop_index, drop_constraint, alter_column(nullable=False)).
      2. ``op.execute("...DROP...")`` / ``op.execute(sa.text("...DROP..."))``
         string-SQL forms — scanned for destructive keywords.

    Both pass-throughs only fire inside ``upgrade()`` function bodies.
    ``downgrade()`` is destructive by design (revert path) and is exempt.
    Top-level / non-function code falls through to the pre-A12 strictness.
    """
    source = path.read_text()
    source_lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return [f"{path.name}:{exc.lineno}: SyntaxError — cannot parse"]

    func_map = _build_func_map(tree)
    consts = _module_string_constants(tree)
    self_created = _tables_created_in(tree, source)
    findings: list[str] = []

    # CONCURRENTLY cannot run inside a transaction block and alembic wraps every
    # migration in one, so a CONCURRENTLY statement without an autocommit block is
    # not a slow migration — it is one that aborts on contact with Postgres. Cheap
    # file-level check, because getting this wrong is the obvious way to comply
    # with the rule below and still break the deploy.
    if re.search(r"\b(create|drop)\s+index\s+concurrently\b", source, re.IGNORECASE):
        if "autocommit_block" not in source:
            findings.append(
                f"{path.name}: uses CREATE/DROP INDEX CONCURRENTLY without "
                "`with op.get_context().autocommit_block():` — CONCURRENTLY cannot "
                "run inside a transaction block and alembic opens one. See "
                "migration 060 for the pattern."
            )

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        # Must be `op.<something>(...)` — only match attribute access on
        # a Name=='op'.
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if not isinstance(func.value, ast.Name) or func.value.id != "op":
            continue

        # Scope filter: only flag inside `upgrade()` bodies. `downgrade()`
        # DROPs are part of the revert contract. Module-level destructive
        # ops (rare) still flag — they execute on every upgrade.
        enclosing = _enclosing_func_name(node, func_map)
        if enclosing == "downgrade":
            continue

        call_name = func.attr

        # Pass 1: typed destructive op (op.drop_table, etc.)
        if call_name in DESTRUCTIVE_CALLS:
            kwarg_filter = DESTRUCTIVE_CALLS[call_name]
            if kwarg_filter is not None and not _kwarg_matches(node, *kwarg_filter):
                continue
            comments = _comment_lines_above(source_lines, node.lineno, SAFETY_LOOKBACK)
            if not any(SAFETY_TOKEN in line for line in comments):
                findings.append(
                    f"{path.name}:{node.lineno}: op.{call_name}(...) lacks a "
                    f"`# SAFETY: ...` justification within the previous "
                    f"{SAFETY_LOOKBACK} lines"
                )
            continue

        # Pass 3: op.create_index(...) on a hot table without
        # postgresql_concurrently=True. The typed-call twin of pass 2's SQL form.
        if call_name == "create_index":
            table = None
            if len(node.args) >= 2:
                candidate = node.args[1]
                if isinstance(candidate, ast.Constant) and isinstance(candidate.value, str):
                    table = candidate.value
            for kw in node.keywords:
                if kw.arg == "table_name" and isinstance(kw.value, ast.Constant):
                    table = kw.value.value
            if table in self_created:
                continue
            if table in CONCURRENT_INDEX_TABLES and not _kwarg_matches(
                node, "postgresql_concurrently", True
            ):
                comments = _comment_lines_above(source_lines, node.lineno, SAFETY_LOOKBACK)
                if not any(SAFETY_TOKEN in line for line in comments):
                    findings.append(
                        f"{path.name}:{node.lineno}: op.create_index(...) on "
                        f"`{table}` without postgresql_concurrently=True — "
                        f"{CONCURRENT_INDEX_TABLES[table]}. A plain build holds a "
                        f"SHARE lock for a full heap scan and blocks every write "
                        f"for its duration."
                    )
            continue

        # Pass 2: op.execute("...DROP...") string SQL (F5 v1.0 GA)
        if call_name == "execute":
            sql = _extract_string_arg(node, consts)
            if sql is None:
                continue

            # Availability, not destructiveness: a plain CREATE INDEX on a table
            # a live path writes blocks that path for the length of the build.
            hot_table = _blocking_index_build(sql)
            if hot_table is not None and hot_table in self_created:
                hot_table = None
            if hot_table is not None:
                comments = _comment_lines_above(source_lines, node.lineno, SAFETY_LOOKBACK)
                if not any(SAFETY_TOKEN in line for line in comments):
                    findings.append(
                        f"{path.name}:{node.lineno}: CREATE INDEX on `{hot_table}` "
                        f"is not CONCURRENTLY — {CONCURRENT_INDEX_TABLES[hot_table]}. "
                        f"A plain build holds a SHARE lock for a full heap scan and "
                        f"blocks every write for its duration (a PARTIAL index does "
                        f"not shorten it). See migration 060 for the pattern."
                    )

            label = _destructive_sql_match(sql)
            if label is None:
                continue
            comments = _comment_lines_above(source_lines, node.lineno, SAFETY_LOOKBACK)
            if not any(SAFETY_TOKEN in line for line in comments):
                findings.append(
                    f"{path.name}:{node.lineno}: op.execute(...) contains "
                    f"{label} but lacks a `# SAFETY: ...` justification "
                    f"within the previous {SAFETY_LOOKBACK} lines"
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
        return [f"`alembic heads` exited {result.returncode}; stderr:\n{result.stderr}"]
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
