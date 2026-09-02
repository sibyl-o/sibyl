"""A decision is a COUNTER on the forecast row, never a new row.

Crypto traded for six weeks recording zero decisions (final day: 1007 signals, 40
approved, 12 filled, zero decision rows). The obvious repair — insert a row at the
post-approval site — is wrong twice, and panel review was unanimous on both:

* **Unbounded.** Approvals are not rare, only rare on the day we measured. A
  mispricing outliving its order TTL re-approves the same contract every cycle:
  ~200 contracts x ~100 cycles/day is ~20k rows/day for ONE economic decision.
* **It corrupts the measurement it enables.** `_SCALAR_LEDGER_SELECT` (the crypto
  RPS reader) selects every row for an event ticker WITHOUT filtering
  `record_only`. A decision row for a traded bracket would join that partition as
  an extra leg carrying a different `predicted_prob`, so it stops telescoping to
  Sigma-p ~= 1 and RPS is scored over a corrupted ladder.

WHAT THESE UNIT TESTS CAN AND CANNOT PROVE. They exercise the guard conditions and
the fail-soft contract against an in-memory double. They CANNOT prove the SQL is
correct — a fake that does not model the engine cannot catch an engine-level bug,
and this repo has been burned by exactly that. The real behaviour (counter
increments, COALESCE on first_approved_at, open-rows-only) is pinned by the
`@pytest.mark.integration` test at the bottom, which runs against Postgres.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
EARLIER = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)
LATER = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _neutralize_ambient_db(request, monkeypatch):
    """Keep the DB-free tests hermetic against the ambient ``get_db()`` singleton.

    Same pattern as ``test_alpha_event_ledger.py``. The fail-soft tests pass
    ``db=None`` on purpose, and without this the ``_db`` property resolves the
    shared singleton — so "no DB" would mean "the developer's populated local
    Postgres", and the assertion would pass or fail by host. Skipped for the
    integration test, which legitimately wants a real connection.
    """
    if request.node.get_closest_marker("integration") is not None:
        return
    import sibyl.db

    def _unavailable():
        raise RuntimeError("ambient DB neutralized for DB-free unit tests")

    monkeypatch.setattr(sibyl.db, "get_db", _unavailable)


class _RecordingDb:
    """Captures the statement and params. Models nothing else, on purpose."""

    def __init__(self, result: tuple | None = (1,), raises: bool = False) -> None:
        self.result = result
        self.raises = raises
        self.calls: list[tuple[str, tuple]] = []

    def execute_returning(self, sql: str, params: tuple) -> Any:
        self.calls.append((sql, params))
        if self.raises:
            raise RuntimeError("boom")
        return self.result


def _ledger(db: Any) -> AlphaEventLedger:
    return AlphaEventLedger(db=db)


def _approve(ledger: AlphaEventLedger, **kw: Any) -> int:
    base = dict(contract_id="KXBTCD-1", model_id="crypto_v16b", model_version=0, approved_at=NOW)
    base.update(kw)
    return ledger.record_approval(**base)


class TestTheContract:
    def test_it_reports_how_many_rows_it_touched(self):
        db = _RecordingDb(result=(3,))
        assert _approve(_ledger(db)) == 3

    def test_it_targets_only_OPEN_unbacktested_rows(self):
        """A settled row's decision already happened; re-counting it would rewrite
        history. Backtest rows are excluded everywhere else in this ledger."""
        db = _RecordingDb()
        _approve(_ledger(db))
        sql, _ = db.calls[0]
        assert "settled_at IS NULL" in sql
        assert "is_backtest" in sql

    def test_it_INCREMENTS_rather_than_setting(self):
        db = _RecordingDb()
        _approve(_ledger(db))
        sql, _ = db.calls[0]
        assert "approval_count = approval_count + 1" in sql, (
            "assignment would lose every prior approval — the count IS the record"
        )

    def test_first_approved_at_is_written_once(self):
        """COALESCE, so 'first' keeps meaning first across later approvals."""
        db = _RecordingDb()
        _approve(_ledger(db))
        sql, _ = db.calls[0]
        assert "COALESCE(first_approved_at" in sql

    def test_it_keys_on_the_contract_not_a_prediction_id(self):
        """Crypto's traded signal carries no prediction_id: its pre-gate write is
        suppressed, and the ladder pass mints ids for synthesized per-bracket
        signals instead. Keying on prediction_id would silently no-op for the one
        domain this repair exists for."""
        db = _RecordingDb()
        _approve(_ledger(db))
        _, params = db.calls[0]
        # Asserted on the PARAMS, not the SQL text: the statement now selects a
        # prediction_id internally to target exactly one row, which is fine. What
        # must stay true is that the CALLER never has to supply one.
        assert "KXBTCD-1" in params and "crypto_v16b" in params


class TestExactlyOneRowIsStamped:
    """An approval is one event; settlement is a fact about the contract.

    `mark_settled_forecasts` updates every open row and is right to — a forecast
    left unsettled stays open forever. Copying that symmetry here would be wrong:
    a live query found ONE crypto contract with 85 open rows, so incrementing all
    would report 85 approvals for one decision and stamp `first_approved_at` onto
    generations that predate it by weeks.
    """

    def test_it_limits_to_a_single_row(self):
        db = _RecordingDb()
        _approve(_ledger(db))
        sql, _ = db.calls[0]
        assert "LIMIT 1" in sql

    def test_it_targets_the_row_the_READER_resolves(self):
        """The binary series is DISTINCT ON (contract_id) ORDER BY predicted_at
        ASC. Stamping the newest forecast would be better attribution and totally
        invisible to the gate."""
        db = _RecordingDb()
        _approve(_ledger(db))
        sql, _ = db.calls[0]
        assert "ORDER BY predicted_at ASC" in sql

    def test_timestamps_cannot_invert_under_out_of_order_arrival(self):
        """Two approvals can reach the row out of order; 'first' must not become
        later than 'last'."""
        db = _RecordingDb()
        _approve(_ledger(db))
        sql, _ = db.calls[0]
        assert "LEAST(" in sql and "GREATEST(" in sql


class TestAnUnmatchedApprovalIsCounted:
    """ "A measurement instrument must NEVER lose data silently" — the comment
    already on this class's health counters. An approval with no forecast row to
    count against is exactly that loss, and it is NOT rare: crypto's ladder writes
    at END of cycle while approvals fire DURING it, so a contract's first tracked
    cycle has no row yet. New listings are where mispricings cluster, so the loss
    is biased rather than random.
    """

    def test_no_matching_row_increments_the_counter(self):
        ledger = _ledger(_RecordingDb(result=(0,)))
        assert _approve(ledger) == 0
        assert ledger.unmatched_approvals == 1

    def test_a_successful_increment_does_not(self):
        ledger = _ledger(_RecordingDb(result=(1,)))
        _approve(ledger)
        assert ledger.unmatched_approvals == 0


class TestFailSoft:
    """Recording a decision must never break the decision."""

    def test_no_db_is_zero_not_an_exception(self):
        assert _approve(_ledger(None)) == 0

    def test_a_missing_model_version_is_zero(self):
        """None version cannot address a row; guessing one would touch the wrong
        model's forecast."""
        db = _RecordingDb()
        assert _approve(_ledger(db), model_version=None) == 0
        assert db.calls == [], "must not issue a query it cannot key"

    def test_a_db_error_is_swallowed_and_reported_as_zero(self):
        assert _approve(_ledger(_RecordingDb(raises=True))) == 0

    def test_no_matching_open_row_is_zero(self):
        assert _approve(_ledger(_RecordingDb(result=(0,)))) == 0


