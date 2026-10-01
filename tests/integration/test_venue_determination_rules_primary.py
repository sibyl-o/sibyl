"""Migration 074 and the captured venue-rules check on real Postgres (#2397, R4 B9).

What a fake cannot prove: 074's own statements run on the real table (up and down), the
venue's text survives the real driver byte for byte (the degree sign included), 069's
append-only trigger still refuses an UPDATE of the new column, and the probe's SQL reads
exactly the rows its contract names (weather, usable, every capture of a ticker captured
in the window) from a real table.

ISOLATION: every statement, 074's DDL included, runs inside ONE transaction on one
borrowed connection, ALWAYS rolled back, so the database is left as found (no durable
column, no row). The DDL holds the table's lock for the test's few milliseconds. The guard
admits only the two test databases, by the configured name AND the connected one.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})
REPO = Path(__file__).resolve().parents[2]
MIGRATION = REPO / "migrations" / "versions" / "074_venue_determination_rules_primary.py"
PAIR = REPO / "tests" / "unit" / "reality" / "fixtures" / "kxhighchi_26aug13_26aug14.json"
#: Far past every real capture, so the probe's window holds only this file's rows.
NOW = datetime(2031, 1, 10, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def sibyl_db():
    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    try:
        database = SibylDatabase(SibylDatabaseConfig.from_env())
        database.fetch_one_dict("SELECT 1 AS n")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"database not available: {exc}")
    yield database
    database.close()


class _Tx:
    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def execute(self, sql: str, params: Any = None) -> None:
        self.cur.execute(sql, params)

    def fetch_all_dicts(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.cur.execute(sql, params)
        cols = [c[0] for c in self.cur.description]
        return [dict(zip(cols, r, strict=True)) for r in self.cur.fetchall()]


def _migration(tx: _Tx) -> Any:
    """074's module, with ``alembic.op.execute`` running on this transaction."""
    saved = sys.modules.get("alembic")
    fake = types.ModuleType("alembic")
    fake.op = types.SimpleNamespace(execute=tx.execute)  # type: ignore[attr-defined]
    sys.modules["alembic"] = fake
    try:
        spec = importlib.util.spec_from_file_location("mig074_pg", MIGRATION)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)
    return mod


@contextmanager
def _transaction(sibyl_db: Any) -> Iterator[_Tx]:
    """One guarded transaction with 074 applied in it, ALWAYS rolled back."""
    configured = os.environ.get("DB_NAME")
    if configured not in TEST_DATABASES:
        pytest.fail(f"run only against {sorted(TEST_DATABASES)}, not {configured!r}")
    with sibyl_db.get_connection() as conn:
        try:
            cur = conn.cursor()
            cur.execute("SELECT current_database()")
            connected = cur.fetchone()[0]
            if connected not in TEST_DATABASES:
                pytest.fail(f"connected to {connected!r}, not a test database")
            tx = _Tx(cur)
            _migration(tx).upgrade()
            yield tx
        finally:
            conn.rollback()


def _column_exists(tx: _Tx) -> bool:
    (row,) = tx.fetch_all_dicts(
        "SELECT count(*) AS n FROM information_schema.columns WHERE table_name = "
        "'venue_determination' AND column_name = 'venue_rules_primary'"
    )
    return bool(row["n"])


def _fixture_leg() -> dict[str, Any]:
    markets = json.loads(PAIR.read_text())["responses"]["live_event_twc_era"]["response"]
    (leg,) = [m for m in markets["markets"] if m["ticker"] == "KXHIGHCHI-26AUG14-B80.5"]
    return leg


def _decode(market: dict[str, Any], ticker: str) -> Any:
    """The REAL decode of the venue's payload, asked under ``ticker``."""
    from sibyl.reality.kalshi_determination import fetch_determination

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"market": market | {"ticker": ticker}}

    class _Client:
        def get(self, url: str) -> _Resp:
            return _Resp()

    return fetch_determination(_Client(), ticker, throttle_s=0.0)


def _record(tx: _Tx, det: Any, domain: str = "weather") -> None:
    from sibyl.reality.determination_store import DeterminationStore

    assert DeterminationStore(tx).record(det, domain=domain)


def _seed(tx: _Tx, ticker: str, rules: str | None, at: datetime, **over: Any) -> None:
    row = {
        "domain": "weather",
        "fetch_error": None,
        "attachment": "confirmed",
        "venue_result": "no",
        "venue_status": "finalized",
    } | over
    tx.execute(
        "INSERT INTO venue_determination (determination_id, venue_ticker, requested_ticker, "
        "domain, venue, venue_result, venue_status, fetched_at, http_status, fetch_error, "
        "attachment, source_url, venue_rules_primary) VALUES (%s, %s, %s, %s, 'kalshi', %s, "
        "%s, %s, 200, %s, %s, 'https://example.invalid', %s)",
        (
            str(uuid.uuid4()), ticker, ticker, row["domain"], row["venue_result"],
            row["venue_status"], at, row["fetch_error"], row["attachment"], rules,
        ),
    )  # fmt: skip


def _ticker(day: str = "31JAN09") -> str:
    return f"KXHIGHCHI-{day}-T{uuid.uuid4().hex[:8].upper()}"


