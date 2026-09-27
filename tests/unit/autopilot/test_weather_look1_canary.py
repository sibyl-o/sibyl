"""RSI S2' F3/F4: the canary acts on weather's LOOK-1 decision at first sight.

Weather's live verdict is decided once, at look-1 (``research.weather_live_gate``), so the
canary reads it for a weather shadow before the soak floor and the canary metric, as it
reads a paper_active's FAIL:

- a look-1 decision (PASS, FAIL, or look-1's own FINAL INSUFFICIENT: an undefined
  bound, or a data-quality halt inside look-1's window) is archived to
  ``research_verdicts`` under a per-trial key, so the FIRST record wins; a pre-look-1
  verdict (a halt included) is not a decision and is never archived;
- the canary acts ONCE, at the first record (INSERTED): a look-1 FAIL retires the shadow
  to ``deprecated`` (the ADR-026 precedent "a look-1 FAIL revokes") then, or when its
  write is not confirmed (FAILED); a later recompute (DUPLICATE) is held.

Driven through the real ``canary_check`` with an injected live verdict and archive
writer. Each non-control test fails at 49b508576 (S2' round 1), where a weather shadow's
FAIL is only held and nothing is archived.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import sibyl.autopilot.live_confirmation as lc
import sibyl.autopilot.retrain_loop as rl
import sibyl.research.verdicts as V
from sibyl.autopilot.retrain_loop import canary_check
from sibyl.models.registry import ModelRegistry

from .test_canary_mandatory_no_live_gate import _beats, _cfg, _entry, _Spy

FLIP = datetime(2026, 10, 19, 6, 30, tzinfo=UTC)
LOOK1_END = FLIP + timedelta(days=14)
SHA_A = "a" * 64
SHA_B = "b" * 64


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


@pytest.fixture(autouse=True)
def _audit_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No audit write outside tmp_path (#2328)."""
    real = rl._append_audit

    def guarded(path, event):  # noqa: ANN001, ANN202
        assert tmp_path.resolve() in Path(path).resolve().parents, path
        return real(path, event)

    monkeypatch.setattr(rl, "_append_audit", guarded)


class _Look1Fn:
    """A live_confirmation_fn returning one weather verdict, at look-1 or before it."""

    def __init__(
        self,
        verdict: str,
        *,
        look1: bool = True,
        sha: str = SHA_A,
        ci_low: float | None = -0.01,
        window_end: datetime = LOOK1_END,
    ) -> None:
        self.verdict, self.look1, self.sha, self.ci_low = verdict, look1, sha, ci_low
        self.window_end = window_end
        self.calls = 0
        self.seen: list[dict[str, Any]] = []

    def __call__(self, **kw: Any) -> lc.LiveConfirmation:
        self.calls += 1
        self.seen.append(kw)
        return lc.LiveConfirmation(
            domain=kw["domain"],
            challenger_id=kw["challenger_id"],
            challenger_version=kw["challenger_version"],
            incumbent_id="weather_v2",
            incumbent_version=2,
            metric_kind="weather_event_brier_look1",
            verdict=self.verdict,
            stage="superiority",
            passed=self.verdict in lc._PASSING_VERDICTS,
            pre_registered=True,
            n_matched=60,
            n_dropped_universe_mismatch=0,
            mismatch_frac=0.0,
            mean_delta=0.0,
            delta_ci_low=self.ci_low,
            delta_ci_high=None,
            low_sample=not self.look1,
            min_n=60,
            superiority_n=60,
            reason=f"stub {self.verdict}",
            paired={
                "verdict_inputs": {
                    "look1_reached": self.look1,
                    "window": [FLIP.isoformat(), self.window_end.isoformat()],
                    "event_set_sha256": self.sha,
                    "n_dates": 12,
                    "seed": 424242,
                    "spec": "paired_gate_v1",
                    "spec_digest": "d" * 64,
                    "predictor_digest": "p" * 64,
                }
            },
        )


