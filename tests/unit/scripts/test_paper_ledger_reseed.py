"""Unit tests for ``scripts/paper_ledger_reseed.py`` — the drifted-shadow-log
re-baseliner (ADR-013 phase 4 operator tool).

The safety contract under test:
- A consistent checkpoint re-seeds and the new log folds BACK to it exactly.
- ``reseed_events`` is atomic CLEAR + re-seed (stale events gone, others kept).
- An INCONSISTENT checkpoint is ``refused`` — never written (the fold-verify
  gate). This is the guard that keeps a bad reseed off the prod DB.
- ``--execute`` is required to write; the default dry-run touches nothing.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
TS = datetime(2026, 6, 5, tzinfo=UTC)


def _load_reseed():
    """Import the script + put scripts/ on the path so its sibling imports
    (``paper_ledger_seed`` / ``paper_ledger_soak``) resolve."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "paper_ledger_reseed", SCRIPTS / "paper_ledger_reseed.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reseed = _load_reseed()


# ── minimal fake DB: DELETE + INSERT(ON CONFLICT) + SELECT on the event log ──
class _Cur:
    def __init__(self, store: list[dict], quarantine: list[dict] | None = None):
        self._store = store
        self._quarantine = quarantine if quarantine is not None else []
        self.rowcount = 0
        self._result: list[tuple] = []

    def execute(self, sql: str, params: tuple) -> None:
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO paper_ledger_reseed_quarantine"):
            # Migration 062: `reseed_events` copies every row it is about to delete
            # into the quarantine table, in the SAME transaction, and then REFUSES
            # to proceed if the two counts disagree. The fake must model that write
            # or the invariant fires against the double rather than against a
            # defect — which is exactly what happened when this was first added.
            # Two shapes: the bulk INSERT…SELECT (4 params) and the zero-row MARKER
            # insert (6 params) recording a reseed that displaced nothing. Every
            # test in THIS file has a non-empty log, so the marker path is unreached
            # here today — handled anyway, because a fake that unpacks a fixed arity
            # breaks confusingly the first time it IS reached.
            _batch, _reason, domain, account = params[0], params[1], params[2], params[3]
            moved = (
                [r for r in self._store if r["domain"] == domain and r["account"] == account]
                if len(params) == 4
                else []
            )
            self._quarantine.extend(moved)
            self.rowcount = len(moved)
        elif s.startswith("DELETE FROM paper_ledger_events"):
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
        elif s.startswith("SELECT idempotency_key FROM paper_ledger_events"):
            # reseed_events' round-4 guard (#2358): the book's _BANKROLL_ rows, which a
            # re-seed must carry. Modelled, or the guard would fire against the double.
            domain, account, contract_id = params
            self._result = [
                (r["idem"],)
                for r in self._store
                if r["domain"] == domain
                and r["account"] == account
                and r["event_type"] == "adjustment"
                and r["contract_id"] == contract_id
            ]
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


def _consistent_ckpt(tmp_path: Path, name: str = "paper_crypto_state.json") -> Path:
    """A checkpoint with one OPEN lot — cash + open_cost − realized == initial."""
    tr = PnLTracker(initial_equity_cents=100_000)
    tr.record_fill("KXBTC", Side.YES, 60, 10)  # buy 10 @60¢ → open, no realized
    ok, _ = tr.check_accounting_consistency()
    assert ok
    p = tmp_path / name
    tr.save_checkpoint(p)
    return p


# ── reseed_events primitive: atomic clear + re-seed ──────────────────────────


def test_reseed_events_clears_then_inserts_only_target_domain():
    from sibyl.learning.paper_ledger import LedgerEvent, load_events, reseed_events

    # Pre-load: 2 stale crypto rows + 1 unrelated nhl row.
    db = _FakeDB(
        [
            {
                "seq": 1,
                "domain": "crypto",
                "account": "paper",
                "event_type": "fill",
                "contract_id": "OLD",
                "side": "yes",
                "quantity": 1,
                "price_cents": 1,
                "fee_cents": 0,
                "multiplier": 1,
                "realized": None,
                "occurred_at": TS,
                "trace_id": None,
                "idem": "stale|1",
            },
            {
                "seq": 2,
                "domain": "crypto",
                "account": "paper",
                "event_type": "fill",
                "contract_id": "OLD2",
                "side": "no",
                "quantity": 2,
                "price_cents": 2,
                "fee_cents": 0,
                "multiplier": 1,
                "realized": None,
                "occurred_at": TS,
                "trace_id": None,
                "idem": "stale|2",
            },
            {
                "seq": 3,
                "domain": "nhl",
                "account": "paper",
                "event_type": "fill",
                "contract_id": "NHL",
                "side": "yes",
                "quantity": 1,
                "price_cents": 5,
                "fee_cents": 0,
                "multiplier": 1,
                "realized": None,
                "occurred_at": TS,
                "trace_id": None,
                "idem": "nhl|1",
            },
        ]
    )
    new = [
        LedgerEvent("crypto", "fill", "KXBTC", "yes", 10, 60, TS, "seed|KXBTC|0"),
    ]
    inserted = reseed_events("crypto", new, db=db)
    assert inserted == 1
    # crypto stale rows gone, replaced by the single seed; nhl untouched.
    crypto = load_events("crypto", db=db)
    assert [e.idempotency_key for e in crypto] == ["seed|KXBTC|0"]
    assert len(load_events("nhl", db=db)) == 1


