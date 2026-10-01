"""ci.yml's non-domains parts run EVERY non-domains unit test file exactly once.

ci.yml splits the old `test (non-domains, tests/unit --ignore=tests/unit/domains)` job into
`scripts/ci_test_shard.py`'s parts (2026-10-01; 1601 s as one job at run 36823560439). The
guard that matters most: the parts are pairwise disjoint and their union is exactly the
file set pytest collects for `tests/unit --ignore=tests/unit/domains`, so no test can drop
out of CI. That file set is generated here by pytest's own rules, and every assumption the
script makes about those rules is pinned.
"""

from __future__ import annotations

import ast
import fnmatch
import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
CI_YML = REPO / ".github" / "workflows" / "ci.yml"


def _load():
    spec = importlib.util.spec_from_file_location(
        "ci_test_shard", REPO / "scripts" / "ci_test_shard.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


SH = _load()


def _job() -> dict:
    return yaml.safe_load(CI_YML.read_text())["jobs"]["test"]


def _pytest_files() -> set[str]:
    """`pytest tests/unit --ignore=tests/unit/domains`'s files, by an independent walk:
    every `test_*.py` / `*_test.py` under tests/unit outside the domains subtree. (No
    directory under tests/unit is one pytest skips, which the next test pins.)"""
    root = REPO / "tests" / "unit"
    return {
        p.relative_to(REPO).as_posix()
        for pat in ("test_*.py", "*_test.py")
        for p in root.rglob(pat)
        if not p.relative_to(REPO).is_relative_to("tests/unit/domains")
    }


# ── the guard ────────────────────────────────────────────────────────────────────────


def test_the_parts_are_disjoint_and_their_union_is_every_non_domains_test_file():
    parts = [SH.shard_files(k) for k in range(1, SH.SHARDS + 1)]
    seen = [f for part in parts for f in part]
    assert len(seen) == len(set(seen)), "a file runs in two parts"
    assert set(seen) == _pytest_files(), "a file runs in no part, or a part runs a non-test"
    assert all(parts), "an empty part"
    assert not any(f.startswith("tests/unit/domains/") for f in seen)


def test_the_universe_is_pytests_by_this_repos_config():
    """The script's file rules are pytest's defaults, and nothing in this repo changes
    them. If a conftest or the ini starts filtering collection, this fails and the script
    must learn the rule."""
    ini = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert "python_files" not in ini and "norecursedirs" not in ini, "teach ci_test_shard.py"
    assert SH.PYTHON_FILES == ("test_*.py", "*_test.py")
    assert SH.IGNORED == ("tests/unit/domains",)
    for conftest in (REPO / "tests").rglob("conftest.py"):
        tree = ast.parse(conftest.read_text())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
            f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
        }
        assert not names & {"collect_ignore", "collect_ignore_glob", "pytest_ignore_collect"}, (
            f"{conftest} filters collection: teach ci_test_shard.py"
        )
    # No directory under tests/unit is one pytest refuses to recurse into.
    for d in (REPO / "tests" / "unit").rglob("*"):
        if d.is_dir() and d.name != "__pycache__":
            assert not any(fnmatch.fnmatch(d.name, p) for p in SH.NORECURSEDIRS), d
    assert set(SH.universe()) == _pytest_files()


def test_the_shard_script_says_ok():
    assert SH.main(["--check"]) == 0


# ── the matrix and the step ──────────────────────────────────────────────────────────


def test_the_matrix_lists_parts_one_to_shards_and_keeps_domains():
    include = _job()["strategy"]["matrix"]["include"]
    parts = sorted(e["part"] for e in include if "part" in e)
    assert parts == list(range(1, SH.SHARDS + 1))
    assert {"shard": "domains", "paths": "tests/unit/domains"} in include
    assert not any("non-domains" == e.get("shard") for e in include), "the old job is gone"
    for e in include:
        if "part" in e:
            assert e == {"shard": f"non-domains-{e['part']}", "part": e["part"]}