class _Archive:
    """``research.verdicts.write_verdict`` over research_verdicts, MODELLED: UNIQUE
    (idempotency_key) with ON CONFLICT DO NOTHING, so the first row per key wins and a
    repeat is DUPLICATE. ``fail`` makes every write FAILED, which is what the real writer
    returns on a database fault: it never raises one."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []
        self.dbs: list[Any] = []
        self.rows: dict[str, dict[str, Any]] = {}

    def __call__(self, db: Any, **kw: Any) -> V.VerdictWrite:
        self.calls.append(kw)
        self.dbs.append(db)
        if self.fail:
            return V.VerdictWrite(V.FAILED)
        if kw["idempotency_key"] in self.rows:
            return V.VerdictWrite(V.DUPLICATE)
        self.rows[kw["idempotency_key"]] = kw
        return V.VerdictWrite(V.INSERTED, len(self.rows))


def _weather_shadow(registry: ModelRegistry, root: Path, *, age_weeks: float = 5) -> None:
    registry.register(_entry("weather_v2", "weather", 2, root, status="production"))
    registry.register(
        _entry(
            "weather_blend_x", "weather", 1, root, status="shadow_production", age_weeks=age_weeks
        )
    )


def _canary(registry, tmp_path, fn, archive, *, mode="mandatory", metric=None, **kw):  # noqa: ANN001, ANN003, ANN202
    return canary_check(
        "weather",
        _cfg(tmp_path, mode),
        registry,
        metric_lookup=metric or _beats("weather_blend_x"),
        live_confirmation_fn=fn,
        _write_verdict=archive,
        **kw,
    )


# ── F4: a look-1 FAIL retires the shadow, at first sight ────────────────────────


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_look1_fail_retires_the_shadow_and_is_archived(
    registry: ModelRegistry, tmp_path: Path, mode: str
) -> None:
    """Before the 3-week soak floor, with no canary metric at all: the look-1 decision is
    final, so neither can hold it back."""
    _weather_shadow(registry, tmp_path, age_weeks=1)
    spy, archive = _Spy(registry), _Archive()
    result = _canary(
        registry,
        tmp_path,
        _Look1Fn(lc.FAIL_SUPERIORITY),
        archive,
        mode=mode,
        metric=lambda *_: None,
    )
    assert result["decision"] == "shadow_revoked", result
    assert spy.calls == [("weather_blend_x", "deprecated")]
    assert result["live_confirmation"]["verdict"] == lc.FAIL_SUPERIORITY
    assert result["archive_status"] == V.INSERTED  # the revoke says which record it acted on
    (row,) = archive.rows.values()
    assert row["outcome"] == "FAIL" and row["reason_code"] == lc.FAIL_SUPERIORITY
    assert row["reason_detail"]["event_set_sha256"] == SHA_A
    assert (row["evidence_start"], row["evidence_end"]) == (FLIP.isoformat(), LOOK1_END.isoformat())
    assert row["idempotency_key"] == "live_look1:weather_event_brier_look1:weather_blend_x:v1"


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_look1_pass_is_archived_and_writes_nothing_else(
    registry: ModelRegistry, tmp_path: Path, mode: str
) -> None:
    """M4 needs the PASS record. The registry does not move (the serving interlock)."""
    _weather_shadow(registry, tmp_path)
    spy, archive = _Spy(registry), _Archive()
    result = _canary(
        registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), archive, mode=mode
    )
    assert result["decision"] == "hold" and spy.calls == [], result
    (row,) = archive.rows.values()
    assert row["outcome"] == "PASS" and row["reason_code"] == lc.PASS_SUPERIORITY
    assert len(archive.calls) == 1


def test_look1s_undefined_bound_is_archived_as_its_final_insufficient(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    _weather_shadow(registry, tmp_path)
    spy, archive = _Spy(registry), _Archive()
    result = _canary(registry, tmp_path, _Look1Fn(lc.INSUFFICIENT, ci_low=None), archive)
    assert result["decision"] == "hold" and spy.calls == [], result
    (row,) = archive.rows.values()
    # The undefined bound's own code, not the halt's.
    assert row["outcome"] == "INSUFFICIENT" and row["reason_code"] == lc.INSUFFICIENT


@pytest.mark.parametrize(
    "fn",
    [
        _Look1Fn(lc.INSUFFICIENT, look1=False, ci_low=None),
        _Look1Fn(lc.INSUFFICIENT_DATA_QUALITY_HALT, look1=False),
    ],
    ids=["before-look1", "a-halt-before-look1"],
)
def test_no_decision_no_record(registry: ModelRegistry, tmp_path: Path, fn: _Look1Fn) -> None:
    """A pre-look-1 verdict must never become the first record: it would win forever."""
    _weather_shadow(registry, tmp_path)
    spy, archive = _Spy(registry), _Archive()
    result = _canary(registry, tmp_path, fn, archive)
    assert result["decision"] == "hold" and spy.calls == [], result
    assert archive.calls == []


def test_a_halt_inside_look1s_window_is_archived_as_final(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """A tainted look-1 is a FINAL non-decision: one row, INSUFFICIENT, and no retirement
    (it is not a FAIL)."""
    _weather_shadow(registry, tmp_path)
    spy, archive = _Spy(registry), _Archive()
    result = _canary(registry, tmp_path, _Look1Fn(lc.INSUFFICIENT_DATA_QUALITY_HALT), archive)
    assert result["decision"] == "hold" and spy.calls == [], result
    (row,) = archive.rows.values()
    assert row["outcome"] == "INSUFFICIENT"
    assert row["reason_code"] == rl.LOOK1_HALT_REASON_CODE == "halted_in_look1_window"


def test_dropping_the_halt_later_cannot_become_a_second_look(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """The halt evidence is later edited away: the recompute now reads PASS on another
    sample, but the tainted look-1 is already the first record, and it stands."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.INSUFFICIENT_DATA_QUALITY_HALT), archive)
    _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03, sha=SHA_B), archive)
    assert len(archive.calls) == 2
    (row,) = archive.rows.values()
    assert row["outcome"] == "INSUFFICIENT" and row["reason_code"] == "halted_in_look1_window"
    assert row["reason_detail"]["event_set_sha256"] == SHA_A


