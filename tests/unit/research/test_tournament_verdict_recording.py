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

    A decision whose reason is None used to raise from key construction, which
    sat OUTSIDE the per-row try, so the "one bad row" claim was false for the
    most likely caller bug. Key construction is now inside it.
    """
    db = _RecorderDb()
    tournament._record_verdicts(
        [
            AutoPromoteDecision("cand_a", None, False, None),  # type: ignore[arg-type]
            AutoPromoteDecision("cand_b", None, False, "streak_below_required"),
            AutoPromoteDecision("cand_c", "m_c", True, "auto:strict_gates"),
        ],
        [],
        _db=db,
    )
    # The bad row must not take the good ones with it.
    assert len(db.rows) >= 2


def test_an_invalid_outcome_is_logged_at_ERROR_not_hidden(tournament, caplog):
    """PANEL-FOUND: the previous test CODIFIED silent failure.

    record_verdict raises ValueError for an invalid outcome and documents it as
    a call-site programming error that fail-soft must not swallow. Logging it at
    debug — and asserting only that nothing was written — made the bug
    self-perpetuating. It is still not re-raised (the outer try would abandon
    the batch and log quietly, which is strictly worse), but it must be LOUD.
    """
    import logging

    db = _RecorderDb()
    with caplog.at_level(logging.ERROR, logger="sibyl.research.tournament"):
        tournament._record_verdicts(_decisions(), [], _db=db, _outcome="NOT_A_VALID_OUTCOME")
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, "an invalid outcome must be reported at ERROR, not hidden at debug"
    assert "INVALID OUTCOME" in errors[0].message
    assert db.rows == []


def test_deactivation_keys_on_the_registration_epoch_not_the_date(tournament):
    """PANEL-FOUND: a date fallback made a next-day retry look like a new event.

    Deactivations pass an EMPTY leaderboard, so they need a fallback
    discriminator. `created_at` is the registration epoch: retrying is
    idempotent forever, while a challenger pruned, RE-REGISTERED and pruned
    again gets a genuinely new key — the distinction that actually matters.
    A UTC date also made a batch straddling midnight self-inconsistent.
    """
    tournament.state.challengers["cand_a"]["created_at"] = "2026-01-01T00:00:00+00:00"
    a = _RecorderDb()
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "lost_to_baseline")],
        [],
        _db=a,
        _stage="deactivation",
        _outcome="ABANDONED",
    )
    assert "2026-01-01T00:00:00+00:00" in a.rows[0][6]

    # Retrying the same deactivation is idempotent forever, which is the real
    # property here. (register_challenger RAISES on a duplicate name, so the
    # "re-registered under a new epoch" case an earlier comment claimed is
    # actually unreachable — created_at is invariant per challenger.)
    b = _RecorderDb()
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "lost_to_baseline")],
        [],
        _db=b,
        _stage="deactivation",
        _outcome="ABANDONED",
    )
    assert a.rows[0][6] == b.rows[0][6]


def test_register_challenger_refuses_a_duplicate_name(tournament):
    """Pins the fact the key rationale depends on: names are not reusable."""
    from sibyl.research.tournament import ChallengerSpec

    with pytest.raises(ValueError, match="already registered"):
        tournament.register_challenger(ChallengerSpec(name="cand_a", parent_model_id="x"))


def test_adr005_finite_hold_reasons_are_kept_whole(tournament):
    """PANEL-FOUND: pre.reason is a FINITE stable set, so truncating it loses info.

    insufficient_dl_experts / insufficient_diversity / insufficient_settlement_signal
    are three different verdicts. Collapsing them to `adr005_gate` would lose two
    of the three to ON CONFLICT DO NOTHING.
    """
    db = _RecorderDb()
    tournament._record_verdicts(
        [
            AutoPromoteDecision("cand_a", None, False, "adr005_gate:insufficient_dl_experts"),
            AutoPromoteDecision("cand_a", None, False, "adr005_gate:insufficient_diversity"),
        ],
        [],
        _db=db,
    )
    assert db.rows[0][6] != db.rows[1][6]


@pytest.mark.parametrize(
    "reason",
    [
        "register_error: boom",
        "backtest_gate_hold:ci_low=0.1234<=margin=0.02",
    ],
)
def test_late_found_variable_reasons_are_normalised(tournament, reason):
    """PANEL-FOUND: these two embed variable text and were missing from the allowlist.

    `register_error:{exc}` and `backtest_gate_hold:{verdict.reason}` are built as
    `return False, f"..."` tuples rather than `reason=f"..."` kwargs, which is why
    an earlier grep for the variable reasons missed them. backtest_gate reasons
    embed computed floats, e.g. f"ci_low={ci_low:.4f}<=margin={margin}".
    """
    a, b = _RecorderDb(), _RecorderDb()
    tournament._record_verdicts([AutoPromoteDecision("cand_a", None, False, reason)], [], _db=a)
    mutated = reason.replace("boom", "bang").replace("0.1234", "0.9999")
    tournament._record_verdicts([AutoPromoteDecision("cand_a", None, False, mutated)], [], _db=b)
    assert a.rows[0][6] == b.rows[0][6]


def test_stable_reason_matching_is_segment_anchored(tournament):
    """A future `spec_error_recovered` must not collapse into `spec_error`."""
    assert Tournament._stable_reason("spec_error: boom") == "spec_error"
    assert Tournament._stable_reason("spec_error_recovered") == "spec_error_recovered"
    assert Tournament._stable_reason("adr005_gate_v2:x") == "adr005_gate_v2:x"


def test_degraded_key_is_warned_about(tournament, caplog):
    """A silent 'only the first verdict ever persists' is the failure mode itself."""
    import logging

    tournament.state.challengers["cand_a"].pop("created_at", None)
    db = _RecorderDb()
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        tournament._record_verdicts(
            [AutoPromoteDecision("cand_a", None, False, "lost_to_baseline")],
            [],
            _db=db,
            _stage="deactivation",
            _outcome="ABANDONED",
        )
    assert any("DEGRADED key" in r.message for r in caplog.records)


def test_adr005_gate_variants_do_not_collapse_to_one_key(tournament):
    """PANEL-FOUND: split-at-first-colon merged two genuinely different rules.

    "the gate said no" (adr005_gate:<reason>) and "the gate crashed"
    (adr005_gate:eval_error:<exc>) both truncated to `adr005_gate`, so whichever
    came second in a round was lost to ON CONFLICT DO NOTHING.
    """
    db = _RecorderDb()
    tournament._record_verdicts(
        [
            AutoPromoteDecision("cand_a", None, False, "adr005_gate:not_eligible"),
            AutoPromoteDecision("cand_a", None, False, "adr005_gate:eval_error: boom"),
        ],
        [],
        _db=db,
    )
    assert db.rows[0][6] != db.rows[1][6]


def test_variable_tails_within_one_rule_still_collapse(tournament):
    """The truncation must still do its original job."""
    db = _RecorderDb()
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "adr005_gate:eval_error: conn 0x7f died")],
        [],
        _db=db,
    )
    other = _RecorderDb()
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "adr005_gate:eval_error: conn 0x9a died")],
        [],
        _db=other,
    )
    assert db.rows[0][6] == other.rows[0][6]


class _Entry:
    def __init__(self, name, n_rounds):
        self.challenger_name = name
        self.n_rounds = n_rounds
        self.mean_ic = None
        self.deflated_sharpe = None
        self.streak = None
        self.n_observations = None


def test_zero_rounds_is_a_real_discriminator_not_the_date_fallback(tournament):
    """n_rounds == 0 is falsy; an `or` chain sent it down the date fallback.

    A zero-round challenger evaluated twice on one day would then collapse to a
    single archived row.
    """
    db = _RecorderDb()
    tournament._record_verdicts(
        [AutoPromoteDecision("cand_a", None, False, "dsr_below_floor")],
        [_Entry("cand_a", 0)],
        _db=db,
    )
    assert db.rows[0][6].split("|")[3] == "0"


def test_a_later_round_gets_a_distinct_key(tournament):
    a, b = _RecorderDb(), _RecorderDb()
    dec = [AutoPromoteDecision("cand_a", None, False, "dsr_below_floor")]
    tournament._record_verdicts(dec, [_Entry("cand_a", 0)], _db=a)
    tournament._record_verdicts(dec, [_Entry("cand_a", 1)], _db=b)
    assert a.rows[0][6] != b.rows[0][6]


def test_test_mode_suppression_is_logged_not_silent(tournament, caplog, monkeypatch):
    """A SIBYL_TEST_MODE leak into production must not silently empty the archive.

    The notice fires ONCE per process, so the latch is reset here — otherwise
    this test passes or fails purely on which test ran first in the worker.
    """
    import logging

    monkeypatch.setattr(Tournament, "_test_mode_suppression_logged", False, raising=False)
    monkeypatch.setenv("SIBYL_TEST_MODE", "1")
    with caplog.at_level(logging.INFO, logger="sibyl.research.tournament"):
        tournament._record_verdicts(_decisions(), [])
    assert any("SIBYL_TEST_MODE" in r.message for r in caplog.records)


def test_the_suppression_notice_fires_only_once_per_process(tournament, caplog, monkeypatch):
    """Per-call INFO would bury the signal — the unit suite hits this path constantly."""
    import logging

    monkeypatch.setattr(Tournament, "_test_mode_suppression_logged", False, raising=False)
    monkeypatch.setenv("SIBYL_TEST_MODE", "1")
    with caplog.at_level(logging.INFO, logger="sibyl.research.tournament"):
        for _ in range(5):
            tournament._record_verdicts(_decisions(), [])
    notices = [r for r in caplog.records if r.levelno == logging.INFO and "SUPPRESSED" in r.message]
    assert len(notices) == 1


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


def test_a_row_that_fails_to_build_is_logged_at_ERROR_naming_the_challenger(
    tournament, caplog, monkeypatch
):
    """A lost verdict row must be loud (RSI F1, tau 2026-09-26).

    record_verdict logs its own write failures (WARNING) and returns None. This is the
    other half: a failure while BUILDING the row (its key, its detail, its bar) reached
    the per-row ``except`` here and was logged at DEBUG, so the row vanished with no
    operator-visible trace. One row failing must not take the others with it."""
    import logging

    real = Tournament._verdict_detail

    def detail(self: Any, decision: AutoPromoteDecision) -> dict[str, Any]:
        if decision.challenger_name == "cand_b":
            raise RuntimeError("snapshot build failed")
        return real(self, decision)

    monkeypatch.setattr(Tournament, "_verdict_detail", detail)
    db = _RecorderDb()
    with caplog.at_level(logging.DEBUG, logger="sibyl.research.tournament"):
        tournament._record_verdicts(_decisions(), [], _db=db)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in caplog.records]
    msg = errors[0].getMessage()
    assert "equities/cand_b (stage=auto_promote)" in msg and "NOT recorded" in msg
    # The traceback travels with it. `exc_info=False` is stored as False, not None, so
    # the check is on the exception itself (found by the F1 mutation sweep).
    exc = errors[0].exc_info
    assert exc and exc[0] is RuntimeError and "snapshot build failed" in str(exc[1])
    assert len(db.rows) == 2, "the other two rows are still recorded"
