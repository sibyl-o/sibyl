"""The round-1 re-score runbook (ADR-026 amendment 2026-10-07), driven through main().

The tournament is a REAL ``WeatherTournament`` over a state file holding round 1 as gmk
persisted it: the pre-fix matrix read from gmk's state (crit 699.28,
``round1_persisted_matrix_20261005.json``) and paired records consistent with it. The
re-run is a fake round script that writes what ``--scores-only`` writes: every θ's record
APPENDED (the stale twin stays before it) and the matrix key replaced by the matrix the
rest cell gives, built from round 1's real rows (crit 1.9973). The registry fake answers
``list_all`` as the production registry does; the tournament's own ``_family_evidence``
reads it. The dry run drives ``would_be_matrix`` on the real rows.
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.research import weather_fitness as wf
from sibyl.research import weather_predictor as wp
from sibyl.research.tournament import TournamentState, WeatherTournament, _utc_round_at

from ..research.test_weather_challenger import _round_script
from ..research.test_weather_g2_rest_cell import (
    FIX,
    NY,
    REGISTERED,
    ROUND1_AT,
    _db,
    _family,
    _matrix,
    _round1,
)

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "weather_rescore_round.py"
_spec = importlib.util.spec_from_file_location("weather_rescore_round", _SCRIPT)
assert _spec is not None and _spec.loader is not None
rr = importlib.util.module_from_spec(_spec)
sys.modules["weather_rescore_round"] = rr
_spec.loader.exec_module(rr)

NOW = datetime(2026, 10, 8, 3, 0, tzinfo=UTC)
BASE = "weather_v2_baseline"
STATE = "tournament_state_weather_venue_v3.json"
BACKUP = "tournament_state_weather_venue_v3.pre-rescore-20261008T030000Z.json"
LOCK = "tournament_state_weather_venue_v3.rescore-lock.json"
#: Round 1's matrix as gmk persisted it (pre-fix; read 2026-10-07T16:15:47Z).
PERSISTED: dict[str, Any] = json.loads((FIX / "round1_persisted_matrix_20261005.json").read_text())[
    "matrix"
]
#: The weekly unit as gmk's manager reported it (2026-10-07T18:11:57Z): idle, last started
#: by round 1's run.
STARTED = "Mon 2026-10-05 02:44:26 EDT"
LOADED = ("loaded", "inactive", "dead", STARTED, "4441112322585")
APPROVED = rr.APPROVED_CHANGES[ROUND1_AT]
OK_SUMMARY = json.dumps({"domain": "weather", "skip_reasons": {}, "scores_only": True})


@pytest.fixture(scope="module")
def fixed() -> dict[str, Any]:
    """The matrix this runbook's re-run records: round 1's real rows under the G2a rule
    (the incumbent's raw Brier), frozen 2026-10-08 before #2498 moved the comparator.
    That is what the 2026-10-11 re-score records."""
    return json.loads((FIX / "round1_g2a_matrix_20261005.json").read_text())["matrix"]


#: The #2498 scorer, captured before ``g2a_scorer`` patches it.
_SCORER_2498 = wf._incumbent_brier


@pytest.fixture(autouse=True)
def g2a_scorer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scorer this runbook runs on (2026-10-11): the G2a rule, b_base = the raw
    incumbent's event Brier. #2498 (ADR-026 amendment 2026-10-08) scores the incumbent
    through the family's identity, and this runbook's round-1 approved change predates it
    (``test_after_2498_this_runbook_refuses_round_1`` pins that it then refuses)."""
    monkeypatch.setattr(
        wf, "_incumbent_brier", lambda rows: wf._brier([(r.p_yes, r.label) for r in rows])
    )


def _name(digest: str) -> str:
    return f"weather_blend_{digest[:12]}"


class _Registry:
    """The production registry's family rows, as ``list_all`` returns them."""

    def __init__(self, digests: Any, *, broken: bool = False) -> None:
        self.digests, self.broken = sorted(digests), broken

    def list_all(self, domain: str | None = None) -> list[Any]:
        if self.broken:
            raise RuntimeError("the registry is unreachable")
        return [
            SimpleNamespace(
                model_id=_name(d),
                domain="weather",
                tags=[wp.FAMILY_TAG],
                metrics={"config_hash": d},
            )
            for d in self.digests
        ]


def _record(name: str, matrix: dict[str, Any], digest: str | None = None) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "challenger_name": name,
        "round_at": ROUND1_AT,
        "ic": 0.05,
        "n_observations": len(matrix["events"]),
        "n_tickers": 0,
        "predictor_digest": digest,
    }
    if digest is not None:
        rows = zip(matrix["events"], matrix["b_ch"][digest], strict=True)
        rec["paired"] = {"events": [[k, b, b_ch, n] for (k, b, n), b_ch in rows]}
    return rec


def _round(matrix: dict[str, Any]) -> list[dict[str, Any]]:
    """One round's records: every θ of the matrix, then the baseline."""
    return [_record(_name(d), matrix, d) for d in sorted(matrix["b_ch"])] + [_record(BASE, matrix)]


def _before() -> dict[str, Any]:
    """Round 1 as gmk holds it: 12 θ and the baseline, records and the persisted matrix."""
    family = _family()
    challengers: dict[str, Any] = {BASE: {"name": BASE, "parent_model_id": "weather_v2"}}
    for d in PERSISTED["b_ch"]:
        challengers[_name(d)] = {
            "name": _name(d),
            "parent_model_id": "weather_v2",
            "predictor": family[d],
            "predictor_digest": d,
            "registered_at": REGISTERED,
        }
    return {
        "challengers": challengers,
        "rounds": _round(PERSISTED),
        "family_matrices": {ROUND1_AT: copy.deepcopy(PERSISTED)},
    }


def _rerun(before: dict[str, Any], matrix: dict[str, Any]) -> dict[str, Any]:
    """What the scores-only re-run writes: the records appended, the matrix replaced."""
    after = copy.deepcopy(before)
    after["rounds"] += _round(matrix)
    after["family_matrices"][ROUND1_AT] = copy.deepcopy(matrix)
    return after


def _write(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, sort_keys=True))


@dataclass
class Run:
    rc: int
    calls: list[list[str]]
    state: Path
    out: str
    err: str

    def restore(self) -> list[str]:
        m = re.search(r"Restore: cp (\S+) (\S+)", self.err)
        assert m is not None, self.err
        return [m.group(1), m.group(2)]