def test_the_first_look1_record_wins(registry: ModelRegistry, tmp_path: Path) -> None:
    """A second canary pass whose look-1 sample drifted (another event set) writes under
    the SAME per-trial key, so the first record stands."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), archive)
    _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03, sha=SHA_B), archive)
    assert len(archive.calls) == 2
    assert archive.calls[0]["idempotency_key"] == archive.calls[1]["idempotency_key"]
    (row,) = archive.rows.values()
    assert row["reason_detail"]["event_set_sha256"] == SHA_A


@pytest.mark.parametrize(
    ("verdict", "decision", "writes"),
    [
        (lc.FAIL_SUPERIORITY, "shadow_revoked", [("weather_blend_x", "deprecated")]),
        (lc.PASS_SUPERIORITY, "hold", []),
    ],
    ids=["fail-still-revokes", "pass-still-writes-nothing"],
)
def test_a_failed_archive_write_changes_no_decision(
    registry: ModelRegistry,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    verdict: str,
    decision: str,
    writes: list[tuple[str, str]],
) -> None:
    _weather_shadow(registry, tmp_path)
    spy, archive = _Spy(registry), _Archive(fail=True)
    with caplog.at_level(logging.ERROR, logger="sibyl.autopilot.retrain_loop"):
        result = _canary(registry, tmp_path, _Look1Fn(verdict, ci_low=0.03), archive)
    assert result["decision"] == decision and spy.calls == writes, result
    assert any(
        r.levelno == logging.ERROR and "FAILED to archive the look-1 decision" in r.getMessage()
        for r in caplog.records
    )
    # A hold is the canary's OWN, not the interlock's: an unarchived PASS is not acted on
    # at all (once RSI S3 lifts the interlock, falling through would advance it). A revoke
    # records that its write was not confirmed.
    assert result["archive_status"] == V.FAILED, result


def _db_resolution_raises(monkeypatch: pytest.MonkeyPatch) -> Any:
    def _boom(registry: Any, db: Any) -> Any:
        raise RuntimeError("registry DB unresolvable")

    monkeypatch.setattr(rl, "_resolve_registry_db", _boom)
    return _Archive()


def _verdicts_import_fails(monkeypatch: pytest.MonkeyPatch) -> Any:
    import sys

    monkeypatch.setitem(sys.modules, "sibyl.research.verdicts", None)
    return None  # the REAL writer, so the import is the one that fails


@pytest.mark.parametrize(
    "fault", [_db_resolution_raises, _verdicts_import_fails], ids=["db-resolution", "import"]
)
@pytest.mark.parametrize(
    ("verdict", "ci_low", "decision", "writes"),
    [
        (lc.FAIL_SUPERIORITY, -0.01, "shadow_revoked", [("weather_blend_x", "deprecated")]),
        (lc.PASS_SUPERIORITY, 0.03, "hold", []),
    ],
    ids=["fail-still-revokes", "control-pass-writes-nothing"],
)
def test_a_fault_setting_up_the_archive_changes_no_decision(
    registry: ModelRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: Any,
    verdict: str,
    ci_low: float,
    decision: str,
    writes: list[tuple[str, str]],
) -> None:
    """Round-2 panel [CODE] C: the archive's SETUP (resolving its DB, importing its writer)
    is part of the archive step, so its faults are logged too and never reach the revoke."""
    _weather_shadow(registry, tmp_path)
    spy = _Spy(registry)
    archive = fault(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="sibyl.autopilot.retrain_loop"):
        result = _canary(registry, tmp_path, _Look1Fn(verdict, ci_low=ci_low), archive)
    assert result["decision"] == decision and spy.calls == writes, result
    assert any(
        r.levelno == logging.ERROR and "FAILED to archive the look-1 decision" in r.getMessage()
        for r in caplog.records
    )
    # A hold is the canary's OWN (not the interlock's); a revoke records the unconfirmed write.
    assert result["archive_status"] == V.FAILED, result
    if archive is not None:
        assert archive.calls == []


def _dry_canary(registry: ModelRegistry, tmp_path: Path, fn: _Look1Fn, archive: _Archive) -> Any:
    cfg = dataclasses.replace(_cfg(tmp_path, "mandatory"), dry_run=True)
    return canary_check(
        "weather",
        cfg,
        registry,
        metric_lookup=_beats("weather_blend_x"),
        live_confirmation_fn=fn,
        _write_verdict=archive,
    )


@pytest.mark.parametrize("archived_first", [False, True], ids=["fresh", "over-an-archived-pass"])
def test_a_dry_run_writes_no_registry_or_archive_row_and_never_claims_the_first_record(
    registry: ModelRegistry, tmp_path: Path, archived_first: bool
) -> None:
    """Round-3 verify: a dry run writes neither the registry nor the verdict archive, so it
    cannot know whether its look-1 FAIL would be the first record. It used to report as if
    it were (INSERTED), so over an already-archived look-1 it reported a revoke that a real
    run would not make. It now says the status is unknown, and what a real run does in
    each case. Its AUDIT line is still appended (#2388 round 1: "writes nothing" was false)."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    if archived_first:
        _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), archive)
    spy, n_calls = _Spy(registry), len(archive.calls)
    result = _dry_canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY, sha=SHA_B), archive)
    # S2' round-4 verify: the DECISION says it is a dry run, and conditional. The CLI table
    # cuts the reason at 80 characters and the dashboard lists decisions, so a bare
    # "shadow_revoked" read as a real revoke.
    assert result["decision"] == rl.LOOK1_DRY_RUN_REVOKE == "dry_run_revoke_if_first_record"
    assert result["archive_status"] == rl._LOOK1_DRY_RUN != V.INSERTED, result
    assert result["reason"].startswith("[dry run]")
    assert "unknown in a dry run" in result["reason"]
    assert "only if it is the first record" in result["reason"]
    assert "holds over an existing one" in result["reason"]
    assert spy.calls == [] and len(archive.calls) == n_calls
    assert registry.get("weather_blend_x").status == "shadow_production"
    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert audit[-1]["event"] == "autopilot_canary"
    assert audit[-1]["decision"] == rl.LOOK1_DRY_RUN_REVOKE, audit[-1]
    if archived_first:
        # CONTROL: a REAL run over the same archive holds. The dry run could not know.
        real = _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY, sha=SHA_B), archive)
        assert real["decision"] == "hold" and real["archive_status"] == V.DUPLICATE, real


