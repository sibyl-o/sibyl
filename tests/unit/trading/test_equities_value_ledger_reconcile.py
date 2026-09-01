"""The ledger<->log invariant this module previously only ASSERTED.

`_Ledger.realized_cents`'s comment claims "Σ(emitted adjustments) is kept
exactly equal to this field, so fold_realized_matches reconciles to 0". Nothing
enforced it, and `_emit_realized` can fail to land FOUR ways of which only ONE
warned:

  1. the `SIBYL_PAPER_LEDGER_SHADOW` gate returns early   — silent
  2. `AppendOutcome.ERROR`                                 — warned (the only one)
  3. a blanket `except Exception`                          — logger.debug, invisible
  4. `ON CONFLICT` dedup on a colliding key                — silent

Observed consequence on gmk: `equities_252d` carried a -1242c gap parked by
PR #1844, which then GREW to -5906c, with nothing in the logs naming the cycle
or the ticker that opened either. These tests pin the detection, not a repair —
the checkpoint stays canonical per ADR-013.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from sibyl.trading.equities_value import EquitiesValueConfig, EquitiesValueRebalanceStrategy

_OCCURRED = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def strat(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    cfg = EquitiesValueConfig(state_path=str(tmp_path / "led.json"), max_holding_days=252)
    s = EquitiesValueRebalanceStrategy(cfg)
    s._ledger.holdings["AAPL"] = {
        "shares": 10.0,
        "entry_price": 100.0,
        "entry_date": "2026-01-01",
    }
    s._realized_at_cycle_start = s._ledger.realized_cents
    s._emitted_this_cycle = 0
    s._unemitted_this_cycle = []
    return s


def _gap(caplog):
    return [r for r in caplog.records if "ledger<->log DIVERGED" in r.message]


def _shadow_off_warnings(caplog):
    return [r for r in caplog.records if "is not '1'" in r.getMessage()]


def test_shadow_off_warns_exactly_once_per_process(strat, caplog):
    """TWO panel rounds pulled this in opposite directions.

    Round 1 (5/7): warning every shadow-off cycle is a false-positive storm on
    dev/backtest hosts — and retraining the operator to ignore this warning is
    the exact failure that let the soak's exit 2 go unread for four days.
    Round 2 (6/7): but returning SILENTLY blinds the check to "shadow was off
    while the accumulator advanced", the leading candidate for THIS incident —
    trading a false positive for a false negative on the incident's own shape.

    Resolution is neither: once per process, and only when something realized.
    """
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        for _ in range(3):
            strat._ledger.holdings["AAPL"] = {
                "shares": 10.0,
                "entry_price": 100.0,
                "entry_date": "2026-01-01",
            }
            strat._realized_at_cycle_start = strat._ledger.realized_cents
            strat._sell_all("AAPL", 120.0, _OCCURRED)
            strat._reconcile_cycle_emissions()
    assert len(_shadow_off_warnings(caplog)) == 1, "storm on repeat cycles"
    assert not _gap(caplog), "the per-cycle DIVERGED warning is not the right shape here"


def test_shadow_off_with_no_realization_is_silent(strat, caplog):
    """A shadow-off host that did not trade has nothing to say."""
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        strat._reconcile_cycle_emissions()
    assert not _shadow_off_warnings(caplog)


def test_a_clean_cycle_is_silent(strat, caplog, monkeypatch):
    """Detection must not cry wolf: emitted == realized-delta logs nothing."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    monkeypatch.setattr(
        strat,
        "_emit_realized",
        lambda t, c, o: setattr(  # noqa: ARG005
            strat, "_emitted_this_cycle", strat._emitted_this_cycle + c
        ),
    )
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        strat._sell_all("AAPL", 120.0, _OCCURRED)
        strat._reconcile_cycle_emissions()
    assert not _gap(caplog)


