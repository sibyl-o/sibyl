"""#2508 / plan M1: the broker reconcilers close rows a COMPLETE broker snapshot omits.

Before this, no reconciler closed a ledger row the broker had stopped reporting, so
the row stayed open at its last mark and was summed into NAV: SKHYV (the pre-rename
ticker of SKHY) double-counted $3,442.80 of REAL capital on live:public, and 42
expired broker-paper options still carried $69,973.00.

The fixtures are recorded: the live:public and broker-paper ledger rows were read
from gmk PG at 2026-10-09T17:00Z, and the broker side is the client output those
rows were written from (see each fixture's ``_source``). No broker is called.

Round-1 fold (the panel's MUSTs): a sub-share holding the parse drops is HELD, never
absent (through the real Alpaca and Public parsers); a closed row survives later
runs (the Alpaca adoption's scar DELETE); a row another writer touched during the
run is never closed on this run's older answer; a run closes at most
max(3, 25%) of an account's open rows without ``--confirm-bulk``; the close is one
write and a retry never overwrites its audit.
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import logging
import os
import sys
import types
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.civil import Basis, civil_day
from sibyl.markets.base import Position as BrokerPosition
from sibyl.markets.base import Side
from sibyl.positions.ledger import VALID_BROKERS, VALID_SIDES, Position
from sibyl.positions.reconcilers.base import (
    ABSENT_REASON,
    BULK_WINDOW,
    REFUSED_EMPTY_REASON,
    AbsentPolicy,
    bulk_close_limit,
)
from sibyl.positions.reconcilers.paper import PaperStateReconciler
from sibyl.positions.reconcilers.public import PublicReconciler
from unit.positions.test_reconcilers._broker_snapshots import serve_snapshots

FIXTURES = Path(__file__).parent / "fixtures"
ARMED = AbsentPolicy(write=True, close=True)
BP = "broker-paper:equities-alpaca"
#: When a seeded row was created: long before any window these tests open.
SEEDED_AT = datetime(2026, 1, 1, tzinfo=UTC)


# ── an in-memory positions_ledger with the real write semantics ─────────────


def _all_zero(r: Position) -> bool:
    return (
        r.local_qty == 0
        and r.local_basis_cents == 0
        and (r.broker_qty or 0) == 0
        and (r.broker_basis_cents or 0) == 0
    )


class FakeLedger:
    """``PositionsLedger`` in memory, on real ``Position`` rows, where these tests lean on it.

    - ``extras`` merges like the JSONB ``||`` (top-level keys, the right side wins);
    - ``upsert``, ``merge_extras``, ``close_absent`` and ``reassign_account`` bump
      ``version``; ``apply_broker_truth`` and ``apply_mark`` do not (as in the SQL);
    - ``merge_extras`` / ``close_absent`` with ``expected_version`` write nothing
      unless the row's version still matches; ``close_absent`` is ONE write;
    - ``snapshot`` returns COPIES, as the real one deserializes fresh rows: a row a
      caller read does not change under it when another writer writes;
    - ``reassign_account`` runs the real statements in order: the scar DELETE (an
      all-zero row under either account with no ``absent_at_broker`` stamp), the
      guarded move, the collision close, which holds (never zeroes) a legacy row
      whose target row carries a stamp (round-2 fold), recorded in ``held``;
    - ``absent_close_times`` returns every ``closed_at`` of the account's stamps;
    - ``created_at`` is the insert's time (``DEFAULT now()``); a seeded row was created
      at :data:`SEEDED_AT` unless it names its own; ``reassign_account`` also returns
      the held pairs ``(legacy_id, target_id, contract_id, side)`` (round-3 fold).
    """

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], Position] = {}
        self.writes: list[str] = []
        self.reassign_calls: list[tuple[str, str]] = []
        self.held: list[tuple[int, int]] = []
        self._next_id = 9_000_000

    def seed(self, account: str, broker: str, row: dict[str, Any]) -> None:
        extras = {"avg_entry_cents": row["avg_entry_cents"]}
        extras["asset_class"] = row.get("asset_class", "us_equity")
        ts = datetime.fromisoformat(row["broker_reconciled_ts"])
        self.rows[(account, row["contract_id"], row["side"])] = Position(
            id=row["id"],
            domain=row.get("domain", "equities"),
            account=account,
            broker=broker,
            contract_id=row["contract_id"],
            side=row["side"],
            local_qty=row["local_qty"],
            local_basis_cents=row["local_basis_cents"],
            local_updated_ts=ts,
            local_source=broker,
            broker_qty=row["local_qty"],
            broker_basis_cents=row["local_basis_cents"],
            broker_reconciled_ts=ts,
            drift_qty=0,
            drift_cents=0,
            version=1,
            extras=extras,
            created_at=row.get("created_at", SEEDED_AT),
            mark_cents=row["mark_cents"],
            mark_ts=ts,
        )

    def upsert(self, *, domain, account, broker, contract_id, side, local_qty,
               local_basis_cents, source, extras=None, expected_version=None):  # fmt: skip
        assert broker in VALID_BROKERS and side in VALID_SIDES and local_qty >= 0 and source
        self.writes.append(f"upsert {account}:{contract_id}:{side} qty={local_qty}")
        key = (account, contract_id, side)
        row = self.rows.get(key)
        if row is None:
            self._next_id += 1
            row = Position(
                id=self._next_id, domain=domain, account=account, broker=broker,
                contract_id=contract_id, side=side, local_qty=local_qty,
                local_basis_cents=local_basis_cents, local_updated_ts=datetime.now(UTC),
                local_source=source, broker_qty=None, broker_basis_cents=None,
                broker_reconciled_ts=None, drift_qty=0, drift_cents=0, version=0,
                created_at=datetime.now(UTC),
            )  # fmt: skip
            self.rows[key] = row
        row.local_qty = local_qty
        row.local_basis_cents = local_basis_cents
        row.local_source = source
        row.extras = {**row.extras, **(extras or {})}
        row.version += 1
        return row.version

    def apply_broker_truth(self, *, account, contract_id, side, broker_qty,
                           broker_basis_cents, ts=None):  # fmt: skip
        assert side in VALID_SIDES and broker_qty >= 0
        row = self.rows.get((account, contract_id, side))
        if row is None:
            return False
        self.writes.append(f"broker {account}:{contract_id}:{side} qty={broker_qty}")
        row.broker_qty, row.broker_basis_cents, row.broker_reconciled_ts = (
            broker_qty,
            broker_basis_cents,
            ts,
        )
        return True

    def apply_mark(self, *, account, contract_id, side, mark_cents, ts=None):
        row = self.rows.get((account, contract_id, side))
        if row is None:
            return False
        self.writes.append(f"mark {account}:{contract_id}:{side}")
        row.mark_cents, row.mark_ts = int(mark_cents), ts
        return True

    def merge_extras(self, *, account, contract_id, side, extras, expected_version=None):
        row = self.rows.get((account, contract_id, side))
        if row is None or (expected_version is not None and row.version != expected_version):
            return False
        self.writes.append(f"extras {account}:{contract_id}:{side}")
        row.extras = {**row.extras, **extras}
        row.version += 1
        return True

    def close_absent(self, *, account, contract_id, side, source, extras, ts, expected_version):
        assert side in VALID_SIDES and source
        row = self.rows.get((account, contract_id, side))
        if row is None or row.version != expected_version:
            return False
        self.writes.append(f"close {account}:{contract_id}:{side}")
        row.local_qty = row.local_basis_cents = 0
        row.broker_qty = row.broker_basis_cents = 0
        row.local_source, row.broker_reconciled_ts = source, ts
        row.extras = {**row.extras, **extras}
        row.version += 1
        return True

    def snapshot(self, *, domain=None, account=None, open_only=True):
        return [
            copy.deepcopy(r)
            for r in self.rows.values()
            if (account is None or r.account == account)
            and (domain is None or r.domain == domain)
            and (not open_only or r.local_qty > 0 or (r.broker_qty or 0) > 0)
        ]

    def has_rows(self, *, account):
        return any(r.account == account for r in self.rows.values())

    def absent_close_times(self, *, account):
        return [
            r.extras[ABSENT_REASON]["closed_at"]
            for r in self.rows.values()
            if r.account == account
            and isinstance((r.extras or {}).get(ABSENT_REASON), dict)
            and r.extras[ABSENT_REASON].get("closed_at") is not None
        ]

    def _scar(self, r: Position) -> bool:
        return _all_zero(r) and (r.extras or {}).get(ABSENT_REASON) is None

    def _holds_collision(self, target: Position) -> bool:
        """The collision close's guard: a target row carrying a stamp OBJECT."""
        return isinstance((target.extras or {}).get(ABSENT_REASON), dict)

    def reassign_account(self, *, old_account, new_account):
        self.reassign_calls.append((old_account, new_account))
        if old_account == new_account:
            return (0, 0, [])
        for key, r in list(self.rows.items()):
            if r.account in (old_account, new_account) and self._scar(r):
                del self.rows[key]
        moved = 0
        for key, r in list(self.rows.items()):
            if r.account == old_account and (new_account, r.contract_id, r.side) not in self.rows:
                del self.rows[key]
                r.account = new_account
                r.version += 1
                self.rows[(new_account, r.contract_id, r.side)] = r
                moved += 1
        closed, held = 0, []
        for r in list(self.rows.values()):
            if r.account == old_account and not _all_zero(r):
                target = self.rows[(new_account, r.contract_id, r.side)]
                if self._holds_collision(target):
                    self.held.append((r.id, target.id))
                    held.append((r.id, target.id, r.contract_id, r.side))
                    continue
                r.local_qty = r.local_basis_cents = 0
                r.broker_qty = r.broker_basis_cents = 0
                r.version += 1
                closed += 1
        return (moved, closed, held)

    def row(self, account: str, contract_id: str, side: str = "BUY") -> Position:
        return self.rows[(account, contract_id, side)]


class PreFixScarLedger(FakeLedger):
    """The scar DELETE as it stood at f0b6b9a12: EVERY all-zero row, stamped or not."""

    def _scar(self, r: Position) -> bool:
        return _all_zero(r)