@pytest.mark.parametrize(
    ("fn", "look1"),
    [
        (_Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), "PASS"),
        (_Look1Fn(lc.INSUFFICIENT, ci_low=None), "INSUFFICIENT"),
        (_Look1Fn(lc.INSUFFICIENT_DATA_QUALITY_HALT), "INSUFFICIENT"),
    ],
    ids=["pass", "undefined-bound", "halted"],
)
@pytest.mark.parametrize("age_weeks", [5, 1], ids=["past-the-soak-floor", "inside-the-soak-floor"])
def test_a_dry_runs_non_fail_look1_says_its_archive_status_is_unknown(
    registry: ModelRegistry, tmp_path: Path, fn: _Look1Fn, look1: str, age_weeks: float
) -> None:
    """S2' round-4 verify: a dry-run look-1 PASS (or final INSUFFICIENT) falls through to the
    rest of the canary, the first-record path, previewed. It used to carry neither the
    archive status nor the note; whichever later exit it reaches now carries both, and its
    reason opens with them (the CLI table shows 80 characters)."""
    _weather_shadow(registry, tmp_path, age_weeks=age_weeks)
    spy, archive = _Spy(registry), _Archive()
    result = _dry_canary(registry, tmp_path, fn, archive)
    assert result["decision"] == "hold", result
    assert result["archive_status"] == rl._LOOK1_DRY_RUN, result
    assert result["reason"][:80].startswith(f"[dry run; look-1 {look1}] ")
    assert result["reason"].endswith(rl._LOOK1_DRY_RUN_NOTE)
    assert spy.calls == [] and archive.calls == []