@pytest.mark.integration
def test_approval_counter_against_real_pg():
    """The test that can actually prove it — the fake above cannot.

    Pins the three behaviours the SQL is responsible for: the counter increments
    across repeated approvals rather than adding rows, `first_approved_at` is
    stable while `last_approved_at` moves, and a settled row is not touched.
    Cleans up after itself; skips when PG is unavailable.
    """
    from sibyl.db import SibylDatabase

    try:
        db = SibylDatabase.from_env()
        db.execute_returning("SELECT 1", ())
    except Exception:  # noqa: BLE001
        pytest.skip("no reachable Postgres")

    ledger = AlphaEventLedger(db=db)
    cid = "TEST-APPROVAL-COUNTER-066"
    db.execute("DELETE FROM alpha_event_ledger WHERE contract_id = %s", (cid,))
    try:
        model_id, model_version = _seed_open_row(db, cid)

        first = ledger.record_approval(
            contract_id=cid, model_id=model_id, model_version=model_version, approved_at=NOW
        )
        assert first == 1

        later = datetime(2026, 9, 1, 13, 0, tzinfo=UTC)
        for _ in range(4):
            ledger.record_approval(
                contract_id=cid, model_id=model_id, model_version=model_version, approved_at=later
            )

        # A SETTLED row for the same contract must be untouched: its decision has
        # already happened, and counting it again rewrites history. Seeded here
        # because mutation-testing showed the guard was unexercised — removing
        # `settled_at IS NULL` reddened nothing without it.
        db.execute(
            "INSERT INTO alpha_event_ledger "
            "(prediction_id, model_id, model_version, domain, contract_id, predicted_prob, "
            " predicted_at, side_known, settled_at, outcome) "
            "VALUES (gen_random_uuid(), %s, 0, 'crypto', %s, 0.5, %s, TRUE, %s, TRUE)",
            # Distinct predicted_at: the natural key is
            # (model_id, model_version, contract_id, predicted_at), so reusing NOW
            # collides with the open row seeded above.
            (model_id, cid, EARLIER, NOW),
        )
        ledger.record_approval(
            contract_id=cid, model_id=model_id, model_version=model_version, approved_at=later
        )
        settled_touched = db.execute_returning(
            "SELECT approval_count FROM alpha_event_ledger "
            "WHERE contract_id = %s AND settled_at IS NOT NULL",
            (cid,),
        )
        assert settled_touched[0] == 0, "a settled row's decision already happened"

        rows = db.execute_returning(
            "SELECT count(*), max(approval_count), min(first_approved_at), max(last_approved_at) "
            "FROM alpha_event_ledger WHERE contract_id = %s AND settled_at IS NULL",
            (cid,),
        )
        n_rows, count, first_at, last_at = rows
        assert n_rows == 1, "approvals must never add rows — that is the whole design"
        assert count == 6  # 5 above + 1 after the settled row was seeded
        assert first_at == NOW, "first_approved_at moved; COALESCE is not holding"
        assert last_at == later
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE contract_id = %s", (cid,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_TEST_MODEL_ID,))


