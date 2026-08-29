"""ADR-013 shadow-ledger emitters for the equities cohort value-rebalance book.

The cohort book is a dollar/NAV book (fractional shares) → a RESIDUAL ledger book
like the base equities Alpaca book: every close/trim emits an 'adjustment' event
carrying the realized delta, and the strategy publishes a residual snapshot
(realized_pnl_cents only) at the soak key. These tests prove the chain:
realized accounting → 'adjustment' emission (tagged equities_<H>d) → residual
snapshot → fold reconciles Σ(adjustments) to the snapshot.

The fake here is Kimi's ON-CONFLICT dict store (#1799 panel round), NOT a
capture list: it mirrors ``UNIQUE(domain, account, idempotency_key)
ON CONFLICT DO NOTHING`` via ``setdefault``-style first-writer-wins, so every
test can assert THE MONEY INVARIANT — row count AND Σ(realized) — instead of
merely observing that ``append_event`` was called. A capture list passed while
production silently dropped the second same-key event; the store cannot.
"""

from __future__ import annotations

import fcntl
import json
import os
from datetime import UTC, datetime

import pytest

import sibyl.learning.paper_ledger as pl
import sibyl.trading.equities_value as ev_mod
from sibyl.learning.paper_ledger import AppendOutcome, LedgerEvent, fold_to_tracker
from sibyl.trading.equities_value import (
    EquitiesValueConfig,
    EquitiesValueRebalanceStrategy,
    _max_seq_from_adjustment_keys,
    _pg_adjustment_seq_floor,
)

TS = datetime(2026, 6, 5, tzinfo=UTC)


def _strat(tmp_path, h: int = 30):
    state = tmp_path / f"equities_value_{h}d_ledger.json"
    ev = EquitiesValueConfig(
        max_holding_days=h,
        state_path=str(state),
        bankroll_dollars=25_000.0,
        round_trip_cost_bps=5.0,
    )
    return EquitiesValueRebalanceStrategy(ev)


class _ConflictStore:
    """In-memory mirror of ``UNIQUE(domain, account, idempotency_key)
    ON CONFLICT DO NOTHING``: first writer wins, a same-key second append is a
    DUPLICATE that stores nothing — exactly the PG semantics whose silent-drop
    direction was the #1799 −1242c drift."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str, str], LedgerEvent] = {}

    def append(self, ev: LedgerEvent, **kw) -> AppendOutcome:
        key = (ev.domain, ev.account, ev.idempotency_key)
        if key in self.store:
            return AppendOutcome.DUPLICATE
        self.store.setdefault(key, ev)
        return AppendOutcome.INSERTED

    def append_batch(self, events, **kw) -> AppendOutcome:
        """#1845: the producer now writes a cycle's events in ONE transaction.

        Modelled ATOMICALLY on purpose — a batch that raises must leave the
        store untouched, because the whole point of the change is that a
        partially-written cycle (committed emits + a rolled-back checkpoint)
        would strand rows for realizations the book no longer believes in.
        """
        if not events:
            return AppendOutcome.DUPLICATE
        staged = dict(self.store)
        inserted = 0
        for ev in events:
            key = (ev.domain, ev.account, ev.idempotency_key)
            if key in staged:
                continue
            staged[key] = ev
            inserted += 1
        self.store = staged
        return AppendOutcome.INSERTED if inserted else AppendOutcome.DUPLICATE

    def rows(self) -> list[LedgerEvent]:
        return list(self.store.values())

    def realized_sum(self) -> int:
        return sum(e.realized_pnl_cents or 0 for e in self.store.values())


def _conflict(monkeypatch) -> _ConflictStore:
    """Patch append_event with the ON-CONFLICT store (no DB)."""
    store = _ConflictStore()
    monkeypatch.setattr(pl, "append_event", store.append)
    monkeypatch.setattr(pl, "append_events_atomic", store.append_batch)
    return store


def test_sell_all_emits_adjustment_with_cohort_domain(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    store = _conflict(monkeypatch)
    s = _strat(tmp_path, 30)
    s._ledger.holdings["AAPL"] = {"shares": 10.0, "entry_price": 100.0, "entry_date": "2026-01-01"}
    s._ledger.cash = 24_000.0

    # Sell 10 @110: proceeds 1100, cost 5bps*1100=0.55, realized=(1100-0.55)-10*100=99.45 → 9945c
    s._sell_all("AAPL", 110.0, TS)
    s._flush_emissions()

    assert s._ledger.realized_cents == 9945
    assert len(store.rows()) == 1
    ev = store.rows()[0]
    assert ev.event_type == "adjustment"
    assert ev.domain == "equities_30d"  # cohort tag, NOT generic "equities"
    assert ev.account == "paper"
    assert ev.realized_pnl_cents == 9945
    assert store.realized_sum() == s._ledger.realized_cents  # the money invariant
    assert "AAPL" not in s._ledger.holdings  # lot closed


def test_residual_snapshot_folds_to_emitted_adjustments(tmp_path, monkeypatch):
    """Σ(stored adjustments) == residual snapshot realized → soak reconciles."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    store = _conflict(monkeypatch)
    s = _strat(tmp_path, 250)
    s._ledger.holdings = {
        "MSFT": {"shares": 5.0, "entry_price": 200.0, "entry_date": "2026-01-01"},
        "NVDA": {"shares": 2.0, "entry_price": 500.0, "entry_date": "2026-01-01"},
    }
    s._ledger.cash = 14_000.0

    s._sell_all("MSFT", 220.0, TS)  # gain

    s._flush_emissions()
    s._sell_partial("NVDA", 1.0, 450.0, TS)  # loss on 1 share

    s._flush_emissions()  # real cycle flushes before the snapshot

    s._write_residual_snapshot()
    snap = json.loads((tmp_path / "paper_equities_250d_state.json").read_text())

    # Residual classification: realized only, NO cash_cents/day_start_equity_cents.
    assert "realized_pnl_cents" in snap
    assert "cash_cents" not in snap and "day_start_equity_cents" not in snap
    assert snap["realized_pnl_cents"] == s._ledger.realized_cents

    # Fold the STORED (post-conflict) events realized-only → reproduces the
    # snapshot exactly. With a capture list this held even when PG dropped
    # rows; with the conflict store it is the actual reconciliation.
    folded = fold_to_tracker(store.rows(), 0)
    assert folded.realized_pnl_cents == snap["realized_pnl_cents"]
    assert all(e.domain == "equities_250d" for e in store.rows())


