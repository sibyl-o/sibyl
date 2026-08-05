"""Real Postgres, because a fake DB cannot fail the way this code failed.

THE REASON THIS FILE EXISTS. The recurrence breaker's window clause was written
``make_interval(hours => %s)`` with a Python float. ``make_interval``'s ``hours``
parameter is ``int4``, psycopg binds a float as ``float8``, and float8->int4 is an
assignment cast rather than an implicit one — so function resolution fails outright
with ``42883: function make_interval(hours => double precision) does not exist``.

That exception landed in ``reseed_count_for_book``'s fail-soft handler, which
returns 0, which PERMITS the heal. The breaker was dead on arrival in production
while the whole unit suite passed — because the unit fakes intercept SQL by string
prefix and never send it to a server. Five review legs found it independently; no
test could have.

The general lesson, and the reason these are integration tests rather than more
unit tests: a double that is taught the shape of a query can only ever confirm the
shape you taught it. SQL that must PARSE, TYPE-CHECK, and RESOLVE against a real
server needs a real server.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from sibyl.db import SibylDatabase, SibylDatabaseConfig
from sibyl.learning.paper_ledger import (
    LedgerEvent,
    idempotency_key,
    load_events,
    reseed_count_for_book,
    reseed_events,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def sibyl_db() -> SibylDatabase:
    """Session-scoped pool; skips when devdb01 or migration 062 is unavailable."""
    cfg = SibylDatabaseConfig.from_env()
    db = SibylDatabase(cfg)
    try:
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            if (cur.fetchone() or [None])[0] != 1:
                pytest.skip("devdb01 returned unexpected result")
            cur.execute("SELECT to_regclass('public.paper_ledger_reseed_quarantine')")
            if (cur.fetchone() or [None])[0] is None:
                pytest.skip("migration 062 not applied on this database")
    except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
        pytest.skip(f"devdb01 not available: {exc}")
    return db


@pytest.fixture
def book(sibyl_db) -> str:
    """A unique book id per test, cleaned up afterwards so runs cannot collide."""
    name = f"__itest_{uuid.uuid4().hex[:10]}"
    yield name
    with sibyl_db.transaction() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM paper_ledger_events WHERE domain = %s", (name,))
        cur.execute("DELETE FROM paper_ledger_reseed_quarantine WHERE domain = %s", (name,))


def _fill(book: str, cid: str, qty: int, price: int) -> LedgerEvent:
    ts = datetime.now(UTC)
    return LedgerEvent(
        domain=book,
        event_type="fill",
        contract_id=cid,
        side="yes",
        quantity=qty,
        price_cents=price,
        occurred_at=ts,
        idempotency_key=idempotency_key("fill", cid, ts, f"{qty}@{price}"),
    )


def test_the_window_clause_actually_RUNS_against_postgres(sibyl_db, book):
    """THE regression. A float window must not blow up the query.

    Asserted by calling with the production window value and a float, then checking
    the count is CORRECT rather than merely non-crashing: the fail-soft handler
    returns 0 on error, so "did not raise" and "returned 0" are indistinguishable
    from the outside. Seeding one reseed first makes the right answer 1, so a
    swallowed SQL error shows up as 0 and fails.
    """
    reseed_events(book, [_fill(book, "KX-A", 1, 50)], reason="boot_drift", db=sibyl_db)

    n = reseed_count_for_book(book, since_hours=168.0, db=sibyl_db)
    assert n == 1, (
        "expected 1 prior reseed; 0 means the windowed query raised and the "
        "fail-soft handler swallowed it — which is exactly how the breaker was "
        "dead on arrival while every unit test passed"
    )
    assert reseed_count_for_book(book, since_hours=None, db=sibyl_db) == 1
    # An int must work too — the signature accepts float | None and callers vary.
    assert reseed_count_for_book(book, since_hours=168, db=sibyl_db) == 1


def test_a_reseed_that_displaced_NOTHING_still_counts(sibyl_db, book):
    """The empty log is the COMMON restore-gap trigger, not an edge case.

    With no marker row the INSERT…SELECT writes nothing, no batch id is persisted,
    and the breaker never arms for precisely the books that trigger it most.
    """
    assert load_events(book, db=sibyl_db) == []
    reseed_events(book, [_fill(book, "KX-B", 2, 40)], reason="boot_drift", db=sibyl_db)
    assert reseed_count_for_book(book, since_hours=168.0, db=sibyl_db) == 1


def test_an_OPERATOR_reseed_does_not_arm_the_breaker(sibyl_db, book):
    """An operator repairing a book after fixing its emitter must not consume the
    book's one automatic heal — otherwise the fix itself blocks the recovery."""
    reseed_events(book, [_fill(book, "KX-C", 1, 10)], reason="operator_reseed", db=sibyl_db)
    assert reseed_count_for_book(book, since_hours=168.0, db=sibyl_db) == 0, (
        "an operator reseed counted as a prior automatic heal"
    )
    reseed_events(book, [_fill(book, "KX-C", 1, 10)], reason="boot_drift", db=sibyl_db)
    assert reseed_count_for_book(book, since_hours=168.0, db=sibyl_db) == 1


def test_every_displaced_row_is_preserved_verbatim(sibyl_db, book):
    """Preserve-don't-delete, against the real schema — including `orig_seq`, which
    is what makes the original log order reconstructable."""
    first = _fill(book, "KX-D", 3, 30)
    reseed_events(book, [first], reason="boot_drift", db=sibyl_db)
    live_before = load_events(book, db=sibyl_db)
    assert len(live_before) == 1

    reseed_events(book, [_fill(book, "KX-E", 4, 20)], reason="boot_drift", db=sibyl_db)

    with sibyl_db.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT contract_id, quantity, price_cents, orig_seq FROM "
            "paper_ledger_reseed_quarantine WHERE domain = %s AND orig_seq IS NOT NULL "
            "ORDER BY id",
            (book,),
        )
        preserved = cur.fetchall()
    assert [r[0] for r in preserved] == ["KX-D"], preserved
    assert preserved[0][1] == 3 and preserved[0][2] == 30
    assert preserved[0][3] is not None, "orig_seq was not preserved"
