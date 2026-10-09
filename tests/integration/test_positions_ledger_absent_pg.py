"""#2508 (DB-01 round 3): the absent-at-broker SQL of ``PositionsLedger``, run by real Postgres.

The unit tests read this SQL's TEXT off a mocked cursor and its INTENT off an in-memory
FakeLedger; neither can see a predicate that Postgres evaluates differently. Here a TEMP
``positions_ledger`` (``LIKE public.positions_ledger INCLUDING ALL``) shadows the real
table on one connection. Its ``id`` has no default, so no shared sequence advances.
Every ``PositionsLedger`` call runs inside that connection's one transaction, which is
rolled back and closed afterwards, so no real row is read or written. The session zone
is New York, so every instant below is compared as an instant.

Pinned: ``reassign_account``'s held-collision exclusion and held-pair SELECT;
``absent_close_times``; ``close_absent``'s version gate; and the reconciler's rolling
window over real rows (``created_at`` and ``closed_at`` read back from Postgres).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sibyl.positions.reconcilers.base import ABSENT_REASON, BULK_WINDOW, AbsentPolicy

pytestmark = pytest.mark.integration

BP, LEG, PUB = "broker-paper:equities-alpaca", "live:equities-alpaca", "live:public"
T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)


def _closed_stamp(closed_at: str = "2026-10-01T00:00:00+00:00") -> dict[str, Any]:
    return {"reason": ABSENT_REASON, "closed_at": closed_at, "prev_local_qty": 1}


class _OneConnection:
    """``get_db()``'s shape over one connection: ``transaction()`` neither commits nor
    rolls back, so every statement stays inside the test's transaction."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        yield self._conn