def test_no_emit_when_shadow_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    store = _conflict(monkeypatch)
    s = _strat(tmp_path, 60)
    s._ledger.holdings["T"] = {"shares": 10.0, "entry_price": 20.0, "entry_date": "2026-01-01"}
    s._sell_all("T", 22.0, TS)
    s._flush_emissions()
    # Realized still tracked in the ledger, but NO shadow event without the gate.
    assert s._ledger.realized_cents != 0
    assert store.rows() == []


def test_realized_survives_ledger_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    _conflict(monkeypatch)
    s = _strat(tmp_path, 90)
    s._ledger.holdings["KO"] = {"shares": 4.0, "entry_price": 50.0, "entry_date": "2026-01-01"}
    s._sell_all("KO", 60.0, TS)
    s._flush_emissions()
    realized = s._ledger.realized_cents
    assert realized > 0
    s._save_ledger()
    # Reload: realized_cents persists so emissions resume from the right baseline.
    s2 = _strat(tmp_path, 90)
    assert s2._ledger.realized_cents == realized


# ── Fix 1 (#1799 panel round): key = adjustment|<ticker>|<seq>, date DROPPED ──


def test_key_shape_is_ticker_seq_no_date(tmp_path, monkeypatch):
    """The key is ``adjustment|<ticker>|<seq>`` — no date segment. ``cycle_seq``
    is monotonic-forever per book (never resets daily), so the date was
    redundant; dropping it kills the UTC-midnight crash-replay duplicate
    (OpenAI's CRITICAL): a replay that crossed midnight used to mint a
    different key (date changed) and double-book the realization."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    store = _conflict(monkeypatch)
    s = _strat(tmp_path, 252)
    s._ledger.cycle_seq = 7
    s._emit_realized("V", 2336, datetime(2026, 6, 27, 17, 39, 0, 100, tzinfo=UTC))
    s._flush_emissions()
    assert list(store.store)[0][2] == "adjustment|V|7", (
        "key must be adjustment|<ticker>|<seq> — seq is monotonic-forever, "
        "the date segment is redundant and reintroduces midnight-replay dupes"
    )


def test_same_cycle_replay_dedups_including_across_midnight(tmp_path, monkeypatch):
    """#41 contract + the UTC-midnight kill: replays of ONE cycle (same
    persisted seq) must dedup to ONE stored row regardless of wall-clock —
    µs-apart (two staggered processes) AND across a UTC midnight (crash at
    23:59, replay at 00:01). Pre-fix the date segment made the midnight replay
    a distinct key → duplicate row. Money invariant: 1 row, Σ == one realized."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    store = _conflict(monkeypatch)
    s = _strat(tmp_path, 252)

    t1 = datetime(2026, 6, 27, 23, 59, 59, 100, tzinfo=UTC)
    t2 = datetime(2026, 6, 27, 23, 59, 59, 130, tzinfo=UTC)  # +30µs (two processes)
    t3 = datetime(2026, 6, 28, 0, 1, 0, tzinfo=UTC)  # crash-replay AFTER midnight
    s._emit_realized("V", 2336, t1)
    s._flush_emissions()
    s._emit_realized("V", 2336, t2)
    s._emit_realized("V", 2336, t3)
    s._flush_emissions()

    assert len(store.rows()) == 1, (
        "same-seq replays must dedup to ONE row — µs-apart and across midnight"
    )
    assert store.realized_sum() == 2336  # the money invariant: booked exactly once


