"""Tests for the shadow paper-ledger event log (ADR-013 phase 2).

Covers the pure fold (no DB) and the producer/loader/shadow-assert against a
lightweight in-memory fake DB that mimics the ``UNIQUE(idempotency_key)
ON CONFLICT DO NOTHING`` semantics.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

from sibyl.learning.paper_ledger import (
    AppendOutcome,
    LedgerEvent,
    append_event,
    fold_matches_tracker,
    fold_realized_matches,
    fold_to_tracker,
    idempotency_key,
    load_events,
    reconcile_on_boot,
    seed_events_from_tracker,
    seed_genesis_marker,
    seed_realized_baseline,
)
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

TS = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)


# ── In-memory fake DB mimicking the table + ON CONFLICT DO NOTHING ──────────


class _FakeCursor:
    def __init__(self, store: list[dict]):
        self._store = store
        self.rowcount = 0
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple) -> None:
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO paper_ledger_events"):
            (
                domain,
                account,
                event_type,
                contract_id,
                side,
                quantity,
                price_cents,
                fee_cents,
                multiplier,
                realized,
                occurred_at,
                trace_id,
                idem,
            ) = params
            # UNIQUE(domain, account, idempotency_key) ON CONFLICT DO NOTHING
            if any(
                r["domain"] == domain and r["account"] == account and r["idem"] == idem
                for r in self._store
            ):
                self.rowcount = 0
                return
            self._store.append(
                {
                    "seq": len(self._store) + 1,
                    "domain": domain,
                    "account": account,
                    "event_type": event_type,
                    "contract_id": contract_id,
                    "side": side,
                    "quantity": quantity,
                    "price_cents": price_cents,
                    "fee_cents": fee_cents,
                    "multiplier": multiplier,
                    "realized": realized,
                    "occurred_at": occurred_at,
                    "trace_id": trace_id,
                    "idem": idem,
                }
            )
            self.rowcount = 1
        elif s.startswith("SELECT") and "FROM paper_ledger_events" in s:
            domain, account = params
            rows = [r for r in self._store if r["domain"] == domain and r["account"] == account]
            rows.sort(key=lambda r: r["seq"])
            self._result = [
                (
                    r["domain"],
                    r["account"],
                    r["event_type"],
                    r["contract_id"],
                    r["side"],
                    r["quantity"],
                    r["price_cents"],
                    r["fee_cents"],
                    r["multiplier"],
                    r["realized"],
                    r["occurred_at"],
                    r["trace_id"],
                    r["idem"],
                )
                for r in rows
            ]

    def fetchall(self) -> list[tuple]:
        return self._result

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, store: list[dict]):
        self._store = store

    def cursor(self):
        return _FakeCursor(self._store)


class _FakeDB:
    def __init__(self):
        self._store: list[dict] = []

    @contextmanager
    def transaction(self):
        yield _FakeConn(self._store)


# ── idempotency key ─────────────────────────────────────────────────────────


def test_idempotency_key_stable_and_discriminated():
    k1 = idempotency_key("fill", "X", TS, "order-1")
    k2 = idempotency_key("fill", "X", TS, "order-1")
    k3 = idempotency_key("fill", "X", TS, "order-2")
    assert k1 == k2
    assert k1 != k3


# ── pure fold ────────────────────────────────────────────────────────────────


def test_fold_reproduces_round_trip():
    events = [
        LedgerEvent("crypto", "fill", "KXBTC", "yes", 10, 60, TS, "fill|KXBTC|a"),
        LedgerEvent("crypto", "fill", "KXBTC", "no", 10, 30, TS, "fill|KXBTC|b"),
    ]
    folded = fold_to_tracker(events, 100_000)
    # Mirror the same fills into a direct tracker.
    ref = PnLTracker(initial_equity_cents=100_000)
    ref.record_fill("KXBTC", Side.YES, 60, 10)
    ref.record_fill("KXBTC", Side.NO, 30, 10)
    assert folded._cash_cents == ref._cash_cents
    assert folded.realized_pnl_cents == ref.realized_pnl_cents == 100

    ok, _ = folded.check_accounting_consistency()
    assert ok


def test_fold_with_fees():
    events = [
        LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "a", fee_cents=20),
    ]
    folded = fold_to_tracker(events, 100_000)
    # cash: 100000 - 600 - 20 = 99380; realized -20 (fee).
    assert folded._cash_cents == 99_380
    assert folded.realized_pnl_cents == -20


def test_fold_settlement_yes_win_matches_live():
    """Settlement fold replays through settle_contract — byte-identical to live."""
    # Live: buy YES @60 x10, market resolves YES → win.
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("KXBTC", Side.YES, 60, 10)
    live.settle_contract("KXBTC", market_outcome_yes=True)

    # Fold the same fill + a settlement event (price 100 = YES resolved).
    events = [
        LedgerEvent("crypto", "fill", "KXBTC", "yes", 10, 60, TS, "f1"),
        LedgerEvent("crypto", "settlement", "KXBTC", "", 0, 100, TS, "s1"),
    ]
    folded = fold_to_tracker(events, 100_000)
    assert folded._cash_cents == live._cash_cents
    assert folded.realized_pnl_cents == live.realized_pnl_cents
    # YES@60 → win pays 100 → +40/contract = +400.
    assert folded.realized_pnl_cents == 400


def test_fold_settlement_no_side_loss_matches_live():
    """A NO-side holder wins when the market resolves NO — fold must agree."""
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("KXBTC", Side.NO, 30, 10)  # hold NO @30
    live.settle_contract("KXBTC", market_outcome_yes=False)  # NO resolves → NO wins

    events = [
        LedgerEvent("crypto", "fill", "KXBTC", "no", 10, 30, TS, "f1"),
        LedgerEvent("crypto", "settlement", "KXBTC", "", 0, 0, TS, "s1"),  # price 0 = NO
    ]
    folded = fold_to_tracker(events, 100_000)
    assert folded._cash_cents == live._cash_cents
    assert folded.realized_pnl_cents == live.realized_pnl_cents


def test_fold_applies_mtm_daily_variation():
    """ADR-013 A2: futures 'mtm' events book the daily variation margin
    (realized_pnl_cents) directly. Invariant preserved."""
    events = [
        # Two daily marks: +$120 then -$45 variation.
        LedgerEvent(
            "futures",
            "mtm",
            "ESM26",
            "buy",
            1,
            500000,
            TS,
            "m1",
            multiplier=50,
            realized_pnl_cents=12000,
        ),
        LedgerEvent(
            "futures",
            "mtm",
            "ESM26",
            "buy",
            1,
            499100,
            TS,
            "m2",
            multiplier=50,
            realized_pnl_cents=-4500,
        ),
    ]
    folded = fold_to_tracker(events, 1_000_000)
    assert folded.realized_pnl_cents == 7500  # 12000 - 4500
    assert folded._cash_cents == 1_007_500  # initial + variation (no open basis)
    ok, residual = folded.check_accounting_consistency()
    assert ok and residual == 0


def test_fold_mtm_no_realized_is_noop():
    """An mtm event without realized_pnl_cents (malformed) is a safe no-op."""
    events = [LedgerEvent("futures", "mtm", "ESM26", "buy", 1, 500000, TS, "m1", multiplier=50)]
    folded = fold_to_tracker(events, 100_000)
    assert folded._cash_cents == 100_000
    ok, _ = folded.check_accounting_consistency()
    assert ok


def test_fold_applies_adjustment_realized():
    """ADR-013 phase 3: 'adjustment' events book realized P&L directly
    (equities notional book has no FIFO). Invariant preserved."""
    events = [
        LedgerEvent("equities", "adjustment", "AAPL", "", 0, 0, TS, "a1", realized_pnl_cents=5000),
        LedgerEvent("equities", "adjustment", "MSFT", "", 0, 0, TS, "a2", realized_pnl_cents=-2000),
    ]
    folded = fold_to_tracker(events, 2_500_000)
    assert folded.realized_pnl_cents == 3000  # 5000 - 2000
    assert folded._cash_cents == 2_503_000  # initial + realized (no open basis)
    ok, residual = folded.check_accounting_consistency()
    assert ok and residual == 0


def test_fold_realized_matches_equities_book():
    """Realized-only assert for the equities residual book."""
    db = _FakeDB()
    append_event(
        LedgerEvent("equities", "adjustment", "AAPL", "", 0, 0, TS, "a1", realized_pnl_cents=5000),
        db=db,
    )
    append_event(
        LedgerEvent("equities", "adjustment", "MSFT", "", 0, 0, TS, "a2", realized_pnl_cents=1000),
        db=db,
    )
    ok, detail = fold_realized_matches("equities", 6000, db=db)
    assert ok, detail
    assert detail["fold_realized_cents"] == 6000
    # A book that diverged from the log:
    ok2, detail2 = fold_realized_matches("equities", 9999, db=db)
    assert not ok2
    assert detail2["realized_delta_cents"] == 6000 - 9999


# ── producer + loader + shadow assert against the fake DB ────────────────────


def test_append_is_idempotent():
    db = _FakeDB()
    ev = LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "dup-key")
    assert append_event(ev, db=db) is AppendOutcome.INSERTED
    # Same idempotency_key → no-op (the dedup contract working, NOT an error).
    assert append_event(ev, db=db) is AppendOutcome.DUPLICATE
    assert len(load_events("crypto", db=db)) == 1


def test_load_events_ordered():
    db = _FakeDB()
    append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
    append_event(LedgerEvent("crypto", "fill", "X", "no", 10, 30, TS, "k2"), db=db)
    evs = load_events("crypto", db=db)
    assert [e.idempotency_key for e in evs] == ["k1", "k2"]


def test_fold_matches_tracker_ok_when_log_mirrors_live():
    db = _FakeDB()
    # Live tracker did a round trip.
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    live.record_fill("X", Side.NO, 30, 10)
    # Log captured the same two fills.
    append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
    append_event(LedgerEvent("crypto", "fill", "X", "no", 10, 30, TS, "k2"), db=db)
    ok, detail = fold_matches_tracker("crypto", live, db=db)
    assert ok, detail
    assert detail["cash_delta_cents"] == 0
    assert detail["realized_delta_cents"] == 0


def test_fold_matches_tracker_detects_missing_event():
    db = _FakeDB()
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 60, 10)
    live.record_fill("X", Side.NO, 30, 10)  # closed in live, +100 realized
    # Log MISSING the closing fill — fold will diverge.
    append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
    ok, detail = fold_matches_tracker("crypto", live, db=db)
    assert not ok
    assert detail["realized_delta_cents"] != 0


def test_fold_matches_tracker_skips_when_no_events():
    db = _FakeDB()
    live = PnLTracker(initial_equity_cents=100_000)
    ok, detail = fold_matches_tracker("crypto", live, db=db)
    assert ok
    assert "skipped" in detail


def test_seed_then_forward_activity_matches():
    """Backfill seed reproduces the open book; forward fills validate against it."""
    db = _FakeDB()
    # Live tracker holds one open position (seeded) then opens another live.
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("OPEN1", Side.YES, 40, 10)  # pre-existing open book

    # Seed the log from the current open book.
    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(ev, db=db)
    # A fold of just the seed reproduces cash for the open book.
    ok, detail = fold_matches_tracker("crypto", live, db=db)
    assert ok, detail
    assert detail["cash_delta_cents"] == 0

    # Forward activity appended live + to the log stays consistent.
    live.record_fill("OPEN2", Side.YES, 55, 5)
    append_event(LedgerEvent("crypto", "fill", "OPEN2", "yes", 5, 55, TS, "fwd|OPEN2|1"), db=db)
    ok2, detail2 = fold_matches_tracker("crypto", live, db=db)
    assert ok2, detail2
    assert detail2["cash_delta_cents"] == 0


def test_seed_is_idempotent():
    db = _FakeDB()
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("X", Side.YES, 40, 10)
    seed = seed_events_from_tracker("crypto", live, TS, log=[])
    for ev in seed:
        append_event(ev, db=db)
    # Re-running the backfill is a no-op (seed-scoped idempotency keys).
    for ev in seed:
        assert append_event(ev, db=db) is AppendOutcome.DUPLICATE
    assert len(load_events("crypto", db=db)) == len(seed)


def test_seed_with_realized_baseline_matches():
    """KEYSTONE (ADR-013 cutover): a book with BOTH open positions and nonzero
    accumulated realized seeds to a fold that reproduces the tracker's cash AND
    realized EXACTLY — both deltas 0. Without the realized baseline the fold
    would report -realized on both and fail the --require-all cutover gate."""
    db = _FakeDB()
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("CLOSED", Side.YES, 60, 10)
    live.record_fill("CLOSED", Side.NO, 30, 10)  # close → +100 realized
    live.record_fill("OPEN", Side.YES, 40, 10)  # still-open book
    assert live.realized_pnl_cents == 100

    for ev in seed_events_from_tracker("crypto", live, TS, log=[]):
        append_event(ev, db=db)
    ok, detail = fold_matches_tracker("crypto", live, db=db)
    assert ok, detail
    assert detail["cash_delta_cents"] == 0
    assert detail["realized_delta_cents"] == 0
    assert detail["fold_realized_cents"] == 100


def test_seed_includes_one_realized_baseline_adjustment():
    """The enhanced seed appends exactly one 'adjustment' baseline carrying the
    tracker's realized, keyed stably per (domain) so re-seeding is a no-op."""
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("CLOSED", Side.YES, 60, 10)
    live.record_fill("CLOSED", Side.NO, 30, 10)  # realized +100
    live.record_fill("OPEN", Side.YES, 40, 10)
    seed = seed_events_from_tracker("crypto", live, TS, log=[])
    adjustments = [e for e in seed if e.event_type == "adjustment"]
    assert len(adjustments) == 1
    assert adjustments[0].realized_pnl_cents == 100
    assert adjustments[0].idempotency_key == "seed-realized|crypto"