def _main(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *argv: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    registry: Any = "default",
    unit: Any = LOADED,
    rc: int = 0,
    stdout: str = OK_SUMMARY,
    during: Any = None,
    now: Any = None,
    db: Any = None,
) -> Run:
    state = (tmp_path / STATE).resolve()
    _write(state, before if before is not None else _before())
    calls: list[list[str]] = []
    # One state for every read, or a list read in turn (the guard, then after the run).
    reads = list(unit) if isinstance(unit, list) else None

    def runner(cmd: list[str]) -> tuple[int, str]:
        calls.append(cmd)
        if during is not None:
            during(state)
        if after is not None:
            _write(state, after)
        return rc, stdout

    code = rr.main(
        ["--as-of", ROUND1_AT, *argv],
        tournament=WeatherTournament(state_path=state, max_active=20),
        registry=_Registry(PERSISTED["b_ch"]) if registry == "default" else registry,
        runner=runner,
        unit_state=(lambda: reads.pop(0)) if reads is not None else (lambda: unit),
        now=now or (lambda: NOW),
        db=db,
    )
    cap = capsys.readouterr()
    return Run(code, calls, state, cap.out, cap.err)


def _files(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir())


def _guards(state: Path, *, dry: bool) -> list[str]:
    """Every guard's line, in order, as round 1's state passes them."""
    lock = (
        "[rescore] guard lock: skipped (a dry run takes no lock and writes nothing)"
        if dry
        else f"[rescore] guard lock: ok (held exclusively: {state.with_name(LOCK)})"
    )
    return [
        lock,
        f"[rescore] guard round: ok (a matrix recorded at {ROUND1_AT})",
        f"[rescore] guard later rounds: ok (none after {ROUND1_AT}; 14 round stamps examined)",
        "[rescore] guard unit: ok (sibyl-tournament-round@weather.service LoadState=loaded "
        f"ActiveState=inactive SubState=dead ExecMainStartTimestamp={STARTED})",
        "[rescore] guard scorer: ok (scores the raw incumbent (G2a))",
        f"[rescore] guard approved change: ok ({NY}: 6 cells, 12 θ)",
        "[rescore] guard family evidence: ok (K=12, 12 digests)",
        "[rescore] guard baseline_refusal: ok (None)",
        "[rescore] guard backup: ok (no tournament_state_weather_venue_v3.pre-rescore-* in "
        f"{state.parent})",
    ]


def _assert_guards_before_any_write(run: Run, *, dry: bool) -> None:
    lines = run.out.splitlines()
    want = _guards(run.state, dry=dry)
    start = lines.index(want[0])
    assert lines[start : start + len(want)] == want
    if not dry:
        backed_up = next(i for i, ln in enumerate(lines) if ln.startswith("[rescore] backed up"))
        assert start + len(want) <= backed_up


# ── the premise, on the real data ────────────────────────────────────────────────────


def test_the_persisted_matrix_is_gmks_round_1(fixed):
    # The fixture is gmk's persisted round 1 (crit 699.28, NY at 5 cells), and the
    # re-scored matrix differs from it at NY 09-30 only (the operator's premise).
    blob = json.dumps(PERSISTED, sort_keys=True).encode()
    assert hashlib.sha256(blob).hexdigest() == (
        "3cc9a0474ea373b2967c25d6c4d84e8c947f15011447c626c1863c9b704c0bfb"
    )  # gmk's, read 2026-10-07T16:15:47Z (PROVENANCE.md)
    crit, n = rr.matrix_crit(PERSISTED, ROUND1_AT)
    assert (round(crit, 4), n) == (699.2812, 12)
    assert rr.pin_to_persisted(fixed, PERSISTED, APPROVED) == ([], [NY])


def test_the_approved_change_is_the_reviewed_result(fixed):
    # The constant the runbook pins NY 09-30 to IS the matrix round 1's real rows give.
    i = [e[0] for e in fixed["events"]].index(NY)
    want = APPROVED[NY]
    assert list(APPROVED) == [NY] and want["n_cells"] == fixed["events"][i][2] == 6
    assert fixed["events"][i][1] == pytest.approx(want["b_base"], rel=0, abs=rr.APPROVED_TOL)
    assert set(want["b_ch"]) == set(fixed["b_ch"])
    for d, row in fixed["b_ch"].items():
        assert row[i] == pytest.approx(want["b_ch"][d], rel=0, abs=rr.APPROVED_TOL), d


# ── a real run ───────────────────────────────────────────────────────────────────────


def test_a_run_backs_up_rescores_verifies_and_says_the_archive_is_not_rewritten(
    tmp_path, capsys, fixed
):
    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed))
    assert run.rc == 0, run.err
    (cmd,) = run.calls
    assert cmd[1].endswith("scripts/tournament_round.py")
    assert cmd[2:] == [
        "--domain", "weather", "--all-active", "--window-days", "7", "--as-of", ROUND1_AT,
        "--scores-only",
    ]  # fmt: skip
    assert (tmp_path / BACKUP).read_text() == json.dumps(before, sort_keys=True)
    assert "recorded matrix 12 θ, crit 699.2812; K=12" in run.out
    assert f"the approved change moved 1 event(s): {NY}" in run.out
    assert "re-scored matrix 12 θ, crit 1.9973" in run.out
    assert run.out.rstrip().endswith(rr.PG_NOT_REWRITTEN)
    assert _files(tmp_path) == sorted([STATE, BACKUP, LOCK])
    _assert_guards_before_any_write(run, dry=False)


def test_the_round_is_scores_only_and_never_registers():
    cmd = rr.round_command(ROUND1_AT, 7)
    assert "--scores-only" in cmd
    assert "--skip-promote" not in cmd and "--register-weather-family" not in cmd


def test_the_backup_and_the_restore_command_come_before_the_round_runs(tmp_path, capsys, fixed):
    # M18: when the round starts, the backup holds the original bytes and the ABSOLUTE
    # restore command is already printed.
    before = _before()
    seen: dict[str, Any] = {}

    def during(state: Path) -> None:
        seen["backup"] = (tmp_path / BACKUP).read_bytes() if (tmp_path / BACKUP).exists() else None
        cap = capsys.readouterr()
        seen["out"], seen["err"] = cap.out, cap.err

    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), during=during)
    assert run.rc == 0, run.err
    assert seen["backup"] == json.dumps(before, sort_keys=True).encode()
    backup, state = (tmp_path / BACKUP).resolve(), (tmp_path / STATE).resolve()
    assert f"[rescore] to restore: cp {backup} {state}" in seen["out"]
    assert f"[rescore] to restore: cp {backup} {state}" in seen["err"]  # on both streams
    assert backup.is_absolute() and state.is_absolute()


