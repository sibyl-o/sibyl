"""#1845 — stop the leak: a realization the log refused must not advance the book.

PR #2008 added DETECTION at both boundaries and repaired nothing, so a gap could
still open; it would just be named when it did. This is the other half.

The panel (7 legs) recommended a four-part cheap slice instead of the durable
outbox the issue proposed. Checking the code rather than taking the advice:

* "Invert the write order — emit to PG first, then checkpoint" was ALREADY
  satisfied. Every realization emits at ``_sell_all``/``_sell_partial`` time,
  and ``_save_ledger`` runs at end of cycle. The order was never the defect.
* The defect was purely that the emit is FAIL-SOFT. The checkpoint advanced
  past a log that had refused an event, and an append-only log cannot be
  back-filled with detail nobody kept — #2007 could only be closed with a lump
  correction because ``equities_value_ledger.json`` keeps no per-realization
  records.

So the whole fix is: if the log refused anything this cycle, do not save.

Rolling the cycle back is not a new code path. Holdings, cash, realized and
``cycle_seq`` all revert together (one file, one write), so the next cycle
recomputes and re-emits under the SAME keys — exactly the
crash-between-append-and-save replay the idempotency contract was built for,
with ON CONFLICT deduping the emits that did land.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import pytest

from sibyl.trading.equities_value import EquitiesValueConfig, EquitiesValueRebalanceStrategy

_OCCURRED = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def strat(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    cfg = EquitiesValueConfig(state_path=str(tmp_path / "led.json"), max_holding_days=252)
    s = EquitiesValueRebalanceStrategy(cfg)
    s._realized_at_cycle_start = s._ledger.realized_cents
    s._emitted_this_cycle = 0
    s._unemitted_this_cycle = []
    s._keys_attempted_this_cycle = set()
    s._emit_failed_this_cycle = False
    s._ledger.holdings["AAPL"] = {
        "shares": 10.0,
        "entry_price": 100.0,
        "entry_date": "2026-01-01",
    }
    return s


def _stub_append(monkeypatch, outcome):
    """Stub the BATCH api — the per-event write no longer exists mid-cycle."""
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "append_events_atomic", lambda *a, **k: outcome)


# ── which failures block, and which do not ────────────────────────


@pytest.mark.parametrize("reason", ["append_error", "append_exception", "key_collision"])
def test_a_refused_realization_blocks_the_checkpoint(strat, reason):
    strat._note_unemitted("AAPL", 500, reason)
    assert strat._emit_failed_this_cycle is True


def test_an_unhandled_outcome_blocks_too(strat):
    """A future AppendOutcome member nobody wired must block, not be assumed
    benign — the prefix carries the offending value."""
    strat._note_unemitted("AAPL", 500, "unknown_outcome:SOMETHING_NEW")
    assert strat._emit_failed_this_cycle is True


def test_shadow_being_switched_off_does_NOT_block(strat):
    """A host with the shadow log disabled has no log to stay in step with.
    Blocking there would stop paper trading on every dev box."""
    strat._note_unemitted("AAPL", 500, "shadow_gate_off")
    assert strat._emit_failed_this_cycle is False


# ── the rollback is real, not just a log line ─────────────────────


def test_a_failed_emit_leaves_the_persisted_book_untouched(strat, monkeypatch, tmp_path, caplog):
    """THE POINT. The on-disk checkpoint must not move past the log."""
    from sibyl.learning.paper_ledger import AppendOutcome

    strat._save_ledger()
    before = json.loads((tmp_path / "led.json").read_text())

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    with caplog.at_level(logging.CRITICAL, logger="sibyl.trading.equities_value"):
        strat._sell_all("AAPL", 120.0, _OCCURRED)
        # in-memory the accumulator HAS taken it...
        assert strat._ledger.realized_cents > before["realized_cents"]
        # ...but the cycle must refuse to persist that.
        strat._flush_emissions()
        strat._reconcile_cycle_emissions()
        # This is the real branch generate_cycle_signals takes.
        if not strat._checkpoint_blocked_by_log_divergence():  # pragma: no cover
            strat._save_ledger()

    after = json.loads((tmp_path / "led.json").read_text())
    assert after["realized_cents"] == before["realized_cents"], "checkpoint advanced past the log"
    assert after["cycle_seq"] == before["cycle_seq"]


def test_a_clean_cycle_still_persists(strat, monkeypatch, tmp_path):
    """Narrowness: the guard must not stop a healthy book from saving."""
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.INSERTED)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._flush_emissions()
    assert strat._emit_failed_this_cycle is False
    strat._save_ledger()
    saved = json.loads((tmp_path / "led.json").read_text())
    assert saved["realized_cents"] == strat._ledger.realized_cents


def test_a_deduped_replay_does_not_block(strat, monkeypatch):
    """A DUPLICATE on the first attempt of a key is the idempotency contract
    working — the row is in the log. Blocking there would wedge the book on
    every crash replay, which is precisely the path this fix relies on."""
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.DUPLICATE)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._flush_emissions()
    assert strat._emit_failed_this_cycle is False


def test_the_refusal_is_logged_at_critical_naming_the_ticker(strat, monkeypatch, caplog):
    """A silent rollback would be its own invisible failure. Exercises the REAL
    guard, not a re-implementation of its log line."""
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._flush_emissions()
    with caplog.at_level(logging.CRITICAL, logger="sibyl.trading.equities_value"):
        blocked = strat._checkpoint_blocked_by_log_divergence()
    assert blocked is True
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "REFUSING to advance" in msg
    assert "AAPL" in msg and "append_error" in msg


def test_a_healthy_cycle_is_not_blocked_and_says_nothing(strat, monkeypatch, caplog):
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.INSERTED)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._flush_emissions()
    with caplog.at_level(logging.CRITICAL, logger="sibyl.trading.equities_value"):
        assert strat._checkpoint_blocked_by_log_divergence() is False
    assert not caplog.records


# ── the rollback must be TOTAL, or it is worse than the bug ───────


def test_emissions_are_buffered_not_written_during_the_cycle(strat, monkeypatch):
    """SELF-CAUGHT, and the reason this PR grew a batch API.

    An earlier design wrote each event as it happened. A cycle that later
    refused its checkpoint therefore did NOT roll back: the emits that had
    already succeeded were COMMITTED. The next cycle recomputes from FRESH
    market data and may not reproduce those realizations at all, leaving the
    log holding events the book never took -- fold ABOVE checkpoint.

    That is strictly worse than the shortfall it replaced: an over-count cannot
    be undone in an append-only log, while a shortfall closes with a stamped
    correction (#2007). So nothing may reach PG mid-cycle.
    """
    import sibyl.learning.paper_ledger as pl

    calls: list[object] = []
    monkeypatch.setattr(pl, "append_event", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(pl, "append_events_atomic", lambda *a, **k: calls.append(a))

    strat._sell_all("AAPL", 120.0, _OCCURRED)
    assert calls == [], "no write may happen before the end-of-cycle flush"
    assert len(strat._pending_emissions) == 1


def test_a_failed_batch_writes_nothing_and_blocks(strat, monkeypatch, caplog):
    """All-or-nothing: on ERROR the transaction rolled back, so the checkpoint
    must be refused and the WHOLE cycle replayed."""
    import sibyl.learning.paper_ledger as pl
    from sibyl.learning.paper_ledger import AppendOutcome

    monkeypatch.setattr(pl, "append_events_atomic", lambda *a, **k: AppendOutcome.ERROR)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._sell_partial  # noqa: B018 — documents that both paths buffer
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        strat._flush_emissions()
    assert strat._emit_failed_this_cycle is True
    assert strat._checkpoint_blocked_by_log_divergence() is True
    assert strat._pending_emissions == [], "the buffer must not leak into the next cycle"


def test_a_successful_batch_counts_every_event_as_emitted(strat, monkeypatch):
    import sibyl.learning.paper_ledger as pl
    from sibyl.learning.paper_ledger import AppendOutcome

    monkeypatch.setattr(pl, "append_events_atomic", lambda *a, **k: AppendOutcome.INSERTED)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    moved = strat._ledger.realized_cents
    strat._flush_emissions()
    assert strat._emitted_this_cycle == moved
    assert strat._emit_failed_this_cycle is False


def test_a_fully_deduped_batch_is_a_clean_replay(strat, monkeypatch):
    """Every key already present = the cycle is being replayed after a refusal.
    That is the designed recovery path and must not block."""
    import sibyl.learning.paper_ledger as pl
    from sibyl.learning.paper_ledger import AppendOutcome

    monkeypatch.setattr(pl, "append_events_atomic", lambda *a, **k: AppendOutcome.DUPLICATE)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._flush_emissions()
    assert strat._emit_failed_this_cycle is False


def test_an_empty_batch_touches_nothing(strat, monkeypatch):
    import sibyl.learning.paper_ledger as pl

    called: list[object] = []
    monkeypatch.setattr(pl, "append_events_atomic", lambda *a, **k: called.append(a))
    strat._flush_emissions()
    assert called == []


# ── PANEL (7/7, CRITICAL): refusing to SAVE is not a rollback ─────


def test_the_in_memory_book_is_restored_not_just_the_file(strat, monkeypatch):
    """THE DEFECT THE PANEL CAUGHT AND I MISSED.

    This is a long-lived daemon. Skipping `_save_ledger()` leaves holdings,
    cash, realized_cents, cycle_seq and nav_history mutated IN MEMORY. The next
    cycle would start from that state, increment cycle_seq again, and the first
    clean cycle would quietly persist the failed cycle's trades — reproducing
    the -5906c leak one cycle later, behind a log line claiming the opposite.
    """
    from sibyl.learning.paper_ledger import AppendOutcome

    strat._cycle_start_snapshot = __import__("copy").deepcopy(strat._ledger)
    before_realized = strat._ledger.realized_cents
    before_holdings = dict(strat._ledger.holdings)
    before_cash = strat._ledger.cash

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._flush_emissions()
    assert strat._ledger.realized_cents != before_realized, "the sell must have applied first"

    assert strat._checkpoint_blocked_by_log_divergence() is True
    assert strat._ledger.realized_cents == before_realized
    assert strat._ledger.cash == before_cash
    assert set(strat._ledger.holdings) == set(before_holdings), "the sold lot must come back"


def test_the_snapshot_is_taken_before_the_sequence_bump(strat):
    """SELF-CAUGHT — and the first version of this file could not have caught it.

    The earlier test hand-built the snapshot at the point it WANTED, then
    asserted the restore worked. That proves nothing about the real ordering. In
    the source the snapshot was taken AFTER `cycle_seq += 1`, so a refused cycle
    handed back the ALREADY-INCREMENTED sequence — the replay would then mint
    DIFFERENT keys and the whole "same keys, ON CONFLICT dedupes" argument
    collapses.

    Assert the ORDER in the source, not a re-enactment of it.
    """
    import inspect

    from sibyl.trading.equities_value import EquitiesValueRebalanceStrategy

    src = inspect.getsource(EquitiesValueRebalanceStrategy._run_cycle)
    snap = src.index("self._cycle_start_snapshot = copy.deepcopy(self._ledger)")
    bump = src.index("self._ledger.cycle_seq += 1")
    assert snap < bump, "the snapshot must precede the seq bump or seq never rolls back"


def test_a_blocked_cycle_does_not_advance_the_sequence(strat, monkeypatch):
    """cycle_seq must revert too, or the replay mints DIFFERENT keys and the
    'same keys, ON CONFLICT dedupes' argument collapses."""
    from sibyl.learning.paper_ledger import AppendOutcome

    strat._ledger.cycle_seq = 41
    strat._cycle_start_snapshot = __import__("copy").deepcopy(strat._ledger)
    strat._ledger.cycle_seq = 42

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    strat._flush_emissions()
    strat._checkpoint_blocked_by_log_divergence()
    assert strat._ledger.cycle_seq == 41


def test_repeated_refusals_report_WEDGED_rather_than_repeating(strat, monkeypatch, caplog):
    """Liveness: a deterministic failure otherwise repeats one CRITICAL forever,
    and 'wedged' reads identically to 'idle' — the book just stops making NAV."""
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    with caplog.at_level(logging.CRITICAL, logger="sibyl.trading.equities_value"):
        for _ in range(strat.BLOCKED_CYCLES_BEFORE_WEDGED):
            strat._emit_failed_this_cycle = True
            strat._cycle_start_snapshot = None
            strat._checkpoint_blocked_by_log_divergence()
    assert any("WEDGED" in r.getMessage() for r in caplog.records)


def test_a_clean_cycle_clears_the_wedge_counter(strat):
    strat._consecutive_blocked_cycles = 2
    assert strat._checkpoint_blocked_by_log_divergence() is False
    assert strat._consecutive_blocked_cycles == 0
