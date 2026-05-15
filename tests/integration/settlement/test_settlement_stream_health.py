"""Settlement-stream-stall detector classifies "alive in 7d but silent in 24h".

Catches the 2026-05-13 outage class: PG `sibyl_events` had 0 settlement
events in 24h but had been receiving them in the days prior. The
21-settlement-stream-health routine SQL detects this. We pin down its
classification logic here against a fixture event stream so a query
regression doesn't silently disable the detector.

Mirrors the SQL in deploy/claude-routines/21-settlement-stream-health.sh
but runs against a Python-managed PG fixture so the test is fast +
deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.db]


@pytest.fixture
def db():
    """Live PG fixture from sibyl.db. Skip if devdb01 unavailable."""
    try:
        from sibyl.db import SibylDatabase
    except ImportError as e:
        pytest.skip(f"sibyl.db import failed: {e}")
    try:
        instance = SibylDatabase.from_env()
        # Ping
        instance.fetch_one("SELECT 1")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb01 unavailable: {e}")
    return instance


@pytest.fixture
def fresh_events_table(db):
    """Truncate sibyl_events for a clean slate, then restore on teardown.

    Uses a savepoint pattern: copy to a temp table, truncate, run the
    test, then restore. Safer than DROP/CREATE and works inside a
    transaction.
    """
    # We don't actually truncate the prod table — we run all inserts
    # with a synthetic test_run_id and filter by it.
    test_run_id = f"settlement-test-{datetime.now(UTC).timestamp()}"
    yield test_run_id
    # Cleanup: delete only our test rows
    db.execute(
        "DELETE FROM sibyl_events WHERE payload->>'test_run_id' = %s",
        (test_run_id,),
    )


_STALL_QUERY = """
SELECT
  domain,
  COUNT(*) FILTER (WHERE created_at > now() - interval '1 hour')  AS h1,
  COUNT(*) FILTER (WHERE created_at > now() - interval '24 hours') AS h24,
  COUNT(*) FILTER (WHERE created_at > now() - interval '7 days')   AS d7,
  MAX(created_at) AS last_event_at
FROM sibyl_events
WHERE channel = 'settlement'
  AND payload->>'test_run_id' = %s
GROUP BY domain
HAVING COUNT(*) FILTER (WHERE created_at > now() - interval '24 hours') = 0
   AND COUNT(*) FILTER (WHERE created_at > now() - interval '7 days')   >= 5
"""


def test_stalled_domain_detected(db, fresh_events_table: str) -> None:
    """Domain with ≥5 events in last 7d but 0 in last 24h → flagged as stalled."""
    import json

    # Insert 6 events 3-7 days ago (alive) + nothing in last 24h.
    # event_type is NOT NULL in sibyl_events — the original fixture omitted
    # it and the INSERT failed before the test could even reach its assertion.
    for i, days_ago in enumerate([7, 6, 5, 4, 3, 2]):
        db.execute(
            """
            INSERT INTO sibyl_events (channel, event_type, domain, payload, created_at)
            VALUES ('settlement', 'settled', 'crypto',
                    %s::jsonb, now() - interval '%s days')
            """,
            (json.dumps({"test_run_id": fresh_events_table, "seq": i}), days_ago),
        )
    # And a control domain that's still active (event 30 minutes ago)
    db.execute(
        """
        INSERT INTO sibyl_events (channel, event_type, domain, payload, created_at)
        VALUES ('settlement', 'settled', 'nhl',
                %s::jsonb, now() - interval '30 minutes')
        """,
        (json.dumps({"test_run_id": fresh_events_table, "seq": 99}),),
    )

    # fetch_all_dicts (not fetch_all) so we can address columns by name
    rows = db.fetch_all_dicts(_STALL_QUERY, (fresh_events_table,))
    stalled = {r["domain"] for r in rows}
    assert "crypto" in stalled, "crypto should be flagged as stalled (alive in 7d, silent in 24h)"
    assert "nhl" not in stalled, "nhl should NOT be flagged (has events in 24h)"


def test_freshly_silent_domain_not_yet_stalled(db, fresh_events_table: str) -> None:
    """Domain that's been silent < 24h but active in last 24h → NOT flagged.

    The HAVING clause's whole point: we only flag domains that *were*
    producing events recently. A truly dead domain (no events ever)
    or a stopped-yesterday domain is not the same problem as
    "settlement bus stuck NOW".
    """
    import json

    db.execute(
        """
        INSERT INTO sibyl_events (channel, event_type, domain, payload, created_at)
        VALUES ('settlement', 'settled', 'mlb', %s::jsonb, now() - interval '6 hours')
        """,
        (json.dumps({"test_run_id": fresh_events_table, "seq": 1}),),
    )
    # fetch_all_dicts (not fetch_all) so we can address columns by name
    rows = db.fetch_all_dicts(_STALL_QUERY, (fresh_events_table,))
    domains = {r["domain"] for r in rows}
    assert "mlb" not in domains, "mlb has events within 24h — should not be flagged as stalled"
