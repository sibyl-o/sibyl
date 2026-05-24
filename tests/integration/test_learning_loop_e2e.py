"""End-to-end test for the learning flywheel substrate (migration 023).

The flywheel claim is:

    anomaly → lesson (kind='anomaly')
            → HYPOTHESIS ticket (caused_by_lesson_id = lesson.id)
            → [tournament evaluates challenger spawned from the ticket]
            → auto_promotion lesson (caused_by_ticket_id = ticket.id)

Until 2026-05-24 the pieces existed but the two FK edges did not — the
"did Sibyl get smarter on the thing it said it would study" question
was unanswerable without log-grovelling. Migration 023 (caused_by_FKs)
+ writer wiring closes that gap. This test exercises the closed loop
end-to-end against a real PG and asserts the joins return the expected
chain.

Driven by AnomalyToTicketSubscriber.handle('drift_detected', …) which
is the cheapest path that exercises the full write surface (drift_route
emits HYPOTHESIS+severity=high when psi > 0.3). No SettlementBus or
tournament walk-forward involved — those are tested elsewhere; this
test owns the FK closure invariant only.

Requires devdb01 PostgreSQL at localhost:5544 with migrations through
023 applied. Module-scoped fixture skips cleanly otherwise.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.db import SibylDatabase, SibylDatabaseConfig


@pytest.fixture(scope="module")
def sibyl_db() -> SibylDatabase:
    cfg = SibylDatabaseConfig.from_env()
    db = SibylDatabase(cfg)
    try:
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            row = cur.fetchone()
        if row is None or row[0] != 1:
            pytest.skip("devdb01 returned unexpected result")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"devdb01 not available: {exc}")

    # Migration 023 must be present for the FK columns we test against.
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT column_name FROM information_schema.columns
             WHERE table_name='research_queue'
               AND column_name='caused_by_lesson_id'
            """
        )
        if cur.fetchone() is None:
            pytest.skip("migration 023 not applied — run 'sibyl db migrate'")
        cur.execute(
            """
            SELECT column_name FROM information_schema.columns
             WHERE table_name='lessons' AND column_name='caused_by_ticket_id'
            """
        )
        if cur.fetchone() is None:
            pytest.skip("migration 023 not applied — run 'sibyl db migrate'")
    yield db
    db.close()


@pytest.fixture
def cleanup(sibyl_db: SibylDatabase):
    """Track inserted row ids for teardown — never delete rows we didn't
    write. Concurrent xdist workers must not step on each other.
    """
    state: dict[str, list[int]] = {"lessons": [], "tickets": []}
    yield state
    with sibyl_db.transaction() as conn, conn.cursor() as cur:
        if state["tickets"]:
            cur.execute(
                "DELETE FROM research_queue WHERE ticket_id = ANY(%s)",
                (state["tickets"],),
            )
        if state["lessons"]:
            cur.execute(
                "DELETE FROM lessons WHERE id = ANY(%s)",
                (state["lessons"],),
            )


