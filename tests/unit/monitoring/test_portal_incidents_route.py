"""INC (DB-11): ``GET /api/portal/incidents/open`` reads the incidents table, the system of
record, through the RSI page's allowlist and redactor (live-09, tomorrow-04).

The route's SQL runs on a real Postgres in tests/integration/test_portal_incidents_sql_pg.py; here, a
fake connection records every statement, and the route's handling is pinned: one READ ONLY
transaction, the store's own active states, critical first, counts by severity over the whole
table (not the page), the redaction, and an unreadable table as an error, never as zero.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import portal_routes_incidents as inc
from sibyl.monitoring.incident_store import _ACTIVE_STATES

ROUTE = "/api/portal/incidents/open"
#: The allowlist: what a served incident may carry, and nothing else.
_FIELDS = {
    "id",
    "event_type",
    "domain",
    "severity",
    "state",
    "first_seen_at",
    "last_seen_at",
    "occurrence_count",
    "closing",
    "message",
    "probe",
    "matched_by",
    "muted",
}


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn, self.sql = conn, ""

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql = " ".join(sql.split())
        self.conn.log.append(self.sql)
        self.conn.params.append(params)
        if self.conn.db.fail_on and self.conn.db.fail_on in self.sql:
            raise RuntimeError("relation incidents: permission denied")

    def fetchall(self) -> list[tuple[Any, ...]]:
        db = self.conn.db
        return list(db.counts if self.sql.startswith("SELECT severity, count(*)") else db.rows)


class _Conn:
    def __init__(self, db: _Db) -> None:
        self.db, self.autocommit = db, db.autocommit
        self.log: list[str] = []
        self.params: list[Any] = []

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor(self)


class _Db:
    """A PG fake: the open-incident rows, the per-severity counts, and every statement."""

    def __init__(
        self,
        rows: list[tuple[Any, ...]],
        counts: list[tuple[str, int]],
        *,
        autocommit: bool = False,
        fail_on: str | None = None,
    ) -> None:
        self.rows, self.counts, self.autocommit, self.fail_on = rows, counts, autocommit, fail_on
        self.connections: list[_Conn] = []

    def get_connection(self) -> _Conn:
        conn = _Conn(self)
        self.connections.append(conn)
        return conn


def _row(
    i: int, severity: str = "warning", message: str | None = None, *, muted: bool = False
) -> tuple[Any, ...]:
    seen = datetime(2026, 10, 9, 13, 19, i, tzinfo=UTC)
    return (
        i,
        "paper_daemon_down",
        None,
        f"acct-ENTITY-{i}",
        severity,
        "open",
        seen,
        seen,
        3,
        False,
        message or f"message {i}",
        None,
        None,
        muted,
    )


@pytest.fixture()
def seam(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {"db": None}
    monkeypatch.setattr(inc, "_db", lambda: box["db"])
    inc._reset_incidents_cache(ttl_s=-1)  # every GET reads afresh; the TTL has its own test
    yield box
    inc._reset_incidents_cache()


@pytest.fixture()
def client(tmp_path: Path, seam: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    for sub in ("data/kill_switches", "models"):
        (tmp_path / sub).mkdir(parents=True)
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.monitoring.auth import reload_keys
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reload_keys()
    reset_event_bus()
    return TestClient(create_app(tmp_path))


def _get(client: Any) -> dict[str, Any]:
    res = client.get(ROUTE)
    assert res.status_code == 200, res.text
    return res.json()


def test_open_incidents_are_read_read_only_critical_first_with_counts(client, seam) -> None:
    rows = [_row(1, "critical"), _row(2, "critical"), _row(3, "warning")]
    seam["db"] = _Db(rows, [("critical", 2), ("warning", 5), ("info", 1)])
    body = _get(client)
    assert [i["id"] for i in body["incidents"]] == [1, 2, 3]
    assert body["by_severity"] == {"critical": 2, "warning": 5, "info": 1, "other": 0}
    assert body["n_open"] == 8 and body["limit"] == inc.LIMIT
    (conn,) = seam["db"].connections
    assert conn.log[:2] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 10000"]
    rows_sql, counts_sql = conn.log[2], conn.log[3]
    assert f"FROM incidents WHERE state IN {_ACTIVE_STATES}" in rows_sql
    assert "ORDER BY (severity = 'critical') DESC, last_seen_at DESC, id DESC" in rows_sql
    assert conn.params[2] == (inc.LIMIT,)
    assert counts_sql == (
        f"SELECT severity, count(*) FROM incidents WHERE state IN {_ACTIVE_STATES}"
        " GROUP BY severity"
    )
    assert body["incidents"][0]["last_seen_at"] == "2026-10-09T13:19:01+00:00"


def test_the_counts_are_the_tables_not_the_pages(client, seam) -> None:
    """More open incidents than the page holds: the counts say so, so the page can say
    'showing L of N' instead of N = L."""
    seam["db"] = _Db([_row(i, "critical") for i in range(1, 4)], [("critical", 140)])
    body = _get(client)
    assert len(body["incidents"]) == 3
    assert body["n_open"] == 140 and body["by_severity"]["critical"] == 140


def test_an_unknown_severity_is_counted_never_dropped(client, seam) -> None:
    seam["db"] = _Db([_row(1)], [("warning", 1), ("sev1", 2)])
    body = _get(client)
    assert body["by_severity"] == {"critical": 0, "warning": 1, "info": 0, "other": 2}
    assert body["n_open"] == 3


def test_a_secret_in_an_incident_never_reaches_the_response(client, seam) -> None:
    """The RSI page's allowlist and redactor (with its quoted-key and AWS arms): the message
    is redacted, and the entity and payload are never served."""
    sentinels = [
        "/home/sibyl/sibyl/data/paper_state_weather_v2.json",
        "https://hooks.slack.com/services/T000/B000/SENTINEL",
        "KALSHI_API_KEY=SENTINEL-SECRET-1",
        "xoxb-1111-2222-SENTINEL",
        "{'api_key': 'SENTINELQUOTED'}",
        "AKIAIOSFODNN7SENTINL",
    ]
    message = "dx-paper degenerate: " + " ".join(sentinels)
    seam["db"] = _Db([_row(1, "critical", message)], [("critical", 1)])
    body = _get(client)
    text = json.dumps(body)
    for s in [*sentinels, "SENTINEL-SECRET-1", "SENTINELQUOTED", "acct-ENTITY-1"]:
        assert s not in text, s
    (item,) = body["incidents"]
    assert set(item) == _FIELDS
    assert item["message"].startswith("dx-paper degenerate: <path> <url> <redacted>")


def test_pg_unreachable_is_an_error_never_zero_incidents(client, seam) -> None:
    body = _get(client)
    assert body["error"] == "PG unreachable: incidents are not shown"
    assert "n_open" not in body and "by_severity" not in body and "incidents" not in body


def test_a_failed_read_is_an_error_never_zero_incidents(client, seam) -> None:
    seam["db"] = _Db([_row(1)], [("warning", 1)], fail_on="GROUP BY severity")
    body = _get(client)
    assert body["error"].startswith("internal error")
    assert "relation incidents" not in json.dumps(body)  # _safe_error: no library text
    assert "n_open" not in body and "by_severity" not in body and "incidents" not in body


def test_an_autocommit_connection_is_refused(client, seam) -> None:
    """``SET TRANSACTION READ ONLY`` on an autocommit connection covers only itself."""
    seam["db"] = _Db([_row(1)], [("warning", 1)], autocommit=True)
    body = _get(client)
    assert body["error"].startswith("internal error") and "incidents" not in body
    assert seam["db"].connections[0].log == []


def test_callers_inside_the_ttl_share_one_read(seam) -> None:
    import asyncio

    seam["db"] = _Db([_row(1)], [("warning", 1)])
    inc._reset_incidents_cache()

    async def twice() -> list[dict[str, Any]]:
        return [await inc.build_open_incidents(), await inc.build_open_incidents()]

    first, second = asyncio.run(twice())
    assert first == second and len(seam["db"].connections) == 1


@pytest.fixture()
def counter(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A fresh process-wide handler-error counter."""
    from sibyl.monitoring import handler_error_counter as hec

    fresh = hec.HandlerErrorCounter()
    monkeypatch.setattr(hec, "_singleton", fresh)
    return fresh