def test_the_lock_is_held_while_the_round_runs(tmp_path, capsys, fixed):
    held: list[bool] = []

    def during(state: Path) -> None:
        # Even a SHARED lock is refused: the run holds it exclusively.
        fd = os.open(tmp_path / LOCK, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            held.append(False)
        except BlockingIOError:
            held.append(True)
        finally:
            os.close(fd)

    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), during=during)
    assert run.rc == 0 and held == [True]


# ── RB5: the guards refuse before anything is written ────────────────────────────────


def _refused(run: Run, tmp_path: Path, why: str, *, lock: bool = True) -> None:
    assert run.rc == 2 and run.calls == []
    assert f"REFUSED: {why}" in run.err
    assert _files(tmp_path) == sorted([STATE, LOCK] if lock else [STATE])
    assert json.loads(run.state.read_text())["family_matrices"][ROUND1_AT] == PERSISTED


def test_a_round_that_does_not_exist_is_refused(tmp_path, capsys):
    before = _before()
    before["family_matrices"]["2026-09-28T06:44:00+00:00"] = before["family_matrices"].pop(
        ROUND1_AT
    )
    run = _main(tmp_path, capsys, before=before)
    assert run.rc == 2 and run.calls == []
    assert f"REFUSED: no recorded round at {ROUND1_AT} in {run.state} (recorded: " in run.err
    assert "(recorded: ['2026-09-28T06:44:00+00:00'])" in run.err
    assert _files(tmp_path) == sorted([STATE, LOCK])


@pytest.mark.parametrize("where", ["matrix", "record"])
def test_a_later_round_is_refused(tmp_path, capsys, where):
    later = "2026-10-12T06:51:54.000001+00:00"
    before = _before()
    if where == "matrix":
        before["family_matrices"][later] = PERSISTED
    else:
        before["rounds"].append({**_record(BASE, PERSISTED), "round_at": later})
    run = _main(tmp_path, capsys, before=before)
    _refused(run, tmp_path, f"a later round already ran ({_utc_round_at(later)})")


def test_an_earlier_round_is_not_refused(tmp_path, capsys, fixed):
    before = _before()
    before["rounds"].insert(
        0, {**_record(BASE, PERSISTED), "round_at": "2026-09-28T06:44:00+00:00"}
    )
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed))
    assert run.rc == 0, run.err


RUNNING = "the weekly round unit is not idle (sibyl-tournament-round@weather.service"
INVISIBLE = (
    "the weekly round unit is not visible to this user's manager "
    "(sibyl-tournament-round@weather.service"
)


@pytest.mark.parametrize(
    "unit, why",
    [
        (("loaded", "active", "running", STARTED, "1"), f"{RUNNING} LoadState=loaded ActiveState=active SubState=running ExecMainStartTimestamp={STARTED})"),
        (("loaded", "activating", "start", STARTED, "1"), f"{RUNNING} LoadState=loaded ActiveState=activating SubState=start ExecMainStartTimestamp={STARTED})"),
        (("loaded", "deactivating", "stop-sigterm", STARTED, "1"), f"{RUNNING} LoadState=loaded ActiveState=deactivating SubState=stop-sigterm ExecMainStartTimestamp={STARTED})"),
        (("loaded", "", "", "", ""), f"{RUNNING} LoadState=loaded ActiveState=? SubState=? ExecMainStartTimestamp=?)"),
        (("loaded", "inactive", "", STARTED, "1"), f"{RUNNING} LoadState=loaded ActiveState=inactive SubState=? ExecMainStartTimestamp={STARTED})"),
        (("loaded", "inactive", "exited", STARTED, "1"), f"{RUNNING} LoadState=loaded ActiveState=inactive SubState=exited ExecMainStartTimestamp={STARTED})"),
        (("loaded", "failed", "dead-ish", STARTED, "1"), f"{RUNNING} LoadState=loaded ActiveState=failed SubState=dead-ish ExecMainStartTimestamp={STARTED})"),
        (("not-found", "inactive", "dead", "", ""), f"{INVISIBLE} LoadState=not-found ActiveState=inactive SubState=dead ExecMainStartTimestamp=?)"),
        (("", "", "", "", ""), f"{INVISIBLE} LoadState=? ActiveState=? SubState=? ExecMainStartTimestamp=?)"),
    ],
)  # fmt: skip
def test_the_weekly_round_unit_must_be_loaded_and_idle(tmp_path, capsys, unit, why):
    run = _main(tmp_path, capsys, unit=unit)
    _refused(run, tmp_path, why)


def test_the_unit_state_is_read_from_this_users_manager(monkeypatch):
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **_kw: Any) -> Any:
        seen["cmd"] = cmd
        return SimpleNamespace(
            returncode=0,
            stdout=(
                f"ExecMainStartTimestamp={STARTED}\nExecMainStartTimestampMonotonic=4441112322585\n"
                "LoadState=loaded\nActiveState=inactive\nSubState=dead\n"
            ),
        )  # the order gmk printed them in

    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    assert rr.read_unit_state() == LOADED
    assert seen["cmd"][:4] == ["systemctl", "--user", "show", rr.UNIT]
    props = [seen["cmd"][i + 1] for i, a in enumerate(seen["cmd"]) if a == "-p"]
    assert props == [
        "LoadState", "ActiveState", "SubState", "ExecMainStartTimestamp",
        "ExecMainStartTimestampMonotonic",
    ]  # fmt: skip


def test_an_unreadable_unit_state_reads_empty(monkeypatch):
    def missing(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(rr.subprocess, "run", missing)
    assert rr.read_unit_state() == ("", "", "", "", "")


def test_a_failed_weekly_unit_is_idle(tmp_path, capsys, fixed):
    before = _before()
    run = _main(
        tmp_path,
        capsys,
        before=before,
        after=_rerun(before, fixed),
        unit=("loaded", "failed", "failed", STARTED, "4441112322585"),
    )
    assert run.rc == 0, run.err


# ── the weekly writer takes no lock: the unit is re-read after the run ─────────────


def test_the_unit_is_reread_after_the_run(tmp_path, capsys, fixed):
    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), unit=[LOADED, LOADED])
    assert run.rc == 0, run.err
    lines = run.out.splitlines()
    after = next(i for i, ln in enumerate(lines) if ln.startswith("[rescore] unit after the run"))
    assert lines[after] == (
        "[rescore] unit after the run: ok (sibyl-tournament-round@weather.service "
        f"LoadState=loaded ActiveState=inactive SubState=dead ExecMainStartTimestamp={STARTED}; "
        "not started since the guard)"
    )
    assert after < lines.index(
        "[rescore] OK: every θ's last record agrees with the matrix (maxstat)"
    )


