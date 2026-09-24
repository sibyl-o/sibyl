"""The dispatch claim path's SQL (migration 067) against a real Postgres.

The unit tests can only pin the SQL TEXT the claim query emits. What matters
is what Postgres DOES with it, and there are two such properties here.

**``safe_timestamptz``.** Postgres' own timestamp parser decides, and
everything it rejects becomes NULL instead of raising. A regex on the date
prefix cannot decide that — ``2024-02-30`` is a perfectly well-shaped date
string that does not name a day — and the cast sits inside the ``WHERE`` of a
``SELECT … FOR UPDATE SKIP LOCKED``, so one raise halts every claim on the
fleet rather than skipping one row.

**The skipped-row aggregate** (panel round 2, O1). ``_log_skipped`` composes
a ``CASE`` mirroring :func:`sibyl.dispatch.queue.skip_reason`, an
``ARRAY_AGG(...)[1:5]`` slice, and — in the SHIPPED PAUSED state — an EMPTY
class array, which is the one input a mock cannot vet: ``= ANY('{}')`` is
where Postgres would say *"cannot determine type of empty array"* if psycopg
did not type the parameter. The whole thing was executed by hand during the
round-2 adjudication and was correct; nothing in CI would have caught a
later slip, so it is executed here instead. These cases INSERT into
``dispatch_tasks`` and never commit — ``get_db().get_connection()`` rolls
back on exit.

Skips when the migration has not been applied to the test database.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.dispatch.queue import _ACKED_AT_SQL, _SKIP_SAMPLE_LIMIT, _skip_reason_sql, skip_reason


def _recent_ack() -> str:
    """An acknowledgement one day old, relative to NOW.

    These tests ran against a fixed `2026-09-10` stamp and a 14-day staleness
    window, so they began failing on 2026-09-24 — on every PR at once, as three
    red integration tests no PR had touched. A "fresh" ack must be fresh when the
    test runs, not when it was written.
    """
    return (datetime.now(UTC) - timedelta(days=1)).isoformat()


# The regression cases from the PR #2173 panel (R5). The first two pass a
# ``^\d{4}-\d{2}-\d{2}`` prefix regex and still raise on the cast.
REJECTED = [
    "2026-99-99T99:99:99+00:00",
    "2024-02-30T00:00:00+00:00",
    "garbage",
    "",
    "   ",
    "2026-09-10T13:00:00+25:00",
]


@pytest.fixture(scope="module")
def cursor():
    try:
        from sibyl.db import get_db

        db = get_db()
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regprocedure('safe_timestamptz(text)')")
            (found,) = cur.fetchone()
            if not found:
                pytest.skip("migration 067 not applied to this database")
            yield cur
    except pytest.skip.Exception:
        raise
    except Exception as exc:  # noqa: BLE001 - no DB substrate here
        pytest.skip(f"postgres not available: {exc}")


@pytest.mark.parametrize("value", REJECTED)
def test_unparseable_stamps_become_null_instead_of_raising(cursor, value: str) -> None:
    cursor.execute("SELECT safe_timestamptz(%s) IS NULL", (value,))
    (is_null,) = cursor.fetchone()
    assert is_null is True, f"{value!r} should not parse"


def test_a_real_stamp_still_parses(cursor) -> None:
    cursor.execute("SELECT safe_timestamptz('2026-09-10T13:00:00+00:00')")
    (parsed,) = cursor.fetchone()
    assert parsed is not None and parsed.year == 2026 and parsed.month == 9


def test_null_input_is_null_output(cursor) -> None:
    """STRICT: the COALESCE fallback to created_at handles a missing key."""
    cursor.execute("SELECT safe_timestamptz(NULL) IS NULL")
    assert cursor.fetchone()[0] is True


def test_the_whole_claim_predicate_survives_a_poisoned_row(cursor) -> None:
    """The shape that actually broke: ONE bad row in the queued set must not
    make the claim's WHERE raise for the others."""
    cursor.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT COALESCE(safe_timestamptz(v), '2000-01-01Z'::timestamptz) AS acked
            FROM unnest(ARRAY[%s,
                              '2024-02-30T00:00:00+00:00',
                              'garbage']) AS v
        ) s
        WHERE s.acked >= now() - (14 * interval '1 day')
        """,
        (_recent_ack(),),
    )
    (n,) = cursor.fetchone()
    assert n == 1  # only the real stamp is inside the window; nothing raised


# ---------------------------------------------------------------------------
# The skipped-row aggregate (panel round 2, O1)
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded(cursor):
    """Four queued rows spanning every skip reason, rolled back afterwards.

    ``created_at`` is set explicitly and increasing, because the ordering of
    the id sample (the OLDEST five) is part of the contract under test.
    """
    fresh = _recent_ack()
    rows = [
        # (payload, created_at, acked_at)
        ({"class": "docs", "acked_at": fresh}, "2026-01-01"),  # claimable
        ({"class": "ops", "acked_at": fresh}, "2026-01-02"),  # wrong class
        ({"acked_at": fresh}, "2026-01-03"),  # unclassified
        ({"class": "docs", "acked_at": "2020-01-01T00:00:00+00:00"}, "2026-01-04"),  # stale
        ({"class": "docs", "acked_at": "not a timestamp at all"}, "2026-01-05"),  # unparseable
    ]
    ids = []
    for payload, created in rows:
        cursor.execute(
            "INSERT INTO dispatch_tasks (parent_session, subtask_brief, payload, created_at) "
            "VALUES (%s, %s, %s::jsonb, %s::timestamptz) RETURNING dispatch_id",
            ("test:o1", "brief", json.dumps(payload), created),
        )
        ids.append(int(cursor.fetchone()[0]))
    yield ids
    # No commit anywhere; `get_connection` rolls back on exit. Delete anyway
    # so a later case in this module cannot see these rows.
    cursor.execute("DELETE FROM dispatch_tasks WHERE parent_session = 'test:o1'")


def _aggregate(cursor, classes, max_age_days, only_ids):
    """Run the EXACT SQL `_log_skipped` composes, scoped to `only_ids`."""
    stale_sql = (
        f"{_ACKED_AT_SQL} < now() - (%s * interval '1 day')"
        if max_age_days is not None
        else "FALSE"
    )
    reason_sql = _skip_reason_sql(classes, stale_sql)
    params: list = []
    if classes is not None:
        params.append(sorted(classes))
    if max_age_days is not None:
        params.append(max_age_days)
    cursor.execute(
        "SELECT reason, COUNT(*), "
        "(ARRAY_AGG(dispatch_id ORDER BY created_at ASC, dispatch_id ASC))"
        f"[1:{_SKIP_SAMPLE_LIMIT}], "
        "(ARRAY_AGG(COALESCE(task_class, '') ORDER BY created_at ASC, dispatch_id ASC))"
        f"[1:{_SKIP_SAMPLE_LIMIT}] "
        "FROM (SELECT dispatch_id, created_at, payload->>'class' AS task_class, "
        f"{reason_sql} AS reason "
        "FROM dispatch_tasks WHERE status = 'queued' AND dispatch_id = ANY(%s)) s "
        "WHERE reason IS NOT NULL GROUP BY reason ORDER BY reason",
        (*params, only_ids),
    )
    return {r[0]: (int(r[1]), list(r[2]), list(r[3])) for r in cursor.fetchall()}


def test_the_aggregate_classifies_every_reason_on_live_pg(cursor, seeded) -> None:
    """The SQL `CASE` must agree with the Python oracle, class precedence
    included — and the class sample must line up with the id sample."""
    claimable, wrong_class, unclassified, stale, unparseable = seeded
    out = _aggregate(cursor, frozenset({"docs", "tests", "lint"}), 14.0, seeded)

    assert out["class_not_in_pilot:ops"] == (1, [wrong_class], ["ops"])
    assert out["unclassified"] == (1, [unclassified], [""])
    # An unparseable `acked_at` reads as NEVER acknowledged, so it is stale —
    # it does not raise, and it is not claimed early.
    assert out["stale_needs_ack"] == (2, [stale, unparseable], ["docs", "docs"])
    assert claimable not in [i for _c, ids, _cl in out.values() for i in ids]

    # Every reason the SQL produced is the one the Python oracle produces.
    assert skip_reason("ops", stale=False, classes=frozenset({"docs"})) == "class_not_in_pilot:ops"
    assert skip_reason(None, stale=False, classes=frozenset({"docs"})) == "unclassified"
    assert skip_reason("docs", stale=True, classes=frozenset({"docs"})) == "stale_needs_ack"


def test_the_paused_state_empty_class_array_does_not_raise(cursor, seeded) -> None:
    """The SHIPPED state is `SIBYL_AUTODEV_PILOT_CLASSES=`, i.e.
    `frozenset()`, i.e. `= ANY('{}')`. Postgres refuses an untyped empty
    array — if psycopg did not type the parameter, the pause switch itself
    would break every claim. Executed, not reasoned about."""
    out = _aggregate(cursor, frozenset(), 14.0, seeded)
    # With an empty pilot set, every classified row is out-of-pilot and every
    # unclassified one is unclassified: nothing is claimable, nothing raises.
    assert out["unclassified"][0] == 1
    assert out["class_not_in_pilot:docs"][0] == 3
    assert out["class_not_in_pilot:ops"][0] == 1
    assert sum(count for count, _ids, _cl in out.values()) == len(seeded)


def test_the_age_gate_alone_still_aggregates(cursor, seeded) -> None:
    """`classes=None` (filter OFF) drops the CASE's class arms entirely; the
    stale arm and its parameter must still line up."""
    _claimable, _wrong, _unclassified, stale, unparseable = seeded
    out = _aggregate(cursor, None, 14.0, seeded)
    assert list(out) == ["stale_needs_ack"]
    assert out["stale_needs_ack"][1] == [stale, unparseable]


def test_the_id_sample_is_capped_and_oldest_first(cursor) -> None:
    """`[1:5]` is a slice, not a LIMIT: the COUNT stays exact past the cap,
    and the ids named are the OLDEST (panel round 2, O3)."""
    ids = []
    for n in range(8):
        cursor.execute(
            "INSERT INTO dispatch_tasks (parent_session, subtask_brief, payload, created_at) "
            "VALUES (%s, %s, %s::jsonb, %s::timestamptz) RETURNING dispatch_id",
            ("test:o1", "brief", json.dumps({"class": "ops"}), f"2026-02-{n + 1:02d}"),
        )
        ids.append(int(cursor.fetchone()[0]))
    try:
        out = _aggregate(cursor, frozenset({"docs"}), None, ids)
        count, sample, classes = out["class_not_in_pilot:ops"]
        assert count == 8, "the count is exact past the sample cap"
        assert sample == ids[:_SKIP_SAMPLE_LIMIT], "oldest first, capped at the slice"
        assert classes == ["ops"] * _SKIP_SAMPLE_LIMIT
    finally:
        cursor.execute("DELETE FROM dispatch_tasks WHERE parent_session = 'test:o1'")
