"""scripts/hunt/respec.py: one finished cycle's specs re-read under other packets.

The cycle, packet and batch are the library test's (``tests/unit/research/
test_hunt_cycle.py``), loaded by path as ``test_hunt_run_cycle`` does.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load_by_path(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_lib = _load_by_path("hunt_cycle_lib_tests", "tests/unit/research/test_hunt_cycle.py")
cli = _load_by_path("hunt_respec_cli", "scripts/hunt/respec.py")


def test_main_writes_one_result_per_packet_and_prints_each_spec(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    res, _llm, _rt = _lib.run(tmp_path)
    own = tmp_path / "packets" / _lib.WEEK / "weather"
    region = _lib.build_packet(tmp_path / "region", quotes=_lib._two_region_quotes(),
                               partition={"name": "two-regions"})  # fmt: skip
    out = tmp_path / "respec.json"
    argv = ["--cycle-dir", str(res.run_dir), "--packets", str(own), "--packets", str(region),
            "--out", str(out)]  # fmt: skip
    assert cli.main(argv) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert [r["cluster_partition"] for r in doc["respec"]] == [None, {"name": "two-regions"}]
    lines = capsys.readouterr().out.splitlines()
    n = len(doc["respec"][0]["specs"])
    assert n > 0 and len(lines) == 2 * n + 1 and lines[-1] == f"respec: {out}"
    assert any("[two-regions] kill_query KILL_QUERY_BELOW_CLUSTER_FLOOR" in x for x in lines)
    # an existing --out is never overwritten
    before = out.read_bytes()
    assert cli.main(argv) == 2
    assert out.read_bytes() == before


def test_main_refuses_a_packet_of_another_week_and_writes_nothing(tmp_path: Path) -> None:
    res, _llm, _rt = _lib.run(tmp_path)
    other = _lib.build_packet(tmp_path / "other", week="2026-W41")
    out = tmp_path / "respec.json"
    argv = ["--cycle-dir", str(res.run_dir), "--packets", str(other), "--out", str(out)]
    assert cli.main(argv) == 2
    assert not out.exists()