def test_a_start_is_seen_without_the_monotonic_stamp(tmp_path, capsys, fixed):
    # A manager that reports no ExecMainStartTimestampMonotonic: the wall stamp still moves.
    before_unit = ("loaded", "inactive", "dead", STARTED, "")
    after_unit = ("loaded", "inactive", "dead", "Sun 2026-10-11 14:00:00 EDT", "")
    before = _before()
    run = _main(
        tmp_path, capsys, before=before, after=_rerun(before, fixed), unit=[before_unit, after_unit]
    )
    _fails(run, f"started during the re-score (ExecMainStartTimestamp {STARTED} -> Sun 2026-10-11")


@pytest.mark.parametrize(
    "after, why",
    [
        (
            ("loaded", "inactive", "dead", "Sun 2026-10-11 14:00:00 EDT", "4900000000000"),
            "the weekly round unit started during the re-score (ExecMainStartTimestamp "
            f"{STARTED} -> Sun 2026-10-11 14:00:00 EDT)",
        ),
        (
            # The same second, a new start: the monotonic stamp still moves.
            ("loaded", "inactive", "dead", STARTED, "4441112999999"),
            f"the weekly round unit started during the re-score (ExecMainStartTimestamp {STARTED}",
        ),
        (
            ("loaded", "active", "running", STARTED, "4441112322585"),
            "the weekly round unit is not idle after the run (sibyl-tournament-round@weather.service "
            "LoadState=loaded ActiveState=active SubState=running",
        ),
        (
            ("", "", "", "", ""),
            "the weekly round unit is not idle after the run (sibyl-tournament-round@weather.service "
            "LoadState=? ActiveState=?",
        ),
    ],
    ids=["started", "started-same-second", "running", "unreadable"],
)
def test_a_weekly_round_during_the_rescore_fails_with_the_restore(
    tmp_path, capsys, fixed, after, why
):
    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), unit=[LOADED, after])
    _fails(run, why)
    assert "[rescore] OK" not in run.out


@pytest.mark.parametrize("mode", [fcntl.LOCK_EX, fcntl.LOCK_SH], ids=["exclusive", "shared"])
def test_another_rescore_holding_the_lock_is_refused(tmp_path, capsys, mode):
    fd = os.open(tmp_path / LOCK, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, mode)
        run = _main(tmp_path, capsys)
    finally:
        os.close(fd)
    assert run.rc == 2 and run.calls == []
    assert f"REFUSED: another re-score holds {(tmp_path / LOCK).resolve()}" in run.err


def test_the_state_is_reread_under_the_lock(tmp_path, capsys):
    # The tournament loaded its state before the lock: a round that ran in between is seen.
    state = (tmp_path / STATE).resolve()
    _write(state, _before())
    t = WeatherTournament(state_path=state, max_active=20)
    later = _before()
    later["family_matrices"]["2026-10-12T06:51:54+00:00"] = PERSISTED
    _write(state, later)
    code = rr.main(
        ["--as-of", ROUND1_AT], tournament=t, registry=_Registry(PERSISTED["b_ch"]),
        runner=lambda _c: (0, OK_SUMMARY), unit_state=lambda: LOADED, now=lambda: NOW,
    )  # fmt: skip
    assert code == 2 and "a later round already ran" in capsys.readouterr().err


# ── RB7: a backup is never overwritten ──────────────────────────────────────────────


def test_an_existing_backup_is_refused_and_named(tmp_path, capsys):
    earlier = tmp_path / "tournament_state_weather_venue_v3.pre-rescore-20261007T000000Z.json"
    earlier.write_text("the first re-score's backup")
    run = _main(tmp_path, capsys)
    assert run.rc == 2 and run.calls == []
    assert f"a pre-rescore backup already exists: {earlier.resolve()}" in run.err
    assert earlier.read_text() == "the first re-score's backup"


def test_the_backup_is_created_exclusively(tmp_path, capsys):
    # A backup that appears between the check and the write is never truncated.
    def now() -> datetime:
        (tmp_path / BACKUP).write_text("someone else's")
        return NOW

    run = _main(tmp_path, capsys, now=now)
    assert run.rc == 2 and run.calls == []
    assert "a pre-rescore backup already exists" in run.err
    assert (tmp_path / BACKUP).read_text() == "someone else's"


# ── RB3: the family evidence is the production registry's ──────────────────────────


def test_the_production_registry_is_attached_when_the_tournament_has_none(
    tmp_path, capsys, fixed, monkeypatch
):
    # Production's tournament carries trials_registry=None: the runbook attaches one.
    built: list[Any] = []

    def production() -> Any:
        built.append(_Registry(PERSISTED["b_ch"]))
        return built[-1]

    monkeypatch.setattr(rr, "_production_registry", production)
    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), registry=None)
    assert run.rc == 0, run.err
    assert len(built) == 1


def test_a_registry_that_cannot_be_built_is_refused(tmp_path, capsys, monkeypatch):
    import sibyl.models.registry as registry_mod

    def broken(*_a: Any, **_k: Any) -> Any:
        raise OSError("no database")

    monkeypatch.setattr(registry_mod, "ModelRegistry", broken)
    run = _main(tmp_path, capsys, registry=None)
    assert run.rc == 2 and run.calls == []
    assert "REFUSED: the production registry cannot be built: no database" in run.err
    assert _files(tmp_path) == [STATE]  # refused before the lock


def test_unreadable_family_evidence_is_refused_never_read_as_zero(tmp_path, capsys):
    run = _main(tmp_path, capsys, registry=_Registry(PERSISTED["b_ch"], broken=True))
    _refused(run, tmp_path, "the family evidence is unreadable (K=None, digests=None)")


@pytest.mark.parametrize("n", [11, 13])
def test_a_family_of_another_size_is_refused(tmp_path, capsys, n):
    digests = sorted(PERSISTED["b_ch"])
    digests = digests[:11] if n == 11 else [*digests, "f" * 64]
    run = _main(tmp_path, capsys, registry=_Registry(digests))
    _refused(run, tmp_path, f"the family has K={n} and {n} digests, expected 12")


def test_a_round_that_would_refuse_is_refused(tmp_path, capsys):
    before = _before()
    before["challengers"][BASE]["active"] = False
    run = _main(tmp_path, capsys, before=before)
    assert run.rc == 2 and run.calls == [] and "REFUSED: the round would refuse:" in run.err
    assert f"the baseline challenger {BASE} in {run.state} is INACTIVE" in run.err


# ── the dry run is a full rehearsal that writes nothing (RB2, M23, X01) ─────────────


