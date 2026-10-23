"""Migration 076 on real Postgres (#2676, PM ruling B): ``weather_research_determination`` is a
catalog-level clone of ``venue_determination``, append-only, and the research store writes to
it and reads its own finality from it, never from ``venue_determination``.

ISOLATION: every statement, 076's DDL included, runs inside ONE transaction on one borrowed
connection, ALWAYS rolled back, so the database is left as found. The guard admits only the
two test databases, by the configured name AND the connected one. If the dev database is
already at 076 the upgrade is a no-op (``IF NOT EXISTS``) and the comparison still holds.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})
REPO = Path(__file__).resolve().parents[2]
MIGRATION = REPO / "migrations" / "versions" / "076_weather_research_determination.py"
RESEARCH = "weather_research_determination"
VENUE = "venue_determination"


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
    saved = sys.modules.get("alembic")
    fake = types.ModuleType("alembic")
    fake.op = types.SimpleNamespace(execute=tx.execute)  # type: ignore[attr-defined]
    sys.modules["alembic"] = fake
    try:
        spec = importlib.util.spec_from_file_location("mig076_pg", MIGRATION)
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


def _columns(tx: _Tx, table: str) -> list[tuple[Any, ...]]:
    rows = tx.fetch_all_dicts(
        "SELECT column_name, data_type, is_nullable, column_default, ordinal_position "
        "FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s "
        "ORDER BY ordinal_position",
        (table,),
    )
    return [(r["column_name"], r["data_type"], r["is_nullable"], r["column_default"]) for r in rows]


def _checks(tx: _Tx, table: str) -> list[str]:
    rows = tx.fetch_all_dicts(
        "SELECT pg_get_constraintdef(c.oid) AS def, c.contype AS t FROM pg_constraint c "
        "JOIN pg_class r ON r.oid = c.conrelid WHERE r.relname = %s ORDER BY 1",
        (table,),
    )
    return [f"{r['t']}:{r['def']}" for r in rows]


def _indexes(tx: _Tx, table: str) -> list[str]:
    rows = tx.fetch_all_dicts(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' "
        "AND tablename = %s ORDER BY indexname",
        (table,),
    )
    return sorted(r["indexdef"].replace(r["indexname"], "<ix>").replace(table, "<t>") for r in rows)


def _relkind(tx: _Tx, table: str) -> str:
    (row,) = tx.fetch_all_dicts("SELECT relkind FROM pg_class WHERE relname = %s", (table,))
    return str(row["relkind"])


def test_the_research_table_is_a_catalog_clone_of_the_venue_table(sibyl_db):
    with _transaction(sibyl_db) as tx:
        venue = _columns(tx, VENUE)
        if "venue_rules_primary" not in {c[0] for c in venue}:
            pytest.skip("the test database is below 074")
        assert _relkind(tx, RESEARCH) == "r"  # a TABLE, never a view
        assert _columns(tx, RESEARCH) == venue
        assert len(venue) == 16
        assert _checks(tx, RESEARCH) == _checks(tx, VENUE)
        assert _indexes(tx, RESEARCH) == _indexes(tx, VENUE)
        assert len(_indexes(tx, RESEARCH)) == 3  # the pkey and the two 069 indexes


def test_the_research_store_writes_and_reads_only_its_own_table(sibyl_db):
    from sibyl.reality.determination_store import DeterminationStore, finalized_capture_timing
    from sibyl.reality.kalshi_determination import VenueDetermination

    ticker = "KXHIGHTATL-31JAN09-T70"
    det = VenueDetermination(
        requested_ticker=ticker, venue_ticker=ticker, venue_result="no",
        venue_status="finalized", fetched_at=datetime(2031, 1, 10, tzinfo=UTC),
        http_status=200, source_url="https://example.invalid", venue_rules_primary="x",
    )  # fmt: skip
    with _transaction(sibyl_db) as tx:
        if "venue_rules_primary" not in {c[0] for c in _columns(tx, VENUE)}:
            pytest.skip("the test database is below 074")
        assert DeterminationStore(tx, table=RESEARCH).record(det, domain="weather")
        (n_r,) = tx.fetch_all_dicts(f"SELECT count(*) AS n FROM {RESEARCH} WHERE requested_ticker = %s", (ticker,))  # noqa: E501  # fmt: skip
        (n_v,) = tx.fetch_all_dicts(f"SELECT count(*) AS n FROM {VENUE} WHERE requested_ticker = %s", (ticker,))  # noqa: E501  # fmt: skip
        assert (n_r["n"], n_v["n"]) == (1, 0)
        got = finalized_capture_timing([ticker], domain="weather", db=tx, table=RESEARCH)
        assert got is not None and set(got) == {ticker}
        assert finalized_capture_timing([ticker], domain="weather", db=tx) == {}


def test_the_research_table_is_append_only(sibyl_db):
    with _transaction(sibyl_db) as tx:
        if "venue_rules_primary" not in {c[0] for c in _columns(tx, VENUE)}:
            pytest.skip("the test database is below 074")
        tx.execute(
            f"INSERT INTO {RESEARCH} (determination_id, fetched_at, source_url, venue, "
            "requested_ticker, domain, attachment) VALUES (gen_random_uuid(), now(), 'u', "
            "'kalshi', 'KXHIGHTATL-31JAN09-T71', 'weather', 'confirmed')"
        )
        tx.execute("SAVEPOINT s")
        with pytest.raises(Exception, match="append-only"):
            tx.execute(f"UPDATE {RESEARCH} SET domain = 'x'")
        tx.execute("ROLLBACK TO SAVEPOINT s")
        with pytest.raises(Exception, match="append-only"):
            tx.execute(f"DELETE FROM {RESEARCH}")
        tx.execute("ROLLBACK TO SAVEPOINT s")
        with pytest.raises(Exception, match="attachment_ck"):
            tx.execute(
                f"INSERT INTO {RESEARCH} (determination_id, fetched_at, source_url, venue, "
                "requested_ticker, domain, attachment) VALUES (gen_random_uuid(), now(), 'u', "
                "'kalshi', 'T', 'weather', 'maybe')"
            )