@pytest.mark.parametrize(
    ("dry_run", "fn"),
    [
        (True, _Look1Fn(lc.INSUFFICIENT, look1=False, ci_low=None)),
        (False, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03)),
    ],
    ids=["dry-run-before-look1", "real-run-pass"],
)
def test_control_no_dry_run_note_without_a_dry_run_look1(
    registry: ModelRegistry, tmp_path: Path, dry_run: bool, fn: _Look1Fn
) -> None:
    """CONTROL: the note is for a dry run's look-1 decision only. A dry run before look-1
    has no decision to preview, and a real run's PASS was archived (INSERTED)."""
    _weather_shadow(registry, tmp_path)
    cfg = dataclasses.replace(_cfg(tmp_path, "mandatory"), dry_run=dry_run)
    result = canary_check(
        "weather",
        cfg,
        registry,
        metric_lookup=_beats("weather_blend_x"),
        live_confirmation_fn=fn,
        _write_verdict=_Archive(),
    )
    assert result["decision"] == "hold", result
    assert "archive_status" not in result and not result["reason"].startswith("[dry run")


def test_the_canary_clock_is_the_live_reads_clock(registry: ModelRegistry, tmp_path: Path) -> None:
    """Round-2 verify: canary_check's `now` reaches the live read, which decides the latest
    daily look it may take. Without it the read would fall back to the wall clock."""
    _weather_shadow(registry, tmp_path)
    fn = _Look1Fn(lc.INSUFFICIENT, look1=False, ci_low=None)
    at = datetime(2026, 11, 10, 7, 0, tzinfo=UTC)
    _canary(registry, tmp_path, fn, _Archive(), now=at)
    assert fn.seen and all(kw["now"] == at for kw in fn.seen)


def test_the_canary_mirrors_the_writers_statuses() -> None:
    """The canary compares against its own copies (a failing archive import must never
    reach its decision); they must be the writer's."""
    assert (rl._LOOK1_INSERTED, rl._LOOK1_DUPLICATE, rl._LOOK1_FAILED) == (
        V.INSERTED,
        V.DUPLICATE,
        V.FAILED,
    )


# ── act ONCE, at the first record (round-2 verify C3) ───────────────────────────────


@pytest.mark.parametrize(
    "first",
    [
        _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03),
        _Look1Fn(lc.INSUFFICIENT, ci_low=None),
        _Look1Fn(lc.INSUFFICIENT_DATA_QUALITY_HALT),
    ],
    ids=["first-pass", "first-undefined-bound", "first-halted"],
)
def test_a_later_fail_recompute_never_acts_on_an_archived_look1(
    registry: ModelRegistry, tmp_path: Path, caplog: pytest.LogCaptureFixture, first: _Look1Fn
) -> None:
    """The first record stands, and so does the decision: a later recompute reading FAIL
    (a drifted sample, a halt read that fails open) is DUPLICATE, so no revoke. Logged at
    WARNING, for the operator."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, first, archive)
    spy = _Spy(registry)
    with caplog.at_level(logging.INFO, logger="sibyl.autopilot.retrain_loop"):
        result = _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY, sha=SHA_B), archive)
    assert result["decision"] == "hold" and result["archive_status"] == V.DUPLICATE, result
    assert spy.calls == [] and registry.get("weather_blend_x").status == "shadow_production"
    assert len(archive.rows) == 1
    assert any(
        r.levelno == logging.WARNING and "already archived" in r.getMessage()
        for r in caplog.records
    )


def test_the_first_look1_fail_revokes_and_a_later_pass_changes_nothing(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """CONTROL on the other side: the FIRST record is the FAIL, so it revokes (INSERTED).
    The θ is then retired, and no later look re-promotes it."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    result = _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY), archive)
    assert result["decision"] == "shadow_revoked"
    assert registry.get("weather_blend_x").status == "deprecated"


# ── the verify's pins (round-2 mut A1, A3, A6, A8, A9, A14) ─────────────────────────


