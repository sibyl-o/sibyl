#!/usr/bin/env python3
"""Sync the Stats lines in CLAUDE.md + README.md with the live repo state.

The 2026-05-15 pipeline audit's T2 finding documented stat drift between the
docs and the actual repo state; that drift recurred (2026-06-30: 407 vs 423
units, 1080 vs 1123 py files, 37 vs 46 migrations — hand-fixed twice in one
session). This script makes the numbers *generated*; `--check` (`just stats`)
reports the drift, but it is NOT wired into CI or `just pre-push` (checked
2026-09-25) — only an advisory Claude Stop hook (`|| true`) and
scripts/hygiene-sweep.sh run it, so /sync Layer 1 must run it.

Usage::

    uv run python scripts/sync_stats.py          # dry-run: print diff, exit 0
    uv run python scripts/sync_stats.py --check  # exit 1 if drift OR a stat
                                                 #   anchor is missing (CI/hook)
    uv run python scripts/sync_stats.py --apply  # rewrite the docs in place
    uv run python scripts/sync_stats.py --json   # machine-readable stats dump

Tracked stats — only fields with a well-defined source of truth that needs
no pytest collection or network:

  * Python source file count + total LOC under ``src/``
  * OCaml ``.ml`` count under ``ocaml/lib`` + ``ocaml/test`` (with lib/test split)
  * systemd unit counts (system + user scope) and their total
  * alembic migration count
  * R script count repo-wide (r_strategies/ flywheel suite + domain scripts) —
    added 2026-07-22 after the R-strategy wave grew it 50->70 across 3 syncs
    while a pass-through regex silently echoed the stale "50" (see count_r_files)

Deliberately NOT tracked: test-suite counts (need pytest collection — slow +
flaky), SQL/Stan counts (near-static, single-digit, left literal in the doc
patterns), and the model registry (``models/registry.json`` is gitignored +
absent under the PG backend per ADR-011, so it can't be a reliable gate input).

``--check`` fails on TWO conditions, so a doc reformat can't silently disable
the gate:
  1. NUMERIC drift — a tracked number in the doc != the computed value.
  2. MISSING ANCHOR — an expected stat line is no longer present in the
     doc's known format (the failure mode that left the OLD patterns dormant).

Exit codes:
  0 — no drift (or dry-run / --json completed)
  1 — drift detected or a stat anchor missing (--check mode only)
  2 — usage error / unreadable target doc
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── Compute current values ──────────────────────────────────────────


def count_python_files() -> int:
    """Python files under src/ (excludes __pycache__)."""
    return sum(1 for p in (REPO_ROOT / "src").rglob("*.py") if "__pycache__" not in p.parts)


def count_src_loc() -> int:
    """Total physical lines across all src/ Python files."""
    total = 0
    for p in (REPO_ROOT / "src").rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        try:
            with p.open("rb") as fh:
                total += sum(1 for _ in fh)
        except OSError:
            continue
    return total


def count_ocaml_files() -> dict[str, int]:
    """OCaml .ml files: {lib, test, total} under ocaml/lib + ocaml/test."""
    ocaml = REPO_ROOT / "ocaml"
    out = {"lib": 0, "test": 0}
    for sub in ("lib", "test"):
        d = ocaml / sub
        if d.is_dir():
            out[sub] = sum(1 for _ in d.rglob("*.ml"))
    out["total"] = out["lib"] + out["test"]
    return out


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


def count_r_files() -> int:
    """R scripts repo-wide (r_strategies/ flywheel suite + domain bayesian/
    ingestion scripts), excluding .venv/renv/.git — matches /sync Layer 1.

    Asks git rather than walking the tree. ``rglob`` does not read
    ``.gitignore``, so it descended into the gitignored worktrees under
    ``.claude/worktrees/`` — 15 full repo copies — and returned 1360 against a
    true 85, which ``just stats-fix`` would then have written into README as
    fact. A name-based skip set needs a new entry for every future dump
    directory; asking git is correct by construction.

    ``renv/`` stays excluded by pathspec, not by accident: ``renv/activate.R``
    IS tracked, but it is renv's own bootstrap rather than a Sibyl script, and
    the documented Layer-1 command excludes it. Dropping the pathspec silently
    moves the published stat 85 -> 86.
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.R", ":(exclude)renv/"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        # Not a git checkout (sdist / tarball): fall back to the walk, with a
        # skip set wide enough to cover the worktree dump directories.
        skip = {".venv", "renv", ".git", ".claude", "node_modules", "_build"}
        return sum(
            1
            for p in REPO_ROOT.rglob("*.R")
            if not skip & set(p.relative_to(REPO_ROOT).parts)
        )
    return out.count(b"\0")


