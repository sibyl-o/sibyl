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
    append_event,
    idempotency_key,
    list_quarantine_batches,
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


# ── schema parity: the guard that actually catches a source ALTER ────────────
#
# An earlier comment in `reseed_events` claimed the explicit column list makes a
# future `ALTER TABLE paper_ledger_events ADD COLUMN` fail loudly. It does the
# OPPOSITE: explicit lists on both sides are stable under a source ALTER, nothing
# errors, and the new column is silently absent from every future quarantine —
# precisely the field an autopsy would want. A review leg caught the inversion.
#
# This is the real guard. It cannot live in a unit test: it compares the two tables
# as the SERVER sees them.

_PROVENANCE_COLUMNS = frozenset({"id", "reseed_batch_id", "reseed_at", "reseed_reason", "orig_seq"})


def _columns(db, table: str) -> set[str]:
    return set(_column_types(db, table))


def _column_types(db, table: str) -> dict[str, str]:
    """name -> data_type. Types matter as much as names: a column present in both
    tables under DIFFERENT types passes a name-only check and then truncates or
    errors at copy time (`ALTER COLUMN quantity TYPE bigint` on the source is the
    concrete input two review legs named)."""
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,),
        )
        return {r[0]: r[1] for r in cur.fetchall()}


def test_the_quarantine_can_hold_every_ledger_column(sibyl_db):
    """Every `paper_ledger_events` column must exist in the quarantine table.

    Add a column to the ledger without adding it here and this fails — which is the
    loud failure the explicit column list does NOT give you. `seq` is exempt: it is
    the source's identity column and is preserved as `orig_seq` instead.
    """
    source = _columns(sibyl_db, "paper_ledger_events") - {"seq"}
    quarantine = _columns(sibyl_db, "paper_ledger_reseed_quarantine")
    missing = source - quarantine
    assert not missing, (
        f"paper_ledger_events has column(s) the quarantine cannot store: {sorted(missing)}. "
        "A reseed would silently drop them from the preserved rows. Add them to "
        "migration 062's table AND to the INSERT…SELECT in reseed_events."
    )


def test_the_quarantine_has_no_columns_beyond_source_plus_provenance(sibyl_db):
    """The other direction: a stray column here means the two drifted and the
    INSERT…SELECT is no longer copying a full row."""
    source = _columns(sibyl_db, "paper_ledger_events") - {"seq"}
    quarantine = _columns(sibyl_db, "paper_ledger_reseed_quarantine")
    unexpected = quarantine - source - _PROVENANCE_COLUMNS
    assert not unexpected, (
        f"quarantine has column(s) that are neither a ledger column nor declared "
        f"provenance: {sorted(unexpected)}"
    )


def test_the_INSERT_actually_copies_every_source_column(sibyl_db, book):
    """Parity of SCHEMA is not parity of the COPY. This asserts the statement in
    `reseed_events` names every source column — the schema could match perfectly
    while the INSERT…SELECT still omitted one."""
    import inspect

    from sibyl.learning import paper_ledger

    src = inspect.getsource(paper_ledger.reseed_events)
    body = src[src.index("INSERT INTO paper_ledger_reseed_quarantine") :]
    body = body[: body.index("FROM paper_ledger_events")]
    for col in _columns(sibyl_db, "paper_ledger_events") - {"seq"}:
        assert col in body, (
            f"reseed_events' quarantine INSERT never names {col!r}, so it is dropped "
            "from every preserved row even though the column exists in both tables"
        )


# ── restore: preservation with no way back is an archive nobody uses ─────────


def test_a_quarantined_batch_can_be_restored(sibyl_db, book):
    from sibyl.learning.paper_ledger import list_quarantine_batches, restore_quarantined_batch

    reseed_events(book, [_fill(book, "KX-R1", 5, 55)], reason="boot_drift", db=sibyl_db)
    reseed_events(book, [_fill(book, "KX-R2", 6, 66)], reason="boot_drift", db=sibyl_db)

    batches = [b for b in list_quarantine_batches(book, db=sibyl_db) if b["rows_displaced"]]
    assert batches, "no batch with displaced rows to restore"
    live_before = {e.contract_id for e in load_events(book, db=sibyl_db)}
    assert "KX-R1" not in live_before, "fixture wrong: KX-R1 should have been displaced"

    n = restore_quarantined_batch(batches[0]["batch_id"], db=sibyl_db)
    assert n >= 1
    assert "KX-R1" in {e.contract_id for e in load_events(book, db=sibyl_db)}


