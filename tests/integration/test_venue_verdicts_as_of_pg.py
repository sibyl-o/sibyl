"""Look-1 AS OF the look, against the REAL statements (RSI S3a-2a, tau 2026-09-30).

``venue_verdicts(as_of=)`` and ``weather_fitness._EVENT_LEGS_SQL_AS_OF`` bound the venue's
captures by ``fetched_at <= as_of`` IN SQL; the unit fake only models that. Here the bound
is pinned from both sides at the exact microsecond, and ``as_of=None`` (every other caller)
is shown to read exactly what an ``as_of`` after every capture reads.

The rows go into a throwaway schema holding a copy of ``venue_determination`` (``LIKE ...
INCLUDING ALL``: the append-only trigger is not copied), dropped afterwards, so nothing
lands in the shared table.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from .test_live_gate_decisions_pg import _local_sequences, _SchemaDb, _unavailable

pytestmark = pytest.mark.integration

#: The look instant.
T = datetime(2026, 10, 15, 0, 0, tzinfo=UTC)
US = timedelta(microseconds=1)
PREFIX = "KXHIGHTST-26OCT14"
BEFORE, AT, AFTER = f"{PREFIX}-B60.5", f"{PREFIX}-T61", f"{PREFIX}-T58"
RESTATED, CLASH = f"{PREFIX}-B59.5", f"{PREFIX}-T57"
ALL = [BEFORE, AT, AFTER, RESTATED, CLASH]


@contextmanager
def _schema() -> Iterator[_SchemaDb]:
    psycopg2 = pytest.importorskip("psycopg2")
    from sibyl.db import SibylDatabaseConfig

    url = SibylDatabaseConfig.from_env().to_url()
    try:
        admin = psycopg2.connect(url)
    except Exception as exc:  # noqa: BLE001
        _unavailable(f"no database: {type(exc).__name__}")
    schema = f"s3a1_itest_{uuid.uuid4().hex[:10]}"
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT to_regclass('public.venue_determination')")
            if cur.fetchone()[0] is None:
                _unavailable("public.venue_determination absent (migration 069 not applied)")
            cur.execute(f"CREATE SCHEMA {schema}")
            cur.execute(
                f"CREATE TABLE {schema}.venue_determination "
                "(LIKE public.venue_determination INCLUDING ALL)"
            )
            _local_sequences(cur, schema, "venue_determination")
        admin.commit()
        yield _SchemaDb(url, schema)
    finally:
        admin.rollback()
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.commit()
        admin.close()


def _capture(sdb: _SchemaDb, ticker: str, result: str, status: str, at: datetime) -> None:
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO venue_determination (determination_id, venue_ticker, "
            "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
            "http_status, fetch_error, attachment, source_url) VALUES "
            "(%s, %s, %s, 'weather', 'kalshi', %s, %s, %s, 200, NULL, 'confirmed', "
            "'https://example.invalid')",
            (str(uuid.uuid4()), ticker, ticker, result, status, at),
        )


@pytest.fixture
def sdb() -> Iterator[_SchemaDb]:
    with _schema() as db:
        _capture(db, BEFORE, "yes", "finalized", T - timedelta(hours=1))
        _capture(db, AT, "no", "finalized", T)
        _capture(db, AFTER, "no", "finalized", T + US)
        # determined YES before the look, finalized NO after it: a restatement the look
        # had not seen yet
        _capture(db, RESTATED, "yes", "determined", T - timedelta(hours=2))
        _capture(db, RESTATED, "no", "finalized", T + timedelta(hours=1))
        # two finalized captures that disagree, the second after the look
        _capture(db, CLASH, "yes", "finalized", T - timedelta(hours=1))
        _capture(db, CLASH, "no", "finalized", T + timedelta(hours=1))
        yield db


def _read(sdb: _SchemaDb, as_of: datetime | None) -> Any:
    from sibyl.reality.determination_store import venue_verdicts

    v = venue_verdicts(ALL, domain="weather", db=sdb, as_of=as_of)
    assert v.lookup_failed is False
    return v


def _fields(v: Any) -> tuple[Any, ...]:
    return (v.decided, v.contradictory, v.unreadable, v.unfinalized, v.lookup_failed)


def test_as_of_the_look_reads_only_what_the_venue_had_said_by_then(sdb: _SchemaDb) -> None:
    v = _read(sdb, T)
    assert v.decided == {BEFORE: True, AT: False, RESTATED: True, CLASH: True}
    assert v.unfinalized == {RESTATED: T - timedelta(hours=2)}
    assert v.contradictory == frozenset()


def test_the_bound_is_inclusive_to_the_microsecond_from_both_sides(sdb: _SchemaDb) -> None:
    assert AT in _read(sdb, T).decided  # fetched_at == as_of: in
    assert AT not in _read(sdb, T - US).decided  # one microsecond earlier: not yet said
    assert AFTER not in _read(sdb, T).decided  # fetched_at == as_of + 1µs: out
    assert AFTER in _read(sdb, T + US).decided  # ... until as_of reaches it


def test_none_reads_what_an_as_of_after_every_capture_reads(sdb: _SchemaDb) -> None:
    none, late = _read(sdb, None), _read(sdb, T + timedelta(days=1))
    assert _fields(none) == _fields(late)
    assert none.decided == {BEFORE: True, AT: False, AFTER: False, RESTATED: False}
    assert none.contradictory == frozenset({CLASH})


def test_the_event_legs_are_bounded_the_same_way(sdb: _SchemaDb) -> None:
    from sibyl.research import weather_fitness as wf

    def legs(as_of: datetime | None) -> set[str]:
        if as_of is None:
            rows = sdb.fetch_all_dicts(wf._EVENT_LEGS_SQL, ([f"{PREFIX}-%"],))
        else:
            rows = sdb.fetch_all_dicts(wf._EVENT_LEGS_SQL_AS_OF, ([f"{PREFIX}-%"], as_of))
        return {r["ticker"] for r in rows}

    assert legs(T) == {BEFORE, AT, RESTATED, CLASH}
    assert legs(T - US) == {BEFORE, RESTATED, CLASH}
    assert legs(T + US) == set(ALL) == legs(None)
