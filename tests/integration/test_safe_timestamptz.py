"""``safe_timestamptz`` (migration 066) against a real Postgres.

The unit tests can only pin the SQL TEXT the claim query emits. The property
that matters is a database property: Postgres' own timestamp parser decides,
and everything it rejects becomes NULL instead of raising. A regex on the
date prefix cannot decide that — ``2024-02-30`` is a perfectly well-shaped
date string that does not name a day — and the cast sits inside the
``WHERE`` of a ``SELECT … FOR UPDATE SKIP LOCKED``, so one raise halts every
claim on the fleet rather than skipping one row.

Skips when the migration has not been applied to the test database.
"""

from __future__ import annotations

import pytest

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
                pytest.skip("migration 066 not applied to this database")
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
            FROM unnest(ARRAY['2026-09-10T13:00:00+00:00',
                              '2024-02-30T00:00:00+00:00',
                              'garbage']) AS v
        ) s
        WHERE s.acked >= now() - (14 * interval '1 day')
        """
    )
    (n,) = cursor.fetchone()
    assert n == 1  # only the real stamp is inside the window; nothing raised
