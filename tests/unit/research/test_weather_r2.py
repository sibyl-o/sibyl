"""RSI PR-3b (G6): measuring the scorecard's R2/weather at promotion time.

``weather_r2.measure_r2`` runs the committed SQL (HEAD's blob) through the scorecard's
own command, with an injected runner here: no test reaches a database (tests/conftest.py
also sets ``SIBYL_R2_MEASUREMENT=off`` for every test process). The classifier's parity
with the real bash ``check_r2`` is pinned in tests/unit/scripts/test_release_criteria_r_rows.py.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.research import weather_r2 as W

from ..scripts.test_release_criteria_r_rows import PROD_R2, _clean_r2

REPO = Path(__file__).resolve().parents[3]


class _Run:
    """Fake ``subprocess.run``: answers the two git reads and the psql command."""

    def __init__(self, *, out: str = "", rc: int = 0, err: str = "", git_rc: int = 0) -> None:
        self.out, self.rc, self.err, self.git_rc = out, rc, err, git_rc
        self.calls: list[tuple[list[str], Any]] = []

    def __call__(self, argv: list[str], **kw: Any) -> Any:
        self.calls.append((argv, kw.get("input")))
        if argv[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(returncode=self.git_rc, stdout="abc1234\n", stderr="")
        if argv[:2] == ["git", "show"]:
            return SimpleNamespace(
                returncode=self.git_rc, stdout=b"-- the committed SQL\n", stderr=b""
            )
        return SimpleNamespace(
            returncode=self.rc, stdout=self.out.encode(), stderr=self.err.encode()
        )


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise the measurement itself, with a fake runner."""
    monkeypatch.delenv(W.DISABLE_ENV, raising=False)


def test_the_committed_sql_goes_through_the_shared_command(live):
    run = _Run(out=_clean_r2())
    m = W.measure_r2(REPO, run=run)
    assert m.status == "PASS" and m.sql_blob == "abc1234" and m.look == "2026-09-24 22:25:35"
    (argv, stdin) = run.calls[-1]
    assert argv == shlex.split((REPO / W.R2_PSQL_FILE).read_text())
    assert stdin == b"-- the committed SQL\n", "HEAD's blob, byte for byte"
    assert [c[0][:2] for c in run.calls[:2]] == [["git", "rev-parse"], ["git", "show"]]
    assert run.calls[1][0] == ["git", "show", f"HEAD:{W.R2_SQL}"]


def test_the_production_capture_is_a_fail(live):
    m = W.measure_r2(REPO, run=_Run(out=PROD_R2))
    assert m.status == "FAIL" and "R2c FAIL" in m.detail


def test_a_failed_query_is_unmeasured(live):
    m = W.measure_r2(REPO, run=_Run(rc=2, err="psql: error: connection refused\n"))
    assert m.status is None and "rc=2" in m.detail and "connection refused" in m.detail


def test_unparseable_output_is_unmeasured_not_a_fail(live):
    """The scorecard files it FAIL; the gate must not read a broken instrument as a
    judgement, so it is UNMEASURED there (and R2_UNMEASURED refuses all the same)."""
    m = W.measure_r2(REPO, run=_Run(out="not,a,csv\n"))
    assert m.status is None and "unparseable" in m.detail


def test_the_sql_not_in_head_is_unmeasured(live):
    m = W.measure_r2(REPO, run=_Run(git_rc=128))
    assert m.status is None and "not in HEAD" in m.detail


def test_no_command_file_is_unmeasured(live, tmp_path):
    m = W.measure_r2(tmp_path, run=_Run(out=_clean_r2()))
    assert m.status is None and W.R2_PSQL_FILE in m.detail