def test_the_reported_gap_equals_the_realized_movement_not_emitted(
    shadow_strat, monkeypatch, caplog
):
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_all("AAPL", 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        moved = shadow_strat._ledger.realized_cents
        shadow_strat._reconcile_cycle_emissions()
    assert moved > 0, "the fixture must actually realize something"
    assert f"{moved}c" in _gap(caplog)[0].getMessage()


def test_reconciliation_never_mutates_the_ledger(strat):
    """ADR-013: the checkpoint is canonical. Detection only — a reconciliation
    gate that quietly rewrites the number it is checking is worthless."""
    strat._sell_all("AAPL", 120.0, _OCCURRED)
    before = (strat._ledger.realized_cents, strat._ledger.cash, strat._ledger.cycle_seq)
    strat._reconcile_cycle_emissions()
    assert (strat._ledger.realized_cents, strat._ledger.cash, strat._ledger.cycle_seq) == before


def test_a_partial_trim_is_covered_too(shadow_strat, monkeypatch, caplog):
    """Both realization sites (_sell_all AND _sell_partial) feed the invariant."""
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_partial("AAPL", 4.0, 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        shadow_strat._reconcile_cycle_emissions()
    assert "AAPL" in _gap(caplog)[0].getMessage()


def test_boot_reconcile_is_skipped_when_shadow_is_off(tmp_path, monkeypatch):
    """No shadow log ⇒ nothing to reconcile against; it must not touch PG."""
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    called: list[object] = []
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "reconcile_realized_checkpoint", lambda *a, **k: called.append(a))
    EquitiesValueRebalanceStrategy(EquitiesValueConfig(state_path=str(tmp_path / "l.json")))
    assert called == []


def test_boot_reconcile_runs_when_shadow_is_on(tmp_path, monkeypatch):
    """The sibling residual books (vrp, mm_kalshi) have always called this; the
    equities cohort books were the only ones without it, which is why the daily
    soak was the sole alarm."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    seen: list[tuple] = []
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "reconcile_realized_checkpoint", lambda *a, **k: seen.append(a) or 0)
    EquitiesValueRebalanceStrategy(
        EquitiesValueConfig(state_path=str(tmp_path / "l.json"), max_holding_days=252)
    )
    assert seen and seen[0][0] == "equities_252d"


def test_boot_reconcile_discards_the_returned_total(tmp_path, monkeypatch):
    """The helper returns what the book "should" boot with, and adopting it
    would silently rewrite realized on the next boot. We reconcile to DETECT."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "reconcile_realized_checkpoint", lambda *a, **k: 999_999)
    s = EquitiesValueRebalanceStrategy(
        EquitiesValueConfig(state_path=str(tmp_path / "l.json"), max_holding_days=252)
    )
    assert s._ledger.realized_cents != 999_999


# ── the REAL emit path (mypy caught what these tests had not) ──────


@pytest.fixture
def shadow_strat(strat, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    return strat


def _stub_append(monkeypatch, outcome):
    import sibyl.learning.paper_ledger as pl

    # #1845 moved the write to an end-of-cycle atomic BATCH.
    monkeypatch.setattr(pl, "append_events_atomic", lambda *a, **k: outcome)


def test_an_inserted_row_counts_as_emitted(shadow_strat, monkeypatch, caplog):
    """REGRESSION: this branch referenced a NON-EXISTENT `AppendOutcome.OK`.

    Every test above stubbed `_emit_realized` wholesale, so the real branch
    never ran and the suite stayed green; mypy caught it, not pytest. The enum
    is INSERTED/DUPLICATE/ERROR. Exercise the actual path.
    """
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.INSERTED)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_all("AAPL", 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        shadow_strat._reconcile_cycle_emissions()
    assert shadow_strat._emitted_this_cycle == shadow_strat._ledger.realized_cents
    assert not _gap(caplog), "a successfully appended row must not report a gap"


def test_a_duplicate_counts_as_emitted_because_the_row_is_in_the_log(
    shadow_strat, monkeypatch, caplog
):
    """Crash replay / staggered double-fire: the dedup contract WORKING.
    Treating it as a loss would fire a warning on every replay."""
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.DUPLICATE)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_all("AAPL", 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        shadow_strat._reconcile_cycle_emissions()
    assert not _gap(caplog)


def test_an_append_error_is_attributed(shadow_strat, monkeypatch, caplog):
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.ERROR)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_all("AAPL", 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        shadow_strat._reconcile_cycle_emissions()
    assert "append_error" in _gap(caplog)[0].getMessage()


def test_an_append_exception_is_attributed(shadow_strat, monkeypatch, caplog):
    """Previously logger.debug only — invisible at the fleet's INFO level."""
    import sibyl.learning.paper_ledger as pl

    def _boom(*a, **k):
        raise RuntimeError("PG exploded")

    monkeypatch.setattr(pl, "append_events_atomic", _boom)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_all("AAPL", 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        shadow_strat._reconcile_cycle_emissions()
    assert "append_exception" in _gap(caplog)[0].getMessage()


def test_a_genuine_key_collision_is_reported_not_counted_as_emitted(
    shadow_strat, monkeypatch, caplog
):
    """PANEL-FOUND (7/7, the strongest finding). DUPLICATE is two events under
    one name and an earlier revision counted BOTH as emitted, masking the exact
    loss this change exists to surface.

    A COLLISION is the same `adjustment|{ticker}|{cycle_seq}` minted twice in
    ONE cycle: the second realization is dropped while `realized_cents` counts
    it. The panel doubted these were distinguishable in-process. They are — a
    replay's key was minted by an EARLIER process, so this cycle has not
    attempted it; a collision's was attempted moments ago by this same cycle.
    """
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.DUPLICATE)
    shadow_strat._ledger.holdings["AAPL"] = {
        "shares": 10.0,
        "entry_price": 100.0,
        "entry_date": "2026-01-01",
    }
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._emit_realized("AAPL", 500, _OCCURRED)  # first: benign replay
        shadow_strat._emit_realized("AAPL", 700, _OCCURRED)  # second: COLLISION
        shadow_strat._ledger.realized_cents += 1200
        shadow_strat._reconcile_cycle_emissions()
    msg = _gap(caplog)[0].getMessage()
    assert "key_collision" in msg
    assert "700c" in msg, "the DROPPED realization must be the one reported"


def test_a_replay_duplicate_stays_silent(shadow_strat, monkeypatch, caplog):
    """The other half: one attempt per key per cycle is the dedup contract
    WORKING. Warning here would fire on every crash replay."""
    from sibyl.learning.paper_ledger import AppendOutcome

    _stub_append(monkeypatch, AppendOutcome.DUPLICATE)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_all("AAPL", 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        shadow_strat._reconcile_cycle_emissions()
    assert not _gap(caplog)


def test_a_failed_boot_reconcile_warns_rather_than_going_quiet(tmp_path, monkeypatch, caplog):
    """PANEL-FOUND: an earlier revision logged this at DEBUG, which is strictly
    LESS observable than not calling the helper at all — an operator at INFO
    sees silence and reads it as "reconciled clean". Fail-soft, but say so."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    import sibyl.learning.paper_ledger as pl

    def _boom(*a, **k):
        raise RuntimeError("PG down at boot")

    monkeypatch.setattr(pl, "reconcile_realized_checkpoint", _boom)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        EquitiesValueRebalanceStrategy(
            EquitiesValueConfig(state_path=str(tmp_path / "l.json"), max_holding_days=252)
        )
    assert [r for r in caplog.records if "reconcile FAILED" in r.getMessage()], (
        "a boot diagnostic that fails silently is worse than no diagnostic"
    )


def test_a_failed_boot_reconcile_still_constructs_the_book(tmp_path, monkeypatch):
    """Fail-soft is load-bearing: a diagnostic must never brick a trading book."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(
        pl, "reconcile_realized_checkpoint", lambda *a, **k: (_ for _ in ()).throw(RuntimeError())
    )
    s = EquitiesValueRebalanceStrategy(
        EquitiesValueConfig(state_path=str(tmp_path / "l.json"), max_holding_days=252)
    )
    assert s._ledger is not None


def test_an_unrecognised_append_outcome_is_not_silently_counted(shadow_strat, monkeypatch, caplog):
    """PANEL-FOUND (round 2): the outcomes were dispatched TWICE — an if/elif on
    INSERTED/DUPLICATE, then a separate `if ERROR`. Mutually exclusive today, so
    correct today; but two dispatches on one value is how a fourth enum member
    later gets handled by neither and quietly counts as emitted. One chain now,
    with an explicit else that refuses to assume."""
    _stub_append(monkeypatch, "SOMETHING_NEW")  # not an AppendOutcome member
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        shadow_strat._sell_all("AAPL", 120.0, _OCCURRED)
        shadow_strat._flush_emissions()
        shadow_strat._reconcile_cycle_emissions()
    assert shadow_strat._emitted_this_cycle == 0, "an unknown outcome must not count as emitted"
    assert "unknown_outcome" in _gap(caplog)[0].getMessage()
