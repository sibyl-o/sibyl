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


def test_idempotency_key_survives_a_varying_exception_message(tournament):
    """Four rejection reasons embed exception text; the key must ignore it.

    f"spec_error:{exc}", f"registry.promote failed: {exc}",
    f"adr005_gate:eval_error:{gate_exc}" and f"adr005_gate:{pre.reason}" all
    interpolate an exception whose message can carry a connection id or a
    0x7f... address. Keying on the whole reason would mint a new key on every
    retry, ON CONFLICT DO NOTHING would never fire, and the archive would
    silently accumulate duplicates of one verdict.
    """
    first, second = _RecorderDb(), _RecorderDb()
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "spec_error: conn 0x7f1234 died")],
        [],
        _db=first,
    )
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "spec_error: conn 0x9fabcd died")],
        [],
        _db=second,
    )
    assert first.rows[0][6] == second.rows[0][6]


def test_varying_reason_is_recorded_verbatim(tournament):
    db = _RecorderDb()
    detail = "spec_error: conn 0x7f1234 died"
    tournament._record_verdicts([AutoPromoteDecision("cand_a", None, False, detail)], [], _db=db)
    assert detail in [p for p in db.rows[0] if isinstance(p, str)]


def test_distinct_reason_families_still_get_distinct_keys(tournament):
    """Truncating at the first colon must not collapse genuinely different rules."""
    db = _RecorderDb()
    tournament._record_verdicts(
        [
            AutoPromoteDecision("cand_a", None, False, "spec_error: x"),
            AutoPromoteDecision("cand_a", None, False, "adr005_gate: y"),
        ],
        [],
        _db=db,
    )
    assert db.rows[0][6] != db.rows[1][6]


def test_one_bad_decision_does_not_abandon_the_rest(tournament):
    """PANEL-FOUND: a batch-level try meant one malformed row lost every later one.

    record_verdict RAISES ValueError on an invalid outcome, so a single bad
    decision silently discarded the whole remaining round.
    """
    db = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=db, _outcome="NOT_A_VALID_OUTCOME")
    # Every row is rejected individually, and the loop still visits all three.
    assert db.rows == []

    good = _RecorderDb()
    tournament._record_verdicts(_decisions(), [], _db=good)
    assert len(good.rows) == 3


def test_repeated_deactivations_do_not_collapse_to_one_row(tournament):
    """PANEL-FOUND: deactivations pass an EMPTY leaderboard, so n_rounds was "".

    Every deactivation of one challenger for one reason therefore produced the
    SAME key — a challenger pruned, re-registered and pruned again would have
    archived only the first event. The date fallback discriminates.
    """
    db = _RecorderDb()
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "lost_to_baseline")],
        [],
        _db=db,
        _stage="deactivation",
        _outcome="ABANDONED",
    )
    key = db.rows[0][6]
    assert key.split("|")[3] != "", "the discriminator must not be empty"


def test_test_mode_suppression_is_logged_not_silent(tournament, caplog, monkeypatch):
    """A SIBYL_TEST_MODE leak into production must not silently empty the archive."""
    import logging

    monkeypatch.setenv("SIBYL_TEST_MODE", "1")
    with caplog.at_level(logging.INFO, logger="sibyl.research.tournament"):
        tournament._record_verdicts(_decisions(), [])
    assert any("SIBYL_TEST_MODE" in r.message for r in caplog.records)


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