def test_learning_loop_closes_end_to_end(
    sibyl_db: SibylDatabase, cleanup: dict[str, list[int]]
) -> None:
    """The minimum viable e2e: a single drift anomaly produces the
    lesson→ticket chain, and a downstream tournament writes the closing
    lesson with the symmetric caused_by_ticket_id FK.

    What this asserts (and what migration 023 protects):

      1. Anomaly subscriber writes one ``lessons`` row (kind='anomaly')
         and one ``research_queue`` row (kind='HYPOTHESIS') with
         ``caused_by_lesson_id`` set to the lesson's id.

      2. A simulated tournament auto-promotion writes a lesson
         (kind='auto_promotion') with ``caused_by_ticket_id`` set to
         the ticket's id.

      3. The two FKs round-trip: query the chain via JOIN and confirm
         (anomaly_lesson) ← caused_by_lesson_id ← ticket ← caused_by_ticket_id ← promotion_lesson.

    This is the load-bearing invariant for ADR-005's "Sibyl gets smarter
    over time" claim — without these FKs, the flywheel was unfalsifiable.
    """
    from sibyl.learning.anomaly_to_ticket import AnomalyToTicketSubscriber
    from sibyl.learning.lessons import LessonsStore
    from sibyl.research.queue import ResearchQueue

    test_marker = f"e2e_learning_loop_{id(cleanup)}"

    # Disable PG dedup store so the same test running twice (or against
    # a polluted DB) doesn't suppress the enqueue. The dedup_key we use
    # below includes the unique id() so collisions across runs are
    # unlikely, but the dedup store would catch the same key from a
    # previous failed run.
    sub = AnomalyToTicketSubscriber(
        queue=ResearchQueue(),
        daily_cap=10_000,
        dedup_store=_NoOpDedup(),
    )

    # PSI well above DRIFT_PSI_THRESHOLD (0.3) — drift_route → HYPOTHESIS,
    # severity=high. The dedup_key encodes domain+feature+UTC date so we
    # uniqueify via the test_marker in the feature name.
    payload = {
        "domain": "equities",
        "feature": f"test_feature_{test_marker}",
        "psi": 0.85,
        "model": "equities_v7",
    }
    ticket_id = sub.handle("drift_detected", payload)
    assert ticket_id is not None, "drift_detected with psi=0.85 must enqueue"
    cleanup["tickets"].append(ticket_id)

    # --- Invariant 1: ticket carries caused_by_lesson_id, lesson exists ---
    with sibyl_db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT caused_by_lesson_id
              FROM research_queue WHERE ticket_id=%s
            """,
            (ticket_id,),
        )
        (caused_by_lesson_id,) = cur.fetchone()
    assert caused_by_lesson_id is not None, (
        "ticket must carry caused_by_lesson_id after anomaly subscriber writes "
        "the lesson first (PR #23 wiring)"
    )
    cleanup["lessons"].append(caused_by_lesson_id)

    # Confirm the lesson exists and is shaped correctly.
    store = LessonsStore()
    anomaly_lesson = store.get(caused_by_lesson_id)
    assert anomaly_lesson is not None
    assert anomaly_lesson.kind == "anomaly"
    assert anomaly_lesson.source == "auto:anomaly_subscriber"
    assert anomaly_lesson.domain == "equities"

    # --- Invariant 2: tournament writes closing lesson with the FK back ---
    promotion_lesson_id = store.write(
        source="auto:tournament",
        kind="auto_promotion",
        summary=f"closed ticket {ticket_id} (test {test_marker})",
        detail={"closed_ticket": ticket_id, "test_marker": test_marker},
        domain="equities",
        caused_by_ticket_id=ticket_id,
    )
    cleanup["lessons"].append(promotion_lesson_id)

    promotion_lesson = store.get(promotion_lesson_id)
    assert promotion_lesson is not None
    assert promotion_lesson.caused_by_ticket_id == ticket_id

    # --- Invariant 3: full chain queryable in one JOIN ---
    with sibyl_db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                anomaly_lesson.id        AS anomaly_lesson_id,
                anomaly_lesson.kind      AS anomaly_kind,
                t.ticket_id              AS ticket_id,
                t.kind                   AS ticket_kind,
                promo_lesson.id          AS promo_lesson_id,
                promo_lesson.kind        AS promo_kind
              FROM research_queue t
              JOIN lessons anomaly_lesson
                ON anomaly_lesson.id = t.caused_by_lesson_id
              JOIN lessons promo_lesson
                ON promo_lesson.caused_by_ticket_id = t.ticket_id
             WHERE t.ticket_id = %s
            """,
            (ticket_id,),
        )
        row = cur.fetchone()
    assert row is not None, (
        "full chain (anomaly_lesson ← ticket ← promo_lesson) must be queryable "
        "via the two new FKs — this is the load-bearing query the dashboard "
        "uses to render 'did we get smarter on X?'"
    )
    assert row[0] == caused_by_lesson_id
    assert row[1] == "anomaly"
    assert row[2] == ticket_id
    assert row[3] == "HYPOTHESIS"
    assert row[4] == promotion_lesson_id
    assert row[5] == "auto_promotion"


def test_caused_by_fks_on_delete_set_null(
    sibyl_db: SibylDatabase, cleanup: dict[str, list[int]]
) -> None:
    """Migration 023 declares both FKs as ON DELETE SET NULL — deleting
    a parent must NOT cascade-delete the child, only blank the FK.

    Without this, GC'ing an old anomaly lesson would silently delete
    every ticket spawned from it (and every closing lesson on those
    tickets in turn). The historical chain would lose entire branches.
    """
    from sibyl.learning.lessons import LessonsStore
    from sibyl.research.queue import ResearchQueue

    store = LessonsStore()
    queue = ResearchQueue()

    seed_id = store.write(
        source="auto:test",
        kind="manual",
        summary="seed for cascade test",
        detail={"test": True},
    )
    cleanup["lessons"].append(seed_id)

    ticket_id = queue.enqueue(
        "HYPOTHESIS",
        {"origin": "test", "domain": "test"},
        caused_by_lesson_id=seed_id,
    )
    cleanup["tickets"].append(ticket_id)

    # Delete the parent lesson — the ticket should survive, with its FK
    # blanked.
    with sibyl_db.transaction() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM lessons WHERE id=%s", (seed_id,))
    # Lesson is gone — drop it from cleanup so teardown doesn't fail.
    cleanup["lessons"].remove(seed_id)

    with sibyl_db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT caused_by_lesson_id FROM research_queue WHERE ticket_id=%s",
            (ticket_id,),
        )
        row = cur.fetchone()
    assert row is not None, "ticket must survive parent lesson deletion"
    assert row[0] is None, "FK must be SET NULL, not CASCADE"


class _NoOpDedup:
    """Test double for PgDedupStore — never suppresses, never records."""

    def is_recently_seen(self, *args: Any, **kwargs: Any) -> bool:
        return False

    def record(self, *args: Any, **kwargs: Any) -> None:
        return None

    def count_in_window(self, *args: Any, **kwargs: Any) -> int | None:
        return 0
