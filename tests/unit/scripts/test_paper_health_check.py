"""Tests for ``scripts/paper_health_check.py``'s expected-trader roster.

Every deploy (``scripts/deploy-local.sh`` step 5b) runs this check, and it printed
three false WARNs. Measured on gmk 2026-10-21 18:50 EDT:

* "Crypto v11" (``paper_state_v11.json``): unit ``sibyl-paper-crypto-v11`` not found,
  no state file -- retired.
* "Edge Harvester" (``paper_harvester_state.json``): no unit, state last written
  2026-06-04 -- retired.
* "DX-Edge" looked for ``ocaml/data/dx_edge_harvest_checkpoint.json`` (absent). The
  live DX trader is the USER unit ``sibyl-dx-paper`` (``main.exe paper-alpaca -config
  configs/paper_alpaca_delta_hedge.toml``, WorkingDirectory the repo root), which writes
  ``data/dx_paper_alpaca_checkpoint.json``. No process writes ``data/paper_dx_pid``.

The fixture holds the LIVE file names, so a roster pointing anywhere else goes red.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "paper_health_check.py"

RETIRED = ("Crypto v11", "Edge Harvester")
RETIRED_FILES = ("paper_state_v11.json", "paper_harvester_state.json")


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("paper_health_check", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod() -> Any:
    return _load_module()


@pytest.fixture
def gmk_root(tmp_path: Path) -> Path:
    """A repo root holding the live DX checkpoint (fresh) and nothing retired."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "dx_paper_alpaca_checkpoint.json").write_text(
        json.dumps({"total_equity_cents": 9_781_474, "positions": []})
    )
    return tmp_path


def _point_at(mod: Any, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "PROJECT_ROOT", root)
    monkeypatch.setattr(mod, "DATA_DIR", root / "data")


def _fake_systemctl(main_pids: dict[str, str], calls: list[list[str]]) -> Any:
    def run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        unit = cmd[-1]
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{main_pids.get(unit, '0')}\n")

    return run


def _dx_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if "DX" in ln]


class TestRoster:
    def test_retired_traders_are_absent(self, mod: Any) -> None:
        names = {entry[0] for entry in mod.EXPECTED_TRADERS}
        paths = " ".join(str(entry[2]) for entry in mod.EXPECTED_TRADERS)
        for name in RETIRED:
            assert name not in names
        for fname in RETIRED_FILES:
            assert fname not in paths

    def test_dx_reads_the_live_checkpoint_and_unit(self, mod: Any) -> None:
        dx = [e for e in mod.EXPECTED_TRADERS if e[1] == "dx"]
        assert len(dx) == 1
        assert dx[0][2] == "data/dx_paper_alpaca_checkpoint.json"
        assert dx[0][4] == "sibyl-dx-paper"


class TestRunHealthCheck:
    def test_live_dx_checkpoint_and_unit_raise_no_dx_warn(
        self,
        mod: Any,
        gmk_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _point_at(mod, gmk_root, monkeypatch)
        calls: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", _fake_systemctl({"sibyl-dx-paper": "4242"}, calls))

        mod.run_health_check()
        out = capsys.readouterr().out

        dx = _dx_lines(out)
        assert dx, out
        assert not any("WARN" in ln for ln in dx), out
        assert any("PID 4242" in ln for ln in dx), out
        for name in RETIRED:
            assert name not in out
        assert [
            "systemctl",
            "--user",
            "show",
            "-p",
            "MainPID",
            "--value",
            "sibyl-dx-paper",
        ] in calls

    def test_dx_unit_down_and_checkpoint_stale_warns(
        self,
        mod: Any,
        gmk_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """MainPID=0 (no process) with a stale checkpoint must still WARN for DX."""
        _point_at(mod, gmk_root, monkeypatch)
        ckpt = gmk_root / "data" / "dx_paper_alpaca_checkpoint.json"
        old = time.time() - 3600
        os.utime(ckpt, (old, old))
        monkeypatch.setattr(subprocess, "run", _fake_systemctl({}, []))

        mod.run_health_check()
        dx = _dx_lines(capsys.readouterr().out)
        assert any("WARN" in ln and "stale" in ln for ln in dx), dx

    def test_systemctl_missing_reads_as_not_running(
        self, mod: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*_a: Any, **_kw: Any) -> Any:
            raise FileNotFoundError("systemctl")

        monkeypatch.setattr(subprocess, "run", boom)
        assert mod.check_unit_alive("sibyl-dx-paper") == (False, None)