# ── 074 itself ─────────────────────────────────────────────────────────────────────────


def test_074_adds_the_column_and_its_downgrade_drops_it(sibyl_db):
    with _transaction(sibyl_db) as tx:
        assert _column_exists(tx)
        _migration(tx).downgrade()
        assert not _column_exists(tx)


def test_the_venues_text_round_trips_byte_for_byte_through_the_real_store(sibyl_db):
    leg, t = _fixture_leg(), _ticker()
    det = _decode(leg, t)
    assert "°" in leg["rules_primary"] and "Chicago(CLIMDW)" in leg["rules_primary"]
    with _transaction(sibyl_db) as tx:
        _record(tx, det)
        stored = tx.fetch_all_dicts(
            "SELECT venue_rules_primary, venue_result FROM venue_determination "
            "WHERE requested_ticker = %s",
            (t,),
        )
    assert stored == [{"venue_rules_primary": leg["rules_primary"], "venue_result": leg["result"]}]


def test_the_append_only_trigger_still_refuses_an_update_of_the_new_column(sibyl_db):
    t = _ticker()
    with _transaction(sibyl_db) as tx:
        _seed(tx, t, "original", NOW)
        tx.execute("SAVEPOINT b9_update")
        with pytest.raises(Exception) as excinfo:
            tx.execute(
                "UPDATE venue_determination SET venue_rules_primary = 'edited' "
                "WHERE requested_ticker = %s",
                (t,),
            )
        tx.execute("ROLLBACK TO SAVEPOINT b9_update")
        (row,) = tx.fetch_all_dicts(
            "SELECT venue_rules_primary FROM venue_determination WHERE requested_ticker = %s",
            (t,),
        )
    assert "append-only" in str(excinfo.value)
    assert row == {"venue_rules_primary": "original"}


# ── the probe's statement on a real table ──────────────────────────────────────────────


def _probe_rows(tx: _Tx) -> list[dict[str, Any]]:
    from sibyl.doctor.probes import venue_rules as vr

    return tx.fetch_all_dicts(vr.CAPTURED_ROWS_SQL, (NOW - vr.CAPTURED_WINDOW,))


def test_the_probe_reads_every_clean_capture_of_a_ticker_seen_in_the_window_and_nothing_else(
    sibyl_db,
):
    seen, old_only, mixed, reach, crypto, broken = (_ticker() for _ in range(6))
    hour, old = NOW - timedelta(hours=1), NOW - timedelta(days=20)
    with _transaction(sibyl_db) as tx:
        _seed(tx, seen, "before the window", old)  # read: the ticker is seen later
        _seed(tx, seen, "in the window", hour)
        _seed(tx, old_only, "never again", old)  # not seen in the window: not read
        # Round 1, K9: a row that kills each domain filter on its own.
        _seed(tx, mixed, "weather side", hour)  # the outer filter keeps this one...
        _seed(tx, mixed, "crypto side", hour, domain="crypto")  # ...and drops this one
        _seed(tx, reach, "old weather", old)  # read only if a crypto capture could
        _seed(tx, reach, "new crypto", hour, domain="crypto")  # make the ticker "seen"
        _seed(tx, crypto, "another domain", hour, domain="crypto")
        # Clean means a fetch that succeeded for OUR ticker, whatever the verdict (K1).
        _seed(tx, broken, "unusable", hour, fetch_error="HTTP 500")
        _seed(tx, broken, "unconfirmed", hour, attachment="unverifiable")
        # An OPEN market (no verdict, status 'active'): read. A filter on the verdict or
        # on the status would drop it (round 2, M4).
        _seed(tx, broken, "no verdict", hour, venue_result="", venue_status="active")
        rows = _probe_rows(tx)
    assert sorted((r["ticker"], r["rules"]) for r in rows) == sorted(
        [
            (seen, "before the window"),
            (seen, "in the window"),
            (mixed, "weather side"),
            (broken, "no verdict"),
        ]
    )


def test_the_probe_finds_a_changed_market_on_a_real_table(sibyl_db):
    from sibyl.doctor import run_probes
    from sibyl.doctor.probe import Severity
    from sibyl.doctor.probes import venue_rules as vr

    # The ticker names the day its text names (Aug 14), so only the station swap is seen.
    leg, t = _fixture_leg(), _ticker("26AUG14")
    with _transaction(sibyl_db) as tx:
        _record(tx, _decode(leg, t))  # fetched now: before the probe's window
        _seed(tx, t, leg["rules_primary"], NOW - timedelta(hours=2))
        moved = leg["rules_primary"].replace("(CLIMDW)", "(CLIORD)")  # a station swap
        _seed(tx, t, moved, NOW - timedelta(hours=1))
        (result,) = run_probes([vr.VenueRulesCapturedProbe(db=tx, clock=lambda: NOW)])
    (critical,) = [f for f in result.findings if f.severity == Severity.CRITICAL]
    entries = {e["kind"]: e for e in critical.measured["drift"]["KXHIGHCHI"]}
    assert "rules_day_not_ticker_day" not in entries, entries
    changed = entries["rules_changed_in_market"]
    assert changed["tickers"] == [t]
    assert changed["texts"][t] == sorted({leg["rules_primary"], moved})
