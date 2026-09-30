"""ADR-026 M4, the writer half (PR-B round 5): a weather promotion's verdict records the
version its flip was BOUND to and the id of the trial ITS pre-registration created.

- PG registry: the INSERT runs inside the flip's own transaction (RSI S3a-1's
  ``transition(then=...)``), and its ``RETURNING trial_id`` is read there.
- JSON registry (best effort): the id comes from the fail-soft pre-registration after the
  flip.

M4 binds a promotion to exactly that trial. An EARLIER flip's trial (a conflict: the
INSERT returns no row) and a trial registered later are never borrowed.

Trial ids here are offset (100 + row), so no id equals a registry version by coincidence
(round 4: with id 1 == version 1, a swapped stamp survived).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from . import test_weather_transactional_flip as twf
from .test_tournament_live_prereg import FakePreregDb, _KeyTaken
from .test_weather_paired_gate import _good25, _v3_tour

FIRST_ID = FakePreregDb.FIRST_ID


class _OffsetCursor(twf._Cursor):
    """The flip's cursor: row i's ``RETURNING trial_id`` is 100 + i."""

    def execute(self, query: str, params: Any = None) -> None:
        super().execute(query, params)
        self._one = (FIRST_ID + len(self.reg.staged) - 1,)


class _ConflictCursor(twf._Cursor):
    """An EARLIER flip already froze this (model, version): ON CONFLICT DO NOTHING, so the
    INSERT writes nothing and returns no row."""

    def execute(self, query: str, params: Any = None) -> None:
        q = " ".join(query.split())
        assert q.startswith("INSERT INTO promotion_trial_registry"), q[:60]
        self._one = None


def _promote(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cursor: type = _OffsetCursor,
    pg: bool = True,
    prereg_db: Any = None,
    version: int | None = None,
    wrap: Any = None,
) -> tuple[Any, Any, Any, Any, dict[str, Any]]:
    """One weather gate promotion. Returns (tournament, registry, the registry the flip
    wrote through, the promoted decision, its archived PASS verdict)."""
    import sibyl.research.verdicts as V

    written: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: written.append(kw) or 1)
    monkeypatch.setattr(twf, "_Cursor", cursor)
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    if version is not None:
        reg.register(replace(reg.get(spec.name), version=version))
    target = twf._TxRegistry(reg) if pg else reg
    if wrap is not None:
        wrap(target, reg)
    decisions = t.auto_promote_eligible(
        t.compute_leaderboard(), target, _verdict_db=object(), _prereg_db=prereg_db
    )
    (promoted,) = [d for d in decisions if d.promoted]
    (verdict,) = [w for w in written if w["stage"] == "auto_promote" and w["outcome"] == "PASS"]
    return t, reg, target, promoted, verdict


def test_the_pg_flip_stamps_its_bound_version_and_its_own_insert_id(tmp_path, monkeypatch):
    """The trial is written inside the flip's transaction; the verdict carries that
    INSERT's own RETURNING id (the fake's first row: 100) and the version the flip was
    bound to, which is the trial's version too. Neither enters the verdict's idempotency
    key or its bar."""
    t, reg, tx, promoted, verdict = _promote(tmp_path, monkeypatch)
    version = int(reg.get(promoted.model_id).version)
    (trial,) = tx.prereg_rows
    assert trial[1] == version == promoted.model_version
    assert promoted.trial_id == FIRST_ID != promoted.model_version
    assert verdict["reason_detail"]["model_version"] == version
    assert verdict["reason_detail"]["trial_id"] == FIRST_ID
    # Round 6 (GLM): the causality premise. M4 compares the trial's registered_at with the
    # verdict's decided_at because both are the database's own now(): the writer never
    # supplies decided_at.
    assert verdict.get("decided_at") is None
    board = {e.challenger_name: e for e in t.compute_leaderboard()}
    entry, spec = board[promoted.challenger_name], t.state.challengers[promoted.challenger_name]
    bare = replace(promoted, model_version=None, trial_id=None)
    stamped_key = t._verdict_key(promoted, entry, spec, "auto_promote")
    assert stamped_key == t._verdict_key(bare, entry, spec, "auto_promote")
    assert verdict["idempotency_key"] == stamped_key
    assert verdict["bar"] == t._verdict_bar()


def test_a_pg_flip_whose_insert_conflicts_stamps_no_trial(tmp_path, monkeypatch):
    """ON CONFLICT DO NOTHING RETURNING: an earlier flip froze this (model, version), so
    the INSERT returns no row. The flip still commits (as on main), and its verdict names
    NO trial: that earlier trial is never this promotion's, and M4 fails it by name."""
    _, reg, tx, promoted, verdict = _promote(tmp_path, monkeypatch, cursor=_ConflictCursor)
    assert reg.get(promoted.model_id).status == "shadow_production" and tx.prereg_rows == []
    assert promoted.trial_id is None and "trial_id" not in verdict["reason_detail"]
    assert verdict["reason_detail"]["model_version"] == reg.get(promoted.model_id).version