def test_distinct_same_day_cycles_land_money_invariant(tmp_path, monkeypatch):
    """Issue #1799 regression (equities_252d −1242c, 2026-08-13): a ticker CAN
    legitimately realize twice on ONE date — aged 252d exit at the 08:56 cycle,
    same-cycle re-buy, then a second exit at the 11:33 cycle after the deploy
    changed the target. With a date-only key the second event collided with the
    first and ``ON CONFLICT DO NOTHING`` silently DROPPED it. Against the
    conflict store the pre-fix code fails THIS test with 1 row and
    Σ == −133 ≠ 487 — the drop is visible, not just the key inequality."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    store = _conflict(monkeypatch)
    s = _strat(tmp_path, 252)

    # Cycle N: the aged lot exits (JBHT −133 of 2026-08-13 08:56).
    s._ledger.cycle_seq += 1
    s._emit_realized("JBHT", -133, datetime(2026, 8, 13, 8, 56, 4, tzinfo=UTC))
    s._flush_emissions()
    # Cycle N+1, SAME date: the re-bought lot exits again (11:33, new target).
    s._ledger.cycle_seq += 1
    s._emit_realized("JBHT", 620, datetime(2026, 8, 13, 11, 33, 25, tzinfo=UTC))
    s._flush_emissions()

    assert len(store.rows()) == 2, (
        "a second same-day realization is a DISTINCT event — a shared key "
        "makes ON CONFLICT DO NOTHING silently drop it (the #1799 drift)"
    )
    assert store.realized_sum() == -133 + 620  # money invariant: BOTH booked


def test_new_keys_cannot_collide_with_legacy_date_shape_rows(tmp_path, monkeypatch):
    """Boundary with DEPLOYED history: legacy rows were keyed
    ``adjustment|<ticker>|<ISO-date>|<disc>`` (4 segments / 3 pipes — both the
    date-only and the unreleased date+seq variants). The new shape has exactly
    2 pipes and an integer third segment, so the keyspaces are DISJOINT — a new
    emission can never be swallowed by (or swallow) a legacy row. No PG
    migration needed."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    store = _conflict(monkeypatch)
    # Pre-existing legacy rows, as deployed pre-#1844.
    for legacy_key in ("adjustment|V|2026-06-27|", "adjustment|V|2026-06-27|0"):
        store.store[("equities_252d", "paper", legacy_key)] = LedgerEvent(
            domain="equities_252d",
            account="paper",
            event_type="adjustment",
            contract_id="V",
            side="",
            quantity=0,
            price_cents=0,
            realized_pnl_cents=111,
            occurred_at=TS,
            idempotency_key=legacy_key,
        )
    s = _strat(tmp_path, 252)
    s._ledger.cycle_seq = 0  # even the lowest seq cannot alias a legacy key
    s._emit_realized("V", 2336, TS)
    s._flush_emissions()
    assert len(store.rows()) == 3  # INSERTED alongside, never deduped against legacy


