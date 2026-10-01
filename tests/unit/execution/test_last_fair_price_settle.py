"""A "last fair price" settle (#2393) is booked at the venue's price, in whole cents.

KXHIGHMIA-26APR11's B80.5 settled ``result='scalar'`` at 0.99: a YES contract was paid 99c
and a NO contract 1c. Every book that holds money must agree on that: the tracker, the
paper market client, the shadow ledger and its replay, and R3's reconciliation. A
record-only row is excluded under the reason's name, never settled with a yes/no label
and never dead-lettered.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.execution.live_trader import SettlementBatch
from sibyl.learning.account_reconciliation import SettleClass, reconcile_book, traded_contracts
from sibyl.learning.paper_ledger import LedgerEvent, fold_to_tracker, strict_event_problem
from sibyl.markets.base import Position, Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.reality.determination_store import VenueVerdicts
from unit.execution import test_venue_determination_capture as sweep_seam

CID = "KXHIGHMIA-26APR11-B80.5"
T0 = datetime(2026, 4, 20, 20, 0, tzinfo=UTC)
ENTRY, QTY = 40, 10


def _tracker(side: Side = Side.YES) -> PnLTracker:
    t = PnLTracker(initial_equity_cents=100_000)
    t.record_fill(CID, side, ENTRY, QTY)
    return t


# ── the tracker ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("side", "yes_cents", "realized"),
    [
        (Side.YES, 99, (99 - ENTRY) * QTY),
        (Side.NO, 99, (1 - ENTRY) * QTY),
        (Side.YES, 1, (1 - ENTRY) * QTY),
        (Side.NO, 1, (99 - ENTRY) * QTY),
    ],
)
def test_a_position_is_paid_the_venues_price_by_its_side(side, yes_cents, realized):
    t = _tracker(side)
    cash_before = t.summary()["cash_cents"]
    assert t.preview_settlement_at(CID, yes_cents) == realized
    assert t.settle_contract_at(CID, yes_cents) == realized
    assert t.realized_pnl_cents == realized
    assert t.summary()["cash_cents"] - cash_before == realized + ENTRY * QTY  # the payout
    assert CID not in t.open_position_ids


@pytest.mark.parametrize("outcome_yes", [True, False])
def test_control_100_and_0_book_exactly_what_a_yes_no_settle_books(outcome_yes):
    binary, priced = _tracker(), _tracker()
    assert binary.settle_contract(CID, outcome_yes) == priced.settle_contract_at(
        CID, 100 if outcome_yes else 0
    )
    assert binary.summary() == priced.summary()


@pytest.mark.parametrize("bad", [101, -1, 99.0, True, "99", None])
def test_a_payout_that_is_not_an_int_in_range_is_refused(bad):
    t = _tracker()
    with pytest.raises(ValueError):
        t.settle_contract_at(CID, bad)
    assert CID in t.open_position_ids


def test_no_position_or_a_directional_one_books_nothing():
    assert PnLTracker(initial_equity_cents=100_000).settle_contract_at(CID, 99) is None
    t = PnLTracker(initial_equity_cents=100_000)
    t.record_fill(CID, Side.BUY, ENTRY, QTY)
    assert t.settle_contract_at(CID, 99) is None
    assert CID in t.open_position_ids


# ── the paper market client ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("side", "paid"), [(Side.YES, 99 * QTY), (Side.NO, 1 * QTY)])
def test_the_paper_client_pays_the_same_price(side, paid):
    client = PaperMarketClient()
    client._positions[CID] = Position(
        contract_id=CID, side=side, quantity=QTY, avg_entry_cents=ENTRY
    )
    before = client._balance_cents
    assert client.settle_contract_at(CID, 99) == [(CID, paid)]
    assert client._balance_cents - before == paid


@pytest.mark.parametrize(("side", "yes", "paid"), [(Side.YES, True, 100 * QTY), (Side.NO, True, 0)])
def test_control_the_paper_clients_yes_no_settle_is_unchanged(side, yes, paid):
    client = PaperMarketClient()
    client._positions[CID] = Position(
        contract_id=CID, side=side, quantity=QTY, avg_entry_cents=ENTRY
    )
    assert client.settle_contract(CID, yes) == [(CID, paid)]


# ── the ledger, its replay and R3 ────────────────────────────────────────────────────


def _events(price: int, realized: int) -> list[LedgerEvent]:
    return [
        LedgerEvent(
            domain="weather",
            event_type="fill",
            contract_id=CID,
            side="yes",
            quantity=QTY,
            price_cents=ENTRY,
            occurred_at=T0,
            idempotency_key="f1",
        ),
        LedgerEvent(
            domain="weather",
            event_type="settlement",
            contract_id=CID,
            side="",
            quantity=0,
            price_cents=price,
            occurred_at=T0,
            idempotency_key="s1",
            realized_pnl_cents=realized,
        ),
    ]


def test_the_replay_books_a_99_settlement_at_99_not_as_no():
    events = _events(99, (99 - ENTRY) * QTY)
    assert all(strict_event_problem(e) is None for e in events)
    assert fold_to_tracker(events, 100_000).realized_pnl_cents == (99 - ENTRY) * QTY


@pytest.mark.parametrize(("venue", "klass"), [(99, SettleClass.AGREE), (98, SettleClass.DISAGREE)])
def test_r3_prices_a_fractional_settle_on_the_venues_price(venue, klass):
    events = _events(99, (99 - ENTRY) * QTY)
    v = VenueVerdicts(decided={}, contradictory=frozenset(), fractional={CID: venue})
    rec = reconcile_book(
        "weather", events, v, asked=traded_contracts(events), initial_equity_cents=100_000
    )
    (record,) = rec.records
    assert record.klass is klass
    assert record.venue_cents == (venue - ENTRY) * QTY
    assert record.restatement_cents == (0 if klass is SettleClass.AGREE else (venue - 99) * QTY)


# ── LiveTrader: a held position, and a record-only row ───────────────────────────────


def test_a_held_position_is_booked_at_the_price_with_no_yes_no_event(monkeypatch):
    import sibyl.learning.paper_ledger as pl

    appended: list[LedgerEvent] = []
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    monkeypatch.setattr(pl, "append_event", appended.append)
    trader = sweep_seam._bare_trader()
    trader._pnl_tracker = _tracker()
    published: list = []
    trader._settlement_bus = type("_Bus", (), {"publish": lambda self, e: published.append(e)})()
    trader._contract_settler = lambda ids: SettlementBatch(fractional={CID: 99})
    trader._settle_expired()
    assert trader._pnl_tracker.realized_pnl_cents == (99 - ENTRY) * QTY
    assert CID in trader._settled_contract_ids
    assert published == [], "a 99c settle must not publish a yes/no SettlementEvent"
    assert [(e.event_type, e.price_cents, e.realized_pnl_cents) for e in appended] == [
        ("settlement", 99, (99 - ENTRY) * QTY)
    ]


def test_a_record_only_row_is_excluded_by_name_never_settled_or_dead_lettered(monkeypatch, caplog):
    import logging

    events: list = []
    sweep_seam._patch_capture(monkeypatch, events, captured_batches=[])
    calls: list[set[str]] = []

    def settler(ids):
        calls.append(set(ids))
        return SettlementBatch(fractional={CID: 99} if CID in ids else {})

    trader = sweep_seam._weather_trader([sweep_seam._row(CID)], events, settler=settler)
    with caplog.at_level(logging.INFO, logger="sibyl.execution.live_trader"):
        for _ in range(5):
            trader._settle_signal_forecasts()
    assert not any(e[0] == "settle" for e in events), "a 99c is not a yes/no label"
    assert CID not in trader._forecast_dead_letter.get("weather", set())
    assert CID not in trader._forecast_settle_misses.get("weather", {}), "not even one miss"
    assert trader._forecast_fractional["weather"] == {CID}
    assert calls == [{CID}], "asked once, then excluded under its name"
    named = [r.getMessage() for r in caplog.records if "venue_fractional_settle" in r.getMessage()]
    assert len(named) == 1 and CID in named[0]


def test_control_an_unaware_consumer_sees_no_settlement_item():
    batch = SettlementBatch(fractional={CID: 99})
    assert list(batch) == [] and batch.pending == frozenset()


# ── round 1 (#2393): the money end to end, the lots, the checkpoint, the payout guard ──


def test_the_paper_clients_payout_moves_inside_settle_expired(monkeypatch):
    # F8b: not the client in isolation: the trader's own settle path pays it.
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "append_event", lambda ev, db=None: None)
    trader = sweep_seam._bare_trader()
    trader._pnl_tracker = _tracker()
    trader._client = PaperMarketClient()
    trader._client._positions[CID] = Position(
        contract_id=CID, side=Side.YES, quantity=QTY, avg_entry_cents=ENTRY
    )
    before = trader._client._balance_cents
    trader._settlement_bus = None
    trader._contract_settler = lambda ids: SettlementBatch(fractional={CID: 99})
    trader._settle_expired()
    assert trader._client._balance_cents - before == 99 * QTY
    assert trader._client._positions[CID].quantity == 0  # closed, as a yes/no settle leaves it


def test_unequal_fifo_lots_realize_the_exact_payout():
    # F8c: 1 YES @ 40c and 1 YES @ 41c, paid 99c each: 198 - 81 = 117c, to the cent.
    t = PnLTracker(initial_equity_cents=100_000)
    t.record_fill(CID, Side.YES, 40, 1)
    t.record_fill(CID, Side.YES, 41, 1)
    assert t.preview_settlement_at(CID, 99) == 117
    assert t.settle_contract_at(CID, 99) == 117
    assert t.realized_pnl_cents == 117


@pytest.mark.parametrize(
    "batch",
    [
        pytest.param(lambda: SettlementBatch([(CID, True)]), id="control-yes-no"),
        pytest.param(lambda: SettlementBatch(fractional={CID: 99}), id="last-fair-price"),
    ],
)
def test_a_restart_after_a_settle_books_it_once(batch, tmp_path, monkeypatch):
    """F3: the checkpoint is saved right after the settle, as after a yes/no one, so a crash
    before the next periodic save restores the position SETTLED: one booking, one ledger
    row, and the fold agrees with the restored tracker."""
    import sibyl.learning.paper_ledger as pl
    from sibyl.learning.paper_ledger import fold_to_tracker

    ckpt = tmp_path / "paper_weather_state.json"
    ledger = [_events(99, 0)[0]]  # the fill
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    monkeypatch.setattr(pl, "append_event", lambda ev, db=None: ledger.append(ev))

    def boot(tracker: PnLTracker):
        trader = sweep_seam._bare_trader()
        trader._pnl_tracker = tracker
        trader._settlement_bus = None
        monkeypatch.setattr(trader, "_ledger_domain_for", lambda cid: "weather")
        monkeypatch.setattr(trader, "_ledger_account", lambda: "paper")
        monkeypatch.setattr(trader, "_append_settlement_record", lambda rec: None)
        monkeypatch.setattr(
            trader, "_write_validator_outcome_row", lambda **kw: None, raising=False
        )
        monkeypatch.setattr(
            trader, "_save_full_checkpoint", lambda: trader._pnl_tracker.save_checkpoint(ckpt)
        )
        trader._contract_settler = lambda ids: batch()
        return trader

    t = _tracker()
    t.save_checkpoint(ckpt)  # the post-fill save
    boot(t)._settle_expired()
    restored = PnLTracker.from_checkpoint(ckpt)  # a crash here; boot from disk
    assert CID not in restored.open_position_ids, "the settle is durable"
    boot(restored)._settle_expired()
    settles = [e for e in ledger if e.event_type == "settlement" and e.contract_id == CID]
    assert len(settles) == 1, settles
    assert fold_to_tracker(ledger, 100_000)._cash_cents == restored._cash_cents


@pytest.mark.parametrize("bad", [99.0, 99.9, True, "99", 101, -1, None])
def test_a_payout_that_is_not_whole_cents_is_skipped_never_coerced(bad, caplog):
    # F6: int(99.9) would have paid 99c; a bool would have paid 1c.
    import logging

    from sibyl.execution.live_trader import settlement_fractional_payouts

    with caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"):
        assert settlement_fractional_payouts(SettlementBatch(fractional={CID: bad})) == {}
    assert any(CID in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("cents", [0, 1, 99, 100])
def test_control_whole_cents_in_range_are_kept_both_bounds_included(cents):
    from sibyl.execution.live_trader import settlement_fractional_payouts

    assert settlement_fractional_payouts(SettlementBatch(fractional={CID: cents})) == {CID: cents}


# ── round 2 (#2393): the checkpoint save, counted ─────────────────────────────────────

CID2 = "KXHIGHMIA-26APR11-B78.5"


def _saving_trader(monkeypatch, tracker, batch, saves, ledger=None, save=None):
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    sink = ledger if ledger is not None else []
    monkeypatch.setattr(pl, "append_event", lambda ev, db=None: sink.append(ev))
    trader = sweep_seam._bare_trader()
    trader._pnl_tracker = tracker
    trader._settlement_bus = None
    monkeypatch.setattr(trader, "_ledger_domain_for", lambda cid: "weather")
    monkeypatch.setattr(trader, "_ledger_account", lambda: "paper")
    monkeypatch.setattr(trader, "_append_settlement_record", lambda rec: None)
    monkeypatch.setattr(trader, "_write_validator_outcome_row", lambda **kw: None, raising=False)

    def counted_save():
        saves.append(sorted(trader._pnl_tracker.open_position_ids))
        if save is not None:
            save(trader)

    monkeypatch.setattr(trader, "_save_full_checkpoint", counted_save)
    trader._contract_settler = lambda ids: batch
    return trader


def test_two_fractional_settles_save_one_checkpoint_and_book_once_across_a_restart(
    tmp_path, monkeypatch
):
    """Round 2: ``if booked_fractional == 1`` survived the round-1 tests (one contract each).
    Two contracts in one batch: ONE save, after both, and a restart books neither again."""
    ckpt, ledger, saves = tmp_path / "state.json", [], []
    t = PnLTracker(initial_equity_cents=100_000)
    t.record_fill(CID, Side.YES, ENTRY, QTY)
    t.record_fill(CID2, Side.NO, ENTRY, QTY)
    batch = SettlementBatch(fractional={CID: 99, CID2: 1})

    def write(trader):
        trader._pnl_tracker.save_checkpoint(ckpt)

    _saving_trader(monkeypatch, t, batch, saves, ledger, save=write)._settle_expired()
    assert saves == [[]], "one save, after both settled"
    restored = PnLTracker.from_checkpoint(ckpt)
    assert restored.open_position_ids == set()
    _saving_trader(monkeypatch, restored, batch, saves, ledger, save=write)._settle_expired()
    settles = sorted((e.contract_id, e.price_cents) for e in ledger if e.event_type == "settlement")
    assert settles == [(CID2, 1), (CID, 99)]
    assert saves == [[]], "the restarted process had nothing to book, so it saved nothing"


def test_a_failing_save_warns_and_the_settle_stands(monkeypatch, caplog):
    import logging

    saves: list = []

    def boom(trader):
        raise OSError("disk full")

    trader = _saving_trader(
        monkeypatch, _tracker(), SettlementBatch(fractional={CID: 99}), saves, save=boom
    )
    with caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"):
        trader._settle_expired()  # does not raise
    assert len(saves) == 1
    assert trader._pnl_tracker.realized_pnl_cents == (99 - ENTRY) * QTY
    assert any("last-fair-price settlement" in r.getMessage() for r in caplog.records)


def test_no_save_when_no_fractional_settle_booked(monkeypatch):
    # A price for a contract this book does not hold books nothing, so it saves nothing.
    saves: list = []
    trader = _saving_trader(
        monkeypatch, _tracker(), SettlementBatch(fractional={"NOT-HELD": 99}), saves
    )
    trader._settle_expired()
    assert saves == []
    assert CID in trader._pnl_tracker.open_position_ids


# ── round 2: each CONSUMER goes through the payout guard, not just the helper ──────────


def test_settle_expired_reads_payouts_through_the_guard(monkeypatch):
    # A raw 99.5 would reach the tracker, which raises: the guard skips it instead.
    trader = sweep_seam._bare_trader()
    trader._pnl_tracker = _tracker()
    trader._settlement_bus = None
    trader._contract_settler = lambda ids: SettlementBatch(fractional={CID: 99.5})
    trader._settle_expired()
    assert CID in trader._pnl_tracker.open_position_ids
    assert CID not in trader._settled_contract_ids


def test_the_forecast_sweep_reads_payouts_through_the_guard(monkeypatch):
    # A bool is not a price: the record-only row is NOT excluded as a last fair price.
    events: list = []
    sweep_seam._patch_capture(monkeypatch, events, captured_batches=[])
    trader = sweep_seam._weather_trader(
        [sweep_seam._row(CID)], events, settler=lambda ids: SettlementBatch(fractional={CID: True})
    )
    trader._settle_signal_forecasts()
    assert CID not in trader._forecast_fractional.get("weather", set())
