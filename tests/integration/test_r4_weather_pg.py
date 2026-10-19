"""ADR-026 R4, weather: the settlement branches whose seam is SQL, through REAL Postgres.

A row-dict fake cannot run SQL, so a unit test through one asserts a proxy wherever the
behaviour lives in a query. These run the real queries on rows the real store writes:

* B6 (#2394), a market under outcome review. Rule 7.1 lets the venue review an outcome,
  and its API reports the review as the market statuses ``disputed`` and ``amended``
  (OpenAPI v3.31.0; the R4 weather research, §1.5-1.6). Until #2394 those statuses were
  dropped by the status FILTERs of ``_VERDICTS_FOR_TICKERS`` (``determination_store.py``)
  before any row dict existed. The ruling (tau, 2026-09-27), now handled: any capture at a
  review status BLOCKS labelling, the 24 h fallback included, until a LATER ``finalized``
  capture, and the block is named (``VenueVerdicts.under_review``).
* B3 (#2393), the agreement check's ORPHAN count (``_VENUE_SETTLED_SQL``) and a
  ``result='scalar'`` capture.
* B4 (#2395), a verdict the venue publishes after 24 h, swept with the store INSERTing the
  real rows and the settler reading them back through the real query.
* B11, a removed market's two shapes (a 404, and ``finalized`` with no result), recorded
  by the real store and read by the scorer's own legs and verdict queries.

The unit half of the branches is ``tests/unit/r4/test_r4_weather_settlement_branches.py``.

XFAIL DISCIPLINE (``tests/unit/r4/r4_xfail.py``): an unhandled branch is
``xfail(strict=True, raises=RequirementUnmet)``, and only the assertions inside its
``with requirement():`` block can raise that. A broken precondition, including a wrong
database, raises ``PreconditionError``; a seam's own AssertionError stays a plain one.
Neither is ever the expected failure.

ISOLATION. Every row is inserted and read inside ONE transaction on one borrowed
connection, and :func:`_transaction` rolls it back in a ``finally`` (``get_connection``
rolls back again on exit, ``sibyl/db.py``), so a failure mid-test leaves no row:
``venue_determination`` is append-only (a trigger refuses DELETE), so a leaked row would be
permanent. Its key is a uuid, so no sequence advances. The guard admits exactly the two
test databases, by the configured name AND the connected one. A test on the venue's real
tickers first requires that no row for them exists, so a row left by anything else is a
PreconditionError, never a silently different read.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from unit.r4 import r4_xfail
from unit.r4 import test_r4_weather_settlement_branches as r4
from unit.reality import test_kalshi_determination as decode_seam
from unit.research import test_weather_venue_fitness as scorer_seam
from unit.scripts import test_check_determination_agreement as agreement_seam

pytestmark = pytest.mark.integration

PreconditionError = r4_xfail.PreconditionError
RequirementUnmet = r4_xfail.RequirementUnmet
require = r4_xfail.require
requirement = r4_xfail.requirement

#: The ONLY databases this file may write to (rows are rolled back): the local dev test
#: database, and CI's throwaway integration service (.github/workflows/integration.yml:35
#: POSTGRES_DB and :46 DB_NAME, both sibyl_test). Named exactly, never a pattern.
TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})
DOMAIN = "weather"
T0 = datetime(2026, 9, 27, 9, 0, tzinfo=UTC)  # the first (determined) capture
NOW = T0 + timedelta(hours=30)  # past the 24 h fallback for a determined-only verdict

#: B6 as the venue would report it: determined YES, then under review (disputed), then
#: amended to NO by the committee, and not yet finalized.
REVIEW = (
    ("yes", "determined", T0),
    ("yes", "disputed", T0 + timedelta(hours=2)),
    ("no", "amended", T0 + timedelta(hours=20)),
)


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
    """The handle the store, the settler and the scorer take (``execute`` and
    ``fetch_all_dicts``), over one cursor inside the test's transaction."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def execute(self, sql: str, params: Any = None) -> None:
        self.cur.execute(sql, params)

    def fetch_all_dicts(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.cur.execute(sql, params)
        cols = [c[0] for c in self.cur.description]
        return [dict(zip(cols, row, strict=True)) for row in self.cur.fetchall()]


@contextmanager
def _transaction(sibyl_db: Any) -> Iterator[_Tx]:
    """One guarded transaction, ALWAYS rolled back, whatever the body does."""
    why = _not_a_test_database(os.environ.get("DB_NAME"))
    require(why is None, str(why))
    with sibyl_db.get_connection() as conn:
        try:
            cur = conn.cursor()
            cur.execute("SELECT current_database()")
            connected = _not_a_test_database(cur.fetchone()[0])
            require(connected is None, f"connected database: {connected}")
            yield _Tx(cur)
        finally:
            conn.rollback()


def _require_absent(tx: _Tx, tickers: Iterable[str]) -> None:
    rows = tx.fetch_all_dicts(
        "SELECT DISTINCT requested_ticker FROM venue_determination "
        "WHERE requested_ticker = ANY(%s)",
        (sorted(tickers),),
    )
    present = [r["requested_ticker"] for r in rows]
    require(not present, f"rows for these tickers already exist: {present}")


def _insert(tx: _Tx, ticker: str, result: str, status: str, at: datetime, *,
            fetch_error: str | None = None, attachment: str = "confirmed") -> None:  # fmt: skip
    tx.execute(
        "INSERT INTO venue_determination (determination_id, venue_ticker, "
        "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
        "http_status, fetch_error, attachment, source_url) VALUES "
        "(%s, %s, %s, %s, 'kalshi', %s, %s, %s, 200, %s, %s, "
        "'https://example.invalid')",
        (str(uuid.uuid4()), ticker, ticker, DOMAIN, result, status, at, fetch_error,
         attachment),
    )  # fmt: skip


def _record(tx: _Tx, det: Any) -> None:
    """Through the REAL store."""
    from sibyl.reality.determination_store import DeterminationStore

    require(DeterminationStore(tx).record(det, domain=DOMAIN), f"not recorded: {det}")


# ══ the guard and the rollback (round 2, tau items 1-2) ═══════════════════════════


def test_a_wrong_configured_database_is_a_precondition_error_never_an_xfail(monkeypatch):
    """Not a database test: the guard refuses before any connection is borrowed."""
    monkeypatch.setenv("DB_NAME", "sibyl")
    with pytest.raises(PreconditionError, match="not 'sibyl'"):
        with _transaction(object()):
            pass
    assert not issubclass(PreconditionError, AssertionError)


def test_a_wrong_connected_database_is_a_precondition_error_and_rolls_back(monkeypatch):
    """The configured name passes, the connected one does not: refused, and the
    connection is still rolled back."""
    monkeypatch.setenv("DB_NAME", "sibyl_test")

    class _Cur:
        def execute(self, sql: str, params: Any = None) -> None:
            pass

        def fetchone(self) -> tuple[str]:
            return ("sibyl",)

    class _Conn:
        rolled_back = 0

        def cursor(self) -> _Cur:
            return _Cur()

        def rollback(self) -> None:
            self.rolled_back += 1

    conn = _Conn()

    class _Db:
        @contextmanager
        def get_connection(self) -> Iterator[_Conn]:
            yield conn

    with pytest.raises(PreconditionError, match="connected database"):
        with _transaction(_Db()):
            pass
    assert conn.rolled_back == 1


def test_a_failure_mid_transaction_leaves_no_row(sibyl_db):
    ticker = f"KXTESTR4RB{uuid.uuid4().hex[:8].upper()}-B68.5"
    with pytest.raises(RuntimeError, match="mid-test"):
        with _transaction(sibyl_db) as tx:
            _insert(tx, ticker, "yes", "finalized", T0)
            raise RuntimeError("mid-test")
    row = sibyl_db.fetch_one_dict(
        "SELECT count(*) AS n FROM venue_determination WHERE requested_ticker = %s", (ticker,)
    )
    assert row is not None and row["n"] == 0


#: Every R4 xfail in this file (see the unit half's discipline tests for the rest). B3
#: (#2393) and B6 (#2394) were its two; both are handled, so none remains. A PLAIN
#: assignment: scripts/check_r4.py reads the registry as an ``ast.Assign``, and an
#: annotated one reads as "no readable EXPECTED_XFAILS" (R4 then FAILs closed).
EXPECTED_XFAILS = frozenset()


def test_every_collected_xfail_expects_only_the_requirement(request):
    """Round 3: the COLLECTED items' EFFECTIVE markers, not this module's decorators."""
    here = Path(__file__)
    mine = [i for i in request.session.items if Path(str(i.path)) == here]
    require(any(i.nodeid == request.node.nodeid for i in mine), "this file was not collected")
    assert r4_xfail.bad_xfails(mine) == []
    marked = {i.originalname for i in mine if next(i.iter_markers("xfail"), None) is not None}
    assert marked <= EXPECTED_XFAILS, f"an xfail was added: {marked - EXPECTED_XFAILS}"
    expected_here = {i.originalname for i in mine} & EXPECTED_XFAILS
    assert expected_here <= marked, f"an xfail was removed: {expected_here - marked}"


# ══ B6: a market under outcome review ═════════════════════════════════════════════


def _verdicts(
    sibyl_db: Any, captures: tuple[tuple[str, str, datetime], ...]
) -> tuple[str, Any, Any]:
    """Insert ``captures`` (result, status, fetched_at) for one fresh ticker, read them back
    through the REAL query, then roll back. Returns (ticker, VenueVerdicts, settleable at
    NOW)."""
    from sibyl.reality.determination_store import settleable, venue_verdicts

    ticker = f"KXTESTR4B6{uuid.uuid4().hex[:8].upper()}-B68.5"
    with _transaction(sibyl_db) as tx:
        for result, status, at in captures:
            _insert(tx, ticker, result, status, at)
        verdicts = venue_verdicts([ticker], domain=DOMAIN, db=tx)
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
def test_b6_a_market_under_review_is_never_labelled_on_its_pre_review_verdict(
    sibyl_db: Any, captures: tuple[tuple[str, str, datetime], ...]
) -> None:
    ticker, v, settle = _verdicts(sibyl_db, captures)
    require(v.lookup_failed is False, "the verdict read failed")
    with requirement():
        assert settle is None, f"settled on the pre-review verdict: {settle}"
        assert ticker not in v.decided, f"decided while under review: {v.decided}"
    assert v.under_review == frozenset({ticker})  # the block is NAMED (#2394)


def test_b6_control_without_a_review_the_24h_fallback_settles(sibyl_db: Any) -> None:
    """The same determined capture with no review status: past 24 h it settles under the
    named fallback, today and after #2394. So the review test above (B6's former strict
    xfail) tests the REVIEW, not the fallback."""
    from sibyl.reality.determination_store import SETTLE_REASON_UNFINALIZED

    ticker, v, settle = _verdicts(sibyl_db, (REVIEW[0],))
    assert v.decided == {ticker: True}
    assert settle == (True, SETTLE_REASON_UNFINALIZED)


def test_b6_control_a_later_finalized_capture_releases_the_review(sibyl_db: Any) -> None:
    """The ruling's release: once a finalized capture follows the review, the finalized
    verdict (the committee's NO here) is the verdict, today and after #2394."""
    from sibyl.reality.determination_store import SETTLE_REASON_FINAL

    released = (*REVIEW, ("no", "finalized", T0 + timedelta(hours=26)))
    ticker, v, settle = _verdicts(sibyl_db, released)
    assert v.decided == {ticker: False}
    assert settle == (False, SETTLE_REASON_FINAL)


def _review_read(sibyl_db: Any, rows: tuple[tuple[Any, ...], ...], *, as_of: Any = None) -> Any:
    """Insert ``rows`` ((result, status, at[, fetch_error, attachment])) for one fresh
    ticker and read them back through the REAL query, optionally as of an instant."""
    from sibyl.reality.determination_store import venue_verdicts

    ticker = f"KXTESTR4B6{uuid.uuid4().hex[:8].upper()}-B68.5"
    with _transaction(sibyl_db) as tx:
        for result, status, at, *rest in rows:
            err, att = (rest + [None, "confirmed"])[:2] if rest else (None, "confirmed")
            _insert(tx, ticker, result, status, at, fetch_error=err, attachment=att)
        v = venue_verdicts([ticker], domain=DOMAIN, db=tx, as_of=as_of)
    require(v.lookup_failed is False, "the verdict read failed")
    return ticker, v


def test_b6_a_review_with_an_empty_result_still_blocks(sibyl_db: Any) -> None:
    """The schema's ``result`` enum allows ``''``: a review is the STATUS. The statement
    admits a confirmed, error-free review row whatever its result."""
    ticker, v = _review_read(sibyl_db, (REVIEW[0], ("", "disputed", T0 + timedelta(hours=2))))
    assert v.under_review == frozenset({ticker}) and ticker not in v.decided


@pytest.mark.parametrize(
    ("final_after", "released"),
    [(timedelta(0), False), (timedelta(microseconds=1), True)],
    ids=["finalized-at-the-same-instant", "a-microsecond-later"],
)
def test_b6_only_a_strictly_later_finalized_capture_releases(
    sibyl_db: Any, final_after: timedelta, released: bool
) -> None:
    review_at = T0 + timedelta(hours=2)
    ticker, v = _review_read(
        sibyl_db,
        (REVIEW[0], ("yes", "disputed", review_at), ("no", "finalized", review_at + final_after)),
    )
    if released:
        assert v.decided == {ticker: False} and v.under_review == frozenset()
    else:
        assert v.under_review == frozenset({ticker}) and ticker not in v.decided


def test_b6_an_amended_capture_alone_blocks(sibyl_db: Any) -> None:
    """``amended`` is a review status in its own right, not only after ``disputed``."""
    ticker, v = _review_read(
        sibyl_db, (("yes", "finalized", T0), ("no", "amended", T0 + timedelta(hours=3)))
    )
    assert v.under_review == frozenset({ticker})


def test_b6_a_review_after_the_release_blocks_again(sibyl_db: Any) -> None:
    """The LATEST review counts: reviewed, finalized, then reviewed again is blocked."""
    ticker, v = _review_read(
        sibyl_db,
        (
            ("yes", "disputed", T0),
            ("no", "finalized", T0 + timedelta(hours=5)),
            ("no", "disputed", T0 + timedelta(hours=9)),
        ),
    )
    assert v.under_review == frozenset({ticker})


def test_b6_the_latest_finalized_capture_releases_a_review_between_two(sibyl_db: Any) -> None:
    """Finalized YES, reviewed, then finalized NO by the committee: the LATEST finalized
    capture is after the review, so it releases (two disagreeing finalized captures then
    read as a contradiction, never resolved by recency)."""
    ticker, v = _review_read(
        sibyl_db,
        (
            ("yes", "finalized", T0),
            ("yes", "disputed", T0 + timedelta(hours=2)),
            ("no", "finalized", T0 + timedelta(hours=26)),
        ),
    )
    assert v.under_review == frozenset() and v.contradictory == frozenset({ticker})


def test_b6_a_later_finalized_capture_with_no_result_releases_into_unreadable(
    sibyl_db: Any,
) -> None:
    """Panel G3: the release clock reads every confirmed, error-free finalized row, so a
    later finalized '' releases the block; the venue's word is then nothing we can score,
    never the pre-review verdict."""
    ticker, v = _review_read(sibyl_db, (*REVIEW, ("", "finalized", T0 + timedelta(hours=26))))
    assert v.under_review == frozenset() and v.decided == {}
    assert v.unreadable == frozenset({ticker})


@pytest.mark.parametrize(
    ("fetch_error", "attachment"),
    [("http 503", "confirmed"), (None, "unverifiable")],
    ids=["a-failed-fetch", "another-market's-answer"],
)
def test_b6_control_a_later_finalized_row_that_is_not_this_market_s_word_does_not_release(
    sibyl_db: Any, fetch_error: Any, attachment: str
) -> None:
    ticker, v = _review_read(
        sibyl_db,
        (*REVIEW, ("no", "finalized", T0 + timedelta(hours=26), fetch_error, attachment)),
    )
    assert v.under_review == frozenset({ticker})


def test_b6_control_a_finalized_capture_with_no_result_alone_is_still_absent(
    sibyl_db: Any,
) -> None:
    """The R4 B11 shape (finalized, no result), now ADMITTED for the release clock: with no
    review it is absent, exactly as before."""
    ticker, v = _review_read(sibyl_db, (("", "finalized", T0),))
    assert ticker not in v.decided and ticker not in v.unreadable
    assert v.under_review == frozenset()


def test_b6_a_later_determined_capture_does_not_release(sibyl_db: Any) -> None:
    """The ruling: only a LATER finalized capture releases the review."""
    ticker, v = _review_read(
        sibyl_db,
        (*REVIEW, ("no", "determined", T0 + timedelta(hours=22))),
    )
    assert v.under_review == frozenset({ticker})


@pytest.mark.parametrize(
    ("fetch_error", "attachment"),
    [("http 503", "confirmed"), (None, "unverifiable")],
    ids=["a-failed-fetch", "another-market's-answer"],
)
def test_b6_control_a_review_row_that_is_not_this_market_s_word_does_not_block(
    sibyl_db: Any, fetch_error: Any, attachment: str
) -> None:
    ticker, v = _review_read(
        sibyl_db,
        (("yes", "finalized", T0), ("yes", "disputed", T0 + timedelta(hours=2), fetch_error,
                                    attachment)),
    )  # fmt: skip
    assert v.decided == {ticker: True} and v.under_review == frozenset()


@pytest.mark.parametrize(
    ("as_of", "blocked"),
    [(T0 + timedelta(hours=2), True), (T0 + timedelta(hours=2) - timedelta(microseconds=1), False)],
    ids=["at-the-review", "a-microsecond-before"],
)
def test_b6_the_review_reads_as_of_the_instant_asked(
    sibyl_db: Any, as_of: datetime, blocked: bool
) -> None:
    """S3a-2a's as-of bound applies to review rows too: a review fetched after a look
    does not block that look's labels."""
    ticker, v = _review_read(
        sibyl_db,
        (("yes", "finalized", T0), ("yes", "disputed", T0 + timedelta(hours=2))),
        as_of=as_of,
    )
    assert (v.under_review == frozenset({ticker})) is blocked
    assert (ticker in v.decided) is (not blocked)


# ══ B3: the agreement check's orphan count sees a 'scalar' capture ══════════════════

B3_EVENT = "kxhighmia_26apr11"
B3_SCALAR = "KXHIGHMIA-26APR11-B80.5"
B3_NO = "KXHIGHMIA-26APR11-T76"


def _orphans_around_recording(sibyl_db: Any, ticker: str) -> tuple[int, int]:
    """The REAL orphan query (``_VENUE_SETTLED_SQL``) before and after the real store
    records ``ticker``'s decoded archive record. Its ledger row is OPEN (never settled),
    so a counted capture is an orphan; since 2026-10-18 a ticker with no ledger row at
    all is not (verify_semantics F3: there is nothing for our settler to resolve).
    Counted as a DELTA: other rows in the window are not this test's."""
    market = r4._listing(B3_EVENT, "archive_event")[ticker]
    sql = agreement_seam._mod()._VENUE_SETTLED_SQL
    since = datetime.now(UTC) - timedelta(hours=1)
    with _transaction(sibyl_db) as tx:
        _require_absent(tx, [ticker])
        model_id = f"__itest_b3_{uuid.uuid4().hex[:10]}"  # rolled back with the rest
        tx.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, %s, 1, '/dev/null', 'candidate')",
            (model_id, DOMAIN),
        )
        tx.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "contract_id, predicted_prob, predicted_at) VALUES (%s, %s, 1, %s, %s, 0.5, %s)",
            (str(uuid.uuid4()), model_id, DOMAIN, ticker, datetime.now(UTC) - timedelta(days=1)),
        )
        before = len(tx.fetch_all_dicts(sql, (DOMAIN, since)))
        _record(tx, r4._decode(market))
        after = len(tx.fetch_all_dicts(sql, (DOMAIN, since)))
    return before, after