class PreFold2CollisionLedger(FakeLedger):
    """The collision close as it stood at 2093922c6: EVERY open legacy row is zeroed."""

    def _holds_collision(self, target: Position) -> bool:
        return False


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


def _public_world() -> tuple[FakeLedger, list[BrokerPosition], dict[str, Any]]:
    """The recorded live:public ledger, and Public's 12-position answer without SKHYV."""
    fx = _load("public_live_2026-10-09.json")
    ledger = FakeLedger()
    broker: list[BrokerPosition] = []
    for row in fx["ledger"]:
        ledger.seed(fx["account"], "public", row)
        if row["contract_id"] in fx["broker_omits"]:
            continue
        # sdk_position_to_sibyl's output shape (public/schemas.py).
        broker.append(
            BrokerPosition(
                contract_id=row["contract_id"],
                side=Side.BUY,
                quantity=row["local_qty"],
                avg_entry_cents=row["avg_entry_cents"],
                domain="equities",
                asset_class="us_equity",
                current_price_cents=row["mark_cents"],
            )
        )
    return ledger, broker, fx


def _public(ledger: FakeLedger, *, returns=None, raises=None, policy=ARMED) -> PublicReconciler:
    client = MagicMock()
    client.get_positions = AsyncMock(return_value=returns, side_effect=raises)
    serve_snapshots(client)
    rec = PublicReconciler(client=client, ledger=ledger)  # type: ignore[arg-type]
    rec.absent_policy = policy
    return rec


def _live_value(monkeypatch, ledger: FakeLedger) -> int:
    """What nav.py folds into 'Live NAV · real capital' for these rows."""
    from sibyl.positions import nav

    class NoBalances:
        def snapshot(self):
            return []

    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", lambda: ledger)
    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", NoBalances)
    return nav._live_aggregates()[1]


# ── red-first: the SKHYV ghost ──────────────────────────────────────────────


def test_a_recorded_public_payload_without_skhyv_closes_it_and_live_value_is_the_broker_sum(
    monkeypatch,
):
    ledger, broker, fx = _public_world()
    # The ledger as gmk read it: 13 rows, 2671386 cents (PG sum at 17:00Z).
    assert _live_value(monkeypatch, ledger) == 2_671_386

    result = _public(ledger, returns=broker).reconcile()

    ghost = ledger.row("live:public", "SKHYV")
    assert (ghost.local_qty, ghost.broker_qty) == (0, 0)
    assert (ghost.local_basis_cents, ghost.broker_basis_cents) == (0, 0)
    stamp = ghost.extras[ABSENT_REASON]
    assert stamp["reason"] == ABSENT_REASON and stamp["closed_at"]
    assert (stamp["prev_local_qty"], stamp["prev_local_basis_cents"]) == (20, 336_000)
    assert stamp["last_seen_at_broker"] == "2026-07-11T06:18:33.632905+00:00"
    assert ghost.mark_cents == 17_214  # the last-known mark is kept, never rewritten
    assert ghost.id == 1_280_648  # closed in place: never deleted
    assert result.rows_orphaned == 1
    (entry,) = result.absent
    assert entry["contract_id"] == "SKHYV" and entry["action"] == "closed"
    assert entry["id"] == 1_280_648 and entry["value_cents"] == 344_280
    assert "expired" not in entry  # an equity has no expiry to judge
    # live value is now exactly the sum over the 12 rows the broker reports
    broker_sum = sum(p.current_price_cents * p.quantity for p in broker)  # type: ignore[operator]
    assert broker_sum == 2_327_106
    assert _live_value(monkeypatch, ledger) == broker_sum
    assert len(ledger.snapshot(account="live:public")) == len(broker) == 12


def test_a_failed_public_fetch_closes_nothing():
    """Must-fail control: no snapshot, no close."""
    ledger, _, _ = _public_world()
    result = _public(ledger, raises=RuntimeError("public get_portfolio 503")).reconcile()
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert len(ledger.snapshot(account="live:public")) == 13
    assert result.rows_orphaned == 0 and result.absent == []
    assert ledger.writes == []
    assert not result.ok


def test_a_partial_reconcile_closes_nothing():
    """One row's write failed: the run is not a complete picture, so nothing closes."""
    ledger, broker, _ = _public_world()
    real_upsert = ledger.upsert

    def flaky(**kw):
        if kw["contract_id"] == "MU":
            raise RuntimeError("PG write timeout")
        return real_upsert(**kw)

    ledger.upsert = flaky  # type: ignore[method-assign]
    result = _public(ledger, returns=broker).reconcile()
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert result.rows_orphaned == 0 and result.absent == []
    assert len(result.errors) == 1


def test_a_failed_ledger_read_before_the_fetch_closes_nothing():
    """The rows a run may judge are read before the fetch: no read, no judgement."""
    ledger, broker, _ = _public_world()

    def down(**kw):
        raise RuntimeError("PG read timeout")

    ledger.snapshot = down  # type: ignore[method-assign]
    result = _public(ledger, returns=broker).reconcile()
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert result.absent == [] and not result.ok


# ── MUST 1: a holding the int parse drops is HELD, never absent ─────────────


_SDK_MODULES = (
    "public_api_sdk",
    "public_api_sdk.exceptions",
    "public_api_sdk.models",
    "public_api_sdk.models.instrument_type",
    "public_api_sdk.models.order",
    "public_api_sdk.models.portfolio",
    "public_api_sdk.models.quote",
)