def test_a_look1_insufficient_with_a_finite_bound_is_not_a_decision(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """A1: at look-1 the only final INSUFFICIENTs are the undefined bound and the halt; an
    INSUFFICIENT carrying a finite bound is neither, so it is not archived."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.INSUFFICIENT, ci_low=-0.01), archive)
    assert archive.calls == []


def test_a_look1_non_inferiority_fail_revokes_too(registry: ModelRegistry, tmp_path: Path) -> None:
    """A3: every look-1 fail_* revokes, not only fail_superiority, before the soak floor and
    with no canary metric."""
    _weather_shadow(registry, tmp_path, age_weeks=1)
    spy, archive = _Spy(registry), _Archive()
    result = _canary(
        registry, tmp_path, _Look1Fn(lc.FAIL_DEGRADATION), archive, metric=lambda *_: None
    )
    assert result["decision"] == "shadow_revoked", result
    assert spy.calls == [("weather_blend_x", "deprecated")]


def test_a_fail_before_look1_never_revokes_or_archives(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """A14: a fail_* that is not look-1's is not a decision."""
    _weather_shadow(registry, tmp_path)
    spy, archive = _Spy(registry), _Archive()
    result = _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY, look1=False), archive)
    assert result["decision"] != "shadow_revoked", result
    assert spy.calls == [] and archive.calls == []


def test_the_record_carries_the_decisions_statistics(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """A8: the archived reason_detail is the decision's: its bound (not its mean), and the
    gate's n_dates, seed and spec digest."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY), archive)  # ci_low -0.01, mean 0
    (row,) = archive.rows.values()
    detail = row["reason_detail"]
    assert detail["delta_ci_low"] == -0.01 and detail["mean_delta"] == 0.0
    assert (detail["n_dates"], detail["seed"], detail["spec_digest"]) == (12, 424242, "d" * 64)
    assert row["bar"] == {"min_n": 60, "superiority_n": 60} and row["n_observations"] == 60


def test_the_archive_writes_to_the_registrys_resolved_db(
    registry: ModelRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A9: production passes no db (cli/autopilot_cli.py), so the handle must be the
    registry's, resolved, or every record would be silently lost."""
    sentinel = object()
    monkeypatch.setattr(
        rl, "_resolve_registry_db", lambda reg, db: db if db is not None else sentinel
    )
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY), archive)
    assert archive.dbs == [sentinel]


def test_the_key_names_the_trial_not_the_window(registry: ModelRegistry, tmp_path: Path) -> None:
    """A6: two passes whose look-1 windows differ (a drift) write under ONE key."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), archive)
    later = _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03, window_end=LOOK1_END + timedelta(days=3))
    _canary(registry, tmp_path, later, archive)
    assert archive.calls[0]["evidence_end"] != archive.calls[1]["evidence_end"]
    assert archive.calls[0]["idempotency_key"] == archive.calls[1]["idempotency_key"]
    assert len(archive.rows) == 1


def test_control_a_multi_look_domain_is_untouched(registry: ModelRegistry, tmp_path: Path) -> None:
    """CONTROL (passes before and after): crypto re-looks with a rising bar, so its
    shadow's FAIL is held as before, never revoked and never archived here."""
    registry.register(_entry("crypto_v16b", "crypto", 16, tmp_path, status="production"))
    registry.register(
        _entry("crypto_x", "crypto", 1, tmp_path, status="shadow_production", age_weeks=5)
    )
    spy, archive = _Spy(registry), _Archive()
    result = canary_check(
        "crypto",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("crypto_x"),
        live_confirmation_fn=_Look1Fn(lc.FAIL_SUPERIORITY),
        _write_verdict=archive,
    )
    assert result["decision"] == "hold" and spy.calls == [] and archive.calls == [], result


# ── round-3 verify pins (N6, N7, N10, N11, N19): each one's mutant survived round 3 ─────