def test_b3_the_orphan_query_counts_a_scalar_capture(sibyl_db: Any) -> None:
    det = r4._decode(r4._listing(B3_EVENT, "archive_event")[B3_SCALAR])
    require((det.venue_result, det.venue_status, det.is_usable) == ("scalar", "finalized", True),
            f"the fixture's scalar cell moved: {det}")  # fmt: skip
    before, after = _orphans_around_recording(sibyl_db, B3_SCALAR)
    with requirement():
        assert after == before + 1, "a finalized 'scalar' capture with no ledger row is no orphan"


def test_b3_control_a_no_capture_is_counted(sibyl_db: Any) -> None:
    """The same event's ``no`` cell, recorded the same way: counted today and after."""
    before, after = _orphans_around_recording(sibyl_db, B3_NO)
    assert after == before + 1


# ══ B4: a verdict published after 24 h, THROUGH the store ═════════════════════════


def _late(markets: dict[str, dict[str, Any]]) -> tuple[datetime, set[str]]:
    day_end = r4._day_end(next(iter(markets.values()))["event_ticker"])
    late = {
        t for t, m in markets.items() if r4._ts(m["settlement_ts"]) - day_end > timedelta(hours=24)
    }
    return day_end, late


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(r4.TestB4HoldForRevision.DEN, id="KXHIGHDEN-25AUG16-at-61.62h"),
        pytest.param(r4.TestB4HoldForRevision.MIA, id="KXHIGHMIA-26APR11-at-211.11h-scalar"),
    ],
)
def test_b4_a_verdict_published_after_24h_is_captured_and_used(
    sibyl_db: Any, monkeypatch: pytest.MonkeyPatch, case: tuple[str, list[float]]
) -> None:
    from sibyl.reality import determination_store as ds

    name, hours = case
    markets = r4._listing(name, "archive_event")
    day_end, late = _late(markets)
    require(bool(late), "the fixture lost its late cells")
    require(
        max(r4._ts(m["settlement_ts"]) for m in markets.values()) - day_end
        < ds.VENUE_SETTLEMENT_BOUND,
        "the case is past the bound",
    )
    with _transaction(sibyl_db) as tx:
        _require_absent(tx, markets)
        run = r4._run_sweeps(monkeypatch, markets, hours, db=tx)
    dead = run.trader._forecast_dead_letter.get("weather", set())
    # Everything the requirement reads is computed first: the block holds only assertions.
    never_reasked = sorted(
        t
        for t in late
        if not any(
            at >= r4._ts(markets[t]["settlement_ts"]) and t in batch for at, batch in run.batches
        )
    )
    binary = {t for t in late if markets[t]["result"] in ("yes", "no")}
    used = {t: run.settled.get(t, (None, None))[1] for t in binary}
    venue = {t: markets[t]["result"] == "yes" for t in binary}
    with requirement():
        assert late & dead == set(), f"dead-lettered: {sorted(late & dead)}"
        assert never_reasked == [], f"never re-asked after the venue settled: {never_reasked}"
        assert used == venue, f"not settled on the venue's verdict: {used} vs {venue}"