def test_a_failed_read_counts_against_live(client, seam, counter, monkeypatch) -> None:
    """Driven, not resolved: the route's handled failure bumps the Live bucket of the
    handler-error widget (round 1: ``_safe_error`` without a path bumped ``unknown``)."""
    seam["db"] = _Db([_row(1)], [("warning", 1)], fail_on="GROUP BY severity")
    assert _get(client)["error"].startswith("internal error")
    assert (counter.errors_in_window("live"), counter.errors_in_window("unknown")) == (1, 0)

    def boom() -> Any:
        raise RuntimeError("incidents exploded")

    monkeypatch.setattr(inc, "read_open_incidents_section", boom)
    assert client.get("/api/portal/live").json()["incidents_open"]["error"].startswith("internal")
    assert (counter.errors_in_window("live"), counter.errors_in_window("unknown")) == (2, 0)


def test_a_muted_incident_is_counted_and_labelled(client, seam) -> None:
    """Its Slack notices are suppressed; it is still open, still counted, and says so."""
    seam["db"] = _Db([_row(1, "critical", muted=True), _row(2, "critical")], [("critical", 2)])
    body = _get(client)
    assert [(i["id"], i["muted"]) for i in body["incidents"]] == [(1, True), (2, False)]
    assert body["by_severity"]["critical"] == 2
    (conn,) = seam["db"].connections
    assert "coalesce(muted_until > now(), false) AS muted" in conn.log[2]