class _SdkStub(types.ModuleType):
    """Any name: an ``Exception`` subclass in ``.exceptions``, a ``MagicMock`` elsewhere."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        exc = self.__name__.endswith(".exceptions")
        value = type(name, (Exception,), {}) if exc else MagicMock(name=name)
        setattr(self, name, value)
        return value


@pytest.fixture
def public_client_cls():
    """The REAL ``PublicClient`` class, with the SDK stubbed only when it is not installed.

    The parse under test, ``schemas.sdk_position_to_sibyl``, reads plain attributes,
    so the portfolio positions are stand-ins carrying the SDK's own attribute names
    (publicdotcom-py 0.1.17 ``PortfolioPosition``: ``instrument.symbol``, ``quantity``,
    ``cost_basis.unit_cost``, ``last_price.last_price``). CI installs the SDK
    (``--extra public``) and stubs nothing. Everything imported against the stub is
    removed afterwards.
    """
    import sibyl.exchanges as exchanges_pkg

    stubbed = importlib.util.find_spec("public_api_sdk") is None
    before = set(sys.modules)
    saved = {n: m for n, m in sys.modules.items() if n.startswith("sibyl.exchanges.public")}
    saved_attr = exchanges_pkg.__dict__.get("public")
    if stubbed:
        for n in saved:
            del sys.modules[n]
        for n in _SDK_MODULES:
            stub = _SdkStub(n)
            stub.__path__ = []  # type: ignore[attr-defined]
            sys.modules[n] = stub
    try:
        from sibyl.exchanges.public.client import PublicClient

        yield PublicClient
    finally:
        if stubbed:
            for n in set(sys.modules) - before:
                del sys.modules[n]
            sys.modules.update(saved)
            if saved_attr is None:
                exchanges_pkg.__dict__.pop("public", None)
            else:
                exchanges_pkg.public = saved_attr  # type: ignore[attr-defined]


def _sdk_position(contract_id: str, quantity: str, unit_cost_cents: int, last_cents: int) -> Any:
    """A stand-in ``PortfolioPosition`` (see ``public_client_cls``)."""
    return SimpleNamespace(
        instrument=SimpleNamespace(symbol=contract_id),
        quantity=Decimal(quantity),
        cost_basis=SimpleNamespace(unit_cost=Decimal(unit_cost_cents) / 100),
        last_price=SimpleNamespace(last_price=Decimal(last_cents) / 100),
    )


def _real_public_client(client_cls: Any, sdk_positions: list[Any]) -> Any:
    from sibyl.exchanges.public.auth import PublicAuth

    class Sdk:
        async def get_portfolio(self) -> Any:
            return SimpleNamespace(positions=sdk_positions)

    client = client_cls(auth=PublicAuth(api_secret="s", account_id="a"))
    client._sdk = Sdk()
    return client


def test_a_public_sub_share_holding_is_held_not_absent(public_client_cls):
    """DIOD sold down to 0.9 share: ``sdk_position_to_sibyl`` drops it (int quantity),
    but Public holds it, so its row stays open and unstamped. SKHYV still closes."""
    fx = _load("public_live_2026-10-09.json")
    ledger, _, _ = _public_world()
    held = [
        _sdk_position(
            r["contract_id"],
            "0.9" if r["contract_id"] == "DIOD" else str(r["local_qty"]),
            r["avg_entry_cents"],
            r["mark_cents"],
        )
        for r in fx["ledger"]
        if r["contract_id"] not in fx["broker_omits"]
    ]
    rec = PublicReconciler(client=_real_public_client(public_client_cls, held), ledger=ledger)  # type: ignore[arg-type]
    rec.absent_policy = ARMED

    result = rec.reconcile()

    diod = ledger.row("live:public", "DIOD")
    assert (diod.local_qty, diod.broker_qty) == (11, 11)  # what is stored is unchanged
    assert ABSENT_REASON not in diod.extras
    assert [(e["contract_id"], e["action"]) for e in result.absent] == [("SKHYV", "closed")]
    assert result.dropped == [
        {"account": "live:public", "contract_id": "DIOD", "side": "BUY",
         "raw_quantity": "0.9", "reason": "sub_share"},
    ]  # fmt: skip
    assert result.rows_seen == 11 and result.ok


def test_a_dropped_holding_on_the_other_side_does_not_hold_this_row(public_client_cls):
    """Must-survive control for the dropped key: (contract_id, side), not the symbol."""
    fx = _load("public_live_2026-10-09.json")
    ledger, _, _ = _public_world()
    sdk = [
        _sdk_position(r["contract_id"], str(r["local_qty"]), r["avg_entry_cents"], r["mark_cents"])
        for r in fx["ledger"]
        if r["contract_id"] not in (*fx["broker_omits"], "DIOD")
    ]
    sdk.append(_sdk_position("DIOD", "-0.4", 8_500, 9_452))  # a sub-share SHORT
    rec = PublicReconciler(client=_real_public_client(public_client_cls, sdk), ledger=ledger)  # type: ignore[arg-type]
    rec.absent_policy = ARMED
    result = rec.reconcile()
    assert sorted(e["contract_id"] for e in result.absent) == ["DIOD", "SKHYV"]
    assert result.dropped[0]["side"] == "SELL"
    assert ledger.row("live:public", "DIOD").local_qty == 0


def test_an_alpaca_sub_share_holding_is_held_not_absent():
    """Through the real ``AlpacaClient.get_positions`` parse: DRI at qty "0.5" rounds to
    0 (banker's rounding) and is dropped, but Alpaca holds it, so its row stays open;
    ADBE at "0.9" rounds to 1 and is updated. The two expired options still close."""
    body = copy.deepcopy(_load("alpaca_paper_2026-10-09.json")["v2_positions"])
    by = {p["symbol"]: p for p in body}
    by["DRI"]["qty"], by["ADBE"]["qty"] = "0.5", "0.9"
    rec, ledger, _ = _alpaca(body)

    result = rec.reconcile()

    dri = ledger.row(BP, "DRI")
    assert (dri.local_qty, dri.broker_qty) == (3, 3) and ABSENT_REASON not in dri.extras
    assert ledger.row(BP, "ADBE").local_qty == 1
    assert sorted((e["contract_id"], e["action"]) for e in result.absent) == [
        ("AAPL260724P00270000", "closed"),
        ("SPY260918P00749000", "closed"),
    ]
    assert [(d["contract_id"], d["side"], d["raw_quantity"]) for d in result.dropped] == [
        ("DRI", "BUY", "0.5")
    ]


def test_a_sub_share_holding_with_no_row_writes_nothing():
    """Must-survive control: a dropped holding is counted as held, never written."""
    body = copy.deepcopy(_load("alpaca_paper_2026-10-09.json")["v2_positions"])
    body.append({**body[0], "symbol": "XOM", "qty": "0.3", "asset_id": "x"})
    rec, ledger, _ = _alpaca(body)
    rec.reconcile()
    assert (BP, "XOM", "BUY") not in ledger.rows
    assert not [w for w in ledger.writes if "XOM" in w]


def test_a_snapshot_that_lost_a_holding_cannot_be_built():
    """The tripwire: every listed holding is parsed or dropped, never silently skipped."""
    from sibyl.markets.base import PositionsSnapshot

    with pytest.raises(ValueError, match="lost holdings"):
        PositionsSnapshot(positions=(), dropped=(), raw_count=1)


def test_a_client_answer_that_is_not_a_snapshot_is_a_failed_fetch():
    """A bare list cannot say what it dropped: the run records an error and judges nothing."""
    ledger, broker, _ = _public_world()
    rec = _public(ledger, returns=broker)
    rec._client.get_positions_snapshot = AsyncMock(return_value=broker)  # type: ignore[attr-defined]
    result = rec.reconcile()
    assert not result.ok and result.absent == []
    assert ledger.row("live:public", "SKHYV").local_qty == 20


# ── the empty snapshot: an error path and a flat account look the same ──────


def test_an_empty_snapshot_closes_nothing_without_the_operators_confirmation():
    ledger, _, _ = _public_world()
    result = _public(ledger, returns=[]).reconcile()
    assert len(ledger.snapshot(account="live:public")) == 13
    assert all(r.local_qty > 0 for r in ledger.rows.values())
    assert {e["action"] for e in result.absent} == {"refused_empty"}
    assert result.rows_orphaned == 13
    # stamped, so the page and the operator can see why nothing closed; the reason is
    # NOT "absent at broker": the run declined to judge an empty answer
    stamp = ledger.row("live:public", "SKHY").extras[ABSENT_REASON]
    assert stamp["refused"] == "empty_snapshot" and stamp["reason"] == REFUSED_EMPTY_REASON


def test_an_empty_snapshot_the_operator_confirmed_closes_the_account():
    """A confirmed flat account is also a confirmed bulk close: 13 of 13 close."""
    ledger, _, _ = _public_world()
    policy = AbsentPolicy(write=True, close=True, confirm_empty={"live:public": 13})
    result = _public(ledger, returns=[], policy=policy).reconcile()
    assert ledger.snapshot(account="live:public") == []
    assert {e["action"] for e in result.absent} == {"closed"}


def test_confirming_another_account_does_not_unlock_this_one():
    """Must-survive control for the confirmation: it is per account."""
    ledger, _, _ = _public_world()
    policy = AbsentPolicy(write=True, close=True, confirm_empty={"live:other": 13})
    _public(ledger, returns=[], policy=policy).reconcile()
    assert len(ledger.snapshot(account="live:public")) == 13


def test_a_one_row_snapshot_is_judged_not_refused_and_the_bulk_limit_holds_it():
    """R4: Public answers with DIOD alone. Not the empty snapshot (it is judged), but
    12 absent of 13 is over the bulk limit: stamped, none closed."""
    ledger, broker, _ = _public_world()
    result = _public(ledger, returns=broker[:1]).reconcile()
    assert len(ledger.snapshot(account="live:public")) == 13
    assert {e["action"] for e in result.absent} == {"held_bulk"}
    assert ledger.row("live:public", "SKHY").extras[ABSENT_REASON]["held"] == "bulk"
    assert result.absent_accounts["live:public"] == {
        "open_rows": 13, "absent": 12, "closed_in_window": 0, "bulk_limit": 3,
        "confirmed": None, "refused_empty": False, "hold": "bulk",
    }  # fmt: skip


# ── MUST 4: the bulk-close limit, max(3, 25% of the account's open rows) ────


def test_the_bulk_limit_is_three_or_a_quarter_of_the_open_rows():
    assert [bulk_close_limit(n) for n in (0, 1, 12, 13, 15, 16, 19, 20, 96)] == [
        3, 3, 3, 3, 3, 4, 4, 5, 24,
    ]  # fmt: skip


@pytest.mark.parametrize(("absent", "closed"), [(3, True), (4, False)])
def test_the_floor_three_absent_of_thirteen_close_four_do_not(absent, closed):
    ledger, broker, _ = _public_world()
    keep = broker[: 12 - (absent - 1)]  # SKHYV is already absent
    result = _public(ledger, returns=keep).reconcile()
    assert len(result.absent) == absent
    assert {e["action"] for e in result.absent} == ({"closed"} if closed else {"held_bulk"})
    assert ledger.row("live:public", "SKHYV").local_qty == (0 if closed else 20)


def _twenty_rows() -> FakeLedger:
    ledger = FakeLedger()
    for i in range(20):
        ledger.seed("live:public", "public", {
            "id": 100 + i, "contract_id": f"T{i:02d}", "side": "BUY", "local_qty": 1,
            "local_basis_cents": 100, "avg_entry_cents": 100, "mark_cents": 100,
            "broker_reconciled_ts": "2026-10-09T17:00:00+00:00",
        })  # fmt: skip
    return ledger


def _held_of(n: int) -> list[BrokerPosition]:
    return [
        BrokerPosition(contract_id=f"T{i:02d}", side=Side.BUY, quantity=1, avg_entry_cents=100,
                       current_price_cents=100)
        for i in range(n)
    ]  # fmt: skip


@pytest.mark.parametrize(("reported", "closed"), [(15, True), (14, False)])
def test_the_quarter_five_absent_of_twenty_close_six_do_not(reported, closed):
    ledger = _twenty_rows()
    result = _public(ledger, returns=_held_of(reported)).reconcile()
    assert len(result.absent) == 20 - reported
    assert {e["action"] for e in result.absent} == ({"closed"} if closed else {"held_bulk"})
    assert len(ledger.snapshot(account="live:public")) == (reported if closed else 20)


def test_confirm_bulk_closes_over_the_limit_for_that_account_only():
    ledger = _twenty_rows()
    other = AbsentPolicy(write=True, close=True, confirm_bulk={"live:other": 18})
    assert {e["action"] for e in _public(ledger, returns=_held_of(2), policy=other)
            .reconcile().absent} == {"held_bulk"}  # fmt: skip
    mine = AbsentPolicy(write=True, close=True, confirm_bulk={"live:public": 18})
    result = _public(ledger, returns=_held_of(2), policy=mine).reconcile()
    assert {e["action"] for e in result.absent} == {"closed"} and len(result.absent) == 18
    assert len(ledger.snapshot(account="live:public")) == 2


def test_a_dry_run_reports_the_bulk_hold():
    ledger = _twenty_rows()
    dry = AbsentPolicy(write=False, close=True)
    result = _public(ledger, returns=_held_of(2), policy=dry).reconcile()
    assert {e["action"] for e in result.absent} == {"would_hold_bulk"}
    assert not [w for w in ledger.writes if "extras" in w or "close" in w]


# ── unarmed and dry-run ─────────────────────────────────────────────────────


def test_unarmed_the_row_is_stamped_absent_but_keeps_its_quantity():
    ledger, broker, _ = _public_world()
    result = _public(ledger, returns=broker, policy=AbsentPolicy()).reconcile()
    ghost = ledger.row("live:public", "SKHYV")
    assert ghost.local_qty == 20 and ghost.broker_qty == 20
    assert ghost.extras[ABSENT_REASON]["reason"] == ABSENT_REASON
    assert "closed_at" not in ghost.extras[ABSENT_REASON]
    assert [e["action"] for e in result.absent] == ["marked"]
    assert AbsentPolicy() == AbsentPolicy(write=True, close=False)  # the default is unarmed


def test_dry_run_writes_nothing_about_absent_rows_and_reports_the_close():
    ledger, broker, _ = _public_world()
    result = _public(
        ledger, returns=broker, policy=AbsentPolicy(write=False, close=True)
    ).reconcile()
    ghost = ledger.row("live:public", "SKHYV")
    assert ghost.local_qty == 20 and ABSENT_REASON not in ghost.extras
    assert not [w for w in ledger.writes if "SKHYV" in w]
    (entry,) = result.absent
    assert entry["action"] == "would_close"
    assert (entry["account"], entry["id"], entry["qty"], entry["mark_cents"]) == (
        "live:public",
        1_280_648,
        20,
        17_214,
    )
    assert entry["value_cents"] == 344_280


def test_a_row_the_broker_reports_again_is_reopened_and_its_stamp_cleared():
    ledger, broker, _ = _public_world()
    _public(ledger, returns=broker).reconcile()
    assert ledger.row("live:public", "SKHYV").local_qty == 0
    back = BrokerPosition(
        contract_id="SKHYV", side=Side.BUY, quantity=20, avg_entry_cents=16800,
        domain="equities", asset_class="us_equity", current_price_cents=17000,
    )  # fmt: skip
    result = _public(ledger, returns=[*broker, back]).reconcile()
    row = ledger.row("live:public", "SKHYV")
    assert row.local_qty == 20 and row.extras[ABSENT_REASON] is None
    assert result.absent == []


def test_a_row_the_broker_reports_is_never_absent():
    """Must-survive control for the predicate: (contract_id, side) both match."""
    ledger, broker, _ = _public_world()
    result = _public(ledger, returns=broker).reconcile()
    assert [e["contract_id"] for e in result.absent] == ["SKHYV"]
    assert ledger.row("live:public", "SKHY").local_qty == 20


def test_the_same_symbol_on_the_other_side_is_absent():
    """A BUY row whose broker position is now SELL is a different position."""
    ledger, broker, _ = _public_world()
    flipped = [
        BrokerPosition(
            contract_id=p.contract_id, side=Side.SELL if p.contract_id == "MU" else p.side,
            quantity=p.quantity, avg_entry_cents=p.avg_entry_cents, domain="equities",
            asset_class="us_equity", current_price_cents=p.current_price_cents,
        )
        for p in broker
    ]  # fmt: skip
    result = _public(ledger, returns=flipped).reconcile()
    assert sorted(e["contract_id"] for e in result.absent) == ["MU", "SKHYV"]
    assert ledger.row("live:public", "MU", "BUY").local_qty == 0
    assert ledger.row("live:public", "MU", "SELL").local_qty == 3


# ── MUST 3: a row another writer touched during the run is never closed ─────


def _with_a_concurrent_write(ledger: FakeLedger, broker: list[BrokerPosition], write) -> Any:
    """Run A's fetch returns ``broker``; as it returns, run B performs ``write``.

    B's write lands after A's fetch and before A's absent pass: the R2 window.
    """

    async def fetch_then_b_writes() -> list[BrokerPosition]:
        write()
        return broker

    rec = _public(ledger, returns=broker)
    rec._client.get_positions = AsyncMock(side_effect=fetch_then_b_writes)  # type: ignore[attr-defined]
    serve_snapshots(rec._client)
    return rec


def _b_reports(ledger: FakeLedger, contract_id: str) -> None:
    """Run B's write for a position its newer fetch saw, as the reconcilers write it."""
    ledger.upsert(domain="equities", account="live:public", broker="public",
                  contract_id=contract_id, side="BUY", local_qty=5, local_basis_cents=50_000,
                  source="public", extras={ABSENT_REASON: None})  # fmt: skip
    ledger.apply_broker_truth(account="live:public", contract_id=contract_id, side="BUY",
                              broker_qty=5, broker_basis_cents=50_000, ts=datetime.now(UTC))  # fmt: skip


def test_a_row_another_run_creates_during_this_runs_fetch_is_not_closed():
    """R2: B creates NEW after A fetched (A's answer predates it). A closes SKHYV only."""
    ledger, broker, _ = _public_world()
    rec = _with_a_concurrent_write(ledger, broker, lambda: _b_reports(ledger, "NEW"))
    result = rec.reconcile()
    assert ledger.row("live:public", "NEW").local_qty == 5
    assert [(e["contract_id"], e["action"]) for e in result.absent] == [("SKHYV", "closed")]


def test_a_row_another_run_confirms_during_this_runs_fetch_is_not_closed():
    """B's newer fetch saw SKHYV and wrote it after A fetched: A's older answer must not
    close it. The control: SKHYV untouched closes (the SKHYV test above)."""
    ledger, broker, _ = _public_world()
    rec = _with_a_concurrent_write(ledger, broker, lambda: _b_reports(ledger, "SKHYV"))
    result = rec.reconcile()
    row = ledger.row("live:public", "SKHYV")
    assert (row.local_qty, row.broker_qty) == (5, 5)
    assert row.extras[ABSENT_REASON] is None
    (entry,) = result.absent
    assert (entry["contract_id"], entry["action"], entry["skipped"]) == (
        "SKHYV", "skipped_changed", "closed",
    )  # fmt: skip
    assert result.rows_orphaned == 0


def test_an_unarmed_stamp_is_not_written_on_a_row_another_run_confirmed():
    ledger, broker, _ = _public_world()
    rec = _with_a_concurrent_write(ledger, broker, lambda: _b_reports(ledger, "SKHYV"))
    rec.absent_policy = AbsentPolicy()
    rec.reconcile()
    assert ledger.row("live:public", "SKHYV").extras[ABSENT_REASON] is None


# ── MUST 5: the close is one write, and a retry never overwrites its audit ──


def test_a_failed_close_leaves_the_row_and_its_audit_and_the_retry_records_the_original():
    """R7: the close's write fails once. Nothing is half-closed, and the retry's stamp
    holds the row's real pre-close values (20 shares, 336000c), not zeros."""
    ledger, broker, _ = _public_world()
    real_abt, real_close = ledger.apply_broker_truth, ledger.close_absent
    state = {"failed": False}

    def fail_once(real):
        def wrapped(**kw):
            if (
                kw["contract_id"] == "SKHYV"
                and kw.get("broker_qty", 0) == 0
                and not state["failed"]
            ):
                state["failed"] = True
                raise RuntimeError("PG timeout")
            return real(**kw)

        return wrapped

    ledger.apply_broker_truth = fail_once(real_abt)  # type: ignore[method-assign]
    ledger.close_absent = fail_once(real_close)  # type: ignore[method-assign]
    first = _public(ledger, returns=broker).reconcile()
    assert state["failed"] and not first.ok
    row = ledger.row("live:public", "SKHYV")
    assert (row.local_qty, row.broker_qty, row.local_basis_cents) == (20, 20, 336_000)

    _public(ledger, returns=broker).reconcile()
    row = ledger.row("live:public", "SKHYV")
    stamp = row.extras[ABSENT_REASON]
    assert (row.local_qty, row.broker_qty) == (0, 0)
    assert (stamp["prev_local_qty"], stamp["prev_local_basis_cents"]) == (20, 336_000)
    assert (stamp["prev_broker_qty"], stamp["prev_broker_basis_cents"]) == (20, 336_000)


def _half_closed(ledger: FakeLedger) -> None:
    """SKHYV as a two-write close that stopped between its writes left it."""
    row = ledger.row("live:public", "SKHYV")
    row.local_qty, row.local_basis_cents = 0, 0
    row.extras = {**row.extras, ABSENT_REASON: {
        "reason": ABSENT_REASON, "since": "2026-10-09T18:00:00+00:00",
        "closed_at": "2026-10-09T18:00:00+00:00", "prev_local_qty": 20,
        "prev_local_basis_cents": 336_000, "prev_broker_qty": 20,
        "prev_broker_basis_cents": 336_000,
    }}  # fmt: skip


def test_closing_a_half_closed_row_keeps_its_pre_close_values():
    ledger, broker, _ = _public_world()
    _half_closed(ledger)
    _public(ledger, returns=broker).reconcile()
    row = ledger.row("live:public", "SKHYV")
    stamp = row.extras[ABSENT_REASON]
    assert (row.local_qty, row.broker_qty) == (0, 0)
    assert (stamp["prev_local_qty"], stamp["prev_local_basis_cents"]) == (20, 336_000)


def test_a_row_reopened_by_a_trade_records_its_own_pre_close_values():
    """Must-survive control: a stale stamp on a row a writer reopened is not the audit."""
    ledger, broker, _ = _public_world()
    _half_closed(ledger)
    row = ledger.row("live:public", "SKHYV")
    row.local_qty, row.local_basis_cents = 5, 85_000  # a trade bought 5 back
    _public(ledger, returns=broker).reconcile()
    stamp = ledger.row("live:public", "SKHYV").extras[ABSENT_REASON]
    assert (stamp["prev_local_qty"], stamp["prev_local_basis_cents"]) == (5, 85_000)


# ── Alpaca, through the real client parse of a recorded /v2/positions body ──


def _alpaca(body: Any, policy=ARMED, ledger: FakeLedger | None = None):
    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient
    from sibyl.positions.reconcilers.alpaca import AlpacaReconciler

    fx = _load("alpaca_paper_2026-10-09.json")
    if ledger is None:
        ledger = FakeLedger()
        for row in fx["ledger"]:
            ledger.seed(fx["account"], "alpaca", row)
    client = AlpacaClient(auth=AlpacaAuth(api_key="k", api_secret="s", paper=True))
    positions = fx["v2_positions"] if body == "recorded" else body
    account = _load("alpaca_paper_account_2026-10-09.json")["v2_account"]
    # Each path answers its own body (#2509 round 1): the cash pass's GET /v2/account
    # got the positions list here, a shape Alpaca never sends, and a refused account
    # body is now a run error.
    client._request = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda method, path, **kw: account if path == "/v2/account" else positions
    )
    balances = MagicMock()
    balances.reassign_account.return_value = (0, 0)
    rec = AlpacaReconciler(client=client, ledger=ledger, balances=balances)  # type: ignore[arg-type]
    rec.absent_policy = policy
    return rec, ledger, fx


