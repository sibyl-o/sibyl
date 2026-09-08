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
increments, COALESCE on first_approved_at, open-rows-only) is pinned against
Postgres by ``tests/integration/settlement/test_alpha_ledger_approval_pg.py``.

Those PG tests used to live at the bottom of THIS file carrying
``@pytest.mark.integration``, and in that position CI ran them in no lane at all:
the unit shards pass ``-m 'not integration'`` (the marker deselects them) and the
integration lane runs ``pytest tests/integration`` (the path excludes them).
Measured on the gating shard's own command: ``23467/23577 tests collected (110
deselected)``, with zero occurrences of ``real_pg``. They live in the integration
tree now because PATH, not intent, is what CI dispatches on.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _neutralize_ambient_db(monkeypatch):
    """Keep these tests hermetic against the ambient ``get_db()`` singleton.

    Same pattern as ``test_alpha_event_ledger.py``. The fail-soft tests pass
    ``db=None`` on purpose, and without this the ``_db`` property resolves the
    shared singleton — so "no DB" would mean "the developer's populated local
    Postgres", and the assertion would pass or fail by host.

    Unconditional, deliberately. It used to exempt ``@pytest.mark.integration``
    tests, and that exemption is what let two real-PG tests sit in this file
    looking wired up while CI collected them in no lane. With it gone, an
    integration test added here fails loudly against the neutralized DB instead of
    quietly not running — the trap reports itself rather than being documented.
    """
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