@pytest.mark.parametrize("exc", [OSError("docker not found"), subprocess.TimeoutExpired("psql", 1)])
def test_a_command_that_cannot_run_is_unmeasured(live, exc):
    run = _Run(out=_clean_r2())

    def raising(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return run(argv, **kw)
        raise exc

    m = W.measure_r2(REPO, run=raising)
    assert m.status is None and type(exc).__name__ in m.detail


def test_off_means_nothing_runs(monkeypatch):
    monkeypatch.setenv(W.DISABLE_ENV, "off")
    run = _Run(out=_clean_r2())
    m = W.measure_r2(REPO, run=run)
    assert m.status is None and run.calls == []


def test_every_test_process_has_the_measurement_off():
    """The environment guard from tests/conftest.py, so a spawned process inherits it."""
    import os

    assert os.environ.get(W.DISABLE_ENV) == "off"


def test_the_meta_carries_blob_look_and_classifier(live):
    meta = W.measure_r2(REPO, run=_Run(out=_clean_r2())).meta()
    assert meta["sql_blob"] == "abc1234" and meta["look"] == "2026-09-24 22:25:35"
    assert meta["classifier"] == W.CLASSIFIER_VERSION and meta["status"] == "PASS"


# ── the round script ──────────────────────────────────────────────────────────────


def _weekly(monkeypatch, tmp_path, *extra: str) -> tuple[Any, list[Any]]:
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    tr._FACTORIES["weather"]().register_challenger(
        ChallengerSpec(name=BASE, parent_model_id="weather_v2")
    )
    calls: list[Any] = []
    seen: list[Any] = []

    def fake(repo_root: Path, **kw: Any) -> W.R2Measurement:
        calls.append(repo_root)
        return W.R2Measurement("PASS", "R2 pass", "abc1234", "2026-09-24 22:25:35")

    monkeypatch.setattr(W, "measure_r2", fake)
    mod = _round_script()
    real = mod.maybe_auto_promote
    monkeypatch.setattr(
        mod,
        "maybe_auto_promote",
        lambda t, **kw: (seen.append((t.r2_verdict, t.r2_meta)), real(t, **kw))[1],
    )
    argv = ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF, *extra]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert mod.main() == 0
    return calls, seen


def test_the_weekly_round_measures_r2_before_the_promote_step(tmp_path, monkeypatch, capsys):
    calls, seen = _weekly(monkeypatch, tmp_path)
    assert calls == [REPO], "once, from the checkout the script runs in"
    assert seen and seen[0][0] == "PASS" and seen[0][1]["sql_blob"] == "abc1234"
    assert "[tour-round] weather R2: PASS (R2 pass)" in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--dry-run", "--skip-promote"])
def test_no_promote_step_no_measurement(tmp_path, monkeypatch, flag):
    calls, _ = _weekly(monkeypatch, tmp_path, flag)
    assert calls == []


def test_a_measurement_that_raises_is_unmeasured(tmp_path, monkeypatch, capsys):
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    tr._FACTORIES["weather"]().register_challenger(
        ChallengerSpec(name=BASE, parent_model_id="weather_v2")
    )

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("docker socket")

    monkeypatch.setattr(W, "measure_r2", boom)
    monkeypatch.setattr(
        sys,
        "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF],
    )
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    assert (
        "[tour-round] weather R2: UNMEASURED (RuntimeError: docker socket)"
        in capsys.readouterr().out
    )


def test_without_a_patch_the_conftest_guard_leaves_it_unmeasured(tmp_path, monkeypatch, capsys):
    """No fake at all: the environment guard alone keeps the real command from running."""
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    tr._FACTORIES["weather"]().register_challenger(
        ChallengerSpec(name=BASE, parent_model_id="weather_v2")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF],
    )
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    assert (
        "weather R2: UNMEASURED (not measured: SIBYL_R2_MEASUREMENT=off)" in capsys.readouterr().out
    )


def test_f3_the_default_runner_is_refused_under_pytest(monkeypatch, tmp_path):
    """F3: a test that removes the environment guard still cannot reach the real command
    (CI runs on gmk, where the command's container is production). Only an injected
    runner measures.

    Inert on ANY tree: ``repo_root`` is an empty directory, so there is no command to
    run. A pre-F3 ``measure_r2`` bound its default runner at definition time, where no
    patch reaches it (there, pointed at the checkout, this test ran the real read-only
    command). The patch catches a default runner resolved at call time."""
    monkeypatch.delenv(W.DISABLE_ENV, raising=False)

    def never(*a: Any, **k: Any) -> Any:
        raise AssertionError("the default runner ran under pytest")

    monkeypatch.setattr(W.subprocess, "run", never)
    m = W.measure_r2(tmp_path)
    assert m.status is None and "refused under pytest" in m.detail
    assert W.measure_r2(REPO, run=_Run(out=_clean_r2())).status == "PASS", "control"