def test_cycle_seq_survives_ledger_roundtrip(tmp_path, monkeypatch):
    """The cycle ordinal must PERSIST: a restart that reset it to 0 would mint
    keys colliding with rows already written under the same seq —
    re-introducing the silent drop after every deploy."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    _conflict(monkeypatch)
    s = _strat(tmp_path, 90)
    s._ledger.cycle_seq = 7
    s._save_ledger()
    s2 = _strat(tmp_path, 90)
    assert s2._ledger.cycle_seq == 7


# ── Fix 2 (Kimi, 6/6): PG seq floor at load — the restore hole ──────────────


def test_max_seq_parser_ignores_legacy_and_foreign_keys():
    """Pure parser: only NEW-shape keys (3 segments, integer seq) contribute;
    legacy date-shape rows, seeds, and junk parse to nothing."""
    keys = [
        "adjustment|V|2026-06-27|0",  # legacy date+seq shape (4 segments)
        "adjustment|JBHT|2026-08-13|",  # legacy date-only shape
        "adjustment|V|7",  # new shape → 7
        "adjustment|KLAC|12",  # new shape → 12
        "adjustment|X|not-an-int",  # junk third segment
        "seed-realized|equities_252d",  # residual seed key
        "fill|X|2026-01-01T00:00:00+00:00|oid",  # different event type
    ]
    assert _max_seq_from_adjustment_keys(keys) == 12
    assert _max_seq_from_adjustment_keys([]) == 0
    assert _max_seq_from_adjustment_keys(["adjustment|V|2026-06-27|3"]) == 0


class _FloorDb:
    """Minimal db fake answering the seq-floor SELECT with fixed key rows."""

    def __init__(self, keys: list[str]):
        self._keys = keys
        self.seen_params: tuple | None = None
        outer = self

        class _Cur:
            def execute(self, sql: str, params: tuple) -> None:
                assert "idempotency_key" in sql and "event_type = 'adjustment'" in sql
                outer.seen_params = params

            def fetchall(self):
                return [(k,) for k in outer._keys]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _Conn:
            def cursor(self):
                return _Cur()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        self._conn = _Conn()

    def transaction(self):
        return self._conn


def test_pg_seq_floor_reads_max_new_shape_seq():
    db = _FloorDb(["adjustment|V|3", "adjustment|K|9", "adjustment|V|2026-06-27|99"])
    assert _pg_adjustment_seq_floor("equities_252d", db=db) == 9
    assert db.seen_params == ("equities_252d", "paper")


def test_pg_seq_floor_fail_soft_on_pg_down():
    class _Boom:
        def transaction(self):
            raise RuntimeError("PG down")

    assert _pg_adjustment_seq_floor("equities_252d", db=_Boom()) is None


def test_pg_seq_floor_refuses_ambient_pool_under_pytest():
    """Same rationale as paper_ledger's ambient-db guard, fail-soft instead of
    raising (this is a read): under pytest with no injected db the probe must
    return None rather than touch whatever get_db() points at."""
    assert _pg_adjustment_seq_floor("equities_252d") is None


def test_restore_rollback_adopts_pg_floor_with_warning(tmp_path, monkeypatch, caplog):
    """The 6/6 restore hole (Kimi's fix): a checkpoint restored from backup
    carries an OLD cycle_seq. Without the floor, the next cycles re-mint seqs
    3..5, collide with rows already in PG, and ON CONFLICT silently DROPS the
    new realizations. _load_ledger must adopt max(persisted, PG floor) and
    WARN, naming the restore-reconciliation runbook need."""
    state = tmp_path / "equities_value_252d_ledger.json"
    state.write_text(json.dumps({"cash": 1000.0, "cycle_seq": 2}))
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: 5)

    ev = EquitiesValueConfig(max_holding_days=252, state_path=str(state))
    with caplog.at_level("WARNING"):
        s = EquitiesValueRebalanceStrategy(ev)
    assert s._ledger.cycle_seq == 5, "must resume from the PG floor, not the stale checkpoint"
    assert any(
        "restore" in r.message.lower() and "runbook" in r.message.lower() for r in caplog.records
    ), "the persisted<floor warning must name the restore-reconciliation runbook need"


def test_pg_floor_unavailable_keeps_persisted_seq(tmp_path, monkeypatch):
    """Fail-soft: PG unreachable → floor=persisted (no crash, no reset)."""
    state = tmp_path / "equities_value_252d_ledger.json"
    state.write_text(json.dumps({"cash": 1000.0, "cycle_seq": 4}))
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: None)
    ev = EquitiesValueConfig(max_holding_days=252, state_path=str(state))
    s = EquitiesValueRebalanceStrategy(ev)
    assert s._ledger.cycle_seq == 4


def test_missing_cycle_seq_key_defaults_to_zero_plus_floor(tmp_path, monkeypatch):
    """A legacy state file (pre-cycle_seq) has NO cycle_seq key: that is a
    valid old shape, not corruption — seq defaults to 0 and the PG floor
    covers any rows the book already wrote under the new shape."""
    state = tmp_path / "equities_value_90d_ledger.json"
    state.write_text(json.dumps({"cash": 500.0, "holdings": {}, "nav_history": []}))
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: 3)
    ev = EquitiesValueConfig(max_holding_days=90, state_path=str(state))
    s = EquitiesValueRebalanceStrategy(ev)
    assert s._ledger_corrupt is False
    assert s._ledger.cycle_seq == 3


# ── Fix 3 (GLM/Kimi M2/Grok/DeepSeek): atomic save + fail-closed corrupt load ──


@pytest.mark.anyio
async def test_corrupt_ledger_refuses_cycle_fail_closed(tmp_path, monkeypatch, caplog):
    """An EXISTING but unreadable checkpoint must NOT silently become a fresh
    book (seq=0 → Grok's colliding-key fountain; cash reset → phantom NAV).
    The strategy loads inert, logs CRITICAL, and REFUSES every cycle until an
    operator repairs the file."""
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: None)
    state = tmp_path / "equities_value_30d_ledger.json"
    state.write_text("{ this is not json")
    ev = EquitiesValueConfig(max_holding_days=30, state_path=str(state))
    with caplog.at_level("CRITICAL"):
        s = EquitiesValueRebalanceStrategy(ev)
    assert s._ledger_corrupt is True
    assert any(r.levelname == "CRITICAL" for r in caplog.records)

    caplog.clear()
    with caplog.at_level("CRITICAL"):
        out = await s.generate_cycle_signals()
    assert out == []
    assert any("refus" in r.message.lower() for r in caplog.records)
    # And the corrupt file was NOT overwritten (evidence preserved).
    s._save_ledger()
    assert state.read_text() == "{ this is not json"


def test_null_cycle_seq_is_corrupt_not_a_crash(tmp_path, monkeypatch):
    """DeepSeek: ``"cycle_seq": null`` → int(None) raises TypeError, which the
    parse-except tuple must catch — routed to the fail-closed corrupt path,
    never an unhandled constructor crash and never a silent seq=0 reset."""
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: None)
    state = tmp_path / "equities_value_30d_ledger.json"
    state.write_text(json.dumps({"cash": 100.0, "cycle_seq": None}))
    ev = EquitiesValueConfig(max_holding_days=30, state_path=str(state))
    s = EquitiesValueRebalanceStrategy(ev)  # must not raise
    assert s._ledger_corrupt is True


def test_unknown_json_keys_survive_rewrite(tmp_path, monkeypatch):
    """Forward-compat: a key written by a newer build (or an operator
    annotation) must not be silently destroyed by this build's save."""
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: None)
    state = tmp_path / "equities_value_60d_ledger.json"
    state.write_text(json.dumps({"cash": 700.0, "cycle_seq": 1, "operator_note": "reseeded 8/14"}))
    ev = EquitiesValueConfig(max_holding_days=60, state_path=str(state))
    s = EquitiesValueRebalanceStrategy(ev)
    s._save_ledger()
    raw = json.loads(state.read_text())
    assert raw["operator_note"] == "reseeded 8/14"
    assert raw["cash"] == 700.0  # known keys still owned by the ledger


def test_save_ledger_uses_unique_temp_names(tmp_path, monkeypatch):
    """OpenAI's shared-.tmp race: two processes writing the SAME ``<path>.tmp``
    interleave and one renames the other's half-written file into place. Each
    save must stage through a UNIQUE temp name."""
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: None)
    s = _strat(tmp_path, 30)
    seen: list[str] = []
    real_replace = os.replace

    def _spy(src, dst):
        seen.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy)
    s._save_ledger()
    s._save_ledger()
    assert len(seen) == 2
    assert seen[0] != seen[1], "temp names must be unique per save (shared-name race)"
    assert seen[0] != f"{s._ev.state_path}.tmp", "the fixed shared temp name is the race"