def test_every_shard_keeps_todays_flags():
    """The xdist/marker flags and the serial pass are the job's, unchanged, for every shard."""
    step = next(s for s in _job()["steps"] if str(s.get("name", "")).startswith("pytest ("))
    run = step["run"]
    assert 'python3 scripts/ci_test_shard.py --part "${{ matrix.part }}"' in run
    assert (
        "uv run pytest \"${targets[@]}\" -q -n 2 -p no:randomly -m 'not integration and not serial'"
        in run
    )
    assert (
        "uv run pytest \"${targets[@]}\" -q -n 0 -p no:randomly -m 'not integration and serial'"
        in run
    )
    assert 'test "$?" = 5' in run


def test_the_required_check_names_are_the_matrix_job_names():
    """GitHub names a matrix job `test (<the entry's values, in order>)`; branch protection
    requires those names (scripts/check_required_check_triggers.py mirrors them)."""
    sys.path.insert(0, str(REPO / "scripts"))
    import check_required_check_triggers as rc

    names = {
        "test (" + ", ".join(str(v) for v in e.values()) + ")"
        for e in _job()["strategy"]["matrix"]["include"]
    }
    assert names == {c for c in rc.REQUIRED_CHECK_WORKFLOWS["ci.yml"] if c.startswith("test (")}


def test_the_coverage_lint_passes_and_fails_on_a_missing_part(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO / "scripts"))
    import check_shard_coverage as cov

    assert cov.main() == 0
    broken = CI_YML.read_text().replace(
        "          - shard: non-domains-3\n            part: 3\n", ""
    )
    assert broken != CI_YML.read_text()
    path = tmp_path / "ci.yml"
    path.write_text(broken)
    monkeypatch.setattr(cov, "CI_YML", path)
    assert cov.main() == 1


# ── the partition itself ─────────────────────────────────────────────────────────────


def test_the_partition_is_deterministic_and_order_independent():
    files = [f"t/test_{i}.py" for i in range(40)]
    weights = {f: float((i * 7) % 13 + 1) for i, f in enumerate(files)}
    a = SH.partition(files, weights, 3)
    assert a == SH.partition(list(reversed(files)), weights, 3)
    assert a == SH.partition(files, dict(reversed(list(weights.items()))), 3)


def test_the_greedy_bound_holds_on_the_real_map():
    """LPT: no part exceeds the lightest by more than the heaviest single file."""
    weights = SH.load_weights()
    fallback = sorted(weights.values())[len(weights) // 2]
    loads = [
        sum(weights.get(f, fallback) for f in SH.shard_files(k)) for k in range(1, SH.SHARDS + 1)
    ]
    assert max(loads) - min(loads) <= max(weights.values())


def test_a_file_missing_from_the_map_still_runs_once():
    files = ["t/test_a.py", "t/test_b.py", "t/test_new.py"]
    bins = SH.partition(files, {"t/test_a.py": 5.0, "t/test_b.py": 1.0}, 2)
    assert sorted(f for b in bins for f in b) == files


@pytest.mark.parametrize("part", [0, SH.SHARDS + 1])
def test_a_part_out_of_range_is_refused(part):
    with pytest.raises(SystemExit):
        SH.shard_files(part)


def test_build_map_costs_a_file_its_nonserial_share_plus_its_serial_time():
    nonserial = (
        "4.00s call     tests/unit/a/test_x.py::test_one\n"
        "0.50s setup    tests/unit/a/test_x.py::test_one\n"
        "2.00s call     tests/unit/b/test_y.py::TestY::test_two[p1]\n"
        "noise line\n"
    )
    serial = "3.00s call     tests/unit/a/test_x.py::test_serial\n"
    assert SH.build_map(nonserial, serial) == {
        "tests/unit/a/test_x.py": 4.5 / SH.XDIST_WORKERS + 3.0,
        "tests/unit/b/test_y.py": 2.0 / SH.XDIST_WORKERS,
    }
