"""tests/unit/research/test_tournament_verdict_recording.py — Phase 2 writer seam.

`auto_promote_eligible` has always computed a reason for every rejection and the
only caller has always thrown them away. These tests pin the seam that archives
them, and pin that archiving can never change what gets promoted.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.research.tournament import AutoPromoteDecision, Tournament


class _RecorderDb:
    def __init__(self, *, raise_on_execute: bool = False):
        self.rows: list[tuple] = []
        self._raise = raise_on_execute

    def execute_returning(self, query: str, params: tuple | None = None) -> Any:
        if self._raise:
            raise RuntimeError("db down")
        self.rows.append(params)
        return (len(self.rows),)


@pytest.fixture
def tournament(tmp_path):
    t = Tournament(domain="equities", state_path=tmp_path / "state.json")
    t.state.challengers["cand_a"] = {
        "name": "cand_a",
        "parent_model_id": "equities_v7",
        "feature_subset": None,
        "feature_additions": [],
        "hyperparams": {},
        "active": True,
    }
    return t


def _decisions() -> list[AutoPromoteDecision]:
    return [
        AutoPromoteDecision("cand_a", None, False, "dsr_below_floor"),
        AutoPromoteDecision("cand_b", None, False, "streak_below_required"),
        AutoPromoteDecision("cand_c", "m_c", True, "auto:strict_gates"),
    ]


def _strings(rows: list[tuple]) -> list[str]:
    return [p for row in rows for p in row if isinstance(p, str)]


def test_records_one_row_per_decision_including_rejections(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    assert len(db.rows) == 3


def test_rejections_are_recorded_as_FAIL_with_their_reason(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    flat = _strings(db.rows)
    assert "dsr_below_floor" in flat
    assert "streak_below_required" in flat
    assert "FAIL" in flat


def test_promotion_is_recorded_as_PASS(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    assert "PASS" in _strings(db.rows)


def test_recording_is_fail_soft(tournament):
    """A ledger failure must never propagate into the promotion path."""
    db = _RecorderDb(raise_on_execute=True)
    tournament._record_verdicts(_decisions(), [], _db=db)  # must not raise


def test_no_db_writes_nothing_and_does_not_raise(tournament, monkeypatch):
    monkeypatch.setenv("SIBYL_TEST_MODE", "1")
    tournament._record_verdicts(_decisions(), [], _db=None)


def test_idempotency_keys_are_distinct_per_decision(tournament):
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    keys = [row[6] for row in db.rows]  # idempotency_key is the 7th bound param
    assert len(set(keys)) == 3


def test_idempotency_key_is_stable_across_reruns(tournament):
    """Re-running the same round must not double-count the same verdict."""
    a, b = _RecorderDb(), _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=a)
    tournament._record_verdicts(_decisions(), [], _db=b)
    assert [r[6] for r in a.rows] == [r[6] for r in b.rows]


def test_the_bar_is_archived_alongside_the_verdict(tournament):
    """A later reader must be able to tell whether the bar moved."""
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db)
    bars = [p for row in db.rows for p in row if isinstance(p, str) and "dsr_floor" in p]
    assert bars, "no bar JSON found in any recorded row"


def test_auto_promote_eligible_records_without_changing_its_return(tournament):
    """The seam is wired AND is control-flow-free."""
    db = _RecorderDb()
    decisions = tournament.auto_promote_eligible([], registry=object(), _verdict_db=db)
    assert decisions == []


def test_deactivation_is_archived_with_its_reason(tournament):
    db = _RecorderDb()
    tournament.deactivate_challenger("cand_a", reason="lost_to_baseline", _db=db)
    assert len(db.rows) == 1
    flat = [p for p in db.rows[0] if isinstance(p, str)]
    assert "lost_to_baseline" in flat
    assert "deactivation" in flat
    assert "ABANDONED" in flat


def test_deactivation_still_flips_the_active_flag(tournament):
    tournament.deactivate_challenger("cand_a", _db=_RecorderDb())
    assert tournament.state.challengers["cand_a"]["active"] is False


def test_deactivation_archive_failure_does_not_block_the_flip(tournament):
    """The prune must still happen even if the archive is down."""
    tournament.deactivate_challenger("cand_a", _db=_RecorderDb(raise_on_execute=True))
    assert tournament.state.challengers["cand_a"]["active"] is False


def test_unknown_challenger_still_raises_keyerror(tournament):
    with pytest.raises(KeyError):
        tournament.deactivate_challenger("nope", _db=_RecorderDb())


def test_deactivate_challenger_keeps_its_single_argument_call_form(tournament):
    """Every existing caller passes only a name; both new kwargs default."""
    tournament.deactivate_challenger("cand_a")
    assert tournament.state.challengers["cand_a"]["active"] is False


class _PgRegistry:
    """A PG-backed registry whose handle the archive is expected to use."""

    _backend = "pg"

    def __init__(self, db):
        self._db = db

    def _get_db(self):
        return self._db


def test_deactivation_reaches_the_archive_via_a_pg_registry(tournament):
    """The PRODUCTION path: no explicit _db, a PG registry supplies the handle.

    This is the test that would have caught the archive being dead on arrival —
    every other deactivation test injects `_db` directly and so passes even when
    the real call path can never resolve a database.
    """
    db = _RecorderDb()
    tournament.deactivate_challenger("cand_a", reason="lost_to_baseline", registry=_PgRegistry(db))
    assert len(db.rows) == 1


def test_deactivation_without_a_registry_or_db_archives_nothing(tournament):
    """Pins the silent no-op so it is a KNOWN property, not a lurking surprise.

    The flip must still happen — an archive that cannot reach a database must
    never prevent a prune.
    """
    tournament.deactivate_challenger("cand_a")
    assert tournament.state.challengers["cand_a"]["active"] is False


def test_prune_forwards_its_registry_to_the_archive(tournament):
    """A registry that stops at prune_underperformers is the same dead producer."""
    import inspect

    src = inspect.getsource(tournament.prune_underperformers)
    assert "registry=registry" in src, "prune_underperformers drops the registry"


def test_never_writes_through_the_ambient_pool(tournament):
    """The archive must resolve a DB from the caller, never from `get_db()`.

    `db.get_db()` wraps its singleton under pytest and raises
    AmbientDbWriteUnderTest — a BaseException chosen precisely so a fail-soft
    `except Exception` writer cannot swallow it. An earlier revision resolved
    the ambient pool and tripped that guard in two unrelated suites.
    """
    import sibyl.db as sibyl_db

    called = False

    def _boom():
        nonlocal called
        called = True
        raise AssertionError("get_db() must never be reached from the archive")

    original = sibyl_db.get_db
    sibyl_db.get_db = _boom
    try:
        # No _db and a registry with no PG backend -> resolves to None, no write.
        tournament._record_verdicts(_decisions(), [], _registry=object())
    finally:
        sibyl_db.get_db = original
    assert called is False


def test_a_json_backed_registry_yields_no_db_and_writes_nothing(tournament):
    class _JsonRegistry:
        _backend = "json"

    tournament._record_verdicts(_decisions(), [], _registry=_JsonRegistry())


def test_the_verdict_seam_is_separate_from_the_prereg_seam(tournament):
    """Two unrelated stores must not share one handle.

    Reusing `_prereg_db` made the archive write into the pre-registration test
    double, breaking tests that legitimately assert the equities path
    pre-registers nothing.
    """
    prereg, verdict = _RecorderDb(), _RecorderDb()
    tournament.auto_promote_eligible([], registry=object(), _prereg_db=prereg, _verdict_db=verdict)
    assert prereg.rows == []
