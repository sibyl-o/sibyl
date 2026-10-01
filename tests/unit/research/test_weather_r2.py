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


# ── round 2, batch 2 (tau's verify at ce96de5ca): the measurement's survivors ────────


class _Run2(_Run):
    """``_Run``, plus every call's keyword arguments, and each git read's rc on its own."""

    def __init__(self, *, blob_rc: int = 0, show_rc: int = 0, **kw: Any) -> None:
        super().__init__(**kw)
        self.blob_rc, self.show_rc = blob_rc, show_rc
        self.kws: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **kw: Any) -> Any:
        self.kws.append(kw)
        r = super().__call__(argv, **kw)
        if argv[:2] == ["git", "rev-parse"] and self.blob_rc:
            return SimpleNamespace(returncode=self.blob_rc, stdout="", stderr="fatal\n")
        if argv[:2] == ["git", "show"] and self.show_rc:
            return SimpleNamespace(returncode=self.show_rc, stdout=b"", stderr=b"fatal\n")
        return r


@pytest.mark.parametrize("rc", [-9, -15, 1, 2])
def test_p_w1_any_non_zero_rc_is_unmeasured_even_with_clean_output(live, rc):
    """P-W1: a signal-killed psql has a NEGATIVE rc. Only 0 is a completed query; any
    other rc is UNMEASURED, even when its (partial) output would classify PASS."""
    m = W.measure_r2(REPO, run=_Run(out=_clean_r2(), rc=rc))
    assert m.status is None and f"rc={rc}" in m.detail


def test_p_w5_w10_w16_the_git_reads_are_exact(live):
    """The SQL is read from THIS repo's HEAD, the blob of that path, each read bounded."""
    run = _Run2(out=_clean_r2())
    assert W.measure_r2(REPO, run=run).status == "PASS"
    (a0, _), (a1, _), (_a2, stdin) = run.calls
    assert a0 == ["git", "rev-parse", "--short", f"HEAD:{W.R2_SQL}"]
    assert a1 == ["git", "show", f"HEAD:{W.R2_SQL}"]
    for kw in run.kws[:2]:
        assert kw["cwd"] == REPO and kw["timeout"] == 30 and kw["capture_output"] is True
    assert run.kws[2]["timeout"] == 300 and stdin == b"-- the committed SQL\n"


@pytest.mark.parametrize(("blob_rc", "show_rc"), [(128, 0), (0, 128), (128, 128)],
                         ids=["blob-fails", "show-fails", "both-fail"])  # fmt: skip
def test_p_w6_either_git_read_failing_is_unmeasured(live, blob_rc, show_rc):
    run = _Run2(out=_clean_r2(), blob_rc=blob_rc, show_rc=show_rc)
    m = W.measure_r2(REPO, run=run)
    assert m.status is None and "not in HEAD" in m.detail
    assert len(run.calls) == 2, "the query never ran"


@pytest.mark.parametrize("case", ["setup-phase", "measurement-env-on", "command-file-present"])
def test_p_w7_e1_e2_the_f3_refusal_has_no_bypass(monkeypatch, tmp_path, case):
    """P-W7 / E-1 / E-2: under pytest the DEFAULT runner is refused in every test phase,
    whatever ``SIBYL_R2_MEASUREMENT`` holds, and whether or not ``repo_root`` holds the
    command file.

    Inert on ANY tree: the module's ``subprocess.run`` is replaced by one that raises, so
    a bypassed guard fails this test and runs nothing; and ``repo_root`` is a temporary
    directory (no git repository) whose command is ``false``."""
    monkeypatch.delenv(W.DISABLE_ENV, raising=False)

    def never(*a: Any, **k: Any) -> Any:
        raise AssertionError("the default runner ran under pytest")

    monkeypatch.setattr(W.subprocess, "run", never)
    (tmp_path / "scripts").mkdir()
    (tmp_path / W.R2_PSQL_FILE).write_text("false\n")
    if case == "setup-phase":
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/unit/x.py::t (setup)")
    if case == "measurement-env-on":
        monkeypatch.setenv(W.DISABLE_ENV, "on")
    m = W.measure_r2(tmp_path)
    assert m.status is None and "refused under pytest" in m.detail


def test_p_w8_an_empty_command_file_is_unmeasured_and_nothing_runs(live, tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / W.R2_PSQL_FILE).write_text("\n")
    run = _Run(out=_clean_r2())
    m = W.measure_r2(tmp_path, run=run)
    assert m.status is None and "is empty" in m.detail and run.calls == []


@pytest.mark.parametrize("label", ["floor", "R2a", "R2c", "R2d"])
def test_p_w9_a_section_with_two_data_rows_is_unparseable(live, label):
    """P-W9: each single-row section must hold EXACTLY one data row (the scorecard's
    ``_ONE_KEYS``). The same row twice is ambiguous: UNMEASURED."""
    lines = _clean_r2().split("\n")
    i = next(n for n, ln in enumerate(lines) if ln.startswith(label + ","))
    out = "\n".join(lines[: i + 1] + [lines[i]] + lines[i + 1 :])
    m = W.measure_r2(REPO, run=_Run(out=out))
    assert m.status is None and f"rows_{label}(≠1)" in m.detail
    assert W.measure_r2(REPO, run=_Run(out=_clean_r2())).status == "PASS", "control"