# ── Fix 4 (Kimi M1): cycle flock — a second process skips, never races ───────


@pytest.mark.anyio
async def test_second_holder_skips_cycle_with_warning(tmp_path, monkeypatch, caplog):
    """Two-process overlap (#41's root cause) is excluded STRUCTURALLY: the
    cycle takes an exclusive non-blocking flock; a contender skips the cycle
    with a WARNING instead of racing the read-modify-write."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    _conflict(monkeypatch)
    monkeypatch.setattr(ev_mod, "_pg_adjustment_seq_floor", lambda domain, **kw: None)
    s = _strat(tmp_path, 30)
    s._ledger.holdings["X"] = {"shares": 5.0, "entry_price": 10.0, "entry_date": "2026-01-01"}
    seq_before = s._ledger.cycle_seq

    # Simulate the OTHER process: an independent handle holding the lock.
    lock_path = f"{s._ev.state_path}.lock"
    other = open(lock_path, "a")
    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with caplog.at_level("WARNING"):
            out = await s.generate_cycle_signals()
        assert out == []
        assert s._ledger.cycle_seq == seq_before, "a skipped cycle must not consume a seq"
        assert "X" in s._ledger.holdings, "a skipped cycle must not touch the book"
        assert any("lock" in r.message.lower() for r in caplog.records)
    finally:
        fcntl.flock(other.fileno(), fcntl.LOCK_UN)
        other.close()

    # Lock released → the next cycle proceeds INTO the rebalance (reaches
    # scoring — stubbed to a data outage so the book is left alone), and the
    # LOCK no longer blocks: no "lock" warning this time.
    import sibyl.domains.equities.value_portfolio as vp
    from sibyl.domains.equities.value_portfolio import ScoreResult

    monkeypatch.setattr(
        vp,
        "score_universe",
        lambda *a, **k: ScoreResult(scores={}, quality_data={}, sector_map={}, latest_close={}),
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        await s.generate_cycle_signals()
    assert not any("lock" in r.message.lower() for r in caplog.records)
    assert any("no scores" in r.message.lower() for r in caplog.records), (
        "the cycle must have actually run once the lock was free"
    )


# ── Fix 6 (OpenAI): append outcome is tri-state; ERROR warns with the key ────


def test_append_error_logs_warning_with_key(tmp_path, monkeypatch, caplog):
    """A NON-conflict append failure (PG down, SQL error) means the event may
    be LOST — silence here was OpenAI's finding. The emitter must WARN with the
    key so the drop is visible before the soak's daily fold catches it."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    monkeypatch.setattr(pl, "append_events_atomic", lambda evs, **kw: AppendOutcome.ERROR)
    s = _strat(tmp_path, 252)
    s._ledger.cycle_seq = 3
    with caplog.at_level("WARNING"):
        s._emit_realized("KLAC", -420, TS)
        s._flush_emissions()
    warnings = [r for r in caplog.records if r.levelno >= 30]
    assert warnings, "an ERROR outcome must be logged at WARNING"
    assert any("adjustment|KLAC|3" in r.message for r in warnings), "the key must be in the log"


def test_append_duplicate_does_not_warn(tmp_path, monkeypatch, caplog):
    """DUPLICATE is the dedup contract WORKING (crash-replay, staggered
    processes) — it must stay quiet at WARNING level."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    monkeypatch.setattr(pl, "append_events_atomic", lambda evs, **kw: AppendOutcome.DUPLICATE)
    s = _strat(tmp_path, 252)
    with caplog.at_level("WARNING"):
        s._emit_realized("KLAC", -420, TS)
        s._flush_emissions()
    assert not [r for r in caplog.records if r.levelno >= 30]
