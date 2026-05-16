#!/usr/bin/env python3
"""Sync CLAUDE.md's Stats section with reality (Phase B #12, audit T2).

The 2026-05-15 pipeline audit's T2 finding documented stat drift between
``CLAUDE.md`` and the actual repo state (93 vs 98 registry entries when
the audit was written; 934 vs 941 Python files now). PR #101 fixed the
one-shot drift; this script makes it self-healing.

Usage::

    uv run python scripts/sync_stats.py          # dry-run: print diff, exit 0
    uv run python scripts/sync_stats.py --check  # exit 1 if drift detected (CI/hook)
    uv run python scripts/sync_stats.py --apply  # rewrite CLAUDE.md in place
    uv run python scripts/sync_stats.py --json   # machine-readable stats dump

The set of tracked stats is intentionally narrow — only fields with
well-defined sources of truth that don't need pytest collection or
network access:

  * Python source file count under ``src/``
  * OCaml lib+test ``.ml`` count under ``ocaml/``
  * systemd unit counts (system + user scope)
  * alembic migration count
  * model registry shape (total + per-status)
  * research registry item count

Test-suite counts are deliberately excluded — they require pytest
collection (slow + flaky) and the line shape varies across CLAUDE.md
revisions. Operator can update those by hand on /sync.

Stop-hook integration::

    {"hooks": {"Stop": [{"hooks": [{"type": "command",
      "command": "uv run python scripts/sync_stats.py --check"}]}]}}

Exit codes:
  0 — no drift (or dry-run completed)
  1 — drift detected (--check mode only)
  2 — usage error / unreadable CLAUDE.md
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── Compute current values ──────────────────────────────────────────


def count_python_files() -> int:
    """Python files under src/ (excludes __pycache__, tests/, scripts/)."""
    return sum(1 for p in (REPO_ROOT / "src").rglob("*.py") if "__pycache__" not in p.parts)


def count_ocaml_files() -> int:
    """OCaml .ml files under ocaml/lib/ + ocaml/test/."""
    ocaml = REPO_ROOT / "ocaml"
    n = 0
    for sub in ("lib", "test"):
        d = ocaml / sub
        if d.is_dir():
            n += sum(1 for _ in d.rglob("*.ml"))
    return n


def count_systemd_units(scope: str) -> int:
    """Count .service + .timer in deploy/systemd[-user]/."""
    name = "systemd" if scope == "system" else "systemd-user"
    d = REPO_ROOT / "deploy" / name
    if not d.is_dir():
        return 0
    return sum(1 for p in d.iterdir() if p.suffix in (".service", ".timer"))


def count_alembic_migrations() -> int:
    d = REPO_ROOT / "migrations" / "versions"
    if not d.is_dir():
        return 0
    return sum(1 for p in d.glob("*.py") if not p.name.startswith("__"))


def model_registry_shape() -> dict[str, int]:
    """Return {total, production, shadow_production, candidate, experimental, deprecated}."""
    path = REPO_ROOT / "models" / "registry.json"
    if not path.is_file():
        return {"total": 0}
    data = json.loads(path.read_text())
    counts: Counter[str] = Counter(v.get("status", "unknown") for v in data.values())
    out = {"total": len(data)}
    for k in (
        "production",
        "shadow_production",
        "candidate",
        "experimental",
        "deprecated",
    ):
        out[k] = counts.get(k, 0)
    return out


def research_registry_count() -> int:
    """Sum item counts across research/categories/*.json."""
    cat_dir = REPO_ROOT / "research" / "categories"
    if not cat_dir.is_dir():
        return 0
    n = 0
    for p in cat_dir.glob("*.json"):
        try:
            data = json.loads(p.read_text())
            n += len(data) if isinstance(data, dict) else 0
        except (OSError, json.JSONDecodeError):
            continue
    return n


def compute_stats() -> dict[str, object]:
    """Compute the canonical stats dict."""
    return {
        "python_src_files": count_python_files(),
        "ocaml_files": count_ocaml_files(),
        "systemd_system_units": count_systemd_units("system"),
        "systemd_user_units": count_systemd_units("user"),
        "alembic_migrations": count_alembic_migrations(),
        "model_registry": model_registry_shape(),
        "research_items": research_registry_count(),
    }


# ── CLAUDE.md surgery ───────────────────────────────────────────────

# Each entry: (regex pattern, lambda(stats) -> replacement string).
# The regex must capture-only what changes; the lambda produces the
# canonical replacement. Patterns are intentionally narrow to avoid
# matching unrelated occurrences elsewhere in the doc.

_PATTERNS: list[tuple[str, str]] = [
    # "Use Serena's symbolic tools ... for navigating the 934-file codebase ..."
    (
        r"(navigating the )\d+(-file codebase)",
        "PY_FILES",
    ),
    # "- 934 Python source files + 39 R + 7 SQL + 6 Stan + 199 OCaml (lib+test)
    #  + 292 deploy units (215 in `deploy/systemd/` + 77 in `deploy/systemd-user/`),
    #  ..., 19 alembic migrations"
    (
        r"(- )\d+( Python source files)",
        "PY_FILES",
    ),
    (
        r"(\+ )\d+( OCaml \(lib\+test\))",
        "OCAML_FILES",
    ),
    (
        r"(\+ )\d+( deploy units \()\d+( in `deploy/systemd/` \+ )"
        r"\d+( in `deploy/systemd-user/`\))",
        "DEPLOY_UNITS",
    ),
    (
        r"(, )\d+( alembic migrations)",
        "MIGRATIONS",
    ),
    # "98 total registry: 6 prod / 1 shadow / 4 candidate / 37 experimental / 50 deprecated"
    (
        r"\d+( total registry: )\d+( prod / )\d+( shadow / )\d+"
        r"( candidate / )\d+( experimental / )\d+( deprecated)",
        "REGISTRY",
    ),
    # "Research registry: 407 items across 22 categories"
    (
        r"(Research registry: )\d+( items)",
        "RESEARCH",
    ),
    # "Production infra (gmk): 290 deploy units in repo (215 system-scope + 75 user-scope)"
    (
        r"(\(gmk\): )\d+( deploy units in repo \()\d+( system-scope \+ )\d+( user-scope\))",
        "DEPLOY_REPO",
    ),
]


def _apply_replacement(text: str, key: str, stats: dict[str, object]) -> str:
    """Run the keyed substitution against `text`."""
    if key == "PY_FILES":
        # Matches both "navigating the N-file" and "- N Python source files"
        text = re.sub(
            r"(navigating the )\d+(-file codebase)",
            lambda m: f"{m.group(1)}{stats['python_src_files']}{m.group(2)}",
            text,
        )
        text = re.sub(
            r"(- )\d+( Python source files)",
            lambda m: f"{m.group(1)}{stats['python_src_files']}{m.group(2)}",
            text,
        )
    elif key == "OCAML_FILES":
        text = re.sub(
            r"(\+ )\d+( OCaml \(lib\+test\))",
            lambda m: f"{m.group(1)}{stats['ocaml_files']}{m.group(2)}",
            text,
        )
    elif key == "DEPLOY_UNITS":
        total = stats["systemd_system_units"] + stats["systemd_user_units"]
        text = re.sub(
            r"(\+ )\d+( deploy units \()\d+( in `deploy/systemd/` \+ )"
            r"\d+( in `deploy/systemd-user/`\))",
            lambda m: (
                f"{m.group(1)}{total}{m.group(2)}"
                f"{stats['systemd_system_units']}{m.group(3)}"
                f"{stats['systemd_user_units']}{m.group(4)}"
            ),
            text,
        )
    elif key == "DEPLOY_REPO":
        total = stats["systemd_system_units"] + stats["systemd_user_units"]
        text = re.sub(
            r"(\(gmk\): )\d+( deploy units in repo \()\d+( system-scope \+ )\d+( user-scope\))",
            lambda m: (
                f"{m.group(1)}{total}{m.group(2)}"
                f"{stats['systemd_system_units']}{m.group(3)}"
                f"{stats['systemd_user_units']}{m.group(4)}"
            ),
            text,
        )
    elif key == "MIGRATIONS":
        text = re.sub(
            r"(, )\d+( alembic migrations)",
            lambda m: f"{m.group(1)}{stats['alembic_migrations']}{m.group(2)}",
            text,
        )
    elif key == "REGISTRY":
        reg = stats["model_registry"]
        text = re.sub(
            r"\d+( total registry: )\d+( prod / )\d+( shadow / )\d+"
            r"( candidate / )\d+( experimental / )\d+( deprecated)",
            lambda m: (
                f"{reg['total']}{m.group(1)}{reg['production']}{m.group(2)}"
                f"{reg['shadow_production']}{m.group(3)}{reg['candidate']}{m.group(4)}"
                f"{reg['experimental']}{m.group(5)}{reg['deprecated']}{m.group(6)}"
            ),
            text,
        )
    elif key == "RESEARCH":
        text = re.sub(
            r"(Research registry: )\d+( items)",
            lambda m: f"{m.group(1)}{stats['research_items']}{m.group(2)}",
            text,
        )
    return text


def rewrite_claude_md(original: str, stats: dict[str, object]) -> str:
    """Return a CLAUDE.md string with all known stat lines updated."""
    out = original
    for _pattern, key in _PATTERNS:
        out = _apply_replacement(out, key, stats)
    return out


# ── CLI ─────────────────────────────────────────────────────────────


def _diff(original: str, updated: str) -> str:
    """Unified diff of CLAUDE.md before/after."""
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile="CLAUDE.md (current)",
            tofile="CLAUDE.md (synced)",
            n=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync CLAUDE.md Stats section with the live repo state.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if drift detected, 0 otherwise. Hook-friendly.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="rewrite CLAUDE.md in place with current stats.",
    )
    mode.add_argument(
        "--json",
        dest="emit_json",
        action="store_true",
        help="emit computed stats as JSON and exit.",
    )
    args = parser.parse_args()

    stats = compute_stats()

    if args.emit_json:
        print(json.dumps(stats, indent=2, default=str))
        sys.exit(0)

    claude_md = REPO_ROOT / "CLAUDE.md"
    if not claude_md.is_file():
        print("ERROR: CLAUDE.md not found", file=sys.stderr)
        sys.exit(2)

    original = claude_md.read_text()
    updated = rewrite_claude_md(original, stats)
    has_drift = original != updated

    if args.check:
        if has_drift:
            print(
                "CLAUDE.md Stats drift detected — run "
                "`uv run python scripts/sync_stats.py --apply` to fix.",
                file=sys.stderr,
            )
            print(_diff(original, updated), file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    if args.apply:
        if has_drift:
            claude_md.write_text(updated)
            print("CLAUDE.md Stats section updated.")
            print(_diff(original, updated))
        else:
            print("CLAUDE.md Stats section already in sync.")
        sys.exit(0)

    # Default: dry-run diff.
    if has_drift:
        print("Drift detected (dry-run, no changes written):")
        print(_diff(original, updated))
    else:
        print("CLAUDE.md Stats section already in sync.")


if __name__ == "__main__":
    main()