def test_a_recorded_alpaca_body_closes_the_expired_option_ghosts():
    rec, ledger, fx = _alpaca("recorded")
    assert rec.account == BP
    result = rec.reconcile()
    assert result.ok and result.rows_seen == 4
    closed = {e["contract_id"]: e for e in result.absent}
    assert set(closed) == {"AAPL260724P00270000", "SPY260918P00749000"}
    assert all(e["action"] == "closed" and e["expired"] is True for e in closed.values())
    # A short ghost: its value at the last mark is a liability (#2509).
    assert closed["AAPL260724P00270000"]["value_cents"] == -17_900
    for cid in closed:
        assert ledger.row(rec.account, cid, "SELL").local_qty == 0
    open_rows = ledger.snapshot(account=rec.account)
    assert sorted((r.contract_id, r.side) for r in open_rows) == [
        ("ADBE", "BUY"),
        ("DRI", "BUY"),
        ("SPY261023P00745000", "BUY"),
        ("SPY261023P00750000", "SELL"),
    ]
    # Value over the open rows is the broker's own signed market_value sum (#2509).
    body_sum = sum(round(float(p["market_value"]) * 100) for p in fx["v2_positions"])
    assert sum(r.to_dict()["market_value_cents"] for r in open_rows) == body_sum == 105_964


