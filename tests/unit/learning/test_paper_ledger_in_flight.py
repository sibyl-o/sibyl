"""The seed builder never re-seeds over an action in flight, and carries the identity rows
forward (#2358 round 4: F1 and M2).

``seed_events_from_tracker`` is the one chokepoint every re-seed goes through (the boot
healer, the operator re-seed, the empty-log backfill, the restatement's P1). A seed built
from a checkpoint that never booked an action's rows would quarantine them and undo the
action (F1). A seed that drops a booked ``_BANKROLL_`` row breaks R3's identity for good,
because the fold cannot see it (M2).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from sibyl.learning.paper_ledger import (
    BANKROLL_CONTRACT_ID,
    InFlightAction,
    LedgerEvent,
    checkpoint_keyed_keys,
    fold_to_tracker,
    in_flight_keys,
    is_checkpoint_keyed,
    seed_events_from_tracker,
)
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

T0 = datetime(2026, 9, 26, 12, tzinfo=UTC)
T1 = datetime(2026, 9, 27, 14, tzinfo=UTC)
DOM = "weather_ensemble"
RESTATEMENT = f"{DOM}:s1:venue_restatement"
DEPOSIT = f"{DOM}:bankroll_reseed:restate-2358"


def _adj(key: str, *, contract: str = "KXHIGHNY-26SEP25-B80.5", price: int = 0, realized=None):
    return LedgerEvent(
        domain=DOM,
        event_type="adjustment",
        contract_id=contract,
        side="",
        quantity=0,
        price_cents=price,
        occurred_at=T0,
        idempotency_key=key,
        realized_pnl_cents=realized,
    )


def _restatement() -> LedgerEvent:
    return _adj(RESTATEMENT, realized=-1_000)


def _deposit(amount: int = -100) -> LedgerEvent:
    return _adj(DEPOSIT, contract=BANKROLL_CONTRACT_ID, price=amount)


def _tracker(*, booked: tuple[str, ...] = ()) -> PnLTracker:
    t = PnLTracker(initial_equity_cents=100_000)
    t.record_fill("KXHIGHNY-26SEP27-B78.5", Side.YES, 50, 4)
    if RESTATEMENT in booked:
        t.record_adjustment(-1_000, key=RESTATEMENT)
    if DEPOSIT in booked:
        t.record_bankroll_reseed(-100, key=DEPOSIT)
    return t


def test_the_checkpoint_keyed_rows_are_exactly_the_two_kinds():
    assert is_checkpoint_keyed(_restatement())
    assert is_checkpoint_keyed(_deposit())
    assert not is_checkpoint_keyed(_adj("x:operator_adjustment", realized=-5))
    fill = LedgerEvent(
        domain=DOM, event_type="fill", contract_id="C", side="yes", quantity=1,
        price_cents=40, occurred_at=T0, idempotency_key="x:venue_restatement",
    )  # fmt: skip
    assert not is_checkpoint_keyed(fill), "only adjustments are booked by key"


def test_in_flight_is_what_the_log_holds_and_the_checkpoint_has_not_booked():
    log = [_restatement(), _deposit(), _adj("x:operator_adjustment", realized=-5)]
    assert in_flight_keys(log, _tracker()) == sorted([RESTATEMENT, DEPOSIT])
    assert in_flight_keys(log, _tracker(booked=(RESTATEMENT,))) == [DEPOSIT]
    assert in_flight_keys(log, _tracker(booked=(RESTATEMENT, DEPOSIT))) == []


@pytest.mark.parametrize("row", [_restatement(), _deposit()], ids=["restatement", "deposit"])
def test_the_seed_refuses_an_action_in_flight(row):
    """F1: the ledger is ahead of the checkpoint by an action's row."""
    with pytest.raises(InFlightAction) as exc:
        seed_events_from_tracker(DOM, _tracker(), T1, log=[row])
    assert exc.value.keys == (row.idempotency_key,)


def test_the_seed_carries_a_booked_bankroll_row_and_still_folds_to_the_checkpoint():
    """M2: the identity row survives the re-seed, unchanged, and the fold does not see it."""
    t = _tracker(booked=(RESTATEMENT, DEPOSIT))
    seed = seed_events_from_tracker(DOM, t, T1, log=[_restatement(), _deposit()])
    carried = [e for e in seed if e.contract_id == BANKROLL_CONTRACT_ID]
    assert carried == [_deposit()], "same key, amount and time"
    assert not any(e.idempotency_key == RESTATEMENT for e in seed), (
        "a booked restatement is absorbed into the realized baseline, never carried"
    )
    folded = fold_to_tracker(seed, t._initial_equity_cents)  # noqa: SLF001
    assert (folded._cash_cents, folded.realized_pnl_cents) == (t._cash_cents, t.realized_pnl_cents)  # noqa: SLF001


def test_carry_unbooked_carries_only_this_actions_unbooked_bankroll_rows():
    t = _tracker(booked=(RESTATEMENT,))
    seed = seed_events_from_tracker(
        DOM, t, T1, log=[_restatement(), _deposit()], carry_unbooked=frozenset({DEPOSIT})
    )
    assert [e.idempotency_key for e in seed if e.contract_id == BANKROLL_CONTRACT_ID] == [DEPOSIT]
    with pytest.raises(ValueError, match="not a _BANKROLL_ row"):
        seed_events_from_tracker(
            DOM, _tracker(), T1, log=[_restatement()], carry_unbooked=frozenset({RESTATEMENT})
        )
    with pytest.raises(ValueError, match="not in the log unbooked"):
        seed_events_from_tracker(DOM, t, T1, log=[], carry_unbooked=frozenset({DEPOSIT}))


def test_an_empty_log_seeds_as_before():
    t = _tracker()
    seed = seed_events_from_tracker(DOM, t, T1, log=[])
    assert not any(e.contract_id == BANKROLL_CONTRACT_ID for e in seed)


class _Db:
    def __init__(self, rows):
        self.rows, self.sql, self.params = rows, None, None

    @contextmanager
    def transaction(self):
        yield self

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params):
        self.sql, self.params = sql, params

    def fetchall(self):
        return self.rows


def test_the_targeted_read_matches_the_suffix_with_right_never_like():
    """``_`` is a LIKE wildcard and ``:venue_restatement`` contains one."""
    db = _Db([(RESTATEMENT,), (DEPOSIT,)])
    assert checkpoint_keyed_keys(DOM, db=db) == {RESTATEMENT, DEPOSIT}
    assert "LIKE" not in db.sql.upper() and "right(idempotency_key, %s) = %s" in db.sql
    assert db.params == (DOM, "paper", BANKROLL_CONTRACT_ID, 18, ":venue_restatement")


def test_the_targeted_read_raises_on_a_database_error():
    class _Broken:
        @contextmanager
        def transaction(self):
            raise ConnectionError("PG down")
            yield  # pragma: no cover

    with pytest.raises(ConnectionError):
        checkpoint_keyed_keys(DOM, db=_Broken())


def test_under_pytest_the_ambient_read_is_sealed():
    """The conftest seals the boot check's ambient read, so no unit test's boot reads a
    real ledger (on a gmk CI runner, production's). Called through the MODULE attribute:
    a name imported at module load is the unsealed original."""
    import sibyl.learning.paper_ledger as pl

    assert pl.checkpoint_keyed_keys("weather") == set()