def compute_stats() -> dict[str, int]:
    """Compute the canonical stats dict (all integers)."""
    ocaml = count_ocaml_files()
    system = count_systemd_units("system")
    user = count_systemd_units("user")
    return {
        "python_src_files": count_python_files(),
        "src_loc": count_src_loc(),
        "src_loc_k": round(count_src_loc() / 1000),
        "ocaml_lib": ocaml["lib"],
        "ocaml_test": ocaml["test"],
        "ocaml_files": ocaml["total"],
        "systemd_system_units": system,
        "systemd_user_units": user,
        "systemd_total": system + user,
        "alembic_migrations": count_alembic_migrations(),
        "r_files": count_r_files(),
    }


# ── Doc surgery ─────────────────────────────────────────────────────
#
# A "rule" is (compiled regex, repl_fn). The regex must match exactly the
# stat-bearing substring in the doc's CURRENT format; repl_fn(match, stats)
# returns the canonical replacement. Each rule is applied to ONE named doc
# (CLAUDE.md uses "N system", README uses "N system-scope" — never cross them).
#
# A rule that matches ZERO times in --check is a FAILURE ("anchor missing"):
# that is how a silent doc-reformat — the bug that left the prior patterns
# dormant against the live CLAUDE.md — surfaces loudly instead of passing.


def _rules_for(rel_path: str) -> list[tuple[re.Pattern[str], object]]:
    if rel_path == "CLAUDE.md":
        return [
            # Stats `deploy/` bullet:  - `deploy/`: 423 systemd units (228 system + 195 user), ...
            (
                re.compile(r"\d+ systemd units \(\d+ system \+ \d+ user\)"),
                lambda m, s: (
                    f"{s['systemd_total']} systemd units "
                    f"({s['systemd_system_units']} system + {s['systemd_user_units']} user)"
                ),
            ),
            # Stats bullet:  ~1123 Python src + 43 R + 7 SQL + 6 Stan + 235 OCaml
            #                + 423 deploy units, ~374K LOC src, 46 alembic migrations
            # R is COMPUTED (count_r_files), not passed through — a prior version
            # captured the old R count via m.group(1) and echoed it back verbatim,
            # so it silently rotted at "50" while the true count grew to 70 across
            # 3 syncs (r_strategies/ wave-1 + review-remediation waves, 2026-07-21;
            # caught + fixed by /sync 2026-07-22). SQL/Stan stay pass-through
            # (no counter below; they change rarely and by hand).
            (
                # R count may carry a descriptive parenthetical (e.g. "84 R
                # (r_strategies/, 37 discoverable + ...)") — tolerate it AND
                # preserve it verbatim on rewrite (group 1), don't drop it.
                re.compile(
                    r"~\d+ Python src \+ \d+ R( \([^)]*\))? \+ (\d+) SQL \+ (\d+) Stan \+ "
                    r"\d+ OCaml \+ \d+ deploy units, ~\d+K LOC src, \d+ alembic migrations"
                ),
                lambda m, s: (
                    f"~{s['python_src_files']} Python src + {s['r_files']} R"
                    f"{m.group(1) or ''} + {m.group(2)} SQL "
                    f"+ {m.group(3)} Stan + {s['ocaml_files']} OCaml + {s['systemd_total']} "
                    f"deploy units, ~{s['src_loc_k']}K LOC src, "
                    f"{s['alembic_migrations']} alembic migrations"
                ),
            ),
        ]
    if rel_path == "README.md":
        return [
            # Deployment prose:  423 systemd units (228 system-scope + 195 user-scope) manage
            (
                re.compile(r"\d+ systemd units \(\d+ system-scope \+ \d+ user-scope\) manage"),
                lambda m, s: (
                    f"{s['systemd_total']} systemd units "
                    f"({s['systemd_system_units']} system-scope + "
                    f"{s['systemd_user_units']} user-scope) manage"
                ),
            ),
            # Stats table:  | Python source | ~1123 files, ~374K LOC |
            (
                re.compile(r"\| Python source \| ~\d+ files, ~\d+K LOC \|"),
                lambda m, s: (
                    f"| Python source | ~{s['python_src_files']} files, ~{s['src_loc_k']}K LOC |"
                ),
            ),
            # Stats table:  | R scripts | 70 files |
            # (previously UNANCHORED — no rule matched this row at all, so it
            # silently rotted at "50 files"; added 2026-07-22.)
            (
                # Tolerate + preserve an optional descriptive parenthetical
                # (see the matching CLAUDE.md rule above for why).
                re.compile(r"\| R scripts \| \d+ files( \([^)]*\))? \|"),
                lambda m, s: f"| R scripts | {s['r_files']} files{m.group(1) or ''} |",
            ),
            # Stats table:  | OCaml source | 235 files (124 lib + 111 test, ~24K + ~25K LOC) |
            (
                re.compile(r"(\| OCaml source \| )\d+( files \()\d+( lib \+ )\d+( test, [^)]*\) \|)"),
                lambda m, s: (
                    f"{m.group(1)}{s['ocaml_files']}{m.group(2)}{s['ocaml_lib']}"
                    f"{m.group(3)}{s['ocaml_test']}{m.group(4)}"
                ),
            ),
            # Stats table:  | Alembic migrations | 46 |
            (
                re.compile(r"\| Alembic migrations \| \d+ \|"),
                lambda m, s: f"| Alembic migrations | {s['alembic_migrations']} |",
            ),
            # Stats table:  | Systemd units | 423 (228 system-scope + 195 user-scope after ...) |
            (
                re.compile(
                    r"(\| Systemd units \| )\d+( \()\d+( system-scope \+ )\d+( user-scope[^)]*\) \|)"
                ),
                lambda m, s: (
                    f"{m.group(1)}{s['systemd_total']}{m.group(2)}{s['systemd_system_units']}"
                    f"{m.group(3)}{s['systemd_user_units']}{m.group(4)}"
                ),
            ),
        ]
    raise ValueError(f"no stat rules for {rel_path}")