def test_dry_run_drives_the_real_scorer_and_writes_nothing(tmp_path, capsys, g2a_scorer):
    before = _before()
    run = _main(tmp_path, capsys, "--dry-run", before=before, db=_db(_round1()["events"]))
    assert run.rc == 0, run.err
    assert run.calls == []
    assert "DRY RUN: the re-run would record 12 θ, crit 1.9973" in run.out
    assert f"the approved change moved 1 event(s): {NY}" in run.out
    assert "DRY RUN OK" in run.out and rr.PG_NOT_REWRITTEN in run.out
    assert _files(tmp_path) == [STATE]  # no backup, no lock
    assert run.state.read_text() == json.dumps(before, sort_keys=True)
    _assert_guards_before_any_write(run, dry=True)


REFUSED_2498 = (
    "REFUSED: the running scorer scores the incumbent through the identity θ (#2498), or "
    "not as the raw incumbent, but APPROVED_CHANGES pins the raw-incumbent (G2a) change: "
    "re-score under --rule identity-baseline"
)


@pytest.mark.parametrize("dry", [True, False], ids=["dry-run", "real-run"])
def test_after_2498_this_runbook_refuses_round_1_before_any_write(
    tmp_path, capsys, monkeypatch, fixed, dry
):
    # The deploy-order constraint, pinned (#2498 review P2). On the #2498 scorer the
    # incumbent is scored through the identity, which this runbook's G2a approved change
    # can never match. Refused at the guard, before the backup and the child, in a real
    # run too, not only by the matrix check after them.
    monkeypatch.setattr(wf, "_incumbent_brier", _SCORER_2498)
    before = _before()
    argv = ["--dry-run"] if dry else []
    run = _main(
        tmp_path, capsys, *argv, before=before, after=_rerun(before, fixed),
        db=_db(_round1()["events"]),
    )  # fmt: skip
    assert run.rc == 2 and run.calls == []
    assert REFUSED_2498 in run.err
    assert _files(tmp_path) == ([STATE] if dry else sorted([STATE, LOCK]))  # no backup


def test_after_2498_the_matrix_check_still_fails_the_g2a_change(monkeypatch):
    # Behind the probe, the matrix check fails too: NY 09-30's b_base moves 2.364e-5
    # under #2498, far past APPROVED_TOL, and ten other clipped events move as well.
    monkeypatch.setattr(wf, "_incumbent_brier", _SCORER_2498)
    new = json.loads(json.dumps(_matrix(_db(_round1()["events"]))))
    failed, _changed = rr.pin_to_persisted(new, PERSISTED, APPROVED)
    assert any(f.startswith(f"{NY}: not the approved change (b_base ") for f in failed)
    assert sum(1 for f in failed if "changed, and not an approved change" in f) == 10


def test_dry_run_with_no_matrix_fails(tmp_path, capsys):
    run = _main(tmp_path, capsys, "--dry-run", db=_db({}))
    assert run.rc == 1 and "DRY RUN FAILED: no matrix would be recorded: window=" in run.err
    assert _files(tmp_path) == [STATE]


@pytest.mark.parametrize("crit", ["2.2", "1.8"])
def test_dry_run_applies_the_expected_crit(tmp_path, capsys, crit, g2a_scorer):
    run = _main(tmp_path, capsys, "--dry-run", "--expect-crit", crit, db=_db(_round1()["events"]))
    assert run.rc == 1 and f"crit 1.9973, expected {float(crit)} ± 0.1" in run.err


def test_dry_run_fails_when_a_settlement_moved_since_the_round(tmp_path, capsys):
    # A verdict that changed since round 1 changes the round: the rehearsal FAILs.
    key = "WX:DAILY_HIGH:2026-09-28:CHI"
    run = _main(
        tmp_path,
        capsys,
        "--dry-run",
        db=_db(_round1()["events"], {"KXHIGHCHI-26SEP28-B69.5": "yes"}),
    )
    assert run.rc == 1 and f"the event set changed: added [], dropped ['{key}']" in run.err


def test_dry_run_refuses_as_the_real_run_would(tmp_path, capsys):
    (tmp_path / "tournament_state_weather_venue_v3.pre-rescore-x.json").write_text("{}")
    run = _main(tmp_path, capsys, "--dry-run", db=_db(_round1()["events"]))
    assert run.rc == 2 and "a pre-rescore backup already exists" in run.err


def test_the_dry_run_matrix_is_the_one_the_round_script_records(tmp_path, fixed):
    # A twin of record_family_matrix, including its choice of the LATEST roster
    # registration: one θ registered after the rest moves the round's events.
    before = _before()
    before["challengers"][_name(sorted(PERSISTED["b_ch"])[0])]["registered_at"] = (
        "2026-10-01T00:00:00+00:00"
    )
    db = _db(_round1()["events"])
    state = tmp_path / STATE
    _write(state, before)
    t = WeatherTournament(state_path=state, max_active=20)
    t.trials_registry = _Registry(PERSISTED["b_ch"])
    would = rr.would_be_matrix(t, ROUND1_AT, 7, db=db)
    _round_script().record_family_matrix(tournament=t, as_of=ROUND1_AT, window_days=7, db=db)
    recorded = TournamentState.load(state).family_matrices[ROUND1_AT]
    assert json.loads(json.dumps(would)) == recorded
    assert len(recorded["events"]) < len(fixed["events"])  # the later registration moved them


# ── the matrix checks (RB4, M20, M21, X02) ─────────────────────────────────────────


def _fails(run: Run, why: str) -> None:
    assert run.rc == 1, run.out
    assert why in run.err, run.err
    assert run.restore()[1] == str(run.state)


def _with(matrix: dict[str, Any], edit: Any) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(json.dumps(matrix))  # lists, so an edit can assign into them
    edit(out)
    return out


def _other(matrix: dict[str, Any]) -> int:
    """The position of round 1's first event other than NY 09-30."""
    return next(i for i, e in enumerate(matrix["events"]) if e[0] != NY)


@pytest.mark.parametrize(
    "crit, ok", [("2.2", False), ("1.8", False), ("2.09", True), ("1.91", True)]
)
def test_the_crit_tolerance_is_two_sided(tmp_path, capsys, fixed, crit, ok):
    before = _before()
    run = _main(tmp_path, capsys, "--expect-crit", crit, before=before, after=_rerun(before, fixed))
    if ok:
        assert run.rc == 0, run.err
    else:
        _fails(run, f"crit 1.9973, expected {float(crit)} ± 0.1")


