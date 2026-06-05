"""Unit tests for ``factory._shadow_reseed_on_boot`` — the ADR-013 boot-time
shadow self-heal (the re-drift backstop).

Contract under test:
- When the shadow log no longer folds back to the restored checkpoint (the
  ``from_checkpoint`` restore gap), the log is re-baselined and now reproduces
  the checkpoint.
- When the log already reproduces the checkpoint, it is a no-op (no write).
- A non-``paper_<book>_state.json`` checkpoint (e.g. ``live_state.json``) is
  skipped — the book id can't be derived to match the soak.
- Fail-soft: a broken DB never propagates an exception out of the boot path.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

from sibyl.cli.factory import _ledger_book_id, _shadow_reseed_on_boot
from sibyl.learning.paper_ledger import (
    append_event,
    fold_to_tracker,
    load_events,
    seed_events_from_tracker,
)
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

TS = datetime(2026, 6, 5, tzinfo=UTC)


# ── fake DB: DELETE + INSERT(ON CONFLICT) + SELECT on paper_ledger_events ──
class _Cur:
    def __init__(self, store: list[dict]):
        self._store = store
        self.rowcount = 0
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple) -> None:
        s = " ".join(sql.split())
        if s.startswith("DELETE FROM paper_ledger_events"):
            domain, account = params
            before = len(self._store)
            self._store[:] = [
                r for r in self._store if not (r["domain"] == domain and r["account"] == account)
            ]
            self.rowcount = before - len(self._store)
        elif s.startswith("INSERT INTO paper_ledger_events"):
            (domain, account, et, cid, side, qty, pc, fee, mult, real, occ, trace, idem) = params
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
                    "event_type": et,
                    "contract_id": cid,
                    "side": side,
                    "quantity": qty,
                    "price_cents": pc,
                    "fee_cents": fee,
                    "multiplier": mult,
                    "realized": real,
                    "occurred_at": occ,
                    "trace_id": trace,
                    "idem": idem,
                }
            )
            self.rowcount = 1
        elif s.startswith("SELECT") and "FROM paper_ledger_events" in s:
            domain, account = params
            rows = sorted(
                (r for r in self._store if r["domain"] == domain and r["account"] == account),
                key=lambda r: r["seq"],
            )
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


class _Conn:
    def __init__(self, store):
        self._store = store

    def cursor(self):
        return _Cur(self._store)


class _FakeDB:
    def __init__(self, store: list[dict] | None = None):
        self._store: list[dict] = store if store is not None else []

    @contextmanager
    def transaction(self):
        yield _Conn(self._store)


class _BrokenDB:
    @contextmanager
    def transaction(self):
        raise RuntimeError("PG down")
        yield  # pragma: no cover


def _tracker_with_open_lot() -> PnLTracker:
    tr = PnLTracker(initial_equity_cents=100_000)
    tr.record_fill("KXBTC", Side.YES, 60, 10)  # open lot: cash 99400, open_cost 600
    return tr


def _cfg(name: str = "data/paper_crypto_state.json", mode: str = "paper"):
    return SimpleNamespace(checkpoint_path=name, mode=mode)


def test_heals_restore_gap_empty_log(monkeypatch):
    """Empty log + restored open lot ⇒ re-baseline so the fold reproduces it."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    db = _FakeDB()
    tr = _tracker_with_open_lot()
    _shadow_reseed_on_boot(_cfg(), tr, db=db)
    events = load_events("crypto", db=db)
    assert events, "expected the drifted log to be re-baselined"
    folded = fold_to_tracker(events, tr._initial_equity_cents)
    assert folded._cash_cents == tr._cash_cents
    assert folded.realized_pnl_cents == tr.realized_pnl_cents


def test_noop_when_log_already_matches(monkeypatch):
    """A log that already folds to the checkpoint is left untouched."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    tr = _tracker_with_open_lot()
    # Pre-seed the log so it already reproduces the tracker.
    seed = seed_events_from_tracker("crypto", tr, TS)
    db = _FakeDB()
    for ev in seed:
        append_event(ev, db=db)
    before = [dict(r) for r in db._store]
    _shadow_reseed_on_boot(_cfg(), tr, db=db)
    assert db._store == before, "matching log must not be rewritten"


def test_skips_non_paper_checkpoint(monkeypatch):
    """live_state.json has no paper_<book>_state.json stem ⇒ skip (no write)."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    db = _FakeDB()
    _shadow_reseed_on_boot(_cfg(name="data/live_state.json"), _tracker_with_open_lot(), db=db)
    assert db._store == []


def test_fail_soft_on_db_error(monkeypatch):
    """A broken DB must never propagate out of the boot path."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    _shadow_reseed_on_boot(_cfg(), _tracker_with_open_lot(), db=_BrokenDB())  # no raise


# ── _ledger_book_id: the soak-key resolver (fixes reconcile_on_boot's "unknown") ──


def test_book_id_paper_stem():
    """paper_<book>_state.json → <book> (NOT trader_config.domain → 'unknown')."""
    assert _ledger_book_id(_cfg("data/paper_crypto_state.json")) == "crypto"


def test_book_id_cohort_stem():
    """Cohort horizon books resolve to their suffixed soak key."""
    assert _ledger_book_id(_cfg("data/paper_equities_250d_state.json")) == "equities_250d"


def test_book_id_live_resolves_from_position():
    """A non-paper checkpoint (live_state.json) resolves from a restored
    position's ticker (KXBTC → crypto), not the misleading 'live' stem."""
    assert _ledger_book_id(_cfg("data/live_state.json"), _tracker_with_open_lot()) == "crypto"


def test_book_id_live_no_positions_is_none():
    """Non-paper checkpoint, no positions to resolve from → None (caller falls back)."""
    empty = PnLTracker(initial_equity_cents=100_000)
    assert _ledger_book_id(_cfg("data/live_state.json"), empty) is None


def test_book_id_no_checkpoint_is_none():
    assert _ledger_book_id(_cfg("")) is None