def test_restore_skips_marker_rows(sibyl_db, book):
    """A zero-row reseed's marker is bookkeeping, not a money event; restoring it
    would inject a fabricated row into the ledger."""
    from sibyl.learning.paper_ledger import list_quarantine_batches, restore_quarantined_batch

    reseed_events(book, [_fill(book, "KX-R5", 9, 99)], reason="boot_drift", db=sibyl_db)
    marker_batch = next(
        b for b in list_quarantine_batches(book, db=sibyl_db) if b["rows_displaced"] == 0
    )
    assert restore_quarantined_batch(marker_batch["batch_id"], db=sibyl_db) == 0
    assert all(e.contract_id != "__reseed_marker__" for e in load_events(book, db=sibyl_db))


def test_a_restore_makes_the_FOLD_reproduce_the_restored_history(sibyl_db, book):
    """THE property. Rows coming back is worthless if the fold then double-counts.

    Found by probing before trusting the design: the first version of
    `restore_quarantined_batch` was ADDITIVE, relying on
    ON CONFLICT (domain, account, idempotency_key) DO NOTHING. But a reseed replaces
    real fills with SYNTHETIC ones (`seed_events_from_tracker` mints a fresh
    timestamp per open lot), so the keys never collide and the restored real fill
    opened the same lot a second time:

        truth 99400c -> after reseed 99400c -> after additive restore 98800c

    Restore is now replace-with-preservation, the same shape as the reseed it
    inverts. This asserts the money, not the row count.
    """
    from sibyl.learning.paper_ledger import (
        append_event,
        fold_to_tracker,
        list_quarantine_batches,
        restore_quarantined_batch,
        seed_events_from_tracker,
    )
    from sibyl.markets.base import Side
    from sibyl.monitoring.pnl_tracker import PnLTracker

    initial = 100_000
    truth = PnLTracker(initial_equity_cents=initial)
    truth.record_fill("KXBTC", Side.YES, 60, 10)
    append_event(_fill(book, "KXBTC", 10, 60), db=sibyl_db)
    assert fold_to_tracker(load_events(book, db=sibyl_db), initial)._cash_cents == (
        truth._cash_cents
    ), "fixture wrong: the live log does not reproduce the truth before the reseed"

    reseed_events(
        book,
        seed_events_from_tracker(
            book, truth, datetime.now(UTC), log=load_events(book, db=sibyl_db)
        ),
        reason="boot_drift",
        db=sibyl_db,
    )
    batch = next(b for b in list_quarantine_batches(book, db=sibyl_db) if b["rows_displaced"])
    restore_quarantined_batch(batch["batch_id"], db=sibyl_db)

    folded = fold_to_tracker(load_events(book, db=sibyl_db), initial)
    assert folded._cash_cents == truth._cash_cents, (
        f"restore double-counted: fold cash {folded._cash_cents} vs truth "
        f"{truth._cash_cents}. The synthetic seed events and the restored real "
        "events both opened the position."
    )
    assert folded.realized_pnl_cents == truth.realized_pnl_cents


def test_a_restore_PRESERVES_what_it_displaces(sibyl_db, book):
    """Undoing a reseed must not itself be destructive, or the operator has one
    irreversible move and no way back from a wrong batch id."""
    from sibyl.learning.paper_ledger import list_quarantine_batches, restore_quarantined_batch

    reseed_events(book, [_fill(book, "KX-S1", 1, 11)], reason="boot_drift", db=sibyl_db)
    reseed_events(book, [_fill(book, "KX-S2", 2, 22)], reason="boot_drift", db=sibyl_db)
    batch = next(b for b in list_quarantine_batches(book, db=sibyl_db) if b["rows_displaced"])

    restore_quarantined_batch(batch["batch_id"], db=sibyl_db)

    reasons = {b["reason"] for b in list_quarantine_batches(book, db=sibyl_db)}
    assert "restore_supersede" in reasons, (
        "the restore deleted the live log without preserving it — the revert is "
        f"not itself revertible. reasons seen: {sorted(reasons)}"
    )


