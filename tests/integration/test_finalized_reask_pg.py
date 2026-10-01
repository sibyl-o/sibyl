"""#2396 (R4 B8): the backfill's re-ask arm, ``_FINALIZED_DUE_FOR_REASK``, on real PostgreSQL.

A settled weather row whose contract the venue has FINALIZED is asked again once its last
capture is older than ``asked_before``, while its FIRST usable finalized capture (the one
durable anchor, also read by ``first_finalized_at``) is at or after ``finalized_since``. The rows go into a throwaway schema holding copies of ``alpha_event_ledger`` and
``venue_determination`` (``LIKE ... INCLUDING ALL``: no foreign keys, no append-only
trigger), dropped afterwards, so nothing lands in the shared tables.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from .test_live_gate_decisions_pg import _local_sequences, _SchemaDb, _unavailable

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=45)
ASKED_BEFORE = NOW - timedelta(days=7)
US = timedelta(microseconds=1)
_TABLES = ("alpha_event_ledger", "venue_determination")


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
            for table in _TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    _unavailable(f"public.{table} absent (its migration is not applied)")
            cur.execute(f"CREATE SCHEMA {schema}")
            for table in _TABLES:
                cur.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
                _local_sequences(cur, schema, table)
        admin.commit()
        yield _SchemaDb(url, schema)
    finally:
        admin.rollback()
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.commit()
        admin.close()


def _settled(sdb: _SchemaDb, contract: str, settled_at: datetime, *, domain: str = "weather",
             backtest: bool = False) -> None:  # fmt: skip
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "contract_id, predicted_prob, predicted_at, settled_at, outcome, quarantined, "
            "is_backtest) VALUES (%s, 'weather_v2', 2, %s, %s, 0.5, %s, %s, TRUE, FALSE, %s)",
            (str(uuid.uuid4()), domain, contract, settled_at - timedelta(days=1), settled_at,
             backtest),
        )  # fmt: skip


def _captured(sdb: _SchemaDb, contract: str, at: datetime, *, status: str = "finalized",
              fetch_error: str | None = None) -> None:  # fmt: skip
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO venue_determination (determination_id, venue_ticker, "
            "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
            "http_status, fetch_error, attachment, source_url) VALUES "
            "(%s, %s, %s, 'weather', 'kalshi', 'yes', %s, %s, 200, %s, 'confirmed', "
            "'https://example.invalid')",
            (str(uuid.uuid4()), contract, contract, status, at, fetch_error),
        )


def _due(sdb: _SchemaDb, *, limit: int = 100) -> list[str]:
    from sibyl.reality.determination_store import finalized_due_for_reask

    return finalized_due_for_reask(
        "weather", finalized_since=SINCE, asked_before=ASKED_BEFORE, limit=limit, db=sdb
    )


def test_a_finalized_settled_market_is_due_once_its_last_capture_is_old_enough() -> None:
    with _schema() as sdb:
        cases = {
            "KXT-DUE": (NOW - timedelta(days=10), "finalized", None),  # asked 10 d ago
            "KXT-RECENT": (NOW - timedelta(days=6), "finalized", None),  # asked 6 d ago
            "KXT-AT": (ASKED_BEFORE, "finalized", None),  # asked exactly at the bound
            "KXT-JUST": (ASKED_BEFORE + US, "finalized", None),  # a microsecond after it
            "KXT-DETERMINED": (NOW - timedelta(days=10), "determined", None),  # never final
            "KXT-UNUSABLE": (NOW - timedelta(days=10), "finalized", "boom"),  # not usable
        }
        for contract, (at, status, err) in cases.items():
            _settled(sdb, contract, NOW - timedelta(days=12))
            _captured(sdb, contract, at, status=status, fetch_error=err)
        # Outside the arm: first finalized before the window; a backtest row; another domain.
        _settled(sdb, "KXT-OLD", SINCE - US)
        _captured(sdb, "KXT-OLD", NOW - timedelta(days=50))
        _settled(sdb, "KXT-BACKTEST", NOW - timedelta(days=12), backtest=True)
        _captured(sdb, "KXT-BACKTEST", NOW - timedelta(days=10))
        _settled(sdb, "KXT-CRYPTO", NOW - timedelta(days=12), domain="crypto")
        _captured(sdb, "KXT-CRYPTO", NOW - timedelta(days=10))
        assert set(_due(sdb)) == {"KXT-DUE", "KXT-AT"}


def test_the_window_runs_from_the_first_finalized_capture_from_both_sides() -> None:
    with _schema() as sdb:
        _settled(sdb, "KXT-IN", NOW - timedelta(days=50))
        _captured(sdb, "KXT-IN", SINCE)  # first finalized AT the window's start: in
        _settled(sdb, "KXT-OUT", NOW - timedelta(days=50))
        _captured(sdb, "KXT-OUT", SINCE - US)
        # Re-asked finalized 9 days ago, FIRST finalized 50 days ago: the anchor is the
        # first one (the earliest), so it is out, however recent its latest answer.
        _settled(sdb, "KXT-REASKED", NOW - timedelta(days=51))
        _captured(sdb, "KXT-REASKED", NOW - timedelta(days=50))
        _captured(sdb, "KXT-REASKED", NOW - timedelta(days=9))
        assert _due(sdb) == ["KXT-IN"]


def test_a_late_first_finalization_is_still_re_asked() -> None:
    """Panel round 1 (OpenAI, Grok, Kimi): settled on a DETERMINED verdict 60 days ago, its
    first FINALIZED capture 20 days ago. Anchored on the settlement, it got no re-ask at
    all; anchored on the first finalized capture, it is inside its window. The converse:
    settled 10 days ago but first finalized 46 days ago is out."""
    with _schema() as sdb:
        _settled(sdb, "KXT-LATE", NOW - timedelta(days=60))
        _captured(sdb, "KXT-LATE", NOW - timedelta(days=59), status="determined")
        _captured(sdb, "KXT-LATE", NOW - timedelta(days=20))
        _captured(sdb, "KXT-LATE", NOW - timedelta(days=10))  # its latest ask
        _settled(sdb, "KXT-EARLY", NOW - timedelta(days=10))
        _captured(sdb, "KXT-EARLY", NOW - timedelta(days=46))
        assert _due(sdb) == ["KXT-LATE"]


def test_the_anchor_read_is_the_first_usable_finalized_capture() -> None:
    from sibyl.reality.determination_store import first_finalized_at

    with _schema() as sdb:
        _captured(sdb, "KXT-A", NOW - timedelta(days=30), status="determined")
        _captured(sdb, "KXT-A", NOW - timedelta(days=25), fetch_error="boom")  # unusable
        _captured(sdb, "KXT-A", NOW - timedelta(days=20))
        _captured(sdb, "KXT-A", NOW - timedelta(days=5))
        _captured(sdb, "KXT-B", NOW - timedelta(days=3), status="determined")
        got = first_finalized_at(["KXT-A", "KXT-B", "KXT-NONE"], db=sdb)
        assert got == {"KXT-A": NOW - timedelta(days=20)}


def test_a_newer_capture_of_any_kind_makes_it_not_due() -> None:
    """The bound reads the LATEST capture: a finalized answer 10 days ago followed by a
    fetch error 2 days ago was asked 2 days ago (the queue moves on)."""
    with _schema() as sdb:
        _settled(sdb, "KXT-A", NOW - timedelta(days=12))
        _captured(sdb, "KXT-A", NOW - timedelta(days=10))
        _captured(sdb, "KXT-A", NOW - timedelta(days=2), fetch_error="404")
        assert _due(sdb) == []


def test_least_recently_asked_first_under_the_limit() -> None:
    with _schema() as sdb:
        for contract, days in (("KXT-NEWER", 8), ("KXT-OLDEST", 20), ("KXT-MIDDLE", 12)):
            _settled(sdb, contract, NOW - timedelta(days=21))
            _captured(sdb, contract, NOW - timedelta(days=days))
        assert _due(sdb) == ["KXT-OLDEST", "KXT-MIDDLE", "KXT-NEWER"]
        assert _due(sdb, limit=1) == ["KXT-OLDEST"]
