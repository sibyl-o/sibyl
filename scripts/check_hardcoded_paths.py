#!/usr/bin/env python3
"""Flag hardcoded absolute home-directory paths in ``src/sibyl/**``.

The recurring failure mode: a module bakes in an operator-specific absolute
path (``/home/sibyl/sibyl/data/...`` on the gmk production box, or a developer's
``/Users/<name>/...`` Mac checkout) instead of deriving the location from
``REPO_ROOT``, an env var, or ``Path.home()``. These literals work on exactly
one machine and break silently everywhere else — CI runners, a second
production host, a contributor's laptop.

This linter scans the Python source tree for two absolute-path prefixes:

* ``/home/sibyl`` — the gmk production home.
* ``/Users/`` — macOS home roots (any developer name).

Anything else fails CI. The fix is to anchor the path on ``REPO_ROOT``
(``Path(__file__).resolve().parents[N]``), read it from an environment variable
with a relative default, or use ``Path.home()`` / ``tempfile`` as appropriate.

A baseline of already-existing literals is grandfathered so this guard can
land green and only block *new* hardcoded paths. Regenerate it after a cleanup
pass with ``scripts/check_hardcoded_paths.py --write-baseline``.

Exit codes
----------
0  — no new findings.
1  — at least one new hardcoded path literal.
2  — unexpected error (scan root missing).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "sibyl"
BASELINE_PATH = Path(__file__).resolve().parent / "check_hardcoded_paths.baseline.txt"

# The two absolute-path prefixes we forbid. Each capture grabs the contiguous
# path literal so the baseline key is the path text (stable across line shifts),
# not the surrounding code. Trailing delimiters (quotes, whitespace, closing
# brackets, backticks) terminate the match.
PATH_RE = re.compile(r"(?:/home/sibyl|/Users/)[^\s'\"`)\\]*")


def _iter_files() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def _scan_file(path: Path) -> list[tuple[int, str, str]]:
    """Return list of ``(line_no, full_line, path_literal)`` findings."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []

    findings: list[tuple[int, str, str]] = []
    for line_no, line in enumerate(lines, start=1):
        for match in PATH_RE.finditer(line):
            findings.append((line_no, line.rstrip(), match.group(0)))
    return findings


def _finding_key(file: str, literal: str) -> str:
    """Stable key for baseline matching — path + literal text, no line number.

    Line numbers shift as files are edited; the ``(file, literal)`` pair stays
    stable so a re-formatted module doesn't re-flag a grandfathered path. Two
    identical literals in the same file collapse to one baseline entry — if one
    is grandfathered the other is too.
    """
    return f"{file}::{literal}"


def _load_baseline() -> set[str]:
    if not BASELINE_PATH.exists():
        return set()
    out: set[str] = set()
    for raw in BASELINE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.add(line)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit findings as JSON to stdout (one object per finding).",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help=(
            "Overwrite the baseline file with current findings. Use this "
            "after a cleanup pass removes some grandfathered literals."
        ),
    )
    parser.add_argument(
        "--ignore-baseline",
        action="store_true",
        help="Report every literal, even those grandfathered into the baseline.",
    )
    args = parser.parse_args()

    if not SRC_ROOT.exists():
        print(f"error: source root not found at {SRC_ROOT}", file=sys.stderr)
        return 2

    all_findings: list[dict[str, object]] = []
    for path in _iter_files():
        for line_no, line, literal in _scan_file(path):
            all_findings.append(
                {
                    "file": str(path.relative_to(REPO_ROOT)),
                    "line": line_no,
                    "literal": literal,
                    "context": line.strip()[:160],
                }
            )

    if args.write_baseline:
        keys = sorted({_finding_key(str(f["file"]), str(f["literal"])) for f in all_findings})
        header = (
            "# Baseline of grandfathered hardcoded absolute-path literals in\n"
            "# src/sibyl/**. Each entry is a ``/home/sibyl`` or ``/Users/`` path\n"
            "# that predates the AD-17 guard. New literals fail CI; fix them by\n"
            "# anchoring on REPO_ROOT, an env var, or Path.home().\n"
            "# Each entry: ``<repo-relative-path>::<path-literal>``.\n"
            "# Regenerate after a cleanup: scripts/check_hardcoded_paths.py --write-baseline\n"
        )
        BASELINE_PATH.write_text(header + "\n".join(keys) + "\n", encoding="utf-8")
        print(f"check_hardcoded_paths: wrote {len(keys)} baseline entries to {BASELINE_PATH}")
        return 0

    baseline = set() if args.ignore_baseline else _load_baseline()
    new_findings = [
        f for f in all_findings if _finding_key(str(f["file"]), str(f["literal"])) not in baseline
    ]

    if args.json:
        print(json.dumps(new_findings, indent=2))
        return 0 if not new_findings else 1

    if not new_findings:
        msg = (
            f"check_hardcoded_paths: {len(all_findings)} literal(s), "
            f"all grandfathered ({len(baseline)} baseline entries)."
            if baseline
            else "check_hardcoded_paths: 0 findings — no hardcoded absolute paths."
        )
        print(msg)
        return 0

    print(
        f"check_hardcoded_paths: {len(new_findings)} NEW hardcoded absolute path(s) "
        f"in src/sibyl/** ({len(baseline)} grandfathered). Anchor each on REPO_ROOT, "
        "an env var, or Path.home().",
        file=sys.stderr,
    )
    for f in new_findings:
        print(f"  {f['file']}:{f['line']}: {f['literal']}", file=sys.stderr)
        print(f"      {f['context']}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