def test_seed_no_realized_baseline_when_zero():
    """A flat-realized book seeds open positions only — no baseline event
    (keeps the existing realized=0 seed behaviour byte-identical)."""
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("OPEN", Side.YES, 40, 10)  # realized 0
    seed = seed_events_from_tracker("crypto", live, TS, log=[])
    assert all(e.event_type == "fill" for e in seed)
    assert seed_realized_baseline("crypto", 0, TS) == []


def test_seed_with_realized_is_idempotent():
    db = _FakeDB()
    live = PnLTracker(initial_equity_cents=100_000)
    live.record_fill("CLOSED", Side.YES, 60, 10)
    live.record_fill("CLOSED", Side.NO, 30, 10)
    live.record_fill("OPEN", Side.YES, 40, 10)
    seed = seed_events_from_tracker("crypto", live, TS, log=[])
    for ev in seed:
        append_event(ev, db=db)
    for ev in seed:  # baseline adjustment included — all no-ops
        assert append_event(ev, db=db) is AppendOutcome.DUPLICATE
    assert len(load_events("crypto", db=db)) == len(seed)


def test_seed_realized_baseline_residual_book_matches():
    """Residual books (equities Alpaca, copy) have no PnLTracker — the standalone
    baseline makes fold_realized_matches pass against the persisted realized."""
    db = _FakeDB()
    for ev in seed_realized_baseline("equities", 6000, TS):
        append_event(ev, db=db)
    ok, detail = fold_realized_matches("equities", 6000, db=db)
    assert ok, detail
    assert detail["fold_realized_cents"] == 6000