def rewrite_doc(rel_path: str, original: str, stats: dict[str, int]) -> tuple[str, list[str]]:
    """Apply all rules for `rel_path`. Returns (updated_text, missing_anchors)."""
    out = original
    missing: list[str] = []
    for pattern, repl in _rules_for(rel_path):
        out, n = pattern.subn(lambda m: repl(m, stats), out)
        if n == 0:
            missing.append(pattern.pattern)
    return out, missing


TARGETS = ("CLAUDE.md", "README.md")


# ── CLI ─────────────────────────────────────────────────────────────


def _diff(rel_path: str, original: str, updated: str) -> str:
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"{rel_path} (current)",
            tofile=f"{rel_path} (synced)",
            n=1,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync CLAUDE.md + README.md Stats with the live repo state.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if drift detected or a stat anchor is missing. Hook/CI-friendly.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="rewrite the target docs in place with current stats.",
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
        print(json.dumps(stats, indent=2))
        sys.exit(0)

    drift = False
    anchor_missing = False
    for rel in TARGETS:
        path = REPO_ROOT / rel
        if not path.is_file():
            print(f"ERROR: {rel} not found", file=sys.stderr)
            sys.exit(2)
        original = path.read_text()
        updated, missing = rewrite_doc(rel, original, stats)

        if missing:
            anchor_missing = True
            print(
                f"{rel}: {len(missing)} stat anchor(s) NOT FOUND — the doc format "
                f"changed; update the rules in scripts/sync_stats.py:",
                file=sys.stderr,
            )
            for pat in missing:
                print(f"    missing: {pat}", file=sys.stderr)

        if original != updated:
            drift = True
            if args.apply:
                path.write_text(updated)
                print(f"{rel}: Stats updated.")
                print(_diff(rel, original, updated))
            else:
                print(f"{rel}: Stats drift detected.", file=sys.stderr)
                print(_diff(rel, original, updated), file=sys.stderr)
        elif args.apply:
            print(f"{rel}: Stats already in sync.")

    if args.check:
        if drift or anchor_missing:
            print(
                "\nStats drift/anchor failure — run "
                "`uv run python scripts/sync_stats.py --apply` (then fix any "
                "missing-anchor rules by hand).",
                file=sys.stderr,
            )
            sys.exit(1)
        sys.exit(0)

    if not args.apply and not args.check:
        # bare invocation = dry-run summary
        if not drift and not anchor_missing:
            print("CLAUDE.md + README.md Stats already in sync.")
    sys.exit(0)


if __name__ == "__main__":
    main()