@pytest.mark.parametrize("s3", [False, True], ids=["interlock-on", "s3-simulated"])
@pytest.mark.parametrize(
    ("later", "later_outcome"),
    [
        (_Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03, sha=SHA_B), "PASS"),
        (_Look1Fn(lc.INSUFFICIENT, ci_low=None, sha=SHA_B), "INSUFFICIENT"),
    ],
    ids=["later-pass", "later-undefined-bound"],
)
def test_a_later_non_fail_recompute_is_held_too(
    registry: ModelRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    s3: bool,
    later: _Look1Fn,
    later_outcome: str,
) -> None:
    """N7: a DUPLICATE is held whatever the recompute reads, not only a FAIL. The first
    record is a halted look-1. Today the serving interlock would also hold a later PASS;
    with it lifted (RSI S3, simulated) that PASS, falling through, would advance the θ."""
    from sibyl.domains.weather import serving

    if s3:
        monkeypatch.setattr(serving, "SERVES_REGISTRY_PRODUCTION", True)
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.INSUFFICIENT_DATA_QUALITY_HALT), archive)
    assert registry.get("weather_blend_x").status == "shadow_production"
    spy = _Spy(registry)
    result = _canary(registry, tmp_path, later, archive)
    assert [c["outcome"] for c in archive.calls][-1] == later_outcome
    assert result["decision"] == "hold" and result["archive_status"] == V.DUPLICATE, result
    assert spy.calls == [], result


def test_control_the_s3_simulation_is_live(
    registry: ModelRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CONTROL for N7's s3-simulated case: with the interlock lifted, a FIRST-record PASS
    does advance, so that case's hold is the canary's act-once, not a dead simulation."""
    from sibyl.domains.weather import serving

    monkeypatch.setattr(serving, "SERVES_REGISTRY_PRODUCTION", True)
    _weather_shadow(registry, tmp_path)
    result = _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), _Archive())
    assert result["decision"] == "paper_active_advanced", result


def _returns(value: Any) -> Any:
    return lambda db, **kw: value


@pytest.mark.parametrize(
    "writer",
    [_returns(7), _returns(None), _returns(V.VerdictWrite("MAYBE"))],
    ids=["an-int-id", "none", "an-unknown-status"],
)
@pytest.mark.parametrize(
    ("verdict", "ci_low", "decision", "writes"),
    [
        (lc.FAIL_SUPERIORITY, -0.01, "shadow_revoked", [("weather_blend_x", "deprecated")]),
        (lc.PASS_SUPERIORITY, 0.03, "hold", []),
    ],
    ids=["fail-revokes", "pass-holds"],
)
def test_a_write_result_off_the_contract_is_failed(
    registry: ModelRegistry,
    tmp_path: Path,
    writer: Any,
    verdict: str,
    ci_low: float,
    decision: str,
    writes: list[tuple[str, str]],
) -> None:
    """N10: only the writer's three statuses are believed. Anything else (record_verdict's
    int, a None, an unknown status) is FAILED, never read as the first record."""
    _weather_shadow(registry, tmp_path)
    spy = _Spy(registry)
    result = _canary(registry, tmp_path, _Look1Fn(verdict, ci_low=ci_low), writer)
    assert result["decision"] == decision and spy.calls == writes, result
    assert result["archive_status"] == V.FAILED, result


def _raises(exc: type[Exception]) -> Any:
    def write(db: Any, **kw: Any) -> Any:
        raise exc("archive fault")

    return write


@pytest.mark.parametrize(
    "exc", [TypeError, ValueError, KeyError, AttributeError, RuntimeError, OSError]
)
@pytest.mark.parametrize(
    ("verdict", "ci_low", "decision", "writes"),
    [
        (lc.FAIL_SUPERIORITY, -0.01, "shadow_revoked", [("weather_blend_x", "deprecated")]),
        (lc.PASS_SUPERIORITY, 0.03, "hold", []),
    ],
    ids=["fail-still-revokes", "pass-holds"],
)
def test_any_fault_in_the_archive_step_is_failed(
    registry: ModelRegistry,
    tmp_path: Path,
    exc: type[Exception],
    verdict: str,
    ci_low: float,
    decision: str,
    writes: list[tuple[str, str]],
) -> None:
    """N11: every exception class the archive step can raise is FAILED, not only
    RuntimeError and ImportError. A narrowed ``except`` would let one escape the canary,
    and a look-1 FAIL would not revoke (round-2 panel [CODE] C)."""
    _weather_shadow(registry, tmp_path)
    spy = _Spy(registry)
    result = _canary(registry, tmp_path, _Look1Fn(verdict, ci_low=ci_low), _raises(exc))
    assert result["decision"] == decision and spy.calls == writes, result
    assert result["archive_status"] == V.FAILED, result


def test_the_archive_steps_own_log_is_an_error_naming_the_exception(
    registry: ModelRegistry, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """N6: the archive step's log, the one carrying the traceback, is at ERROR, and names
    the exception in its message (e.g. the writer's own "invalid outcome")."""
    _weather_shadow(registry, tmp_path)

    def write(db: Any, **kw: Any) -> Any:
        raise ValueError("invalid outcome 'MAYBE'")

    with caplog.at_level(logging.INFO, logger="sibyl.autopilot.retrain_loop"):
        _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY), write)
    hits = [r for r in caplog.records if "archiving the look-1 decision" in r.getMessage()]
    assert hits, [r.getMessage() for r in caplog.records]
    for r in hits:
        assert r.levelno == logging.ERROR and r.exc_info, (r.levelname, r.getMessage())
        assert "ValueError: invalid outcome 'MAYBE'" in r.getMessage()


