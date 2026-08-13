"""Rotate the append-only JSONL ledgers per their declared policies.

Oneshot driver for :mod:`sibyl.monitoring.jsonl_rotation` — the file list and
per-file retention live IN CODE (``POLICIES``), never hand-typed on prod. Run
daily by ``sibyl-jsonl-rotate.timer``; safe to re-run (a pass with nothing to
archive is a no-op).

Usage:

    uv run python scripts/rotate_jsonl.py [--root DIR] [--only NAME ...] [--dry-run]

Exit codes: 0 = every file rotated or cleanly skipped; 1 = at least one file
FAILED (its raw file is untouched — the rotation is fail-closed).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from sibyl.monitoring.jsonl_rotation import POLICIES, rotate_all


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        default=".",
        help="Repo root the data/ paths resolve against (default: cwd).",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        metavar="NAME",
        choices=[p.name for p in POLICIES],
        help="Rotate only this policy (repeatable). Default: all declared files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be kept/archived without writing anything.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    policies = POLICIES
    if args.only:
        policies = tuple(p for p in POLICIES if p.name in set(args.only))

    results = rotate_all(root=Path(args.root), policies=policies, dry_run=args.dry_run)
    failed = 0
    for result in results:
        print(json.dumps(result.to_dict()))
        if result.reason.startswith("FAILED"):
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
