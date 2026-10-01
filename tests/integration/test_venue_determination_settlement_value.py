"""Migration 073 on real Postgres: a pre-073 row reads back unchanged (#2393).

``venue_settlement_value`` is NULL on every row captured before 073 (the append-only
trigger refuses UPDATE, so it stays NULL), and the new reader must tolerate that: a
finalized ``scalar`` capture with no value is NOT fractional and stays unreadable, as it
was before 073. A 073 capture carrying ``'0.9900'`` is fractional at 99 cents, and a NULL
beside it is "not recorded", not a second price.

ISOLATION: every row is written and read inside ONE transaction on one borrowed
connection, ALWAYS rolled back; the guard admits only the two test databases, by the
configured name AND the connected one (the R4 Postgres file's rule).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

pytestmark = pytest.mark.integration

TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})
AT = datetime(2026, 4, 20, 20, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def sibyl_db():
    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    try:
        database = SibylDatabase(SibylDatabaseConfig.from_env())
        database.fetch_one_dict("SELECT 1 AS n")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"database not available: {exc}")
    row = database.fetch_one_dict(
        "SELECT count(*) AS n FROM information_schema.columns "
        "WHERE table_name = 'venue_determination' AND column_name = 'venue_settlement_value'"
    )
    if not row or not row["n"]:
        pytest.skip("venue_settlement_value absent: run `alembic upgrade head` (073)")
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


@contextmanager
def _transaction(sibyl_db: Any) -> Iterator[_Tx]:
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
            yield _Tx(cur)
        finally:
            conn.rollback()


def _ticker() -> str:
    return f"KXTEST{uuid.uuid4().hex[:10].upper()}"


def _pre_073_insert(tx: _Tx, ticker: str) -> None:
    """A capture as code before 073 wrote it: the column is never named, so it is NULL."""
    tx.execute(
        "INSERT INTO venue_determination (determination_id, venue_ticker, requested_ticker, "
        "domain, venue, venue_result, venue_status, fetched_at, http_status, fetch_error, "
        "attachment, source_url) VALUES (%s, %s, %s, 'weather', 'kalshi', 'scalar', "
        "'finalized', %s, 200, NULL, 'confirmed', 'https://example.invalid')",
        (str(uuid.uuid4()), ticker, ticker, AT),
    )


def _record_073(tx: _Tx, ticker: str, value: str) -> None:
    """A capture through the REAL store, carrying the venue's settlement value."""
    from sibyl.reality.determination_store import DeterminationStore
    from sibyl.reality.kalshi_determination import VenueDetermination

    det = VenueDetermination(
        requested_ticker=ticker,
        venue_ticker=ticker,
        venue_result="scalar",
        venue_status="finalized",
        venue_expiration_value="",
        venue_settlement_value=value,
        fetched_at=AT,
        source_url="https://example.invalid",
        http_status=200,
    )
    assert DeterminationStore(tx).record(det, domain="weather")


def _verdicts(tx: _Tx, ticker: str) -> Any:
    from sibyl.reality.determination_store import venue_verdicts

    return venue_verdicts([ticker], domain="weather", db=tx)


def test_a_pre_073_scalar_row_reads_back_unreadable_as_before(sibyl_db):
    t = _ticker()
    with _transaction(sibyl_db) as tx:
        _pre_073_insert(tx, t)
        stored = tx.fetch_all_dicts(
            "SELECT venue_settlement_value FROM venue_determination WHERE requested_ticker = %s",
            (t,),
        )
        v = _verdicts(tx, t)
    assert stored == [{"venue_settlement_value": None}]
    assert (v.fractional, t in v.unreadable, v.lookup_failed) == ({}, True, False)


def test_a_073_capture_stores_the_value_verbatim_and_reads_as_fractional(sibyl_db):
    t = _ticker()
    with _transaction(sibyl_db) as tx:
        _record_073(tx, t, "0.9900")
        stored = tx.fetch_all_dicts(
            "SELECT venue_settlement_value FROM venue_determination WHERE requested_ticker = %s",
            (t,),
        )
        v = _verdicts(tx, t)
    assert stored == [{"venue_settlement_value": "0.9900"}]
    assert v.fractional == {t: 99} and t not in v.unreadable


def test_a_null_beside_a_value_is_not_a_second_price(sibyl_db):
    """A contract captured once before 073 and once after: the NULL is 'not recorded'."""
    t = _ticker()
    with _transaction(sibyl_db) as tx:
        _pre_073_insert(tx, t)
        _record_073(tx, t, "0.9900")
        v = _verdicts(tx, t)
    assert v.fractional == {t: 99}


def test_two_different_values_are_unreadable(sibyl_db):
    t = _ticker()
    with _transaction(sibyl_db) as tx:
        _record_073(tx, t, "0.9900")
        _record_073(tx, t, "0.9800")
        v = _verdicts(tx, t)
    assert (v.fractional, t in v.unreadable) == ({}, True)