def test_genesis_marker_folds_to_zero_state_tracker():
    """A zero-state tracker book (no positions, 0 realized) seeds nothing, so it
    gets a genesis marker — the fold of which reproduces the zero-state EXACTLY,
    so the --require-all gate passes instead of treating an empty log as failure."""
    db = _FakeDB()
    live = PnLTracker(initial_equity_cents=100_000)  # fresh — no fills, 0 realized
    for ev in seed_genesis_marker("mlb", TS):
        append_event(ev, db=db)
    ok, detail = fold_matches_tracker("mlb", live, db=db)
    assert ok, detail
    assert "skipped" not in detail  # log is non-empty → really validated, not vacuous
    assert detail["cash_delta_cents"] == 0
    assert detail["realized_delta_cents"] == 0


def test_genesis_marker_folds_to_zero_realized_residual():
    """A residual book with 0 realized (equities/mm before any close) — the
    genesis marker makes fold_realized_matches pass (0 == 0) on a non-empty log."""
    db = _FakeDB()
    for ev in seed_genesis_marker("mm_economics", TS):
        append_event(ev, db=db)
    ok, detail = fold_realized_matches("mm_economics", 0, db=db)
    assert ok, detail
    assert "skipped" not in detail
    assert detail["fold_realized_cents"] == 0


