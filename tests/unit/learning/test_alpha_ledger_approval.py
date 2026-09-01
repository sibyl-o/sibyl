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
        sql, params = db.calls[0]
        assert "prediction_id" not in sql
        assert "KXBTCD-1" in params and "crypto_v16b" in params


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
