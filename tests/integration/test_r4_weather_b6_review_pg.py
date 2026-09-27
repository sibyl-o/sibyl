"""ADR-026 R4, weather, branch B6: a market under outcome review, through REAL Postgres.

Rule 7.1 lets the venue review an outcome, and its API reports the review as the market
statuses ``disputed`` and ``amended`` (OpenAPI v3.31.0; the R4 weather research, §1.5-1.6).
The ruling on #2394 (tau, 2026-09-27): any capture showing a review status BLOCKS
labelling, the 24 h fallback included, until a LATER ``finalized`` capture; the block is
named.

Why this file, and not the unit suite: the review statuses are dropped by the status
FILTERs of ``_VERDICTS_FOR_TICKERS`` (``determination_store.py``) in SQL, before any row
dict exists. The unit fakes return pre-aggregated ``final_verdicts`` /
``determined_verdicts`` and cannot see a ``disputed`` capture at all, so only the real
query can fail here. The unit half of the branches is
``tests/unit/reality/test_r4_weather_settlement_branches.py``.

UNHANDLED today: the ``xfail(strict=True, raises=AssertionError)`` cases assert the
REQUIRED behaviour, so the fix turns them XPASS and red. A broken precondition raises
``_PreconditionError``, never an AssertionError, so it is a real failure. Each xfail has a
CONTROL that passes today and after the fix.

Isolation. ``venue_determination`` is append-only (a trigger refuses DELETE), so every row
is inserted and read inside ONE transaction on one borrowed connection, then rolled back:
no rows are left behind. The table's primary key is a uuid, so no sequence advances. The
guard admits exactly the two test databases, by the configured name AND the connected one.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

pytestmark = pytest.mark.integration

#: The ONLY databases this file may write to (rows are rolled back): the local dev test
#: database, and CI's throwaway integration service (.github/workflows/integration.yml:35
#: POSTGRES_DB and :46 DB_NAME, both sibyl_test). Named exactly, never a pattern.
TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})
DOMAIN = "weather"
T0 = datetime(2026, 9, 27, 9, 0, tzinfo=UTC)  # the first (determined) capture
NOW = T0 + timedelta(hours=30)  # past the 24 h fallback for a determined-only verdict

#: The branch as the venue would report it: determined YES, then under review (disputed),
#: then amended to NO by the committee, and not yet finalized.
REVIEW = (
    ("yes", "determined", T0),
    ("yes", "disputed", T0 + timedelta(hours=2)),
    ("no", "amended", T0 + timedelta(hours=20)),
)


class _PreconditionError(RuntimeError):
    """A broken precondition of an xfail test: never counted as the expected failure."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise _PreconditionError(message)


def _not_a_test_database(name: Any) -> str | None:
    if name in TEST_DATABASES:
        return None
    return f"run only against {' or '.join(sorted(TEST_DATABASES))}, not {name!r}"


@pytest.fixture(scope="module")
def sibyl_db():
    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    try:
        database = SibylDatabase(SibylDatabaseConfig.from_env())
        if database.fetch_one_dict("SELECT 1 AS n") is None:
            pytest.skip("database returned no row")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"database not available: {exc}")
    row = database.fetch_one_dict(
        "SELECT to_regclass('public.venue_determination') IS NOT NULL AS present"
    )
    if not row or not row["present"]:
        pytest.skip("venue_determination absent: run `alembic upgrade head`")
    yield database
    database.close()


class _Tx:
    """``venue_verdicts``' ``db.fetch_all_dicts`` over one cursor, inside the transaction."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def fetch_all_dicts(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.cur.execute(sql, params)
        cols = [c[0] for c in self.cur.description]
        return [dict(zip(cols, row, strict=True)) for row in self.cur.fetchall()]


def _verdicts(
    sibyl_db: Any, captures: tuple[tuple[str, str, datetime], ...]
) -> tuple[str, Any, Any]:
    """Insert ``captures`` (result, status, fetched_at) for one fresh ticker, read them back
    through the REAL query, then roll back. Returns (ticker, VenueVerdicts, settleable at
    NOW)."""
    from sibyl.reality.determination_store import settleable, venue_verdicts

    why = _not_a_test_database(os.environ.get("DB_NAME"))
    assert why is None, why
    ticker = f"KXTESTR4B6{uuid.uuid4().hex[:8].upper()}-B68.5"
    with sibyl_db.get_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT current_database()")
        connected = _not_a_test_database(cur.fetchone()[0])
        assert connected is None, f"connected database: {connected}"
        for result, status, at in captures:
            cur.execute(
                "INSERT INTO venue_determination (determination_id, venue_ticker, "
                "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
                "http_status, fetch_error, attachment, source_url) VALUES "
                "(%s, %s, %s, %s, 'kalshi', %s, %s, %s, 200, NULL, 'confirmed', "
                "'https://example.invalid')",
                (str(uuid.uuid4()), ticker, ticker, DOMAIN, result, status, at),
            )
        verdicts = venue_verdicts([ticker], domain=DOMAIN, db=_Tx(cur))
        conn.rollback()
    return ticker, verdicts, settleable(verdicts, ticker, now=NOW)


@pytest.mark.parametrize(
    "captures",
    [
        pytest.param(REVIEW, id="determined-then-disputed-then-amended"),
        pytest.param(
            (("yes", "finalized", T0), ("yes", "disputed", T0 + timedelta(hours=2))),
            id="finalized-then-disputed",
        ),
    ],
)
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="#2394: a capture at a review status (disputed/amended) blocks labelling, the "
    "24h fallback included, until a LATER finalized capture; the block is named",
)
def test_a_market_under_review_is_never_labelled_on_its_pre_review_verdict(
    sibyl_db: Any, captures: tuple[tuple[str, str, datetime], ...]
) -> None:
    ticker, v, settle = _verdicts(sibyl_db, captures)
    _require(v.lookup_failed is False, "the verdict read failed")
    assert settle is None, f"settled on the pre-review verdict: {settle}"
    assert ticker not in v.decided, f"decided while under review: {v.decided}"


def test_control_without_a_review_the_24h_fallback_settles(sibyl_db: Any) -> None:
    """The same determined capture with no review status: past 24 h it settles under the
    named fallback, today and after #2394. So the xfail above tests the REVIEW, not the
    fallback."""
    from sibyl.reality.determination_store import SETTLE_REASON_UNFINALIZED

    ticker, v, settle = _verdicts(sibyl_db, (REVIEW[0],))
    assert v.decided == {ticker: True}
    assert settle == (True, SETTLE_REASON_UNFINALIZED)


def test_control_a_later_finalized_capture_releases_the_review(sibyl_db: Any) -> None:
    """The ruling's release: once a finalized capture follows the review, the finalized
    verdict (the committee's NO here) is the verdict, today and after #2394."""
    from sibyl.reality.determination_store import SETTLE_REASON_FINAL

    released = (*REVIEW, ("no", "finalized", T0 + timedelta(hours=26)))
    ticker, v, settle = _verdicts(sibyl_db, released)
    assert v.decided == {ticker: False}
    assert settle == (False, SETTLE_REASON_FINAL)