def test_genesis_marker_is_idempotent():
    db = _FakeDB()
    marker = seed_genesis_marker("mlb", TS)
    for ev in marker:
        append_event(ev, db=db)
    for ev in marker:
        assert append_event(ev, db=db) is AppendOutcome.DUPLICATE
    assert len(load_events("mlb", db=db)) == 1


def test_genesis_marker_is_noop_under_forward_activity():
    """Forward fills appended after the genesis marker still reconcile — the
    genesis is a harmless zero no-op the fold absorbs."""
    db = _FakeDB()
    live = PnLTracker(initial_equity_cents=100_000)
    for ev in seed_genesis_marker("mlb", TS):
        append_event(ev, db=db)
    # The book then opens a position; the live producer logs the fill.
    live.record_fill("Y", Side.YES, 40, 10)
    append_event(LedgerEvent("mlb", "fill", "Y", "yes", 10, 40, TS, "fwd|Y|1"), db=db)
    ok, detail = fold_matches_tracker("mlb", live, db=db)
    assert ok, detail
    assert detail["cash_delta_cents"] == 0


def test_append_fail_soft_on_db_error():
    class _BrokenDB:
        @contextmanager
        def transaction(self):
            raise RuntimeError("pg down")
            yield  # pragma: no cover

    assert (
        append_event(LedgerEvent("crypto", "fill", "X", "yes", 1, 50, TS, "k"), db=_BrokenDB())
        is AppendOutcome.ERROR
    )
    assert load_events("crypto", db=_BrokenDB()) == []


