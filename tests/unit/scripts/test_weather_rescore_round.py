"""The round-1 re-score runbook (ADR-026 amendment 2026-10-07), driven through main().

The tournament is a fake holding round 1's REAL matrix under the G2 rest cell (built
from the round-1 fixture's rows) and paired records consistent with it; the round script
is a fake runner. The runbook must refuse a round that does not exist, write nothing on
--dry-run, back up before it runs, never register, and fail loudly (with the restore
command) when the result is not maxstat over 12 θ at crit about 2.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ..research.test_weather_g2_rest_cell import ROUND1_AT, _db, _matrix, _round1

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "weather_rescore_round.py"
_spec = importlib.util.spec_from_file_location("weather_rescore_round", _SCRIPT)
assert _spec is not None and _spec.loader is not None
rr = importlib.util.module_from_spec(_spec)
sys.modules["weather_rescore_round"] = rr
_spec.loader.exec_module(rr)

NOW = datetime(2026, 10, 8, 3, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def fixed_matrix() -> dict[str, Any]:
    return _matrix(_db(_round1()["events"]))


class _State:
    def __init__(self, data: dict[str, Any]) -> None:
        self.family_matrices = data["family_matrices"]
        self.challengers = data["challengers"]
        self.paired = data["paired"]

    @classmethod
    def load(cls, path: Path) -> _State:
        return cls(json.loads(Path(path).read_text()))


class _Tournament:
    """The four things the runbook reads: the state (file-backed), rounds_for, the
    family evidence, and the roster."""

    trials_registry = None

    def __init__(self, path: Path) -> None:
        self.state_path = path
        self.state = _State.load(path)

    def rounds_for(self, name: str) -> list[Any]:
        paired = self.state.paired.get(name)
        return [] if paired is None else [SimpleNamespace(round_at=ROUND1_AT, paired=paired)]

    def _family_evidence(self) -> tuple[int, frozenset[str]]:
        return 12, frozenset(self.state.family_matrices[ROUND1_AT]["b_ch"])

    def list_challengers(self, active_only: bool = True) -> list[Any]:
        return []


def _state_data(matrix: dict[str, Any]) -> dict[str, Any]:
    """A state whose every θ's paired record is its matrix row (what one round writes)."""
    challengers = {f"weather_blend_{d[:12]}": {"predictor_digest": d} for d in matrix["b_ch"]}
    paired = {
        f"weather_blend_{d[:12]}": {
            "events": [
                [key, b_base, b_ch, n]
                for (key, b_base, n), b_ch in zip(matrix["events"], row, strict=True)
            ]
        }
        for d, row in matrix["b_ch"].items()
    }
    return {"family_matrices": {ROUND1_AT: matrix}, "challengers": challengers, "paired": paired}


def _write(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, sort_keys=True))


def _run(tmp_path: Path, data: dict[str, Any], *argv: str, after: dict[str, Any] | None = None):
    state = tmp_path / "tournament_state_weather_venue_v3.json"
    _write(state, data)
    calls: list[list[str]] = []

    def runner(cmd: list[str]) -> int:
        calls.append(cmd)
        if after is not None:
            _write(state, after)
        return 0

    rc = rr.main(
        ["--as-of", ROUND1_AT, *argv], tournament=_Tournament(state), runner=runner, now=lambda: NOW
    )
    return rc, calls, state


def test_a_round_that_does_not_exist_is_refused(tmp_path, fixed_matrix, capsys):
    data = _state_data(fixed_matrix)
    data["family_matrices"] = {}
    rc, calls, state = _run(tmp_path, data)
    assert (rc, calls) == (2, [])
    assert "REFUSED: no recorded round" in capsys.readouterr().err
    assert sorted(p.name for p in tmp_path.iterdir()) == [state.name]


def test_dry_run_reports_the_would_be_crit_and_writes_nothing(
    tmp_path, fixed_matrix, monkeypatch, capsys
):
    monkeypatch.setattr(rr, "would_be_matrix", lambda *_a: fixed_matrix)
    data = _state_data(fixed_matrix)
    rc, calls, state = _run(tmp_path, data, "--dry-run")
    out = capsys.readouterr().out
    assert (rc, calls) == (0, [])
    assert "DRY RUN: the re-run would record 12 θ, crit 1.9973" in out
    assert sorted(p.name for p in tmp_path.iterdir()) == [state.name]  # no backup either
    assert json.loads(state.read_text()) == json.loads(json.dumps(data, sort_keys=True))


def test_a_run_backs_up_rescores_and_verifies(tmp_path, fixed_matrix, capsys):
    data = _state_data(fixed_matrix)
    rc, calls, state = _run(tmp_path, data, after=data)
    out = capsys.readouterr().out
    assert rc == 0, out
    (cmd,) = calls
    assert cmd[1].endswith("scripts/tournament_round.py")
    assert cmd[2:] == [
        "--domain",
        "weather",
        "--all-active",
        "--window-days",
        "7",
        "--as-of",
        ROUND1_AT,
        "--skip-promote",
    ]
    backup = tmp_path / "tournament_state_weather_venue_v3.pre-rescore-20261008T030000Z.json"
    assert backup.read_text() == json.dumps(data, sort_keys=True)
    assert "re-scored matrix 12 θ, crit 1.9973" in out and "OK" in out


def test_the_round_is_never_re_registered():
    cmd = rr.round_command(ROUND1_AT, 7)
    assert "--skip-promote" in cmd and "--register-weather-family" not in cmd


def test_a_crit_away_from_about_2_fails_with_the_restore_command(tmp_path, fixed_matrix, capsys):
    data = _state_data(fixed_matrix)
    rc, _calls, state = _run(tmp_path, data, "--expect-crit", "5.0", after=data)
    err = capsys.readouterr().err
    assert rc == 1
    assert "crit 1.9973, expected 5.0 ± 0.1" in err
    assert (
        f"Restore: cp {state.with_name(state.stem + '.pre-rescore-20261008T030000Z.json')}" in err
    )


def test_fewer_digests_fail(tmp_path, fixed_matrix, capsys):
    data = _state_data(fixed_matrix)
    rc, _calls, _state = _run(tmp_path, data, "--expect-digests", "13", after=data)
    assert rc == 1 and "12 digests, expected 13" in capsys.readouterr().err


def test_a_theta_whose_record_disagrees_with_the_matrix_fails(tmp_path, fixed_matrix, capsys):
    data = _state_data(fixed_matrix)
    after = json.loads(json.dumps(data))
    name = sorted(after["paired"])[0]
    after["paired"][name]["events"][0][2] += 0.01  # its record no longer equals its matrix row
    rc, _calls, _state = _run(tmp_path, data, after=after)
    err = capsys.readouterr().err
    assert rc == 1 and f"{name}: the matrix disagrees with the paired record" in err


def test_a_failed_round_exit_fails_with_the_restore_command(tmp_path, fixed_matrix, capsys):
    data = _state_data(fixed_matrix)
    state = tmp_path / "tournament_state_weather_venue_v3.json"
    _write(state, data)
    rc = rr.main(
        ["--as-of", ROUND1_AT],
        tournament=_Tournament(state),
        runner=lambda _cmd: 3,
        now=lambda: NOW,
    )
    err = capsys.readouterr().err
    assert rc == 1 and "the round exited 3. Restore: cp " in err