def test_b4_control_cells_settled_inside_the_window_settle_through_the_store(
    sibyl_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep's own path, end to end through Postgres: the two DEN cells the venue
    settled inside 24 h are captured, INSERTed, read back by the real query and settled on
    the venue's verdict at the first sweep after it."""
    from sibyl.reality import determination_store as ds

    name, hours = r4.TestB4HoldForRevision.DEN
    markets = r4._listing(name, "archive_event")
    day_end, late = _late(markets)
    early = set(markets) - late
    require(early == {"KXHIGHDEN-25AUG16-B87.5", "KXHIGHDEN-25AUG16-T85"}, f"early: {early}")
    read_through: list[Any] = []
    real_read = ds.venue_verdicts

    def spy(*args: Any, **kwargs: Any) -> Any:
        read_through.append(kwargs.get("db"))
        return real_read(*args, **kwargs)

    # Before the settler is built (it imports the reader when it is made).
    monkeypatch.setattr(ds, "venue_verdicts", spy)
    with _transaction(sibyl_db) as tx:
        _require_absent(tx, markets)
        run = r4._run_sweeps(monkeypatch, markets, hours, db=tx)
        stored = tx.fetch_all_dicts(
            "SELECT count(*) AS n FROM venue_determination WHERE requested_ticker = ANY(%s)",
            (sorted(markets),),
        )[0]["n"]
    assert stored == sum(len(batch) for _, batch in run.batches), "a capture was not stored"
    assert read_through and all(db is tx for db in read_through), "the settler read elsewhere"
    assert {t: v for t, v in run.settled.items() if t in early} == {
        t: (day_end + timedelta(hours=16.5), False) for t in early
    }


# ══ B11: a removed market's two shapes reach the scorer ═══════════════════════════

B11_LEG = r4.TestB11VoidOrRemoved.CHI


class _ScorerReads:
    """The scorer's three statements. The COHORT (our own ledger rows, which B11 is not
    about) comes from the unit seam's fake; the event LEGS and the VERDICTS, the two
    reads a capture decides, run as the real SQL on the rows the store just wrote."""

    def __init__(self, fake: Any, tx: _Tx) -> None:
        self.fake, self.tx = fake, tx

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        from sibyl.reality import determination_store as ds
        from sibyl.research import weather_fitness as wf

        if query is wf._COHORT_SQL:
            return self.fake.fetch_all_dicts(query, params)
        if query is wf._EVENT_LEGS_SQL or query is ds._VERDICTS_FOR_TICKERS:
            return self.tx.fetch_all_dicts(query, params)
        raise PreconditionError(f"unexpected statement: {query[:60]!r}")


def _b11_det(shape: str) -> Any:
    chi = r4._day26("CHI")
    if shape == "404":
        body = r4._fixture("kxhighmia_26apr11")["responses"]["live_ticker"]["response"]
        return r4.fetch_determination(
            # Removed: 404 from the live endpoint AND the archive.
            decode_seam._Client([decode_seam._Response(404, body)] * 2),
            B11_LEG,
            throttle_s=0.0,
        )
    if shape == "finalized-no-result":
        return r4._decode(r4._copy(chi[B11_LEG], result=""))
    return r4._decode(chi[B11_LEG])


def _score_recorded(sibyl_db: Any, shape: str) -> Any:
    events = {c: r4._day26(c) for c in ("CHI", "DEN", "LAX")}
    legs = {t: m for markets in events.values() for t, m in markets.items()}
    fake = scorer_seam._db_of(*(r4._event(markets) for markets in events.values()))
    with _transaction(sibyl_db) as tx:
        _require_absent(tx, legs)
        for ticker, market in legs.items():
            _record(tx, _b11_det(shape) if ticker == B11_LEG else r4._decode(market))
        return r4._score(_ScorerReads(fake, tx))


@pytest.mark.parametrize("shape", ["404", "finalized-no-result"])
def test_b11_each_shape_reaches_the_scorer_as_no_verdict(sibyl_db: Any, shape: str) -> None:
    """Each shape, recorded by the real store, is a LEG (the legs query sees its row) with
    NO verdict (the verdict query's usable filter drops it): the event is undecided and
    never labelled."""
    det = _b11_det(shape)
    require(det.is_usable is False, f"the {shape} shape decoded as usable: {det}")
    r = _score_recorded(sibyl_db, shape)
    assert "event_undecided=6" in r.notes, r.notes
    assert r.n_observations == 2


def test_b11_control_the_same_leg_with_its_verdict_is_scored(sibyl_db: Any) -> None:
    r = _score_recorded(sibyl_db, "finalized")
    assert r.n_observations == 3, r.notes


@pytest.mark.parametrize(
    ("later_value", "expected"),
    [("0.9900", 99), ("0.98", None)],
    ids=["the-same-price-is-fractional", "a-different-price-is-unreadable"],
)
def test_b6_a_price_under_review_is_blocked_then_reads_the_venues_exact_cents(
    sibyl_db: Any, later_value: str, expected: int | None
) -> None:
    """#2394 round 2 P2 (OpenAI-6, GLM-1, Kimi-1), on real PostgreSQL through the REAL
    statement: a market FINALIZED at a last fair price ('scalar', 0.9900), then put under
    review, is ``under_review``, never ``fractional``; as of an instant before the
    release it still is. A later finalized capture at the same price releases it into
    ``fractional`` at exactly 99 cents. At a different price the two finalized prices
    disagree, so it is ``unreadable`` (B3's rule), never a guessed price."""
    from sibyl.reality.determination_store import venue_verdicts

    ticker = f"KXTESTR4B6{uuid.uuid4().hex[:8].upper()}-B68.5"

    def ins(tx: _Tx, result: str, status: str, at: datetime, value: str | None) -> None:
        tx.execute(
            "INSERT INTO venue_determination (determination_id, venue_ticker, "
            "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
            "http_status, fetch_error, attachment, source_url, venue_settlement_value) "
            "VALUES (%s, %s, %s, %s, 'kalshi', %s, %s, %s, 200, NULL, 'confirmed', "
            "'https://example.invalid', %s)",
            (str(uuid.uuid4()), ticker, ticker, DOMAIN, result, status, at, value),
        )

    with _transaction(sibyl_db) as tx:
        ins(tx, "scalar", "finalized", T0, "0.9900")
        ins(tx, "", "disputed", T0 + timedelta(hours=1), None)
        reviewed = venue_verdicts([ticker], domain=DOMAIN, db=tx)
        ins(tx, "scalar", "finalized", T0 + timedelta(hours=2), later_value)
        released = venue_verdicts([ticker], domain=DOMAIN, db=tx)
        before = venue_verdicts([ticker], domain=DOMAIN, db=tx, as_of=T0 + timedelta(hours=1.5))
    require(not (reviewed.lookup_failed or released.lookup_failed), "a verdict read failed")
    assert reviewed.under_review == frozenset({ticker}) and reviewed.fractional == {}
    assert before.under_review == frozenset({ticker}) and before.fractional == {}
    assert released.under_review == frozenset()
    if expected is None:
        assert released.fractional == {} and released.unreadable == frozenset({ticker})
    else:
        assert released.fractional == {ticker: expected}