# ── reseed_one_book: round-trip, dry-run, refuse ─────────────────────────────


def test_reseed_one_book_round_trip_writes_and_folds_back(tmp_path: Path):
    from sibyl.learning.paper_ledger import fold_matches_tracker

    p = _consistent_ckpt(tmp_path)
    db = _FakeDB(
        [  # a stale row that must be cleared
            {
                "seq": 1,
                "domain": "crypto",
                "account": "paper",
                "event_type": "fill",
                "contract_id": "STALE",
                "side": "yes",
                "quantity": 9,
                "price_cents": 9,
                "fee_cents": 0,
                "multiplier": 1,
                "realized": None,
                "occurred_at": TS,
                "trace_id": None,
                "idem": "stale|x",
            },
        ]
    )
    res = reseed.reseed_one_book(p, "crypto", occurred_at=TS, execute=True, db=db)
    assert res["action"] == "reseeded"
    assert res["verify_ok"] is True
    assert res["cash_delta_cents"] == 0 and res["realized_delta_cents"] == 0
    # The re-baselined log now folds back to the canonical checkpoint.
    live = PnLTracker.from_checkpoint(p)
    ok, detail = fold_matches_tracker("crypto", live, db=db)
    assert ok, detail


def test_reseed_one_book_dry_run_writes_nothing(tmp_path: Path):
    p = _consistent_ckpt(tmp_path)
    db = _FakeDB()
    res = reseed.reseed_one_book(p, "crypto", occurred_at=TS, execute=False, db=db)
    assert res["action"] == "dry-run"
    assert res["verify_ok"] is True
    assert db._store == []  # nothing written


def test_reseed_one_book_refuses_inconsistent_checkpoint(tmp_path: Path):
    """A checkpoint whose invariant is broken must be REFUSED, not written —
    the fold can't reproduce it, so writing would bake a wrong baseline."""
    p = _consistent_ckpt(tmp_path)
    raw = json.loads(p.read_text())
    raw["cash_cents"] = int(raw["cash_cents"]) + 100  # break cash+oc−real==initial by $1
    p.write_text(json.dumps(raw))

    db = _FakeDB()
    res = reseed.reseed_one_book(p, "crypto", occurred_at=TS, execute=True, db=db)
    assert res["action"] == "refused"
    assert res["verify_ok"] is False
    assert abs(res["cash_delta_cents"]) == 100
    assert db._store == []  # refused ⇒ NO prod-DB write


def test_reseed_events_refuses_to_drop_a_bankroll_reseed_row():
    """#2358 round 4: R3's identity (initial equity == bankroll + the _BANKROLL_ rows) is
    invisible to the fold, so a re-seed that drops such a row breaks it for good. The
    primitive refuses, before it moves anything, whatever built the seed; a seed that
    carries the row is written as usual."""
    from sibyl.learning.paper_ledger import (
        BANKROLL_CONTRACT_ID,
        LedgerEvent,
        load_events,
        reseed_events,
    )

    row = {
        "seq": 1,
        "domain": "weather_ensemble",
        "account": "paper",
        "event_type": "adjustment",
        "contract_id": BANKROLL_CONTRACT_ID,
        "side": "",
        "quantity": 0,
        "price_cents": -100,
        "fee_cents": 0,
        "multiplier": 1,
        "realized": None,
        "occurred_at": TS,
        "trace_id": None,
        "idem": "weather_ensemble:bankroll_reseed:restate-2358",
    }
    store = [dict(row)]
    db = _FakeDB(store)
    seed_without = [LedgerEvent("weather_ensemble", "fill", "KX", "yes", 1, 40, TS, "seed|KX|0")]
    with pytest.raises(RuntimeError, match="would drop bankroll re-seed row"):
        reseed_events("weather_ensemble", seed_without, db=db)
    assert store == [row], "nothing moved"

    carried = LedgerEvent(
        "weather_ensemble", "adjustment", BANKROLL_CONTRACT_ID, "", 0, -100, TS, row["idem"]
    )
    assert reseed_events("weather_ensemble", [*seed_without, carried], db=db) == 2
    assert {e.idempotency_key for e in load_events("weather_ensemble", db=db)} == {
        "seed|KX|0",
        row["idem"],
    }