def test_a_non_list_alpaca_body_is_an_empty_snapshot_and_closes_nothing():
    """``get_positions`` turns a 204 / empty body / an object into ``[]``: the
    error path the empty rule exists for."""
    rec, ledger, _ = _alpaca({})
    result = rec.reconcile()
    assert result.rows_seen == 0
    assert len(ledger.snapshot(account=rec.account)) == 6
    assert {e["action"] for e in result.absent} == {"refused_empty"}


def test_an_option_that_has_not_expired_is_not_marked_expired():
    rec, ledger, fx = _alpaca(_load("alpaca_paper_2026-10-09.json")["v2_positions"][:3])
    result = rec.reconcile()
    by = {e["contract_id"]: e for e in result.absent}
    # expiry 2026-10-23, judged against the snapshot's own US Eastern day
    today_et = civil_day(datetime.now(UTC), Basis.KALSHI_ET)
    assert by["SPY261023P00750000"]["expired"] is (today_et > date(2026, 10, 23))
    assert by["AAPL260724P00270000"]["expired"] is True


def test_an_alpaca_row_the_broker_reports_again_is_reopened_and_its_stamp_cleared():
    rec, ledger, fx = _alpaca(_load("alpaca_paper_2026-10-09.json")["v2_positions"][:3])
    rec.absent_policy = AbsentPolicy()  # unarmed: SPY261023P00750000 is stamped
    rec.reconcile()
    row = ledger.row(rec.account, "SPY261023P00750000", "SELL")
    assert row.extras[ABSENT_REASON]["reason"] == ABSENT_REASON
    rec2, _, _ = _alpaca("recorded", ledger=ledger)
    rec2.reconcile()
    assert ledger.row(rec.account, "SPY261023P00750000", "SELL").extras[ABSENT_REASON] is None


# ── MUST 2: a closed row and its stamp survive every later run ──────────────


def test_a_closed_alpaca_row_and_its_stamp_survive_later_runs():
    """R1: the adoption's scar DELETE as it stood (every all-zero row, under both
    labels) ran on EVERY Alpaca run. With nothing under the legacy label it does not
    run, so the closed rows and their stamps are still there two runs later."""
    ledger = PreFixScarLedger()
    for row in _load("alpaca_paper_2026-10-09.json")["ledger"]:
        ledger.seed(BP, "alpaca", row)
    for _ in range(3):
        rec, _, _ = _alpaca("recorded", ledger=ledger)
        rec.reconcile()
    for cid in ("AAPL260724P00270000", "SPY260918P00749000"):
        row = ledger.row(BP, cid, "SELL")
        assert row.local_qty == 0 and row.extras[ABSENT_REASON]["prev_local_qty"] == 1
    assert ledger.reassign_calls == []


def test_a_closed_row_survives_an_adoption_that_does_run():
    """With a legacy row to adopt, the re-key runs, and its DELETE spares a stamped
    closed row (the real SQL's predicate, pinned in test_ledger.py). The legacy row
    moves in."""
    ledger = FakeLedger()
    for row in _load("alpaca_paper_2026-10-09.json")["ledger"]:
        ledger.seed(BP, "alpaca", row)
    rec, _, _ = _alpaca("recorded", ledger=ledger)
    rec.reconcile()  # closes the two expired options
    ledger.seed("live:equities-alpaca", "alpaca", {
        "id": 7, "contract_id": "SNDK", "side": "BUY", "local_qty": 1, "local_basis_cents": 9,
        "avg_entry_cents": 9, "mark_cents": 9, "broker_reconciled_ts": "2026-07-01T00:00:00+00:00",
    })  # fmt: skip
    rec2, _, _ = _alpaca("recorded", ledger=ledger, policy=AbsentPolicy())
    result = rec2.reconcile()
    assert ledger.reassign_calls == [("live:equities-alpaca", BP)]
    assert ledger.row(BP, "SNDK").local_qty == 1  # adopted
    assert ledger.row(BP, "AAPL260724P00270000", "SELL").extras[ABSENT_REASON]["closed_at"]
    assert [e["contract_id"] for e in result.absent] == ["SNDK"]  # judged after adoption


def test_a_dry_run_adopts_nothing():
    ledger = FakeLedger()
    ledger.seed("live:equities-alpaca", "alpaca", {
        "id": 7, "contract_id": "SNDK", "side": "BUY", "local_qty": 1, "local_basis_cents": 9,
        "avg_entry_cents": 9, "mark_cents": 9, "broker_reconciled_ts": "2026-07-01T00:00:00+00:00",
    })  # fmt: skip
    rec, _, _ = _alpaca("recorded", ledger=ledger, policy=AbsentPolicy(write=False, close=True))
    rec._balances.reassign_account.reset_mock()  # type: ignore[attr-defined]
    rec.reconcile()
    assert ledger.reassign_calls == []
    rec._balances.reassign_account.assert_not_called()  # type: ignore[attr-defined]
    assert ("live:equities-alpaca", "SNDK", "BUY") in ledger.rows


# ── paper: 'reconciled' is the state file's own last write ──────────────────


def test_paper_rows_are_stamped_with_the_state_files_last_write(tmp_path):
    """positions-04: a frozen crypto state file read 'reconciled 51s ago'."""
    state = tmp_path / "paper_crypto_state.json"
    state.write_text(
        json.dumps(
            {"positions": {"KXETH-26AUG2909-B2437": {
                "side": "no", "quantity": 1, "fills_fifo": [[34, 1]], "mark_cents": 66}}}
        )
    )  # fmt: skip
    written = datetime(2026, 8, 29, 13, 34, 54, tzinfo=UTC)
    os.utime(state, (written.timestamp(), written.timestamp()))
    led = MagicMock()
    led.apply_broker_truth.return_value = True
    led.snapshot.return_value = []
    PaperStateReconciler(data_dir=tmp_path, ledger=led).reconcile()
    assert led.apply_broker_truth.call_args.kwargs["ts"] == written
    assert led.apply_mark.call_args.kwargs["ts"] == written


# ── the CLI: --dry-run, the arm, --confirm-empty (driven through main) ──────