class TestReconcileOnBoot:
    """ADR-013 phase 5 cutover: fold-vs-checkpoint reconciliation at boot."""

    def test_agreeing_log_returns_checkpoint_unchanged(self):
        db = _FakeDB()
        ckpt = PnLTracker(initial_equity_cents=100_000)
        ckpt.record_fill("X", Side.YES, 60, 10)
        for ev in seed_events_from_tracker("crypto", ckpt, TS, log=[]):
            append_event(ev, db=db)
        out = reconcile_on_boot("crypto", ckpt, db=db)
        assert out is ckpt  # unchanged object — log adds nothing

    def test_empty_log_returns_checkpoint(self):
        db = _FakeDB()
        ckpt = PnLTracker(initial_equity_cents=100_000)
        ckpt.record_fill("X", Side.YES, 60, 10)
        out = reconcile_on_boot("crypto", ckpt, db=db)
        assert out is ckpt

    def test_disagreement_fold_wins(self):
        db = _FakeDB()
        # Checkpoint says realized=0 (only an open); log says a close happened.
        ckpt = PnLTracker(initial_equity_cents=100_000)
        ckpt.record_fill("X", Side.YES, 60, 10)  # open only → realized 0
        append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
        append_event(
            LedgerEvent("crypto", "fill", "X", "no", 10, 30, TS, "k2"), db=db
        )  # close +100
        out = reconcile_on_boot("crypto", ckpt, db=db)
        assert out is not ckpt  # replaced by the fold
        assert out.realized_pnl_cents == 100  # the fold's realized wins

    def test_disagreement_preserves_aux_state(self):
        db = _FakeDB()
        ckpt = PnLTracker(initial_equity_cents=100_000)
        ckpt.record_fill("X", Side.YES, 60, 10)
        ckpt._auxiliary = {"kill_switch": {"triggered": True}, "drawdown": None}
        append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
        append_event(LedgerEvent("crypto", "fill", "X", "no", 10, 30, TS, "k2"), db=db)
        out = reconcile_on_boot("crypto", ckpt, db=db)
        # Non-ledger aux state carried forward onto the winning fold.
        assert out._auxiliary["kill_switch"] == {"triggered": True}

    def test_error_returns_checkpoint(self):
        class _BrokenDB:
            def transaction(self):
                raise RuntimeError("pg down")

        ckpt = PnLTracker(initial_equity_cents=100_000)
        ckpt.record_fill("X", Side.YES, 60, 10)
        # load_events fails-soft to [] → empty → returns checkpoint.
        out = reconcile_on_boot("crypto", ckpt, db=_BrokenDB())
        assert out is ckpt

    def test_partial_log_does_not_clobber_checkpoint(self):
        """COMPLETENESS GUARD: a seeded (partial) log folds to LOWER realized
        than the checkpoint — it must NOT win (would wipe valid history)."""
        db = _FakeDB()
        # Checkpoint carries real realized history (e.g. +5000 from past closes).
        ckpt = PnLTracker(initial_equity_cents=100_000)
        ckpt._realized_pnl_cents = 5000
        ckpt._cash_cents = 105_000
        # Log was seeded from the open book only → realized ~0 (one open fill).
        append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "seed1"), db=db)
        out = reconcile_on_boot("crypto", ckpt, db=db)
        # Fold realized (0) << checkpoint realized (5000) → keep checkpoint.
        assert out is ckpt
        assert out.realized_pnl_cents == 5000

    def test_fold_more_complete_still_wins(self):
        """When the fold's realized is HIGHER (more complete), it still wins."""
        db = _FakeDB()
        ckpt = PnLTracker(initial_equity_cents=100_000)
        ckpt.record_fill("X", Side.YES, 60, 10)  # open only → realized 0
        append_event(LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "k1"), db=db)
        append_event(LedgerEvent("crypto", "fill", "X", "no", 10, 30, TS, "k2"), db=db)  # +100
        out = reconcile_on_boot("crypto", ckpt, db=db)
        assert out is not ckpt
        assert out.realized_pnl_cents == 100