def test_p_w13_a_column_name_the_scorecard_skips_is_skipped(live):
    """P-W13: a key whose name the scorecard's ``read`` loop would skip (here a hyphen) is
    skipped by the port too; a well-formed key beside it is kept."""
    lines = _clean_r2().split("\n")
    i = next(n for n, ln in enumerate(lines) if ln.startswith("c,events_with_venue_scalar"))
    lines[i] += ",bad-name"
    lines[i + 1] += ",7"
    parsed = W.parse_r2_csv("\n".join(lines))
    assert "R2d_bad-name" not in parsed and parsed["R2d_ambiguous"] == "0"


def test_p_w15a_a_failed_or_unrun_query_keeps_the_sql_blob(live):
    """The failure returns still name the SQL they would have run (D6 provenance)."""
    assert W.measure_r2(REPO, run=_Run(rc=2, err="psql: error: x\n")).sql_blob == "abc1234"
    run = _Run(out=_clean_r2())

    def raising(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return run(argv, **kw)
        raise OSError("docker not found")

    assert W.measure_r2(REPO, run=raising).sql_blob == "abc1234"


def test_p_w15b_no_look_line_is_none_not_empty(live):
    out = "\n".join(_clean_r2().split("\n")[2:])  # no look_utc header, no look row
    m = W.measure_r2(REPO, run=_Run(out=out))
    assert m.status == "PASS" and m.look is None


@pytest.mark.parametrize("exc", [OSError("git not found"), subprocess.TimeoutExpired("git", 30)])
def test_p_w15d_a_git_read_that_raises_is_unmeasured(live, exc):
    def raising(argv: list[str], **kw: Any) -> Any:
        raise exc

    m = W.measure_r2(REPO, run=raising)
    assert m.status is None and "git could not read" in m.detail


def test_p_w15e_the_meta_detail_is_capped_at_300():
    assert len(W.R2Measurement(None, "x" * 1000, None, None).meta()["detail"]) == 300


def test_p_w15f_the_error_line_is_picked_from_stderr_not_the_first_line(live):
    err = "Pseudo-terminal will not be allocated\npsql: error: connection to server failed\n"
    m = W.measure_r2(REPO, run=_Run(rc=2, err=err))
    assert "psql: error: connection to server failed" in m.detail
    assert "Pseudo-terminal" not in m.detail


def test_p_r3_a_measurement_that_raises_clears_a_stale_verdict(tmp_path, monkeypatch):
    """P-R3: the round's tournament may already carry a verdict (the instance is cached
    per process). A measurement that raises must leave it UNMEASURED, never the stale
    PASS."""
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
    t = tr.get_tournament("weather")
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    t.r2_verdict = "PASS"  # stale, from an earlier measurement in this process

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("docker socket")

    monkeypatch.setattr(W, "measure_r2", boom)
    monkeypatch.setattr(
        sys,
        "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF],
    )
    assert _round_script().main() == 0
    assert tr.get_tournament("weather") is t and t.r2_verdict is None


@pytest.mark.parametrize("value", ["2", None], ids=["two", "missing"])
def test_p_w12_an_unexpected_r2b_bad_is_never_pass(value):
    """P-W12 (latent): only R2b_bad == "0" parses; "2" or a missing key is unparseable,
    never PASS."""
    parsed = W.parse_r2_csv(_clean_r2())
    assert W.classify_r2(parsed)[0] == "PASS", "control"
    if value is None:
        del parsed["R2b_bad"]
    else:
        parsed["R2b_bad"] = value
    status, detail, ok = W.classify_r2(parsed)
    assert status != "PASS" and ok is False and "R2b-columns" in detail


def test_every_verdict_cte_reads_the_outcome_review_chronology():
    """#2394 round 3 (R3-REG-1): each of R2a, R2b and R2c reads its verdicts (``u``) after
    the ticker's LATEST review only from later usable finalized captures, so a pre-review
    verdict is never compared or certified. What the clause DOES is pinned on PostgreSQL
    (tests/integration/test_r2_weather_review_pg.py); this keeps a unit run from missing a
    copy that lost it."""
    sql = (REPO / W.R2_SQL).read_text()
    review = (
        "WITH rv AS (\n"
        "  SELECT requested_ticker, max(fetched_at) AS last_review\n"
        "  FROM venue_determination\n"
        "  WHERE domain = 'weather' AND fetch_error IS NULL AND attachment = 'confirmed'\n"
        "    AND lower(venue_status) IN ('disputed', 'amended')\n"
    )
    after = (
        "    AND (rv.last_review IS NULL\n"
        "         OR (lower(d.venue_status) = 'finalized' AND d.fetched_at > rv.last_review))\n"
    )
    assert sql.count("u AS (") == 3
    assert sql.count(review) == 3
    assert sql.count("LEFT JOIN rv ON rv.requested_ticker = d.requested_ticker") == 3
    assert sql.count(after) == 3