@pytest.mark.parametrize("n", [11, 13])
def test_the_digest_count_is_checked_both_sides(tmp_path, capsys, fixed, n):
    def edit(m: dict[str, Any]) -> None:
        if n == 11:
            del m["b_ch"][sorted(m["b_ch"])[0]]
        else:
            m["b_ch"]["f" * 64] = list(m["b_ch"][sorted(m["b_ch"])[0]])

    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, _with(fixed, edit)))
    _fails(run, f"{n} digests, expected 12")


def test_no_matrix_after_the_run_fails(tmp_path, capsys, fixed):
    # The round script drops the stale matrix when the new one fails, and exits 0.
    before = _before()
    after = _rerun(before, fixed)
    del after["family_matrices"][ROUND1_AT]
    run = _main(tmp_path, capsys, before=before, after=after)
    _fails(run, f"no matrix at {ROUND1_AT} after the run")


@pytest.mark.parametrize(
    "what, edit, why",
    [
        (
            "b_base",
            lambda m, i: m["events"][i].__setitem__(1, m["events"][i][1] + 1e-3),
            "changed, and not an approved change (b_base",
        ),
        (
            "cells+2",
            lambda m, i: m["events"][i].__setitem__(2, m["events"][i][2] + 2),
            "cells 6 -> 8, θ moved: none)",
        ),
        (
            "theta",
            lambda m, i: m["b_ch"][sorted(m["b_ch"])[0]].__setitem__(i, 0.5),
            "θ moved: 1cdc8ba5c14a)",
        ),
        ("dropped", None, "the event set changed: added [], dropped"),
    ],
)
def test_the_rescore_must_equal_the_persisted_round_except_the_rest_cell(
    tmp_path, capsys, fixed, what, edit, why
):
    i = _other(fixed)

    def change(m: dict[str, Any]) -> None:
        if edit is None:
            del m["events"][i]
            for row in m["b_ch"].values():
                del row[i]
        else:
            edit(m, i)

    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, _with(fixed, change)))
    _fails(run, why)


def _ny(matrix: dict[str, Any]) -> int:
    return [e[0] for e in matrix["events"]].index(NY)


def test_ny_with_every_brier_shifted_is_not_the_approved_change(tmp_path, capsys, fixed):
    # Review round 2's counterexample 1: +0.125 on NY's baseline and every θ keeps every
    # gain, so crit is unchanged, and the old "+1 cell" exemption passed it.
    def shift(m: dict[str, Any]) -> None:
        i = _ny(m)
        m["events"][i][1] += 0.125
        for row in m["b_ch"].values():
            row[i] += 0.125

    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, _with(fixed, shift)))
    _fails(run, f"{NY}: not the approved change (b_base ")
    assert "θ off the approved values: 1cdc8ba5c14a, 1e314a4d55f0" in run.err
    assert "re-scored matrix 12 θ, crit 1.9973" in run.out and "expected 2.0" not in run.err


def test_an_unrelated_event_gaining_a_cell_is_not_the_approved_change(tmp_path, capsys, fixed):
    # Counterexample 2: CHI 6 -> 7 cells, every score unchanged (crit unchanged).
    i = _other(fixed)
    key, n = fixed["events"][i][0], fixed["events"][i][2]
    before = _before()
    run = _main(
        tmp_path, capsys, before=before,
        after=_rerun(before, _with(fixed, lambda m: m["events"][i].__setitem__(2, n + 1))),
    )  # fmt: skip
    _fails(run, f"{key}: changed, and not an approved change (b_base ")
    assert f"cells {n} -> {n + 1}, θ moved: none)" in run.err
    assert "re-scored matrix 12 θ, crit 1.9973" in run.out


@pytest.mark.parametrize(
    "delta, ok", [(5e-13, True), (-5e-13, True), (5e-12, False), (-5e-12, False)]
)
@pytest.mark.parametrize("field", ["b_base", "theta"])
def test_the_approved_values_are_pinned_to_a_tight_tolerance_both_sides(fixed, delta, ok, field):
    def nudge(m: dict[str, Any]) -> None:
        i = _ny(m)
        if field == "b_base":
            m["events"][i][1] += delta
        else:
            m["b_ch"][sorted(m["b_ch"])[3]][i] += delta

    failed, changed = rr.pin_to_persisted(_with(fixed, nudge), PERSISTED, APPROVED)
    assert changed == [NY]
    if ok:
        assert failed == []
    else:
        why = "b_base " if field == "b_base" else "θ off the approved values: 506eda588ff6"
        assert len(failed) == 1 and failed[0].startswith(f"{NY}: not the approved change (")
        assert why in failed[0]


def test_ny_at_another_cell_count_is_not_the_approved_change(fixed):
    for n in (5, 7):
        cells = _with(fixed, lambda m, n=n: m["events"][_ny(m)].__setitem__(2, n))
        failed, _changed = rr.pin_to_persisted(cells, PERSISTED, APPROVED)
        assert failed == [f"{NY}: not the approved change (cells {n}, approved 6)"]


def test_the_changed_events_must_be_the_approved_ones(fixed):
    i = _other(fixed)
    key, b, n = PERSISTED["events"][i]
    also = {d: row[i] for d, row in PERSISTED["b_ch"].items()}
    approved = {**APPROVED, key: {"b_base": b, "n_cells": n, "b_ch": also}}  # approves "no change"
    assert rr.pin_to_persisted(fixed, PERSISTED, approved) == (
        [f"the changed events [{NY!r}] are not the approved {sorted(approved)}"],
        [NY],
    )


def test_an_approved_change_must_name_every_theta(fixed):
    short = {NY: {**APPROVED[NY], "b_ch": dict(list(APPROVED[NY]["b_ch"].items())[1:])}}
    failed, _changed = rr.pin_to_persisted(fixed, PERSISTED, short)
    assert failed == [f"{NY}: not the approved change (its θ are not the approved ones)"]


def test_an_approved_event_must_be_in_the_round(fixed):
    elsewhere = {**APPROVED, "WX:DAILY_HIGH:2026-10-06:DEN": APPROVED[NY]}
    assert rr.pin_to_persisted(fixed, PERSISTED, elsewhere) == (
        ["the approved event(s) ['WX:DAILY_HIGH:2026-10-06:DEN'] are not in the round"],
        [],
    )