# ── reconcile_realized_checkpoint — shared residual-book boot reconcile ──────


class TestReconcileRealizedCheckpoint:
    @staticmethod
    def _events(*pnls: int):
        from datetime import UTC, datetime

        from sibyl.learning.paper_ledger import LedgerEvent

        ts = datetime(2026, 7, 9, tzinfo=UTC)
        return [
            LedgerEvent("vrp", "adjustment", f"C{i}", "", 0, 0, ts, f"k{i}", realized_pnl_cents=p)
            for i, p in enumerate(pnls)
        ]

    def test_adopts_fold_under_canonical_gate(self, monkeypatch):
        import sibyl.learning.paper_ledger as pl

        monkeypatch.setenv("SIBYL_PAPER_LEDGER_CANONICAL", "1")
        monkeypatch.setattr(pl, "load_events", lambda *a, **k: self._events(500, -120))
        assert pl.reconcile_realized_checkpoint("vrp", 500) == 380

    def test_keeps_checkpoint_without_gate(self, monkeypatch, caplog):
        import logging as _logging

        import sibyl.learning.paper_ledger as pl

        monkeypatch.delenv("SIBYL_PAPER_LEDGER_CANONICAL", raising=False)
        monkeypatch.setattr(pl, "load_events", lambda *a, **k: self._events(500, -120))
        with caplog.at_level(_logging.WARNING):
            assert pl.reconcile_realized_checkpoint("vrp", 500) == 500
        assert any("keeping the checkpoint" in r.message for r in caplog.records)

    def test_match_is_silent(self, monkeypatch, caplog):
        import logging as _logging

        import sibyl.learning.paper_ledger as pl

        monkeypatch.setattr(pl, "load_events", lambda *a, **k: self._events(380))
        with caplog.at_level(_logging.WARNING):
            assert pl.reconcile_realized_checkpoint("vrp", 380) == 380
        assert not caplog.records

    def test_empty_log_keeps_checkpoint(self, monkeypatch):
        import sibyl.learning.paper_ledger as pl

        monkeypatch.setenv("SIBYL_PAPER_LEDGER_CANONICAL", "1")
        monkeypatch.setattr(pl, "load_events", lambda *a, **k: [])
        assert pl.reconcile_realized_checkpoint("vrp", 777) == 777

    def test_failsoft_on_ledger_error(self, monkeypatch):
        import sibyl.learning.paper_ledger as pl

        def _boom(*a, **k):
            raise RuntimeError("pg down")

        monkeypatch.setattr(pl, "load_events", _boom)
        assert pl.reconcile_realized_checkpoint("vrp", 42) == 42


# ── AppendOutcome tri-state (#1799 panel round, fix 6) ───────────────────────


def test_append_outcome_distinguishes_insert_duplicate_error():
    """The old ``bool`` return conflated "already there" (the dedup contract
    WORKING) with "the write failed" (the event may be LOST) — a caller could
    not warn on the loss direction. The tri-state enum separates them while
    keeping truthiness (INSERTED truthy, both others falsy) so existing
    ``if append_event(...)`` insert-counting callers are unchanged."""
    from sibyl.learning.paper_ledger import AppendOutcome

    db = _FakeDB()
    ev = LedgerEvent("crypto", "fill", "X", "yes", 10, 60, TS, "tri-key")
    first = append_event(ev, db=db)
    second = append_event(ev, db=db)
    assert first is AppendOutcome.INSERTED
    assert second is AppendOutcome.DUPLICATE

    class _Boom:
        def transaction(self):
            raise RuntimeError("PG down")

    assert append_event(ev, db=_Boom()) is AppendOutcome.ERROR

    # bool-compat: seed scripts count inserts via truthiness.
    assert bool(first) is True
    assert bool(second) is False
    assert bool(AppendOutcome.ERROR) is False