@pytest.mark.parametrize("case", ["created", "insert-failed", "conflict"])
def test_the_json_flip_stamps_its_best_effort_trial(tmp_path, monkeypatch, case):
    """The JSON backend: the conditional flip, then the fail-soft pre-registration, bound
    to the same version. Its id is stamped when THAT call created the trial, and none
    when the insert failed or an earlier flip had frozen the key."""
    db = {"created": FakePreregDb(), "insert-failed": FakePreregDb(fail=True),
          "conflict": _KeyTaken()}[case]  # fmt: skip
    _, reg, _, promoted, verdict = _promote(tmp_path, monkeypatch, pg=False, prereg_db=db)
    version = int(reg.get(promoted.model_id).version)
    assert verdict["reason_detail"]["model_version"] == version == promoted.model_version
    assert verdict.get("decided_at") is None  # the database's now(), never the writer's
    if case == "created":
        (trial,) = db.rows
        assert trial[1] == version
        assert verdict["reason_detail"]["trial_id"] == promoted.trial_id == FIRST_ID
    else:
        assert promoted.trial_id is None and "trial_id" not in verdict["reason_detail"]


@pytest.mark.parametrize("pg", [True, False], ids=["pg", "json"])
def test_the_stamp_is_the_bound_version_not_a_read_after_the_flip(tmp_path, monkeypatch, pg):
    """The θ is re-registered right after the flip commits: the verdict and the trial
    still carry the version the flip was bound to, never a re-read's. Red on a stamp read
    from the registry after the flip, and (JSON) on a best-effort trial that re-reads."""

    def reregister_after_the_flip(tx: Any, reg: Any) -> None:
        real = tx.transition

        def transition(model_id: str, **kw: Any) -> bool:
            out = real(model_id, **kw)
            # A NEW row, as a PG re-read returns (the JSON registry's get hands out its
            # stored object, so an in-place edit would move the loop's read too).
            reg._entries[model_id] = replace(reg.get(model_id), version=kw["version"] + 1)
            return out

        tx.transition = transition

    db = None if pg else FakePreregDb()
    _, reg, tx, promoted, verdict = _promote(
        tmp_path, monkeypatch, pg=pg, prereg_db=db, wrap=reregister_after_the_flip
    )
    (trial,) = tx.prereg_rows if pg else db.rows
    assert int(reg.get(promoted.model_id).version) == trial[1] + 1  # it did move
    assert verdict["reason_detail"]["model_version"] == trial[1] == promoted.model_version


@pytest.mark.parametrize("pg", [True, False], ids=["pg", "json"])
def test_a_v0_promotion_stamps_version_0(tmp_path, monkeypatch, pg):
    """Version 0 is a real version. Its stamp is 0, never dropped as falsy and never 1."""
    db = None if pg else FakePreregDb()
    _, _, tx, promoted, verdict = _promote(tmp_path, monkeypatch, pg=pg, prereg_db=db, version=0)
    rows = tx.prereg_rows if pg else db.rows
    (trial,) = rows
    assert trial[1] == 0 == promoted.model_version
    assert verdict["reason_detail"]["model_version"] == 0
    assert verdict["reason_detail"]["trial_id"] == FIRST_ID


class _Attempt:
    """One transaction attempt's cursor: its pre-registration INSERT returns ``row``."""

    def __init__(self, row: tuple[int, ...] | None) -> None:
        self._row = row

    def execute(self, query: str, params: Any = None) -> None:
        q = " ".join(query.split())
        assert q.startswith("INSERT INTO promotion_trial_registry"), q[:60]

    def fetchone(self) -> tuple[int, ...] | None:
        return self._row


@pytest.mark.parametrize(
    ("second", "want"),
    [((FIRST_ID + 1,), FIRST_ID + 1), (None, None)],
    ids=["second-attempt-commits-its-own", "second-attempt-conflicts"],
)
def test_a_re_run_then_stamps_only_the_last_attempt(tmp_path, monkeypatch, second, want):
    """Round 6 (GLM, Kimi): ``transition()`` runs ``then=`` once today (no retry). If it
    ever re-ran it (a rolled-back first attempt, then a committed second), the stamp must
    be the LAST attempt's: its own INSERT's id, or none when that INSERT conflicted. Red on
    the first attempt's id, and on a conflict that keeps the stale first id."""

    def re_running(tx: Any, reg: Any) -> None:
        def transition(model_id: str, *, then: Any = None, **kw: Any) -> bool:
            then(_Attempt((FIRST_ID,)))  # attempt 1: INSERT returned 100, then rolled back
            then(_Attempt(second))  # attempt 2: the one that commits
            return bool(reg.transition(model_id, **kw))

        tx.transition = transition

    _, _, _, promoted, verdict = _promote(tmp_path, monkeypatch, wrap=re_running)
    assert promoted.trial_id == want
    assert verdict["reason_detail"].get("trial_id") == want