def test_a_round_with_no_approved_change_is_refused(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(rr, "APPROVED_CHANGES", {})
    run = _main(tmp_path, capsys)
    _refused(run, tmp_path, f"no approved change for {ROUND1_AT} (approved: [])")


def test_the_persisted_digests_are_pinned(fixed):
    swapped = _with(
        fixed, lambda m: m["b_ch"].__setitem__("f" * 64, m["b_ch"].pop(sorted(m["b_ch"])[0]))
    )
    assert rr.pin_to_persisted(swapped, PERSISTED, APPROVED) == (
        ["the matrix's digests are not the persisted round's"],
        [],
    )


def test_a_matrix_of_another_family_fails(tmp_path, capsys, fixed):
    # Twelve digests, but one is not the registered family's.
    swapped = _with(
        fixed, lambda m: m["b_ch"].__setitem__("f" * 64, m["b_ch"].pop(sorted(m["b_ch"])[0]))
    )
    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, swapped))
    _fails(run, "the matrix's digests are not the registered family's")
    assert "digests, expected 12" not in run.err


def test_a_relative_state_path_gets_an_absolute_restore(tmp_path, capsys, monkeypatch, fixed):
    # Production's state path is relative (WEATHER_VENUE_STATE_PATH): the restore must
    # still name absolute paths, and work from anywhere.
    before = _before()
    _write(tmp_path / STATE, before)
    monkeypatch.chdir(tmp_path)
    code = rr.main(
        ["--as-of", ROUND1_AT, "--expect-crit", "5.0"],
        tournament=WeatherTournament(state_path=Path(STATE), max_active=20),
        registry=_Registry(PERSISTED["b_ch"]),
        runner=lambda _c: (_write(tmp_path / STATE, _rerun(before, fixed)), (0, OK_SUMMARY))[1],
        unit_state=lambda: LOADED,
        now=lambda: NOW,
    )
    err = capsys.readouterr().err
    assert code == 1
    run = Run(code, [], (tmp_path / STATE).resolve(), "", err)
    backup, state = run.restore()
    assert Path(backup).is_absolute() and Path(state) == (tmp_path / STATE).resolve()
    monkeypatch.chdir("/")
    subprocess.run(["cp", backup, state], check=True)
    assert (tmp_path / STATE).read_text() == json.dumps(before, sort_keys=True)


# ── the records (RB8, M22, X03, the stale twin) ───────────────────────────────────


def test_a_stale_twin_before_the_fresh_record_is_read_last_wins(tmp_path, capsys, fixed):
    # The happy path's state holds both records at round_at; the re-score passes only
    # because the LAST one is read.
    before = _before()
    after = _rerun(before, fixed)
    names = [r["challenger_name"] for r in after["rounds"] if r["round_at"] == ROUND1_AT]
    assert len(names) == 2 * 13 and len(set(names)) == 13
    run = _main(tmp_path, capsys, before=before, after=after)
    assert run.rc == 0, run.err


def test_a_stale_twin_after_the_fresh_record_fails(tmp_path, capsys, fixed):
    before = _before()
    after = _rerun(before, fixed)
    after["rounds"] += _round(PERSISTED)  # the stale record is now the last one
    run = _main(tmp_path, capsys, before=before, after=after)
    _fails(
        run,
        "G2 judges it by bonferroni: Bonferroni over K=12 (the matrix disagrees with the paired record at",
    )


def test_a_theta_with_no_record_at_the_round_fails(tmp_path, capsys, fixed):
    before = _before()
    victim = _name(sorted(fixed["b_ch"])[0])
    after = _rerun(before, fixed)
    after["rounds"] = [r for r in after["rounds"] if r["challenger_name"] != victim]
    run = _main(tmp_path, capsys, before=before, after=after)
    _fails(run, f"{victim}: no record at {ROUND1_AT}")


def test_an_unscored_theta_record_fails(tmp_path, capsys, fixed):
    before = _before()
    after = _rerun(before, fixed)
    victim = after["rounds"][-2]  # the last θ's fresh record
    victim["ic"] = None
    run = _main(tmp_path, capsys, before=before, after=after)
    _fails(run, f"{victim['challenger_name']}: no scored paired record at {ROUND1_AT}")


def test_a_matrix_short_of_k_is_judged_bonferroni_and_fails(tmp_path, capsys, fixed):
    before = _before()
    dropped = sorted(fixed["b_ch"])[0]
    run = _main(
        tmp_path, capsys, before=before,
        after=_rerun(before, _with(fixed, lambda m: m["b_ch"].pop(dropped))),
    )  # fmt: skip
    _fails(run, "G2 judges it by bonferroni: Bonferroni over K=12 (the matrix covers 11 of K=12")


def test_a_matrix_theta_with_no_roster_entry_fails(tmp_path, capsys, fixed):
    before = _before()
    after = _rerun(before, fixed)
    gone = _name(sorted(fixed["b_ch"])[0])
    del after["challengers"][gone]
    after["rounds"] = [r for r in after["rounds"] if r["challenger_name"] != gone]
    run = _main(tmp_path, capsys, before=before, after=after)
    _fails(run, f"1 θ of the matrix have no roster entry ({sorted(fixed['b_ch'])[0][:12]})")


def test_the_records_are_judged_against_the_registered_family(tmp_path, fixed):
    # Twelve digests in the matrix, but the family holds one it lacks: G2 falls back to
    # Bonferroni for every θ. Against the family itself, every θ is maxstat.
    state = tmp_path / STATE
    _write(state, _rerun(_before(), fixed))
    t = WeatherTournament(state_path=state, max_active=20)
    other = frozenset([*sorted(fixed["b_ch"])[1:], "f" * 64])
    out = rr.record_checks(t, ROUND1_AT, 12, other)
    assert len(out) == 12
    assert all(
        "by bonferroni: Bonferroni over K=12 (the matrix lacks 1 of the family's 12" in o
        for o in out
    )
    assert rr.record_checks(t, ROUND1_AT, 12, frozenset(fixed["b_ch"])) == []


def test_a_digest_less_roster_entry_is_not_a_theta(tmp_path, capsys, fixed):
    before = _before()
    before["challengers"]["weather_legacy"] = {
        "name": "weather_legacy", "parent_model_id": "weather_v2", "active": False,
    }  # fmt: skip
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed))
    assert run.rc == 0, run.err


def test_the_baseline_needs_a_scored_record_at_the_round(tmp_path, capsys, fixed):
    before = _before()
    after = _rerun(before, fixed)
    after["rounds"][-1]["ic"] = None  # the baseline's fresh record, read last-wins
    run = _main(tmp_path, capsys, before=before, after=after)
    _fails(run, f"{BASE}: the baseline has no scored record at {ROUND1_AT}")