def _script():
    path = Path(__file__).resolve().parents[4] / "scripts" / "positions_reconcile.py"
    spec = importlib.util.spec_from_file_location("positions_reconcile_absent", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("dry_run", "env", "write", "close"),
    [
        (False, {}, True, False),  # deployed and unarmed: stamp only
        (False, {"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, True, True),  # armed
        (False, {"SIBYL_RECONCILE_CLOSE_ABSENT": "true"}, True, False),  # only "1" arms
        (True, {"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, False, True),  # a dry run writes nothing
    ],
)
def test_only_the_env_var_arms_the_close_and_a_dry_run_writes_nothing(dry_run, env, write, close):
    policy = _script().absent_policy(
        dry_run=dry_run, confirm_empty=[("live:public", 13)], confirm_bulk=[(BP, 61)], environ=env
    )
    assert (policy.write, policy.close) == (write, close)
    assert policy.confirm_empty == {"live:public": 13}
    assert policy.confirm_bulk == {BP: 61}


def _drive(monkeypatch, capsys, argv, *, env=None, returns=None, others=()):
    class NoPg:
        def upsert(self, **kw: Any) -> None:  # the cash pass's rows never reach PG here
            pass

    mod = _script()
    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", NoPg)
    ledger, broker, _ = _public_world()
    rec = _public(ledger, returns=broker if returns is None else returns, policy=AbsentPolicy())
    monkeypatch.setattr(mod, "_build_reconcilers", lambda only: [*others, rec])
    monkeypatch.setattr(mod, "_check_drift_after", lambda: {"n_breaches": 0})
    monkeypatch.setattr(mod, "_record_nav_snapshot", lambda: False)
    monkeypatch.setattr(mod, "_write_outcome_lesson", lambda summary, drift: None)
    monkeypatch.setattr(mod, "_escalate", lambda summary, drift: False)
    monkeypatch.setattr("sys.argv", ["positions_reconcile.py", *argv])
    monkeypatch.delenv("SIBYL_RECONCILE_CLOSE_ABSENT", raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    rc = mod.main()
    return rc, ledger, capsys.readouterr().out


def test_the_first_prod_run_dry_run_lists_what_would_close_and_writes_nothing(monkeypatch, capsys):
    rc, ledger, out = _drive(
        monkeypatch, capsys, ["--dry-run"], env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}
    )
    assert rc == 0
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert ABSENT_REASON not in ledger.row("live:public", "SKHYV").extras
    assert (
        "[absent] live:public: 1 absent at broker, value_cents=344280 {'would_close': 1} "
        "(dry run: nothing written)"
    ) in out
    assert (
        "[absent]   would_close id=1280648 SKHYV/BUY qty=20 mark_cents=17214 "
        "value_cents=344280 last_seen=2026-07-11T06:18:33.632905+00:00"
    ) in out
    payload = json.loads(out.strip().splitlines()[-1])
    assert payload["reconcilers"][0]["absent"][0]["action"] == "would_close"


def test_an_armed_run_closes_and_reports_it(monkeypatch, capsys):
    rc, ledger, out = _drive(monkeypatch, capsys, [], env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"})
    assert rc == 0
    assert ledger.row("live:public", "SKHYV").local_qty == 0
    assert (
        "[absent] live:public: 1 absent at broker, value_cents=344280 {'closed': 1} (close armed)"
        in out
    )


def test_an_unarmed_run_stamps_only(monkeypatch, capsys):
    rc, ledger, out = _drive(monkeypatch, capsys, [])
    assert rc == 0
    assert ledger.row("live:public", "SKHYV").local_qty == 20
    assert ledger.row("live:public", "SKHYV").extras[ABSENT_REASON]["reason"] == ABSENT_REASON
    assert (
        "{'marked': 1} (close not armed, stamped only; SIBYL_RECONCILE_CLOSE_ABSENT=1 arms it)"
        in out
    )


def test_confirm_empty_reaches_the_reconciler(monkeypatch, capsys):
    rc, ledger, out = _drive(
        monkeypatch, capsys, ["--confirm-empty", "live:public=13"],
        env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, returns=[],
    )  # fmt: skip
    assert rc == 0
    assert ledger.snapshot(account="live:public") == []
    assert "{'closed': 13} (close armed)" in out


def test_an_armed_run_over_the_bulk_limit_holds_and_says_how_to_confirm(monkeypatch, capsys):
    _, broker, _ = _public_world()
    rc, ledger, out = _drive(
        monkeypatch, capsys, [], env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, returns=broker[:1]
    )
    assert rc == 0
    assert len(ledger.snapshot(account="live:public")) == 13
    assert "{'held_bulk': 12} (close armed)" in out
    assert (
        "[absent] live:public: 12 of 13 open rows absent, with 0 closed in the last 24 h, over "
        "the bulk limit 3: nothing closed; after a --dry-run: --confirm-bulk live:public=12"
    ) in out


def test_confirm_bulk_reaches_the_reconciler(monkeypatch, capsys):
    _, broker, _ = _public_world()
    rc, ledger, out = _drive(
        monkeypatch, capsys, ["--confirm-bulk", "live:public=12"],
        env={"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}, returns=broker[:1],
    )  # fmt: skip
    assert rc == 0
    assert len(ledger.snapshot(account="live:public")) == 1
    assert "{'closed': 12} (close armed)" in out


def test_a_dropped_holding_is_reported(monkeypatch, capsys):
    from sibyl.markets.base import DroppedPosition

    mod = _script()
    ledger, broker, _ = _public_world()
    rec = _public(ledger, returns=broker)
    dropped = DroppedPosition(contract_id="DIOD", side=Side.BUY, raw_quantity="0.9")

    async def snap():
        from unit.positions.test_reconcilers._broker_snapshots import snapshot

        return snapshot([p for p in broker if p.contract_id != "DIOD"], [dropped])

    rec._client.get_positions_snapshot = snap  # type: ignore[attr-defined]
    mod._report_absent([rec.reconcile()], ARMED)
    out = capsys.readouterr().out
    assert (
        "[dropped] live:public: DIOD/BUY raw_quantity=0.9 (sub_share): counted as held, "
        "row unchanged"
    ) in out
    assert ledger.row("live:public", "DIOD").local_qty == 11


def test_a_closed_row_is_not_listed_again():
    """The pass reads OPEN rows: the next armed run has nothing left to close."""
    ledger, broker, _ = _public_world()
    _public(ledger, returns=broker).reconcile()
    again = _public(ledger, returns=broker).reconcile()
    assert again.absent == [] and again.rows_orphaned == 0


# ── round-2 fold (ADJUDICATION_R2): the reviewer's repros, red first ────────

LEG = "live:equities-alpaca"
ARM_ENV = {"SIBYL_RECONCILE_CLOSE_ABSENT": "1"}
T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)


def _pos(contract_id: str) -> BrokerPosition:
    return BrokerPosition(contract_id=contract_id, side=Side.BUY, quantity=1, avg_entry_cents=100,
                          current_price_cents=100)  # fmt: skip


def _adbe() -> dict[str, Any]:
    return next(
        r for r in _load("alpaca_paper_2026-10-09.json")["ledger"] if r["contract_id"] == "ADBE"
    )


def _alpaca_body(**qty: str) -> list[dict[str, Any]]:
    """The recorded /v2/positions body with some symbols' ``qty`` replaced."""
    body = copy.deepcopy(_load("alpaca_paper_2026-10-09.json")["v2_positions"])
    for item in body:
        if item["symbol"] in qty:
            item["qty"] = qty[item["symbol"]]
    return body


# MUST 1: --dry-run writes nothing to the ledger


def test_a_dry_run_writes_nothing_to_the_ledger_not_even_the_reported_rows():
    """The dry run used to refresh every reported row. Now it writes nothing and counts
    what a real run would update (an open row) or insert (no open row)."""
    ledger, broker, _ = _public_world()
    before = copy.deepcopy(ledger.rows)
    result = _public(
        ledger, returns=[*broker, _pos("NEW")], policy=AbsentPolicy(write=False, close=True)
    ).reconcile()
    assert ledger.writes == []
    assert ledger.rows == before
    assert (result.rows_would_update, result.rows_would_insert) == (12, 1)
    assert (result.rows_updated, result.rows_inserted) == (0, 0)
    assert [(e["contract_id"], e["action"]) for e in result.absent] == [("SKHYV", "would_close")]


def test_a_dry_run_while_a_row_awaits_adoption_creates_no_duplicate(caplog):
    """Repro G1 (Gemini HIGH): ADBE sits only under the legacy label. The dry run upserted
    it under the new label, so the next real run found that key taken, zeroed the legacy
    row as a collision, and the row's id and history were gone. Now the dry run writes
    nothing (and says adoption is pending), and the next real run moves the row intact."""
    ledger = FakeLedger()
    ledger.seed(LEG, "alpaca", _adbe())
    rec, _, _ = _alpaca("recorded", ledger=ledger, policy=AbsentPolicy(write=False, close=True))
    with caplog.at_level(logging.WARNING, logger="sibyl.positions.reconcilers.alpaca"):
        rec.reconcile()
    assert (BP, "ADBE", "BUY") not in ledger.rows
    assert ledger.writes == [] and ledger.reassign_calls == []
    assert ledger.row(LEG, "ADBE").local_qty == 2
    assert "await adoption" in caplog.text

    rec2, _, _ = _alpaca("recorded", ledger=ledger, policy=AbsentPolicy())  # the next timer run
    rec2.reconcile()
    moved = ledger.row(BP, "ADBE")
    assert (moved.id, moved.local_qty, moved.broker_qty) == (1_207_288, 2, 2)
    assert (LEG, "ADBE", "BUY") not in ledger.rows


def test_a_real_run_moves_a_legacy_row_intact():
    """Must-survive control for the repro above: with no dry run first, the row moves."""
    ledger = FakeLedger()
    ledger.seed(LEG, "alpaca", _adbe())
    rec, _, _ = _alpaca("recorded", ledger=ledger, policy=AbsentPolicy())
    rec.reconcile()
    assert ledger.row(BP, "ADBE").id == 1_207_288
    assert (LEG, "ADBE", "BUY") not in ledger.rows


class _WritesOnly:
    """A reconciler with no read-only mode (paper, Kalshi, IBKR): it always writes."""

    name = "paper"

    def __init__(self) -> None:
        self.ran = False

    def reconcile(self):
        from sibyl.positions.reconcilers.base import ReconcilerResult

        self.ran = True
        now = datetime.now(UTC)
        return ReconcilerResult(reconciler_name=self.name, started_at=now, finished_at=now)

    def cash_balances(self) -> list[tuple[str, str, int]]:
        return []


def test_a_dry_run_skips_a_reconciler_that_cannot_run_without_writing(monkeypatch, capsys):
    writer = _WritesOnly()
    rc, ledger, out = _drive(monkeypatch, capsys, ["--dry-run"], others=[writer])
    assert rc == 0 and not writer.ran
    assert ledger.writes == []
    assert "[paper] skipped: a --dry-run writes nothing" in out
    assert "would_update=12 would_insert=0" in out
    # Must-survive control: a real run still runs it.
    writer = _WritesOnly()
    _drive(monkeypatch, capsys, [], others=[writer])
    assert writer.ran


def test_only_public_and_alpaca_run_in_a_dry_run():
    """The flag the CLI reads: only these two honour ``absent_policy.write=False``. Paper,
    Kalshi and IBKR write in every run, so a dry run must skip them."""
    from sibyl.positions import reconcilers as r

    classes = (r.PaperStateReconciler, r.AlpacaReconciler, r.KalshiReconciler,
               r.IbkrReconciler, r.PublicReconciler)  # fmt: skip
    assert {c.__name__ for c in classes if c.dry_run_read_only} == {
        "AlpacaReconciler",
        "PublicReconciler",
    }


# MUST 2: an adoption never zeroes an open legacy row against a stamped target row


def _stamped_closed_target_and_open_legacy(ledger: FakeLedger) -> None:
    ledger.seed(BP, "alpaca", _adbe())
    target = ledger.row(BP, "ADBE")
    target.local_qty = target.local_basis_cents = target.broker_qty = target.broker_basis_cents = 0
    target.extras = {**target.extras, ABSENT_REASON: {
        "reason": ABSENT_REASON, "closed_at": "2026-10-01T00:00:00+00:00", "prev_local_qty": 1,
    }}  # fmt: skip
    ledger.seed(LEG, "alpaca", {**_adbe(), "id": 77})


def test_an_open_legacy_row_is_held_not_zeroed_against_a_stamped_target():
    """Repro O1 (OpenAI HIGH 1): ADBE is closed and stamped under the target label and OPEN
    (2 shares) under the legacy one; Alpaca now lists ADBE at 0.5 (dropped: no write
    repairs it). The collision close zeroed the open legacy row, so both were closed while
    the broker holds the stock. Now the key is held for the operator and nothing changes;
    the ERROR naming both ids is the ledger's (test_ledger.py, and real PG)."""
    ledger = FakeLedger()
    _stamped_closed_target_and_open_legacy(ledger)
    rec, _, _ = _alpaca(_alpaca_body(ADBE="0.5"), ledger=ledger, policy=AbsentPolicy())
    result = rec.reconcile()
    legacy, target = ledger.row(LEG, "ADBE"), ledger.row(BP, "ADBE")
    assert (legacy.local_qty, legacy.broker_qty, legacy.local_basis_cents) == (2, 2, 51_234)
    assert (target.local_qty, target.extras[ABSENT_REASON]["closed_at"]) == (
        0,
        "2026-10-01T00:00:00+00:00",
    )
    assert ledger.held == [(77, 1_207_288)]
    assert [d["contract_id"] for d in result.dropped] == ["ADBE"]
    # The defect, on the collision close as it stood at 2093922c6: both rows closed.
    old = PreFold2CollisionLedger()
    _stamped_closed_target_and_open_legacy(old)
    rec, _, _ = _alpaca(_alpaca_body(ADBE="0.5"), ledger=old, policy=AbsentPolicy())
    rec.reconcile()
    assert old.row(LEG, "ADBE").local_qty == old.row(BP, "ADBE").local_qty == 0


# MUST 3: the bulk limit is rolling over 24 hours


def test_a_persistently_truncated_answer_closes_at_most_the_limit_in_24_hours():
    """Repro R-a (GLM MEDIUM): every run the broker lists all but the last 3 open rows. Each
    run was under its own limit, so 7 runs closed 19 of 20. The window counts this
    account's closes in the last 24 h: 3 close, then every run holds them."""
    ledger = _twenty_rows()
    closed = 0
    for _ in range(7):
        open_ids = sorted(r.contract_id for r in ledger.snapshot(account="live:public"))
        listed = open_ids[:-3] if len(open_ids) > 3 else open_ids[:1]
        result = _public(ledger, returns=[_pos(c) for c in listed]).reconcile()
        closed += sum(e["action"] == "closed" for e in result.absent)
    assert closed == 3 <= bulk_close_limit(20)
    assert len(ledger.snapshot(account="live:public")) == 17
    assert {e["action"] for e in result.absent} == {"held_bulk"}
    j = result.absent_accounts["live:public"]
    assert (j["open_rows"], j["closed_in_window"], j["bulk_limit"], j["hold"]) == (17, 3, 5, "bulk")


@pytest.mark.parametrize(("more", "closes"), [(4, True), (5, False)])
def test_the_window_limit_is_that_of_the_rows_open_at_its_start(more, closes):
    """20 rows open at the window's start: 5 closes in 24 h. One closed; 4 more fit
    (1 + 4 = 5; a limit of the 19 open NOW would allow 4 in all); 5 more do not."""
    ledger = _twenty_rows()
    _public(ledger, returns=_held_of(19)).reconcile()  # T19 closes
    result = _public(ledger, returns=_held_of(19 - more)).reconcile()
    assert len(result.absent) == more
    assert {e["action"] for e in result.absent} == ({"closed"} if closes else {"held_bulk"})
    j = result.absent_accounts["live:public"]
    assert (j["closed_in_window"], j["bulk_limit"]) == (1, 5)


@pytest.mark.parametrize(
    ("age", "closes"),
    [(timedelta(hours=24), True), (timedelta(hours=24) - timedelta(microseconds=1), False)],
)
def test_a_close_counts_against_the_limit_for_24_hours(age, closes):
    """Three of 20 rows were closed ``age`` before this run, and three more are absent now.
    Inside the window 3 + 3 = 6 is over 5 (the limit of the 20 open at its start): held.
    A close exactly 24 h old has left the window: 3 of 17 is within 4: closed."""
    ledger = _twenty_rows()
    for cid in ("T17", "T18", "T19"):
        r = ledger.row("live:public", cid)
        r.local_qty = r.local_basis_cents = r.broker_qty = r.broker_basis_cents = 0
        r.extras = {**r.extras, ABSENT_REASON: {"reason": ABSENT_REASON,
                                                "closed_at": (T0 - age).isoformat()}}  # fmt: skip
    rec = _public(ledger, returns=[])
    result = rec._start_result()
    rec._reconcile_absent(
        ledger, result, account="live:public", seen={(f"T{i:02d}", "BUY") for i in range(14)},
        ts=T0, before=ledger.snapshot(account="live:public"),
    )  # fmt: skip
    assert [e["contract_id"] for e in result.absent] == ["T14", "T15", "T16"]
    assert {e["action"] for e in result.absent} == ({"closed"} if closes else {"held_bulk"})


# MUST 4: a confirmation is bound to the count the operator reviewed


@pytest.mark.parametrize(("named", "closes"), [(17, False), (18, True), (19, False)])
def test_confirm_bulk_closes_only_the_count_the_operator_reviewed(named, closes):
    ledger = _twenty_rows()
    policy = AbsentPolicy(write=True, close=True, confirm_bulk={"live:public": named})
    result = _public(ledger, returns=_held_of(2), policy=policy).reconcile()
    assert len(result.absent) == 18
    assert {e["action"] for e in result.absent} == (
        {"closed"} if closes else {"held_confirm_mismatch"}
    )
    assert len(ledger.snapshot(account="live:public")) == (2 if closes else 20)
    if not closes:
        assert ledger.row("live:public", "T19").extras[ABSENT_REASON]["held"] == "confirm_mismatch"


def test_a_one_position_answer_under_the_reviewed_count_closes_nothing():
    """Repro R-b (GLM MEDIUM): the operator reviewed a dry run with 18 absent and passed
    --confirm-bulk live:public=18; the armed run's answer lists ONE position, 19 absent.
    It closed 19 of 20; now nothing closes and both counts are reported."""
    ledger = _twenty_rows()
    policy = AbsentPolicy(write=True, close=True, confirm_bulk={"live:public": 18})
    result = _public(ledger, returns=_held_of(1), policy=policy).reconcile()
    assert len(ledger.snapshot(account="live:public")) == 20
    assert {e["action"] for e in result.absent} == {"held_confirm_mismatch"}
    j = result.absent_accounts["live:public"]
    assert (j["absent"], j["confirmed"], j["hold"]) == (19, 18, "confirm_mismatch")


@pytest.mark.parametrize(("named", "closes"), [(12, False), (13, True), (14, False)])
def test_confirm_empty_closes_only_the_rows_the_operator_reviewed(named, closes):
    ledger, _, _ = _public_world()
    policy = AbsentPolicy(write=True, close=True, confirm_empty={"live:public": named})
    result = _public(ledger, returns=[], policy=policy).reconcile()
    assert {e["action"] for e in result.absent} == ({"closed"} if closes else {"refused_empty"})
    assert len(ledger.snapshot(account="live:public")) == (0 if closes else 13)
    assert result.absent_accounts["live:public"]["confirmed"] == named


def test_the_dry_run_prints_the_confirmation_to_use(monkeypatch, capsys):
    _, broker, _ = _public_world()
    rc, ledger, out = _drive(monkeypatch, capsys, ["--dry-run"], env=ARM_ENV, returns=broker[:1])
    assert rc == 0 and ledger.writes == []
    assert "--confirm-bulk live:public=12" in out
    rc, ledger, out = _drive(monkeypatch, capsys, ["--dry-run"], env=ARM_ENV, returns=[])
    assert rc == 0 and ledger.writes == []
    assert "--confirm-empty live:public=13" in out


def test_an_armed_run_closes_with_the_reviewed_count_and_holds_when_the_answer_changed(
    monkeypatch, capsys
):
    _, broker, _ = _public_world()
    rc, ledger, out = _drive(monkeypatch, capsys, ["--confirm-bulk", "live:public=12"],
                             env=ARM_ENV, returns=broker[:1])  # fmt: skip
    assert rc == 0 and len(ledger.snapshot(account="live:public")) == 1
    assert "{'closed': 12} (close armed)" in out
    rc, ledger, out = _drive(monkeypatch, capsys, ["--confirm-bulk", "live:public=12"],
                             env=ARM_ENV, returns=broker[:2])  # fmt: skip
    assert rc == 0 and len(ledger.snapshot(account="live:public")) == 13
    assert "{'held_confirm_mismatch': 11} (close armed)" in out
    assert (
        "--confirm-bulk live:public=12 was reviewed, this run finds 11 absent (-1): nothing closed"
    ) in out


@pytest.mark.parametrize("flag", ["--confirm-bulk", "--confirm-empty"])
def test_a_confirmation_without_the_reviewed_count_is_a_usage_error(monkeypatch, capsys, flag):
    with pytest.raises(SystemExit) as exc:
        _drive(monkeypatch, capsys, [flag, "live:public"], env=ARM_ENV, returns=[])
    assert exc.value.code == 2


def test_an_unarmed_run_over_the_limit_never_says_a_confirmation_closes(monkeypatch, capsys):
    _, broker, _ = _public_world()
    rc, ledger, out = _drive(monkeypatch, capsys, [], returns=broker[:1])
    (hint,) = [line for line in out.splitlines() if "over the bulk limit" in line]
    assert "confirms" not in hint and "not armed" in hint
    assert len(ledger.snapshot(account="live:public")) == 13


# SHOULD: a holding at quantity 0 is not a holding; a fractional short; since


def test_an_alpaca_position_listed_at_quantity_zero_is_absent():
    """R-c: DRI listed with qty "0" was counted as a dropped sub-share, so its row was
    held forever. Only 0 < qty < 1 is a sub-share; qty 0 is absent by the normal rules."""
    rec, ledger, _ = _alpaca(_alpaca_body(DRI="0"))
    result = rec.reconcile()
    assert result.dropped == []
    assert sorted(e["contract_id"] for e in result.absent) == [
        "AAPL260724P00270000", "DRI", "SPY260918P00749000",
    ]  # fmt: skip
    assert ledger.row(BP, "DRI").local_qty == 0  # 3 of 6: within the limit, closed


def test_alpaca_dust_above_zero_is_still_a_held_sub_share():
    """Must-survive control: 0 < qty < 1, however small, is held."""
    rec, ledger, _ = _alpaca(_alpaca_body(DRI="0.00005"))
    result = rec.reconcile()
    assert [(d["contract_id"], d["raw_quantity"]) for d in result.dropped] == [("DRI", "0.00005")]
    assert ledger.row(BP, "DRI").local_qty == 3


def test_a_public_position_listed_at_quantity_zero_is_absent(public_client_cls):
    """R-c on Public, through the real client parse: DIOD at quantity 0 is not a holding."""
    fx = _load("public_live_2026-10-09.json")
    ledger, _, _ = _public_world()
    sdk = [
        _sdk_position(r["contract_id"], "0" if r["contract_id"] == "DIOD" else str(r["local_qty"]),
                      r["avg_entry_cents"], r["mark_cents"])
        for r in fx["ledger"]
        if r["contract_id"] not in fx["broker_omits"]
    ]  # fmt: skip
    rec = PublicReconciler(client=_real_public_client(public_client_cls, sdk), ledger=ledger)  # type: ignore[arg-type]
    rec.absent_policy = ARMED
    result = rec.reconcile()
    assert result.dropped == []
    assert sorted(e["contract_id"] for e in result.absent) == ["DIOD", "SKHYV"]
    assert ledger.row("live:public", "DIOD").local_qty == 0


def test_an_alpaca_fractional_short_holds_its_sell_row():
    """A survivor of the round-2 sweep (the dropped side always BUY): the short put leg is
    now listed at qty "-0.4", side "short". It is dropped as SELL and holds its SELL row."""
    rec, ledger, _ = _alpaca(_alpaca_body(SPY261023P00750000="-0.4"))
    result = rec.reconcile()
    assert [(d["contract_id"], d["side"]) for d in result.dropped] == [
        ("SPY261023P00750000", "SELL")
    ]
    row = ledger.row(BP, "SPY261023P00750000", "SELL")
    assert row.local_qty == 1 and ABSENT_REASON not in row.extras
    assert sorted(e["contract_id"] for e in result.absent) == [
        "AAPL260724P00270000", "SPY260918P00749000",
    ]  # fmt: skip


def test_an_absent_stamp_keeps_the_since_of_its_first_run():
    """A survivor of the round-2 sweep (``since`` never carried): unarmed, SKHYV is stamped
    on every run and ``since`` stays the first run's; a stamp of another reason (a refused
    empty answer) starts its own."""
    ledger, broker, _ = _public_world()
    _public(ledger, returns=broker, policy=AbsentPolicy()).reconcile()
    first = ledger.row("live:public", "SKHYV").extras[ABSENT_REASON]["since"]
    _public(ledger, returns=broker, policy=AbsentPolicy()).reconcile()
    assert ledger.row("live:public", "SKHYV").extras[ABSENT_REASON]["since"] == first
    _public(ledger, returns=[], policy=AbsentPolicy()).reconcile()
    refused = ledger.row("live:public", "SKHYV").extras[ABSENT_REASON]
    assert refused["reason"] == REFUSED_EMPTY_REASON and refused["since"] > first


# ── round-3 fold (ADJUDICATION_R3): the reviewer's repros, red first ────────

# MUST 2: closed_at is the time of the close, not the run's start


@pytest.mark.parametrize(
    ("later", "closes"),
    [
        (timedelta(hours=24, minutes=1), False),  # the reviewer's run: 12:01 the next day
        (timedelta(hours=24, minutes=10) - timedelta(microseconds=1), False),
        (timedelta(hours=24, minutes=10), True),  # the closes are exactly 24 h old
    ],
)
def test_a_slow_runs_closes_count_for_24_hours_from_the_close(monkeypatch, later, closes):
    """Repro OpenAI-3: a run starts at 12:00 and its closes land at 12:10. Stamped 12:00, they
    had left the window for a run starting at 12:01 the next day, which closed 3 more: 8
    closes in 24 h against a limit of 5. ``closed_at`` is now the clock at the close."""
    import sibyl.positions.reconcilers.base as base

    t1 = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(base, "_clock", lambda: t1 + timedelta(minutes=10), raising=False)
    ledger = _twenty_rows()
    rec = _public(ledger, returns=[])
    first = rec._start_result()
    rec._reconcile_absent(ledger, first, account="live:public",
                          seen={(f"T{i:02d}", "BUY") for i in range(15)}, ts=t1,
                          before=ledger.snapshot(account="live:public"))  # fmt: skip
    second = rec._start_result()
    rec._reconcile_absent(ledger, second, account="live:public",
                          seen={(f"T{i:02d}", "BUY") for i in range(12)}, ts=t1 + later,
                          before=ledger.snapshot(account="live:public"))  # fmt: skip
    assert [e["action"] for e in first.absent] == ["closed"] * 5
    assert [e["contract_id"] for e in second.absent] == ["T12", "T13", "T14"]
    assert {e["action"] for e in second.absent} == ({"closed"} if closes else {"held_bulk"})
    stamp = ledger.row("live:public", "T19").extras[ABSENT_REASON]
    assert (stamp["closed_at"], stamp["since"]) == (
        "2026-10-09T12:10:00+00:00",  # the close
        "2026-10-09T12:00:00+00:00",  # the run that first found it absent
    )


# MUST 3: the window's limit is that of the rows open at its start


def test_rows_created_inside_the_window_do_not_raise_its_limit():
    """Repro OpenAI-1, through reconcile(): 20 rows open at the window's start, 5 closed. Four
    new holdings arrive, then a truncated answer omits T14 (still held). Counted in the
    window's start (19 open + 5 closed = 24, limit 6), the new rows let a 6th close; of
    the 20 rows open at its start the limit is 5."""
    ledger = _twenty_rows()
    first = _public(ledger, returns=_held_of(15)).reconcile()
    held_now = [f"T{i:02d}" for i in range(15)] + ["N1", "N2", "N3", "N4"]
    _public(ledger, returns=[_pos(c) for c in held_now]).reconcile()  # inserts N1..N4
    third = _public(ledger, returns=[_pos(c) for c in held_now if c != "T14"]).reconcile()
    assert [e["action"] for e in first.absent] == ["closed"] * 5
    assert [(e["contract_id"], e["action"]) for e in third.absent] == [("T14", "held_bulk")]
    j = third.absent_accounts["live:public"]
    assert (j["open_rows"], j["closed_in_window"], j["bulk_limit"]) == (19, 5, 5)
    assert ledger.row("live:public", "T14").local_qty == 1


@pytest.mark.parametrize(
    ("created", "closes"),
    [(timedelta(0), True), (timedelta(microseconds=1), False), (None, False)],
)
def test_a_row_counts_toward_the_window_start_iff_created_by_then(created, closes):
    """16 rows were created long before the window, 4 at ``created`` after its start (None:
    no creation time). Five are absent: within the limit of 20 rows (5), over that of 16
    (4). A row created exactly at the start was open at it; one without a creation time
    is not shown to have been, so it does not raise the limit."""
    ledger = _twenty_rows()
    for i in range(16, 20):
        row = ledger.row("live:public", f"T{i:02d}")
        row.created_at = None if created is None else T0 - BULK_WINDOW + created
    rec = _public(ledger, returns=[])
    result = rec._start_result()
    rec._reconcile_absent(ledger, result, account="live:public",
                          seen={(f"T{i:02d}", "BUY") for i in range(15)}, ts=T0,
                          before=ledger.snapshot(account="live:public"))  # fmt: skip
    assert [e["contract_id"] for e in result.absent] == ["T15", "T16", "T17", "T18", "T19"]
    assert {e["action"] for e in result.absent} == ({"closed"} if closes else {"held_bulk"})


# MUST 4: a held adoption collision is a run error


def _held_world() -> tuple[Any, FakeLedger]:
    """The O1 world (an OPEN legacy ADBE, its target closed and stamped; Alpaca lists ADBE at
    0.5) plus GHOST, an open target-account row the broker no longer lists."""
    ledger = FakeLedger()
    _stamped_closed_target_and_open_legacy(ledger)
    ledger.seed(BP, "alpaca", {**_adbe(), "id": 88, "contract_id": "GHOST"})
    rec, _, _ = _alpaca(_alpaca_body(ADBE="0.5"), ledger=ledger, policy=ARMED)
    return rec, ledger


def test_a_held_adoption_collision_is_a_run_error_naming_both_rows():
    """GLM: the held collision was an ERROR in the journal only; the run exited 0, and the
    webhook and the digest stayed quiet. It needs the operator, so it is a run error, and
    the absent pass judges nothing (the adoption did not complete)."""
    rec, ledger = _held_world()
    result = rec.reconcile()
    (err,) = result.errors
    assert "held ADBE/BUY" in err and "id=77" in err and "id=1207288" in err
    assert not result.ok and result.absent == [] and result.absent_accounts == {}
    assert ledger.row(BP, "GHOST").local_qty == 2  # not closed on an incomplete run
    assert ledger.row(LEG, "ADBE").local_qty == 2  # held, not zeroed


def test_a_held_adoption_collision_exits_non_zero(monkeypatch, capsys):
    """Through main(): exit 1, and the error is in the summary the lesson and the digest
    carry."""
    rec, _ = _held_world()
    rc, _, out = _drive(monkeypatch, capsys, [], env=ARM_ENV, others=[rec])
    assert rc == 1 and "total_errors=1" in out and "held ADBE/BUY" in out


def test_without_a_held_collision_the_adoption_is_no_error():
    """Must-survive control: the same world with an unstamped target collision-closes the
    legacy row (the classic adoption), records no error, and judges GHOST."""
    rec, ledger = _held_world()
    ledger.row(BP, "ADBE").extras.pop(ABSENT_REASON)
    ledger.row(BP, "ADBE").local_qty = 1  # an open, unstamped target
    result = rec.reconcile()
    assert result.errors == [] and ledger.row(LEG, "ADBE").local_qty == 0
    assert [(e["contract_id"], e["action"]) for e in result.absent] == [("GHOST", "closed")]


# SHOULD: the confirmation parser's guards (Grok, Kimi)


def test_an_account_label_may_hold_an_equals_sign():
    """Grok: the LAST '=' splits ACCOUNT from N (``partition`` would read N as 'b=3')."""
    assert _script().account_count("a=b=3") == ("a=b", 3)


@pytest.mark.parametrize("value", ["live:public=\u0661\u0663", "live:public=-1", "=3"])
def test_a_count_that_is_not_ascii_digits_is_refused(value):
    """Kimi: ``int()`` reads the Arabic-Indic '\u0661\u0663' as 13, and ``isdigit`` accepts it."""
    with pytest.raises(argparse.ArgumentTypeError):
        _script().account_count(value)


@pytest.mark.parametrize("flag", ["--confirm-bulk", "--confirm-empty"])
def test_a_confirmation_naming_an_account_twice_is_a_usage_error(monkeypatch, capsys, flag):
    """Kimi: two reviewed counts for one account never silently keep the last one."""
    with pytest.raises(SystemExit) as exc:
        _drive(monkeypatch, capsys, [flag, "live:public=12", flag, "live:public=13"],
               env=ARM_ENV, returns=[])  # fmt: skip
    assert exc.value.code == 2