def test_the_halts_route_fails_closed(client, counter, monkeypatch) -> None:
    """Round 1, MUST 1: a server error reading the halts is ``available: false`` with an
    error and no count, never ``{halts: [], count: 0}`` (which read as TRADING CLEAN)."""

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("kill_switches dir unreadable")

    monkeypatch.setattr("sibyl.monitoring.portal_routes._collect_active_halts", boom)
    body = client.get("/api/portal/halts/active").json()
    assert (body["available"], body["count"], body["halts"]) == (False, None, [])
    assert body["error"].startswith("internal error") and "unreadable" not in body["error"]
    composite = client.get("/api/portal/live").json()["halts_active"]
    assert (composite["available"], composite["count"]) == (False, None)
    assert counter.errors_in_window("live") == 2 and counter.errors_in_window("unknown") == 0


def test_the_live_composite_carries_the_same_read(client, seam) -> None:
    """Live's one round-trip has the incidents beside the halts; on a section error the page
    falls back to this route, which answers the same."""
    seam["db"] = _Db([_row(1, "critical")], [("critical", 1)])
    live = client.get("/api/portal/live").json()
    section = live["incidents_open"]
    assert section["by_severity"]["critical"] == 1 and [i["id"] for i in section["incidents"]] == [
        1
    ]
    assert {k: v for k, v in section.items() if k != "generated_at"} == {
        k: v for k, v in _get(client).items() if k != "generated_at"
    }


def test_the_tomorrow_composites_halts_fail_closed(client, counter, monkeypatch) -> None:
    """Round 2 SHOULD: /api/portal/tomorrow's halts section answers like the route and the Live
    composite: available false, count null, an attributed error (never "0 halts")."""

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("kill_switches dir unreadable")

    monkeypatch.setattr("sibyl.monitoring.portal_routes._collect_active_halts", boom)
    halts = client.get("/api/portal/tomorrow").json()["halts"]
    assert (halts["available"], halts["count"], halts["halts"]) == (False, None, [])
    assert halts["error"].startswith("internal error")
    # Attributed to Live (other /tomorrow sections may fail in this env, unattributed).
    assert counter.errors_in_window("live") == 1