@pytest.mark.parametrize("reason", ["scorer_failed", "record_failed"])
def test_a_scorer_or_record_failure_in_the_run_fails(tmp_path, capsys, fixed, reason):
    before = _before()
    summary = json.dumps({"domain": "weather", "skip_reasons": {reason: 1, "inactive": 2}})
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), stdout=summary)
    _fails(run, f"1 θ skipped: {reason}")
    assert "inactive" not in run.err


def test_a_benign_skip_does_not_fail(tmp_path, capsys, fixed):
    before = _before()
    summary = f'[tour-round] OK\n{json.dumps({"skip_reasons": {"inactive": 2}})}\n{{"not": "it"}}'
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), stdout=summary)
    assert run.rc == 0, run.err


def test_a_run_with_no_summary_line_fails(tmp_path, capsys, fixed):
    before = _before()
    run = _main(
        tmp_path, capsys, before=before, after=_rerun(before, fixed), stdout="[tour-round] OK"
    )
    _fails(run, "the round printed no summary line")


# ── RB6: every failure after the backup names the restore, and the restore works ──


def test_a_backup_that_does_not_match_fails_before_the_round(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(rr, "_sha256", lambda p: Path(p).name)
    run = _main(tmp_path, capsys)
    assert run.rc == 1 and run.calls == [] and "does not match the state file" in run.err
    assert "Restore" not in run.err and "to restore" not in run.out  # never offered


def test_a_backup_that_cannot_be_written_stops_with_the_state_untouched(
    tmp_path, capsys, monkeypatch
):
    def unreadable(_path: Path) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(rr, "_sha256", unreadable)
    run = _main(tmp_path, capsys)
    backup = (tmp_path / BACKUP).resolve()
    assert run.rc == 1 and run.calls == []
    assert (
        f"FAILED: the backup {backup} could not be written (OSError: disk full). The state is "
        "untouched; remove the partial backup before a retry." in run.err
    )
    assert "Restore" not in run.err and "to restore" not in run.out
    assert json.loads(run.state.read_text()) == json.loads(json.dumps(_before(), sort_keys=True))


def test_a_failure_printing_the_result_still_names_the_restore(
    tmp_path, capsys, monkeypatch, fixed
):
    import builtins

    def fragile(*a: Any, **k: Any) -> None:
        if a and str(a[0]).startswith("[rescore] OK"):
            raise BrokenPipeError("stdout closed")
        builtins.print(*a, **k)

    monkeypatch.setattr(rr, "print", fragile, raising=False)
    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed))
    _fails(run, "FAILED: BrokenPipeError: stdout closed")


def test_an_interrupt_during_the_round_names_the_restore(tmp_path, capsys):
    def during(state: Path) -> None:
        raise KeyboardInterrupt

    run = _main(tmp_path, capsys, during=during)
    assert run.rc == 130 and "FAILED: KeyboardInterrupt" in run.err
    assert run.restore()[1] == str(run.state)


#: A real run in a child process whose stdout is an OS PIPE (capsys proves only Python's
#: ordering). Its round waits until the test has READ the restore line from the pipe.
_PIPE_DRIVER = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[4])
from unit.scripts import test_weather_rescore_round as T
from sibyl.research.tournament import WeatherTournament

state, go, after = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(Path(sys.argv[3]).read_text())
# The scorer this runbook runs on (G2a), as the autouse g2a_scorer fixture sets it in-process.
T.wf._incumbent_brier = lambda rows: T.wf._brier([(r.p_yes, r.label) for r in rows])

def runner(cmd):
    deadline = time.monotonic() + 20
    while not go.exists():
        if time.monotonic() > deadline:
            return 9, ""
        time.sleep(0.05)
    T._write(state, after)
    return 0, T.OK_SUMMARY

sys.exit(T.rr.main(
    ["--as-of", T.ROUND1_AT],
    tournament=WeatherTournament(state_path=state, max_active=20),
    registry=T._Registry(T.PERSISTED["b_ch"]),
    runner=runner, unit_state=lambda: T.LOADED, now=lambda: T.NOW,
))
"""


def test_the_restore_command_reaches_a_pipe_before_the_round_runs(tmp_path, fixed):
    # Unflushed, the restore line sits in the child's buffer: the round waits 20 s for a
    # reader that never sees it, exits 9, and the run fails.
    state, go, after = (tmp_path / STATE).resolve(), tmp_path / "go", tmp_path / "after.json"
    before = _before()
    _write(state, before)
    after.write_text(json.dumps(_rerun(before, fixed)))
    driver = tmp_path / "driver.py"
    driver.write_text(_PIPE_DRIVER)
    tests_root = Path(__file__).resolve().parents[2]
    path = [str(tests_root.parent / "src"), os.environ.get("PYTHONPATH", "")]
    proc = subprocess.Popen(
        [sys.executable, str(driver), str(state), str(go), str(after), str(tests_root)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in path if p)},
    )
    out: queue.Queue[str] = queue.Queue()
    err: list[str] = []
    assert proc.stdout is not None and proc.stderr is not None
    readers = [
        threading.Thread(target=lambda: [out.put(ln) for ln in proc.stdout], daemon=True),
        threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    restore = f"[rescore] to restore: cp {state.with_name(BACKUP)} {state}\n"
    deadline, seen = time.monotonic() + 60, []
    while restore not in seen and time.monotonic() < deadline:
        try:
            seen.append(out.get(timeout=1))
        except queue.Empty:
            continue
    go.touch()  # only now may the round run
    rc = proc.wait(timeout=60)
    for reader in readers:  # both pipes drained to EOF before anything is asserted
        reader.join(timeout=10)
        assert not reader.is_alive()
    assert restore in seen
    assert rc == 0, "".join(err)
    assert restore in err


def test_a_failed_round_exit_fails_with_a_working_restore(tmp_path, capsys, fixed):
    before = _before()
    run = _main(tmp_path, capsys, before=before, after=_rerun(before, fixed), rc=3)
    _fails(run, "the round exited 3")
    assert run.state.read_text() != json.dumps(before, sort_keys=True)
    subprocess.run(["cp", *run.restore()], check=True)
    assert run.state.read_text() == json.dumps(before, sort_keys=True)


def test_an_exception_after_the_backup_still_prints_the_restore(tmp_path, capsys):
    def during(state: Path) -> None:
        raise RuntimeError("the round crashed mid-write")

    run = _main(tmp_path, capsys, during=during)
    _fails(run, "FAILED: RuntimeError: the round crashed mid-write")


def test_a_state_the_round_left_unreadable_prints_the_restore(tmp_path, capsys):
    def during(state: Path) -> None:
        state.write_text("{ truncated")

    run = _main(tmp_path, capsys, during=during)
    _fails(run, "FAILED: JSONDecodeError")