def test_a_restore_preserves_ORDER_so_the_fold_replays_correctly(sibyl_db, book):
    """`fold_to_tracker` replays in `seq ASC`, and restored rows get FRESH seqs. A
    fill that folded before its settlement must still do so, or a settlement lands
    with no open lot to close and both cash and realized diverge."""
    from sibyl.learning.paper_ledger import list_quarantine_batches, restore_quarantined_batch

    for cid, qty, px in (("KX-O1", 1, 10), ("KX-O2", 2, 20), ("KX-O3", 3, 30)):
        append_event(_fill(book, cid, qty, px), db=sibyl_db)
    ordered_before = [e.contract_id for e in load_events(book, db=sibyl_db)]

    reseed_events(book, [_fill(book, "KX-NEW", 9, 90)], reason="boot_drift", db=sibyl_db)
    batch = next(b for b in list_quarantine_batches(book, db=sibyl_db) if b["rows_displaced"])
    restore_quarantined_batch(batch["batch_id"], db=sibyl_db)

    assert [e.contract_id for e in load_events(book, db=sibyl_db)] == ordered_before, (
        "restored rows came back in a different order than they were written"
    )


def test_shared_columns_have_the_SAME_TYPE_in_both_tables(sibyl_db):
    """Name parity is not enough. `ALTER TABLE paper_ledger_events ALTER COLUMN
    quantity TYPE bigint` leaves every name-based check green while the quarantine
    silently narrows the value on copy — or errors at reseed time, which is the
    destructive moment. Two review legs named this exact input."""
    source = _column_types(sibyl_db, "paper_ledger_events")
    quarantine = _column_types(sibyl_db, "paper_ledger_reseed_quarantine")
    mismatched = {
        col: (source[col], quarantine[col])
        for col in set(source) & set(quarantine)
        if col != "seq" and source[col] != quarantine[col]
    }
    assert not mismatched, (
        "column(s) share a name but not a type between the ledger and its "
        f"quarantine: {mismatched}. A reseed would narrow or reject these values at "
        "exactly the moment the original rows are being destroyed."
    )


def _adjustment(book: str, key: str, *, contract: str = "C", price: int = 0, realized=None):
    return LedgerEvent(
        domain=book,
        event_type="adjustment",
        contract_id=contract,
        side="",
        quantity=0,
        price_cents=price,
        occurred_at=datetime.now(UTC),
        idempotency_key=key,
        realized_pnl_cents=realized,
    )


def test_the_in_flight_read_RUNS_against_postgres_and_never_uses_like(sibyl_db, book):
    """#2358 round 4: the boot check's targeted read. The decoy differs from the suffix
    only where the suffix has an underscore, the one character LIKE treats as a wildcard."""
    from sibyl.learning.paper_ledger import BANKROLL_CONTRACT_ID, checkpoint_keyed_keys

    restated = f"{book}:s1:venue_restatement"
    deposit = f"{book}:bankroll_reseed:restate-2358"
    for ev in (
        _adjustment(book, restated, realized=-1_000),
        _adjustment(book, deposit, contract=BANKROLL_CONTRACT_ID, price=-100),
        _adjustment(book, f"{book}:s2:venueXrestatement", realized=-5),  # the LIKE decoy
        _adjustment(book, f"{book}:operator", realized=-7),
        _fill(book, "C", 1, 40),
    ):
        append_event(ev, db=sibyl_db)
    assert checkpoint_keyed_keys(book, db=sibyl_db) == {restated, deposit}


def test_reseed_events_refuses_to_drop_a_bankroll_row_in_postgres(sibyl_db, book):
    """#2358 round 4: the primitive's guard runs inside the real transaction and moves
    nothing when it refuses."""
    from sibyl.learning.paper_ledger import BANKROLL_CONTRACT_ID

    deposit = _adjustment(
        book, f"{book}:bankroll_reseed:restate-2358", contract=BANKROLL_CONTRACT_ID, price=-100
    )
    append_event(deposit, db=sibyl_db)
    append_event(_fill(book, "C", 1, 40), db=sibyl_db)
    before = load_events(book, db=sibyl_db)
    with pytest.raises(RuntimeError, match="would drop bankroll re-seed row"):
        reseed_events(book, [_fill(book, "D", 2, 30)], reason="boot_drift", db=sibyl_db)
    assert load_events(book, db=sibyl_db) == before
    assert list_quarantine_batches(book, db=sibyl_db) == []
    reseed_events(book, [_fill(book, "D", 2, 30), deposit], reason="boot_drift", db=sibyl_db)
    keys = {e.idempotency_key for e in load_events(book, db=sibyl_db)}
    assert deposit.idempotency_key in keys
