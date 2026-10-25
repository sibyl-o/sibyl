#!/usr/bin/env python3
"""Partition the non-domains unit-test FILES into ``SHARDS`` CI shards, balanced by duration.

**Why.** ci.yml's ``test`` job ran ``tests/unit --ignore=tests/unit/domains`` as ONE matrix
entry. At run 36823560439 it took 1601 s (about 29.4k tests), while every other job took
10 min or less. The self-hosted runners then sat idle while that one job finished.

**The universe** is every file ``pytest tests/unit --ignore=tests/unit/domains`` would
collect, by pytest's own rules as this repo configures them:
- a file under ``tests/unit`` whose name matches ``python_files`` (pytest's default
  ``test_*.py`` / ``*_test.py``; pyproject sets none);
- not under the ignored ``tests/unit/domains``;
- not under a directory pytest does not recurse into (the default ``norecursedirs``;
  pyproject sets none).

No conftest under ``tests`` defines ``collect_ignore`` or ``pytest_ignore_collect``.
``tests/unit/ci/test_ci_test_shard.py`` pins every assumption in this paragraph, so a new
one fails that test instead of silently changing what the shards run.

**The weights** come from ``scripts/ci_shard_durations.json``: file → the seconds the file
costs ONE shard. That is its non-serial test time divided by the job's 2 xdist workers,
plus its serial test time, which the job runs on one worker. ``--build-map`` rebuilds the
map from two ``--durations=0`` logs. A file missing from the map, such as a new test file,
weighs the map's median.

Measure on the runners, not on a Mac: per-test cost on gmk does not track a Mac's (on
2026-10-24 a Mac-built map ranked the parts in the wrong order). ci.yml does not print
durations, so the 2026-10-24 map came from one ``workflow_dispatch`` run of a branch whose
two test passes carried ``--durations=0 --durations-min=0``. Each part's job log holds the
non-serial pass, its summary line, then the serial pass: split there, concatenate the
parts, and feed the two logs to ``--build-map``.

**The partition** is a deterministic greedy (LPT) bin-pack: files by descending weight,
then by path; each to the currently lightest shard, ties to the lowest index. Every file
lands in exactly one shard, by construction, and ``--check`` asserts it.

Usage:
  ci_test_shard.py --part K                     the files of shard K (1..SHARDS), one per line
  ci_test_shard.py --check                      every file in exactly one shard (exit 1 if not)
  ci_test_shard.py --plan                       each shard's file count and estimated seconds
  ci_test_shard.py --build-map NONSERIAL SERIAL rewrite the map from two --durations=0 logs

Stdlib only: ``scripts/check_shard_coverage.py`` imports it in the ``workflow-lint`` job,
which has nothing but PyYAML installed.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import statistics
import sys
from collections.abc import Iterable
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: How many shards the ``test`` job's non-domains entries form. ci.yml's matrix must list
#: parts 1..SHARDS exactly; ``scripts/check_shard_coverage.py`` asserts it.
SHARDS = 3
ROOT = "tests/unit"
IGNORED = ("tests/unit/domains",)
#: pytest's defaults (pyproject sets neither ``python_files`` nor ``norecursedirs``).
PYTHON_FILES = ("test_*.py", "*_test.py")
NORECURSEDIRS = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")
#: The job's xdist workers for the non-serial pass (``-n 2`` in ci.yml).
XDIST_WORKERS = 2
DURATIONS = REPO / "scripts" / "ci_shard_durations.json"


def universe(repo: Path = REPO) -> list[str]:
    """Every file ``pytest tests/unit --ignore=tests/unit/domains`` collects, repo-relative,
    sorted."""
    root = repo / ROOT
    out: list[str] = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(repo)
        if not any(fnmatch.fnmatch(path.name, pat) for pat in PYTHON_FILES):
            continue
        if any(rel.is_relative_to(ig) for ig in IGNORED):
            continue
        dirs = rel.parent.relative_to(ROOT).parts
        if any(fnmatch.fnmatch(d, pat) for d in dirs for pat in NORECURSEDIRS):
            continue
        out.append(rel.as_posix())
    return sorted(out)


def load_weights(path: Path = DURATIONS) -> dict[str, float]:
    data = json.loads(path.read_text())
    return {str(k): float(v) for k, v in data["seconds_per_shard"].items()}


def partition(
    files: Iterable[str], weights: dict[str, float], shards: int = SHARDS
) -> list[list[str]]:
    """Deterministic greedy bin-pack: heaviest file first (ties by path) into the lightest
    shard (ties to the lowest index). Returns ``shards`` sorted file lists."""
    files = sorted(set(files))
    fallback = statistics.median(weights.values()) if weights else 1.0
    load = [0.0] * shards
    bins: list[list[str]] = [[] for _ in range(shards)]
    for f in sorted(files, key=lambda f: (-weights.get(f, fallback), f)):
        k = min(range(shards), key=lambda i: (load[i], i))
        bins[k].append(f)
        load[k] += weights.get(f, fallback)
    return [sorted(b) for b in bins]


def shard_files(part: int, repo: Path = REPO, shards: int = SHARDS) -> list[str]:
    if not 1 <= part <= shards:
        raise SystemExit(f"ci_test_shard: --part must be 1..{shards}, got {part}")
    weights = load_weights(repo / DURATIONS.relative_to(REPO))
    return partition(universe(repo), weights, shards)[part - 1]


_DURATION_LINE = re.compile(r"^\s*([0-9.]+)s\s+(?:setup|call|teardown)\s+(\S+?\.py)::")


def _seconds_by_file(log: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in log.splitlines():
        m = _DURATION_LINE.match(line)
        if m:
            out[m.group(2)] = out.get(m.group(2), 0.0) + float(m.group(1))
    return out


def build_map(nonserial_log: str, serial_log: str) -> dict[str, float]:
    """file -> seconds it costs one shard: non-serial / XDIST_WORKERS + serial."""
    nonserial, serial = _seconds_by_file(nonserial_log), _seconds_by_file(serial_log)
    files = set(nonserial) | set(serial)
    return {
        f: round(nonserial.get(f, 0.0) / XDIST_WORKERS + serial.get(f, 0.0), 3)
        for f in sorted(files)
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--part", type=int)
    g.add_argument("--check", action="store_true")
    g.add_argument("--plan", action="store_true")
    g.add_argument("--build-map", nargs=2, metavar=("NONSERIAL_LOG", "SERIAL_LOG"))
    args = ap.parse_args(argv)

    if args.build_map:
        nonserial, serial = (Path(p).read_text() for p in args.build_map)
        seconds = build_map(nonserial, serial)
        DURATIONS.write_text(
            json.dumps(
                {
                    "about": "file -> seconds it costs one CI shard (non-serial / "
                    f"{XDIST_WORKERS} xdist workers + serial); scripts/ci_test_shard.py "
                    "--build-map rewrites it",
                    "seconds_per_shard": seconds,
                },
                indent=1,
                sort_keys=True,
            )
            + "\n"
        )
        print(f"wrote {len(seconds)} files to {DURATIONS.relative_to(REPO)}")
        return 0
    if args.part is not None:
        files = shard_files(args.part)
        if not files:
            raise SystemExit(f"ci_test_shard: shard {args.part} is empty")
        print("\n".join(files))
        return 0
    files = universe()
    weights = load_weights()
    bins = partition(files, weights)
    if args.plan:
        fallback = statistics.median(weights.values())
        for i, b in enumerate(bins, 1):
            est = sum(weights.get(f, fallback) for f in b)
            print(f"shard {i}: {len(b)} files, ~{est:.0f}s")
        return 0
    seen = [f for b in bins for f in b]
    if sorted(seen) != files or len(seen) != len(set(seen)) or not all(bins):
        print("ci_test_shard: the shards do not partition the non-domains unit files")
        return 1
    print(f"ci_test_shard: OK — {len(files)} files in {SHARDS} disjoint, non-empty shards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