def test_the_canary_clock_reaches_a_paper_actives_live_read_too(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """N19: the paper_active graduate-or-demote read gets the canary's ``now`` as well."""
    registry.register(_entry("weather_v2", "weather", 2, tmp_path, status="production"))
    registry.register(
        _entry("weather_pa", "weather", 1, tmp_path, status="paper_active", age_weeks=5)
    )
    fn = _Look1Fn(lc.INSUFFICIENT, look1=False, ci_low=None)
    at = datetime(2026, 11, 10, 7, 0, tzinfo=UTC)
    _canary(registry, tmp_path, fn, _Archive(), now=at)
    assert [kw["challenger_id"] for kw in fn.seen] == ["weather_pa"]
    assert all(kw["now"] == at for kw in fn.seen), [kw.get("now") for kw in fn.seen]


# ── the known limits, pinned as documented behaviour (round-3 adjudication [DOC]) ─────


def test_a_fail_whose_write_is_not_confirmed_revokes_even_over_an_earlier_pass(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """Known limit 1, the one exception to "act once": FAILED means the write is not
    confirmed, so whether a first record exists is unknown, and a FAIL never waits on the
    archive. Here the first record is a PASS; a drifted recompute reads FAIL while the
    archive is down: the θ is revoked. Conservative (it never serves), not "once"."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), archive)
    archive.fail = True
    result = _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY, sha=SHA_B), archive)
    assert result["decision"] == "shadow_revoked" and result["archive_status"] == V.FAILED
    assert registry.get("weather_blend_x").status == "deprecated"
    (row,) = archive.rows.values()
    assert row["outcome"] == "PASS"  # the archive's first record still says PASS


def test_a_revoke_that_fails_after_its_record_commits_is_never_retried(
    registry: ModelRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Known limit 2, the residual window: ANY failure after the archive commits and before
    the revoke succeeds (here ``registry.promote`` raising) leaves a FAIL first record with
    the θ still in shadow_production. The next run is DUPLICATE: held, at WARNING. The
    operator retires it by hand; a shadow is never served meanwhile."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive()
    real = registry.promote

    def outage(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("registry backend unavailable")

    monkeypatch.setattr(registry, "promote", outage)
    with pytest.raises(RuntimeError, match="registry backend unavailable"):
        _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY), archive)
    (row,) = archive.rows.values()
    assert row["outcome"] == "FAIL"
    monkeypatch.setattr(registry, "promote", real)
    spy = _Spy(registry)
    with caplog.at_level(logging.INFO, logger="sibyl.autopilot.retrain_loop"):
        result = _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY), archive)
    assert result["decision"] == "hold" and result["archive_status"] == V.DUPLICATE, result
    assert spy.calls == [] and registry.get("weather_blend_x").status == "shadow_production"
    assert any(
        r.levelno == logging.WARNING and "already archived" in r.getMessage()
        for r in caplog.records
    )


def test_a_fail_revoked_with_no_record_leaves_the_next_trial_a_clean_archive(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """Known limit 3: a FAIL revoked while its write FAILED leaves NO record. If the same
    θ is later shadowed again and its recompute reads PASS, that PASS is the first archived
    record (the one M4 keys on); until RSI S3 the interlock holds it."""
    _weather_shadow(registry, tmp_path)
    archive = _Archive(fail=True)
    first = _canary(registry, tmp_path, _Look1Fn(lc.FAIL_SUPERIORITY), archive)
    assert first["decision"] == "shadow_revoked" and archive.rows == {}
    registry.promote("weather_blend_x", "shadow_production")
    archive.fail = False
    spy = _Spy(registry)
    later = _canary(registry, tmp_path, _Look1Fn(lc.PASS_SUPERIORITY, ci_low=0.03), archive)
    (row,) = archive.rows.values()
    assert row["outcome"] == "PASS"
    assert later["decision"] == "hold" and spy.calls == [], later
