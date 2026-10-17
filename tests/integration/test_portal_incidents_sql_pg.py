"""The incidents route's SQL on a real Postgres (integration; INC round 1, MUST 6).

The unit tests drive the route through a fake cursor, which cannot see SQL syntax, the
store's active-state fragment, the critical-first ordering, the per-severity GROUP BY or the
muted expression. These run the route's own statements on a real server, READ ONLY: against
a CTE that shadows the ``incidents`` table (so no row is written anywhere), and once against
the real table. Deselected by default (``-m integration``); it needs the dev DB's ``DB_*``.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from sibyl.monitoring import portal_routes_incidents as inc

pytestmark = pytest.mark.integration

#: Open rows in every active state and severity, a muted one and one whose mute expired,
#: plus two that must not appear: a resolved critical and a closed warning.
_SHADOW = """WITH incidents(id, event_type, domain, entity, severity, state, first_seen_at,
  last_seen_at, occurrence_count, recovery_pending_since, payload, muted_until) AS (VALUES
 (1, 'paper_daemon_down', NULL, 'acct-1', 'critical', 'open', now() - interval '3 h',
  now() - interval '2 h', 4, NULL::timestamptz,
  '{"message": "daemon down", "details": {"probe": "units"}}'::jsonb, NULL::timestamptz),
 (2, 'unit_liveness', NULL, NULL, 'critical', 'investigating', now() - interval '1 h',
  now() - interval '10 min', 1, now(), '{"message": "liveness"}'::jsonb, NULL),
 (3, 'ledger_drift', 'nfl', NULL, 'warning', 'open', now(), now() - interval '5 min', 2, NULL,
  '{"message": "drift"}'::jsonb, NULL),
 (4, 'doctor_probe', NULL, NULL, 'info', 'draft_pending_review', now(),
  now() - interval '20 min', 1, NULL, '{"message": "draft"}'::jsonb, NULL),
 (5, 'odd', NULL, NULL, 'sev1', 'open', now(), now() - interval '30 min', 1, NULL,
  '{"message": "odd severity"}'::jsonb, NULL),
 (6, 'old_critical', NULL, NULL, 'critical', 'resolved', now(), now(), 1, NULL,
  '{"message": "resolved"}'::jsonb, NULL),
 (7, 'old_warning', NULL, NULL, 'warning', 'closed', now(), now(), 1, NULL,
  '{"message": "closed"}'::jsonb, NULL),
 (8, 'noisy', NULL, NULL, 'warning', 'open', now(), now() - interval '40 min', 9, NULL,
  '{"message": "noisy"}'::jsonb, now() + interval '1 day'),
 (9, 'was_muted', NULL, NULL, 'warning', 'open', now(), now() - interval '50 min', 1, NULL,
  '{"message": "mute expired"}'::jsonb, now() - interval '1 day')
) """


@pytest.fixture()
def conn() -> Any:
    psycopg2 = pytest.importorskip("psycopg2")
    keys = ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME")
    if not all(os.environ.get(k) for k in keys):
        pytest.skip("the dev DB's DB_* environment is not set")
    try:
        c = psycopg2.connect(
            host=os.environ["DB_HOST"],
            port=os.environ["DB_PORT"],
            user=os.environ["DB_USER"],
            password=os.environ["DB_PASSWORD"],
            dbname=os.environ["DB_NAME"],
            connect_timeout=3,
        )
    except psycopg2.OperationalError as exc:
        pytest.skip(f"no Postgres: {exc}")
    yield c
    c.rollback()
    c.close()


class _Db:
    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def get_connection(self) -> Any:
        return self.conn


def _shadowed(conn: Any) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    rows_sql, counts_sql = inc._sql()
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(_SHADOW + rows_sql, (inc.LIMIT,))
        rows = list(cur.fetchall())
        cur.execute(_SHADOW + counts_sql)
        counts = sorted(cur.fetchall())
    conn.rollback()
    return rows, counts


def test_active_states_critical_first_and_counts(conn: Any) -> None:
    rows, counts = _shadowed(conn)
    # The store's active states only (no resolved, no closed); critical first, then newest.
    assert [r[0] for r in rows] == [2, 1, 3, 4, 5, 8, 9]
    assert counts == [("critical", 2), ("info", 1), ("sev1", 1), ("warning", 3)]
    # The muted label: a future muted_until only; NULL and an expired mute are not muted.
    assert {r[0]: r[13] for r in rows} == {
        2: False,
        1: False,
        3: False,
        4: False,
        5: False,
        8: True,
        9: False,
    }
    # The closing flag and the message/probe extraction the view reads.
    by_id = {r[0]: r for r in rows}
    assert by_id[2][9] is True and by_id[1][9] is False
    assert (by_id[1][10], by_id[1][11]) == ("daemon down", "units")


def test_the_read_runs_on_the_real_table(conn: Any) -> None:
    body = inc.read_open_incidents(_Db(conn))
    assert set(body["by_severity"]) == {"critical", "warning", "info", "other"}
    assert body["n_open"] == sum(body["by_severity"].values())
    assert len(body["incidents"]) <= inc.LIMIT
    assert all(isinstance(i["muted"], bool) for i in body["incidents"])