_TEST_MODEL_ID = "TEST-approval-counter-066"


@pytest.mark.integration
def test_duplicate_open_rows_get_exactly_one_increment_real_pg():
    """The defect the panel blocked on, proven against Postgres.

    A live query found one crypto contract with 85 open rows. Incrementing all of
    them would report 85 approvals for a single decision. Only the earliest — the
    row `DISTINCT ON (contract_id) ORDER BY predicted_at ASC` resolves — may be
    stamped.
    """
    from sibyl.db import SibylDatabase

    try:
        db = SibylDatabase.from_env()
        db.execute_returning("SELECT 1", ())
    except Exception:  # noqa: BLE001
        pytest.skip("no reachable Postgres")

    ledger = AlphaEventLedger(db=db)
    cid = "TEST-APPROVAL-DUPES-066"
    db.execute("DELETE FROM alpha_event_ledger WHERE contract_id = %s", (cid,))
    try:
        model_id, model_version = _seed_open_row(db, cid)
        # a SECOND open row for the same contract, later forecast generation
        db.execute(
            "INSERT INTO alpha_event_ledger "
            "(prediction_id, model_id, model_version, domain, contract_id, predicted_prob, "
            " predicted_at, side_known) "
            "VALUES (gen_random_uuid(), %s, 0, 'crypto', %s, 0.6, %s, TRUE)",
            (model_id, cid, LATER),
        )

        touched = ledger.record_approval(
            contract_id=cid, model_id=model_id, model_version=model_version, approved_at=NOW
        )
        assert touched == 1, f"stamped {touched} rows for one approval"

        rows = db.execute_returning(
            "SELECT sum(approval_count), count(*) FROM alpha_event_ledger WHERE contract_id = %s",
            (cid,),
        )
        assert rows[0] == 1, "one approval must total one, however many rows exist"
        assert rows[1] == 2, "both rows must survive — only the stamp is scoped"

        stamped = db.execute_returning(
            "SELECT predicted_at FROM alpha_event_ledger "
            "WHERE contract_id = %s AND approval_count > 0",
            (cid,),
        )
        assert stamped[0] == NOW, (
            "the EARLIEST row must be stamped — it is what the reader resolves"
        )
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE contract_id = %s", (cid,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_TEST_MODEL_ID,))


def _seed_open_row(db: Any, contract_id: str):
    """Insert one open forecast row, seeding the model_registry FK it needs.

    Deliberately seeds its own model rather than borrowing whatever row happens
    to be in the table. Reusing an arbitrary existing model made this test SKIP on
    an empty database — and a skipped integration test proves nothing while
    rendering green, which is the failure this whole change is about.
    """
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'crypto', 0, '/tmp/test-approval-066', 'experimental') "
        "ON CONFLICT (model_id) DO NOTHING",
        (_TEST_MODEL_ID,),
    )
    db.execute(
        "INSERT INTO alpha_event_ledger "
        "(prediction_id, model_id, model_version, domain, contract_id, predicted_prob, "
        " predicted_at, side_known) "
        "VALUES (gen_random_uuid(), %s, 0, 'crypto', %s, 0.5, %s, TRUE)",
        (_TEST_MODEL_ID, contract_id, NOW),
    )
    return _TEST_MODEL_ID, 0
