"""The RSI route's operational SQL on a real Postgres (integration; it feeds no gate).

The unit tests drive the route through a fake cursor, which cannot see SQL syntax, psycopg2's
named-parameter binding or the incident match predicate's logic. These run the route's own
statements on a real server, READ ONLY: the incident match against a CTE that shadows the
``incidents`` table (so no row is written anywhere), and the trip and incident reads against
the real tables. Deselected by default (``-m integration``); it needs the dev DB's ``DB_*``.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from sibyl.monitoring import portal_routes_rsi as rsi

pytestmark = pytest.mark.integration

#: One synthetic row per match tier, plus three that must not match: a resolved straddle
#: page, another domain's row, and an unrelated system page.
_SHADOW = """WITH incidents(id, event_type, domain, entity, severity, state, first_seen_at,
  last_seen_at, occurrence_count, recovery_pending_since, payload) AS (VALUES
 (1, 'system', NULL, NULL, 'critical', 'open', now(), now(), 1, NULL::timestamptz,
  '{"message": "clock drift on the round timer", "details": {"probe": "weather_straddle"}}'::jsonb),
 (2, 'doctor_probe', NULL, NULL, 'warning', 'open', now(), now(), 2, NULL,
  '{"message": "venue", "details": {"probe": "venue_rules"}}'::jsonb),
 (3, 'single_look_stuck', 'weather', NULL, 'warning', 'investigating', now(), now(), 1, now(),
  '{"message": "stuck"}'::jsonb),
 (4, 'weather_feed_gap', NULL, NULL, 'info', 'open', now(), now(), 1, NULL,
  '{"message": "gap"}'::jsonb),
 (5, 'paper_daemon_down', NULL, NULL, 'critical', 'open', now(), now(), 1, NULL,
  '{"message": "Paper daemon(s) not active: sibyl-paper-weather=failed"}'::jsonb),
 (6, 'ledger_drift', 'nfl', NULL, 'warning', 'open', now(), now(), 1, NULL,
  '{"message": "nfl drift"}'::jsonb),
 (7, 'system', NULL, NULL, 'critical', 'resolved', now(), now(), 1, NULL,
  '{"message": "weather straddle old", "details": {"probe": "weather_straddle"}}'::jsonb),
 (8, 'system', NULL, NULL, 'warning', 'open', now(), now(), 1, NULL,
  '{"message": "disk at 91 percent", "details": {"probe": "disk"}}'::jsonb)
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


def _match(conn: Any, probes: list[str]) -> tuple[list[tuple[int, str]], Any]:
    rows_sql, count_sql = rsi._incident_sql()
    params = {
        "dom": "weather",
        "probes": probes,
        "pat_w": "%weather%",
        "pat_s": "%straddle%",
        "limit": 50,
    }
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(_SHADOW + rows_sql, params)
        got = [(r[0], r[12]) for r in cur.fetchall()]
        cur.execute(_SHADOW + count_sql, params)
        counts = cur.fetchone()
    conn.rollback()
    return got, counts


def test_the_incident_match_labels_each_tier(conn: Any) -> None:
    got, counts = _match(conn, rsi._INCIDENT_PROBES)
    # Critical first, then newest, then id descending; the straddle page (event_type
    # 'system', no domain) is found by its probe tag alone.
    assert got == [
        (5, "message_text"),
        (1, "straddle"),
        (4, "event_type"),
        (3, "domain"),
        (2, "probe"),
    ]
    assert counts == (5, 7)


def test_the_trip_and_incident_reads_run_on_the_real_tables(conn: Any) -> None:
    trips = rsi.read_trips(_Db(conn))
    assert isinstance(trips["n_trips"], int) and len(trips["trips"]) <= rsi._TRIPS_LIMIT
    assert all(isinstance(t["at"], str) for t in trips["trips"])
    incidents = rsi.read_incidents(_Db(conn))
    assert isinstance(incidents["n_active"], int)
    assert 0 <= incidents["n_weather"] <= incidents["n_active"]


def test_the_straddle_page_is_found_by_its_probe_tag_alone(conn: Any) -> None:
    """Its message names neither weather nor the straddle, its event_type is 'system' and its
    domain is NULL: without the probe arm the row is lost."""
    got, counts = _match(conn, [])
    assert [i for i, _ in got] == [5, 4, 3]  # the straddle (1) and venue (2) pages are gone
    assert counts == (3, 7)