@pytest.fixture
def cur(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    psycopg2 = pytest.importorskip("psycopg2")
    from sibyl.db import SibylDatabaseConfig

    try:
        conn = psycopg2.connect(SibylDatabaseConfig.from_env().to_url(), connect_timeout=10)
    except Exception as exc:  # noqa: BLE001 - no DB substrate here
        pytest.skip(f"postgres not available: {type(exc).__name__}")
    try:
        with conn.cursor() as c:
            c.execute("SELECT to_regclass('public.positions_ledger')")
            if c.fetchone()[0] is None:
                pytest.skip("public.positions_ledger absent (migration 014 not applied)")
            c.execute(
                "CREATE TEMP TABLE positions_ledger (LIKE public.positions_ledger INCLUDING ALL)"
            )
            c.execute("ALTER TABLE pg_temp.positions_ledger ALTER COLUMN id DROP DEFAULT")
            c.execute("SET LOCAL TIME ZONE 'America/New_York'")
            c.execute(
                "SELECT n.nspname LIKE 'pg_temp%' FROM pg_class k "
                "JOIN pg_namespace n ON n.oid = k.relnamespace "
                "WHERE k.oid = to_regclass('positions_ledger')"
            )
            assert c.fetchone()[0] is True  # the unqualified name is the TEMP table
        monkeypatch.setattr("sibyl.positions.ledger.get_db", lambda: _OneConnection(conn))
        with conn.cursor() as c:
            yield c
    finally:
        conn.rollback()
        conn.close()


def _row(
    c: Any,
    id_: int,
    account: str,
    contract_id: str,
    *,
    side: str = "BUY",
    qty: int = 1,
    extras: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    version: int = 1,
) -> None:
    c.execute(
        "INSERT INTO positions_ledger (id, domain, account, broker, contract_id, side, "
        "local_qty, local_basis_cents, broker_qty, broker_basis_cents, extras, version, "
        "created_at, mark_cents) VALUES (%s, 'equities', %s, %s, %s, %s, %s, %s, %s, %s, "
        "%s, %s, COALESCE(%s, now()), 100)",
        (id_, account, "public" if account == PUB else "alpaca", contract_id, side, qty,
         qty * 100, qty, qty * 100, json.dumps(extras or {}), version, created_at),
    )  # fmt: skip


def _qty(c: Any, id_: int) -> tuple[str, int, int, int]:
    c.execute(
        "SELECT account, local_qty, broker_qty, version FROM positions_ledger WHERE id = %s",
        (id_,),
    )
    return c.fetchone()


def _ledger() -> Any:
    from sibyl.positions.ledger import PositionsLedger

    return PositionsLedger()


# reassign_account: the collision close's exclusion and the held-pair SELECT


def test_an_open_legacy_row_against_a_stamped_target_is_held_and_returned(cur: Any) -> None:
    _row(cur, 1207288, BP, "ADBE", qty=0, extras={ABSENT_REASON: _closed_stamp()})
    _row(cur, 77, LEG, "ADBE", qty=2)  # open: held, never zeroed
    marked = {ABSENT_REASON: {"reason": ABSENT_REASON, "since": "2026-10-09T12:00:00+00:00"}}
    _row(cur, 900, BP, "IRDM", qty=3, extras=marked)  # open, stamped (unarmed): held too
    _row(cur, 901, LEG, "IRDM", qty=3)
    _row(cur, 500, BP, "MSFT", qty=3)  # an open, unstamped BUY target ...
    _row(cur, 502, BP, "MSFT", side="SELL", qty=0, extras={ABSENT_REASON: _closed_stamp()})
    _row(cur, 501, LEG, "MSFT", qty=3)  # ... so this BUY is collision-closed (GLM-a)
    _row(cur, 600, BP, "NVDA", qty=4, extras={ABSENT_REASON: None})  # a cleared stamp
    _row(cur, 601, LEG, "NVDA", qty=4)  # collision-closed
    _row(cur, 800, BP, "DRI", qty=0, extras={ABSENT_REASON: _closed_stamp()})
    _row(cur, 801, LEG, "DRI", qty=0, extras={ABSENT_REASON: _closed_stamp()})  # closed (GLM-b)
    _row(cur, 700, LEG, "SNDK", qty=1)  # no target: moves

    moved, closed, held = _ledger().reassign_account(old_account=LEG, new_account=BP)

    assert (moved, closed) == (1, 2)
    assert sorted(held) == [(77, 1207288, "ADBE", "BUY"), (901, 900, "IRDM", "BUY")]
    assert _qty(cur, 77) == (LEG, 2, 2, 1) and _qty(cur, 901) == (LEG, 3, 3, 1)
    assert _qty(cur, 501) == (LEG, 0, 0, 2) and _qty(cur, 601) == (LEG, 0, 0, 2)
    assert _qty(cur, 801) == (LEG, 0, 0, 1)  # a closed legacy row is neither closed nor held
    assert _qty(cur, 700) == (BP, 1, 1, 2)  # moved intact
    # Idempotent: the next run moves and closes nothing, and holds the same pairs.
    again = _ledger().reassign_account(old_account=LEG, new_account=BP)
    assert (again[0], again[1], sorted(again[2])) == (0, 0, sorted(held))


# absent_close_times: every closed_at on the account, open row or closed


def test_absent_close_times_reads_every_closed_at_open_or_closed(cur: Any) -> None:
    a, b = "2026-10-09T12:10:00+00:00", "2026-10-09T13:00:00+00:00"
    _row(cur, 1, PUB, "CLOSED", qty=0, extras={ABSENT_REASON: _closed_stamp(a)})
    _row(cur, 2, PUB, "REOPENED", qty=1, extras={ABSENT_REASON: _closed_stamp(b)})
    _row(cur, 3, PUB, "MARKED", extras={ABSENT_REASON: {"reason": ABSENT_REASON}})
    _row(cur, 4, PUB, "CLEARED", extras={ABSENT_REASON: None})
    _row(cur, 5, PUB, "NULL_AT", qty=0, extras={ABSENT_REASON: {"closed_at": None}})
    _row(cur, 6, PUB, "PLAIN")
    _row(cur, 7, "live:other", "OTHER", qty=0, extras={ABSENT_REASON: _closed_stamp(a)})

    assert sorted(_ledger().absent_close_times(account=PUB)) == [a, b]


# close_absent: one write, at the version read


def test_close_absent_closes_only_at_the_version_read(cur: Any) -> None:
    led = _ledger()
    _row(cur, 1, PUB, "SKHYV", qty=20, version=3,
         extras={"avg_entry_cents": 16800, ABSENT_REASON: {"reason": ABSENT_REASON}})  # fmt: skip
    stamp = {ABSENT_REASON: {**_closed_stamp(), "prev_local_qty": 20}}
    kw: dict[str, Any] = dict(account=PUB, contract_id="SKHYV", side="BUY", source="public",
                              extras=stamp, ts=T0)  # fmt: skip

    assert not led.close_absent(**kw, expected_version=2)  # another writer moved it
    assert _qty(cur, 1) == (PUB, 20, 20, 3)
    assert led.close_absent(**kw, expected_version=3)
    cur.execute(
        "SELECT local_qty, local_basis_cents, broker_qty, broker_basis_cents, version, "
        "local_source, broker_reconciled_ts, mark_cents, extras FROM positions_ledger"
    )
    lq, lb, bq, bb, version, source, reconciled, mark, extras = cur.fetchone()
    assert (lq, lb, bq, bb, version, source, mark) == (0, 0, 0, 0, 4, "public", 100)
    assert reconciled == T0
    assert extras == {"avg_entry_cents": 16800, **stamp}
    assert not led.close_absent(**kw, expected_version=3)  # a retry at the old version
    assert _qty(cur, 1) == (PUB, 0, 0, 4)


# the rolling window over real rows: created_at and closed_at, read back from Postgres


def test_the_window_counts_rows_open_at_its_start_and_closes_from_their_close_time(
    cur: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T00-T15 were created two days before T0, T16-T19 an hour before it.

    A. At T0, five absent of the 16 rows open at the window's start (limit 4): held.
    B. At T0 + 1 min, three absent: closed by a close stamped T0 + 10 min (the clock).
    C. At T0 + 24 h 5 min those closes are still in the window: 3 + 3 absent of the 20
       rows open at its start (limit 5): held.
    """
    import sibyl.positions.reconcilers.base as base
    from sibyl.positions.reconcilers.public import PublicReconciler

    for i in range(20):
        _row(cur, 2000 + i, PUB, f"T{i:02d}",
             created_at=T0 - (timedelta(hours=1) if i >= 16 else timedelta(days=2)))  # fmt: skip
    monkeypatch.setattr(base, "_clock", lambda: T0 + timedelta(minutes=10), raising=False)
    led = _ledger()
    rec = PublicReconciler(client=object(), ledger=led)  # type: ignore[arg-type]
    rec.absent_policy = AbsentPolicy(write=True, close=True)

    def run(ts: datetime, absent: set[int]) -> tuple[set[str], dict[str, Any]]:
        res = rec._start_result()
        seen = {(f"T{i:02d}", "BUY") for i in range(20) if i not in absent}
        before = led.snapshot(account=PUB)
        rec._reconcile_absent(led, res, account=PUB, seen=seen, ts=ts, before=before)
        assert res.errors == []
        return {e["action"] for e in res.absent}, res.absent_accounts[PUB]

    actions, j = run(T0, {11, 12, 13, 14, 15})
    assert (actions, j["open_rows"], j["bulk_limit"]) == ({"held_bulk"}, 20, 4)
    actions, j = run(T0 + timedelta(minutes=1), {13, 14, 15})
    assert (actions, j["bulk_limit"]) == ({"closed"}, 4)
    closed_at = led.absent_close_times(account=PUB)
    assert [datetime.fromisoformat(t) for t in closed_at] == [T0 + timedelta(minutes=10)] * 3
    actions, j = run(T0 + BULK_WINDOW + timedelta(minutes=5), {10, 11, 12})
    assert (actions, j["open_rows"], j["closed_in_window"], j["bulk_limit"]) == (
        {"held_bulk"}, 17, 3, 5,
    )  # fmt: skip
