#!/usr/bin/env python3
"""Guard: every unit test file is reachable by some CI test shard.

The ci.yml `test` job runs a matrix of shards, each with a `paths` string fed to
pytest. A hand-maintained explicit path list silently dropped ~524 unit tests
once (dispatch/positions/push/tracking + 12 loose test_*.py) — they ran only in
the non-paging nightly, never as a merge gate (CI audit 2026-06-04). On
free-tier GitHub the CI matrix IS the only merge protection, so a coverage hole
lets regressions land on main.

This lint parses the matrix and fails if any `tests/unit/**/test_*.py` is not
collected by at least one shard, so the gate can't silently shrink again.
- It understands plain dir/file tokens and `--ignore=<path>` exclusions in a
  shard's `paths`.
- It understands a `part: K` shard, which runs the files `scripts/ci_test_shard.py
  --part K` lists (2026-10-01).
- The matrix must list parts 1..SHARDS exactly, or a part would run nowhere.

Run: python scripts/check_shard_coverage.py   (exit 0 = all covered, 1 = gap)
Wired into the ci.yml `workflow-lint` job.
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
TEST_ROOT = REPO / "tests" / "unit"


def _include(ci_yml: Path) -> list[dict]:
    data = yaml.safe_load(ci_yml.read_text())
    job = (data.get("jobs") or {}).get("test") or {}
    include = (((job.get("strategy") or {}).get("matrix") or {}).get("include")) or []
    return [e for e in include if isinstance(e, dict)]


def _shard_paths(ci_yml: Path) -> list[str]:
    """The `paths` string of each entry in the test job's matrix.include."""
    out = [str(e["paths"]) for e in _include(ci_yml) if e.get("paths")]
    if not out:
        raise SystemExit("check_shard_coverage: could not find jobs.test matrix include[].paths")
    return out


def _shard_parts(ci_yml: Path) -> list[int]:
    """The `part` of each entry that runs a scripts/ci_test_shard.py part."""
    return sorted(int(e["part"]) for e in _include(ci_yml) if e.get("part") is not None)


def _part_files() -> set[str]:
    """Every file some ci_test_shard.py part runs (repo-relative). The parts are disjoint
    and their union is the non-domains file set by construction; `--check` and
    tests/unit/ci/test_ci_test_shard.py assert it. Stdlib only, as this job has PyYAML and
    nothing else."""
    sys.path.insert(0, str(REPO / "scripts"))
    import ci_test_shard

    return {f for k in range(1, ci_test_shard.SHARDS + 1) for f in ci_test_shard.shard_files(k)}


def _covers(paths_str: str, test_file: Path) -> bool:
    """Would `pytest <paths_str>` collect ``test_file``? Tokens are include
    paths; ``--ignore=<p>`` tokens exclude a subtree. A file is covered iff it is
    under an include path and under no ignore path."""
    rel = test_file.relative_to(REPO)
    includes: list[Path] = []
    ignores: list[Path] = []
    for tok in paths_str.split():
        if tok.startswith("--ignore="):
            ignores.append(Path(tok[len("--ignore=") :]))
        elif tok.startswith("-"):
            continue  # other pytest flags don't affect collection scope
        else:
            includes.append(Path(tok))

    def _under(child: Path, parent: Path) -> bool:
        return child == parent or parent in child.parents

    if not any(_under(rel, inc) for inc in includes):
        return False
    return not any(_under(rel, ig) for ig in ignores)


def main() -> int:
    shard_paths = _shard_paths(CI_YML)
    parts = _shard_parts(CI_YML)
    part_files: set[str] = set()
    if parts:
        sys.path.insert(0, str(REPO / "scripts"))
        import ci_test_shard

        want = list(range(1, ci_test_shard.SHARDS + 1))
        if parts != want:
            print(
                f"check_shard_coverage: FAIL — the matrix lists parts {parts}, but "
                f"scripts/ci_test_shard.py splits into {want}: a part would run nowhere"
            )
            return 1
        part_files = _part_files()
    test_files = sorted(TEST_ROOT.rglob("test_*.py"))
    uncovered = [
        f.relative_to(REPO)
        for f in test_files
        if not any(_covers(p, f) for p in shard_paths)
        and f.relative_to(REPO).as_posix() not in part_files
    ]
    if uncovered:
        print("check_shard_coverage: FAIL — these unit test files gate NO merge:")
        for f in uncovered:
            print(f"  {f}")
        print(
            f"\n{len(uncovered)} file(s) unreachable by the ci.yml test matrix. The domains "
            "shard runs `tests/unit/domains`, and the non-domains parts run every file "
            "scripts/ci_test_shard.py lists for `tests/unit --ignore=tests/unit/domains`, so "
            "a gap means a shard or that script's file rules narrowed it."
        )
        return 1
    print(f"check_shard_coverage: OK — all {len(test_files)} unit test files are gated.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
