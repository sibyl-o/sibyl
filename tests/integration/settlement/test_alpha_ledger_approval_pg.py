"""Real-PG proof of the approval counter's SQL — the half a fake cannot reach.

``record_approval`` is one statement doing four things at once: a CTE that picks
the EARLIEST open row, an increment, a COALESCE that pins ``first_approved_at``,
and LEAST/GREATEST to keep out-of-order approvals ordered. The unit tests beside
it (``tests/unit/learning/test_alpha_ledger_approval.py``) drive a
``_RecordingDb`` that captures the statement and returns a canned tuple. That
double models nothing about SQL, deliberately — so it cannot tell whether the
statement is even valid, let alone whether ``settled_at IS NULL`` scopes what it
claims to. Only an engine can.

WHY THIS FILE EXISTS SEPARATELY FROM THOSE UNIT TESTS. These two tests were
written under ``tests/unit/learning/`` carrying ``@pytest.mark.integration``, and
in that position CI runs them in NO lane:

  * ``test (domains)``      — ``pytest tests/unit/domains … -m 'not integration'``
  * ``test (non-domains)``  — ``pytest tests/unit --ignore=tests/unit/domains …
                                -m 'not integration and not serial'``
                              → the path matches, the MARKER deselects them.
  * ``integration``         — ``pytest tests/integration -m "integration and not
                                serial"`` → the marker matches, the PATH excludes
                              them.
  * ``test-deep``           — explicit crypto/equities DL paths, ``-m 'not
                              integration'`` → neither.

Measured on the gating shard's own command before the move: ``23467/23577 tests
collected (110 deselected)``, with ZERO occurrences of ``real_pg``. The marker
that makes a test an integration test is also what hides it from the only lane
that runs its directory, so the pair rendered green for the same reason a deleted
test does — nothing ran. This repo has an explicit lesson about controls whose
null was never measured; an integration test under ``tests/unit/`` is that shape.

The sibling ``test_acted_cohort_window_pg.py`` documents the same trap from the
scoreboard side. Path is the discriminator CI actually uses, so path is where
this has to be fixed.

Run: ``uv run pytest tests/integration/settlement/test_alpha_ledger_approval_pg.py
-m integration -o "addopts=" -q``
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger

pytestmark = [pytest.mark.integration, pytest.mark.db]

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
EARLIER = datetime(2026, 8, 31, 12, 0, tzinfo=UTC)
LATER = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)

_TEST_MODEL_ID = "TEST-approval-counter-066"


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


def _db_or_skip():
    from sibyl.db import SibylDatabase

    try:
        db = SibylDatabase.from_env()
        db.execute_returning("SELECT 1", ())
    except Exception:  # noqa: BLE001
        pytest.skip("no reachable Postgres")
    return db


def test_approval_counter_against_real_pg():
    """The test that can actually prove it — the fake beside it cannot.

    Pins the three behaviours the SQL is responsible for: the counter increments
    across repeated approvals rather than adding rows, `first_approved_at` is
    stable while `last_approved_at` moves, and a settled row is not touched.
    Cleans up after itself; skips when PG is unavailable.
    """
    db = _db_or_skip()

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


def test_duplicate_open_rows_get_exactly_one_increment_real_pg():
    """The defect the panel blocked on, proven against Postgres.

    A live query found one crypto contract with 85 open rows. Incrementing all of
    them would report 85 approvals for a single decision. Only the earliest — the
    row `DISTINCT ON (contract_id) ORDER BY predicted_at ASC` resolves — may be
    stamped.
    """
    db = _db_or_skip()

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
