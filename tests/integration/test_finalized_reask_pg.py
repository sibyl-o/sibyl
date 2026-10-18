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
from typing import Any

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
              fetch_error: str | None = None, domain: str = "weather") -> None:  # fmt: skip
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO venue_determination (determination_id, venue_ticker, "
            "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
            "http_status, fetch_error, attachment, source_url) VALUES "
            "(%s, %s, %s, %s, 'kalshi', 'yes', %s, %s, 200, %s, 'confirmed', "
            "'https://example.invalid')",
            (str(uuid.uuid4()), contract, contract, domain, status, at, fetch_error),
        )


def _due(sdb: _SchemaDb, *, limit: int = 100) -> list[str]:
    from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND, finalized_due_for_reask

    return finalized_due_for_reask(
        "weather",
        finalized_since=SINCE,
        review_since=NOW - VENUE_SETTLEMENT_BOUND,
        asked_before=ASKED_BEFORE,
        limit=limit,
        db=sdb,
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


def test_the_configured_arm_clock_is_the_first_finalized_and_the_last_capture() -> None:
    """``finalized_capture_timing`` (the live trader's configured arm, verify F2): the
    first USABLE FINALIZED capture and the last capture of ANY kind, in the domain; a
    ticker never finalized there is absent."""
    from sibyl.reality.determination_store import finalized_capture_timing

    with _schema() as sdb:
        _captured(sdb, "KXT-A", NOW - timedelta(days=30), status="determined")
        _captured(sdb, "KXT-A", NOW - timedelta(days=25), fetch_error="boom")  # unusable
        _captured(sdb, "KXT-A", NOW - timedelta(days=20))  # first finalized
        _captured(sdb, "KXT-A", NOW - timedelta(days=2), fetch_error="404")  # last capture
        _captured(sdb, "KXT-B", NOW - timedelta(days=3), status="determined")  # never final
        _captured(sdb, "KXT-C", NOW - timedelta(days=4), domain="economics")  # other domain
        got = finalized_capture_timing(
            ["KXT-A", "KXT-B", "KXT-C", "KXT-NONE"], domain="weather", db=sdb
        )
        assert got == {"KXT-A": (NOW - timedelta(days=20), NOW - timedelta(days=2))}
        econ = finalized_capture_timing(["KXT-A", "KXT-C"], domain="economics", db=sdb)
        assert econ == {"KXT-C": (NOW - timedelta(days=4), NOW - timedelta(days=4))}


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


# ══ #2394 panel G4: an OUTSTANDING outcome review is re-asked on its own cadence ═══════


def _review_due(sdb: _SchemaDb, *, limit: int = 100) -> list[str]:
    from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND, review_due_for_reask

    return review_due_for_reask(
        "weather",
        review_since=NOW - VENUE_SETTLEMENT_BOUND,
        asked_before=NOW - timedelta(hours=24),
        limit=limit,
        db=sdb,
    )


def test_an_outstanding_review_is_due_once_a_day_from_both_sides() -> None:
    """Finalized long ago (past #2396's 45-day window), then disputed: due once its last
    capture is 24 h old, AT the bound included, not a microsecond before it."""
    with _schema() as sdb:
        for contract, asked in (("KXT-DUE", NOW - timedelta(days=2)),
                                ("KXT-AT", NOW - timedelta(hours=24)),
                                ("KXT-JUST", NOW - timedelta(hours=24) + US)):  # fmt: skip
            _settled(sdb, contract, NOW - timedelta(days=60))
            _captured(sdb, contract, NOW - timedelta(days=59))
            _captured(sdb, contract, asked, status="disputed")
        assert set(_review_due(sdb)) == {"KXT-DUE", "KXT-AT"}


def test_the_review_episode_is_bounded_from_its_first_review_from_both_sides() -> None:
    """VENUE_SETTLEMENT_BOUND from the FIRST outstanding review: a venue that keeps
    answering `disputed` cannot extend it."""
    from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND

    with _schema() as sdb:
        start = NOW - VENUE_SETTLEMENT_BOUND
        for contract, first in (("KXT-IN", start), ("KXT-OUT", start - US)):
            _settled(sdb, contract, NOW - timedelta(days=60))
            _captured(sdb, contract, NOW - timedelta(days=59))
            _captured(sdb, contract, first, status="disputed")
            _captured(sdb, contract, NOW - timedelta(days=2), status="disputed")  # re-disputed
        assert _review_due(sdb) == ["KXT-IN"]


def test_a_released_or_unconfirmed_review_is_not_due() -> None:
    with _schema() as sdb:
        _settled(sdb, "KXT-RELEASED", NOW - timedelta(days=20))
        _captured(sdb, "KXT-RELEASED", NOW - timedelta(days=5), status="disputed")
        _captured(sdb, "KXT-RELEASED", NOW - timedelta(days=3))  # finalized after: released
        _settled(sdb, "KXT-FAILED", NOW - timedelta(days=20))
        _captured(sdb, "KXT-FAILED", NOW - timedelta(days=19))
        _captured(sdb, "KXT-FAILED", NOW - timedelta(days=3), status="disputed", fetch_error="503")
        assert _review_due(sdb) == []


# ══ #2394 panel G2: remediation neither corrects nor releases during a review ══════════


def _remediation() -> Any:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "remediate_weather_from_venue.py"
    spec = importlib.util.spec_from_file_location("remediate_wx_g2", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ledger(sdb: _SchemaDb, contract: str, *, outcome: bool, reason: str | None = None) -> None:
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "contract_id, predicted_prob, predicted_at, settled_at, outcome, quarantined, "
            "quarantine_reason, is_backtest) VALUES (%s, 'weather_v2', 2, 'weather', %s, 0.5, "
            "%s, %s, %s, %s, %s, FALSE)",
            (str(uuid.uuid4()), contract, NOW - timedelta(days=3), NOW - timedelta(days=2),
             outcome, reason is not None, reason),
        )  # fmt: skip


@pytest.mark.parametrize("reviewed", [True, False], ids=["under-review", "control-no-review"])
def test_remediation_skips_a_ticker_under_outcome_review(reviewed: bool) -> None:
    """Finalized YES, then disputed with an EMPTY result (it drops out of `_USABLE`): the
    newest usable capture is the pre-review YES. Under review, the disagreeing ledger row
    is not offered for correction and the quarantined one is not released; without the
    review (the CONTROL) both are."""
    script = _remediation()
    with _schema() as sdb:
        _captured(sdb, "KXT-WRONG", NOW - timedelta(days=2))  # finalized YES
        _ledger(sdb, "KXT-WRONG", outcome=False)
        _captured(sdb, "KXT-HELD", NOW - timedelta(days=2))
        _ledger(sdb, "KXT-HELD", outcome=True, reason="weather: venue returned HTTP 404 (x)")
        if reviewed:
            for contract in ("KXT-WRONG", "KXT-HELD"):
                with sdb.transaction() as conn, conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO venue_determination (determination_id, venue_ticker, "
                        "requested_ticker, domain, venue, venue_result, venue_status, "
                        "fetched_at, http_status, fetch_error, attachment, source_url) "
                        "VALUES (%s, %s, %s, 'weather', 'kalshi', '', 'disputed', %s, 200, "
                        "NULL, 'confirmed', 'https://example.invalid')",
                        (str(uuid.uuid4()), contract, contract, NOW - timedelta(days=1)),
                    )
        offered = {r["contract_id"] for r in sdb.fetch_all_dicts(
            script._LEDGER_VS_VENUE_SQL, ("weather", "weather"))}  # fmt: skip
        like = tuple(f"{pre}%" for pre in script._OWNED_REASON_PREFIXES)
        released = sdb.fetch_all_dicts(
            script._UNQUARANTINE_SQL, ("weather", like[0], like[1], "weather", "weather")
        )
        assert ("KXT-WRONG" in offered) is (not reviewed)
        assert (len(released) == 1) is (not reviewed)


def _cap(sdb: _SchemaDb, contract: str, at: datetime, status: str, result: str | None,
         *, requested: str | None = None, domain: str = "weather") -> None:  # fmt: skip
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO venue_determination (determination_id, venue_ticker, "
            "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
            "http_status, fetch_error, attachment, source_url) VALUES (%s, %s, %s, %s, "
            "'kalshi', %s, %s, %s, 200, NULL, 'confirmed', 'https://example.invalid')",
            (
                str(uuid.uuid4()),
                requested or contract,
                requested or contract,
                domain,
                result,
                status,
                at,
            ),
        )


_REVIEW_AT = NOW - timedelta(days=1)


@pytest.mark.parametrize(
    ("pre", "release", "acts", "held"),
    [
        ("finalized", None, False, True),
        ("finalized", ("finalized", "", timedelta(hours=12)), False, True),
        ("finalized", ("finalized", None, timedelta(hours=12)), False, True),
        ("determined", ("finalized", "", timedelta(hours=12)), False, True),
        # A price releases the review; the pre-review YES beside it is then CONTRADICTORY.
        ("finalized", ("finalized", "scalar", timedelta(hours=12)), False, False),
        ("finalized", ("finalized", "yes", timedelta(0)), False, True),
        ("finalized", ("other-ticker", "yes", timedelta(hours=12)), False, True),
        ("finalized", ("finalized", "yes", timedelta(microseconds=1)), True, False),
        ("finalized", ("no-review", None, None), True, False),
        # domain scope (round 2 low): only THIS domain's captures open or release a review
        ("finalized", ("other-domain-review", None, None), True, False),
        ("finalized", ("other-domain-release", "yes", timedelta(hours=12)), False, True),
    ],
    ids=[
        "open",
        "released-by-empty",
        "released-by-null",
        "determined-then-released-by-empty",
        "released-into-a-price",
        "finalized-at-the-same-instant",
        "another-tickers-finalized",
        "CONTROL-released-a-microsecond-later",
        "CONTROL-no-review",
        "another-domains-review-holds-nothing",
        "another-domains-finalized-releases-nothing",
    ],
)
def test_only_a_later_usable_finalized_capture_lets_remediation_act(pre, release, acts, held):
    """#2394 round 2 H1 + P1(b), on real PostgreSQL. Pre-review YES, a review at
    ``_REVIEW_AT`` (disputed, empty result), then the release under test. WRONG holds NO
    (correctable to YES), HELD is quarantined under an owned reason. Remediation corrects
    (offered and not contradictory, as ``main()`` filters) and releases ONLY when a later
    USABLE finalized capture follows the review, or there was no review. A later finalized
    '' / NULL, the same instant, or another ticker's finalized capture leaves both held by
    the review; a price releases it into a contradiction. Either way the pre-review YES is
    never written, and the report names the held tickers."""
    script = _remediation()
    with _schema() as sdb:
        for c in ("KXT-WRONG", "KXT-HELD"):
            _cap(sdb, c, _REVIEW_AT - timedelta(days=1), pre, "yes")
        _ledger(sdb, "KXT-WRONG", outcome=False)
        _ledger(sdb, "KXT-HELD", outcome=True, reason="weather: venue returned HTTP 404 (x)")
        kind = release[0] if release else None
        for c in ("KXT-WRONG", "KXT-HELD"):
            if kind == "other-domain-review":
                _cap(sdb, c, _REVIEW_AT, "disputed", "", domain="crypto")
            elif kind != "no-review":
                _cap(sdb, c, _REVIEW_AT, "disputed", "")
            if kind == "other-domain-release":
                _cap(sdb, c, _REVIEW_AT + release[2], "finalized", "yes", domain="crypto")
            if kind == "finalized":
                _cap(sdb, c, _REVIEW_AT + release[2], "finalized", release[1])
            elif kind == "other-ticker":
                _cap(sdb, c, _REVIEW_AT + release[2], "finalized", "yes", requested=f"{c}-X")
        offered = {r["contract_id"] for r in sdb.fetch_all_dicts(
            script._LEDGER_VS_VENUE_SQL, ("weather", "weather"))}  # fmt: skip
        contradictory = {r["requested_ticker"] for r in sdb.fetch_all_dicts(
            script._CONTRADICTORY_SQL, ("weather", "weather"))}  # fmt: skip
        like = tuple(f"{p}%" for p in script._OWNED_REASON_PREFIXES)
        released = sdb.fetch_all_dicts(
            script._UNQUARANTINE_SQL, ("weather", like[0], like[1], "weather", "weather")
        )
        named = {r["contract_id"] for r in sdb.fetch_all_dicts(
            script._UNDER_REVIEW_SQL, ("weather",))}  # fmt: skip
        assert ("KXT-WRONG" in offered - contradictory) is acts
        assert (len(released) == 1) is acts
        assert named == ({"KXT-WRONG", "KXT-HELD"} if held else set())


# ══ #2394 round 2 H3: the review TIMING every capture candidate is read for ════════════


def test_outstanding_review_timing_reads_the_episode_and_the_last_capture() -> None:
    """``outstanding_review_timing`` on real PostgreSQL: an outstanding review answers
    (its FIRST outstanding review capture, the ticker's LAST capture of any kind). Released,
    failed-fetch, unverifiable and other-domain reviews, and an unreviewed ticker, are
    absent."""
    from sibyl.reality.determination_store import outstanding_review_timing

    with _schema() as sdb:
        _captured(sdb, "KXT-OPEN", NOW - timedelta(days=4))  # finalized YES
        _captured(sdb, "KXT-OPEN", NOW - timedelta(days=3), status="disputed")
        _captured(sdb, "KXT-OPEN", NOW - timedelta(days=2), status="amended")
        _captured(sdb, "KXT-OPEN", NOW - timedelta(days=1), status="disputed", fetch_error="503")
        _captured(sdb, "KXT-RELEASED", NOW - timedelta(days=3), status="disputed")
        _captured(sdb, "KXT-RELEASED", NOW - timedelta(days=2))  # finalized later
        _captured(sdb, "KXT-FAILED", NOW - timedelta(days=3), status="disputed", fetch_error="x")
        _cap(sdb, "KXT-NONE", NOW - timedelta(days=3), "finalized", "yes")
        # a finalized capture at the review's own instant is not LATER: still outstanding
        _captured(sdb, "KXT-SAME", NOW - timedelta(days=3), status="disputed")
        _captured(sdb, "KXT-SAME", NOW - timedelta(days=3))
        # another domain's finalized capture releases nothing (the store reads one domain)
        _captured(sdb, "KXT-XDOM", NOW - timedelta(days=3), status="disputed")
        _cap(sdb, "KXT-XDOM", NOW - timedelta(days=2), "finalized", "yes", domain="crypto")
        with sdb.transaction() as conn, conn.cursor() as cur:
            for contract, attachment, domain in (("KXT-UNVERIFIABLE", "unverifiable", "weather"),
                                                 ("KXT-CRYPTO", "confirmed", "crypto")):  # fmt: skip
                cur.execute(
                    "INSERT INTO venue_determination (determination_id, venue_ticker, "
                    "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
                    "http_status, fetch_error, attachment, source_url) VALUES (%s, %s, %s, %s, "
                    "'kalshi', '', 'disputed', %s, 200, NULL, %s, 'https://example.invalid')",
                    (str(uuid.uuid4()), contract, contract, domain, NOW - timedelta(days=3),
                     attachment),
                )  # fmt: skip
        got = outstanding_review_timing(
            ["KXT-OPEN", "KXT-RELEASED", "KXT-FAILED", "KXT-NONE", "KXT-UNVERIFIABLE",
             "KXT-CRYPTO", "KXT-SAME", "KXT-XDOM"], domain="weather", db=sdb)  # fmt: skip
        # the episode's first OUTSTANDING review (day 3), the last capture of any kind (day 1,
        # the failed fetch included: the 24 h cadence runs from the last ASK)
        assert got == {
            "KXT-OPEN": (NOW - timedelta(days=3), NOW - timedelta(days=1)),
            "KXT-SAME": (NOW - timedelta(days=3), NOW - timedelta(days=3)),
            # its last capture is its own domain's (day 3), not the crypto one (day 2)
            "KXT-XDOM": (NOW - timedelta(days=3), NOW - timedelta(days=3)),
        }


# ══ #2394 round 3: ONE owner for a ticker under an OUTSTANDING review ══════════════════


def _arms(sdb: _SchemaDb) -> dict[str, list[str]]:
    from sibyl.reality.determination_store import uncaptured_settled_tickers

    return {
        "uncaptured": uncaptured_settled_tickers("weather", since=SINCE, limit=100, db=sdb),
        "review": _review_due(sdb),
        "reask": _due(sdb),
    }


def test_one_arm_owns_a_reviewed_ticker_from_both_sides_of_the_bound() -> None:
    """The ownership rule (``_UNCAPTURED_SETTLED``'s comment; round 3 H3-r3-1 and
    R3-REG-2), on real PostgreSQL. An OUTSTANDING review inside VENUE_SETTLEMENT_BOUND of
    its first review capture (AT the bound included) is the review arm's alone; a
    microsecond past it, the re-ask arm's if the venue finalized it, nobody's if not; the
    uncaptured arm holds neither. CONTROLS: a review released by an empty finalized result
    (no usable verdict, not outstanding) stays uncaptured; a review released by a usable
    one is re-asked; a determined-only ticker is uncaptured. Every ticker was last asked 8+
    days ago, so each cadence alone would offer it."""
    from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND

    at = NOW - VENUE_SETTLEMENT_BOUND
    histories: dict[str, tuple[tuple[datetime, str, str | None], ...]] = {
        "KXT-DET-REV-IN": ((NOW - timedelta(days=20), "determined", "yes"), (at, "disputed", "")),
        "KXT-DET-REV-PAST": ((NOW - timedelta(days=20), "determined", "yes"),
                             (at - US, "disputed", "")),
        "KXT-FIN-REV-IN": ((NOW - timedelta(days=20), "finalized", "yes"), (at, "disputed", "")),
        "KXT-FIN-REV-PAST": ((NOW - timedelta(days=20), "finalized", "yes"),
                             (at - US, "disputed", "")),
        "KXT-DET-RELEASED-EMPTY": ((NOW - timedelta(days=20), "determined", "yes"),
                                   (NOW - timedelta(days=15), "disputed", ""),
                                   (NOW - timedelta(days=14), "finalized", "")),
        "KXT-FIN-RELEASED": ((NOW - timedelta(days=20), "finalized", "yes"),
                             (NOW - timedelta(days=15), "disputed", ""),
                             (NOW - timedelta(days=9), "finalized", "yes")),
        "KXT-DET-ONLY": ((NOW - timedelta(days=9), "determined", "yes"),),
    }  # fmt: skip
    with _schema() as sdb:
        for contract, captures in histories.items():
            _settled(sdb, contract, NOW - timedelta(days=21))
            for at_, status, result in captures:
                _cap(sdb, contract, at_, status, result)
        arms = _arms(sdb)
        owners = {c: sorted(a for a, got in arms.items() if c in got) for c in histories}
        assert owners == {
            "KXT-DET-REV-IN": ["review"],
            "KXT-DET-REV-PAST": [],
            "KXT-FIN-REV-IN": ["review"],
            "KXT-FIN-REV-PAST": ["reask"],
            "KXT-DET-RELEASED-EMPTY": ["uncaptured"],
            "KXT-FIN-RELEASED": ["reask"],
            "KXT-DET-ONLY": ["uncaptured"],
        }


def test_each_arm_reads_only_its_own_domains_captures() -> None:
    """Domain parity (round 3 low): every capture read the three arms correlate is the
    ledger row's domain, as the verdict statement's is. Another domain's review holds
    nothing, its finalized capture neither satisfies, anchors nor releases, and its
    capture is not an ask. CONTROL beside each: the same history in this domain."""
    from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND

    inside = NOW - VENUE_SETTLEMENT_BOUND + timedelta(days=1)
    histories: dict[str, tuple[tuple[datetime, str, str | None, str], ...]] = {
        # a review held only by another domain's disputed capture: uncaptured
        "KXT-X-REVIEW": ((NOW - timedelta(days=9), "determined", "yes", "weather"),
                         (NOW - timedelta(days=8), "disputed", "", "crypto")),
        "KXT-C-REVIEW": ((NOW - timedelta(days=9), "determined", "yes", "weather"),
                         (NOW - timedelta(days=8), "disputed", "", "weather")),
        # a usable finalized capture of another domain: still uncaptured, never re-asked
        "KXT-X-FINAL": ((NOW - timedelta(days=9), "determined", "yes", "weather"),
                        (NOW - timedelta(days=8), "finalized", "yes", "crypto")),
        "KXT-C-FINAL": ((NOW - timedelta(days=9), "determined", "yes", "weather"),
                        (NOW - timedelta(days=8), "finalized", "yes", "weather")),
        # another domain's finalized capture releases nothing: still under review
        "KXT-X-RELEASE": ((NOW - timedelta(days=20), "finalized", "yes", "weather"),
                          (inside, "disputed", "", "weather"),
                          (NOW - timedelta(days=8), "finalized", "yes", "crypto")),
        "KXT-C-RELEASE": ((NOW - timedelta(days=20), "finalized", "yes", "weather"),
                          (inside, "disputed", "", "weather"),
                          (NOW - timedelta(days=8), "finalized", "yes", "weather")),
        # another domain's recent capture is not an ask of this one
        "KXT-X-ASKED": ((NOW - timedelta(days=20), "finalized", "yes", "weather"),
                        (NOW - timedelta(days=1), "finalized", "yes", "crypto")),
        "KXT-C-ASKED": ((NOW - timedelta(days=20), "finalized", "yes", "weather"),
                        (NOW - timedelta(days=1), "finalized", "yes", "weather")),
        "KXT-X-REV-ASKED": ((NOW - timedelta(days=20), "finalized", "yes", "weather"),
                            (inside, "disputed", "", "weather"),
                            (NOW - timedelta(hours=1), "disputed", "", "crypto")),
        "KXT-C-REV-ASKED": ((NOW - timedelta(days=20), "finalized", "yes", "weather"),
                            (inside, "disputed", "", "weather"),
                            (NOW - timedelta(hours=1), "disputed", "", "weather")),
    }  # fmt: skip
    with _schema() as sdb:
        for contract, captures in histories.items():
            _settled(sdb, contract, NOW - timedelta(days=21))
            for at_, status, result, domain in captures:
                _cap(sdb, contract, at_, status, result, domain=domain)
        arms = _arms(sdb)
        owners = {c: sorted(a for a, got in arms.items() if c in got) for c in histories}
        assert owners == {
            "KXT-X-REVIEW": ["uncaptured"],
            "KXT-C-REVIEW": ["review"],
            "KXT-X-FINAL": ["uncaptured"],
            "KXT-C-FINAL": ["reask"],
            "KXT-X-RELEASE": ["review"],
            "KXT-C-RELEASE": ["reask"],
            "KXT-X-ASKED": ["reask"],
            "KXT-C-ASKED": [],
            "KXT-X-REV-ASKED": ["review"],
            "KXT-C-REV-ASKED": [],
        }


@pytest.mark.parametrize("arm", ["uncaptured", "review", "reask"])
def test_each_arm_orders_on_its_own_domains_last_capture(arm: str) -> None:
    """Least recently asked first, on THIS domain's captures: OLD was asked here before
    NEW, so it leads, though another domain captured it since."""
    from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND

    first, again = {
        "uncaptured": (("determined", "yes"), ("determined", "yes")),
        "review": (("finalized", "yes"), ("disputed", "")),
        "reask": (("finalized", "yes"), ("finalized", "yes")),
    }[arm]
    inside = NOW - VENUE_SETTLEMENT_BOUND + timedelta(days=1)
    with _schema() as sdb:
        for contract, asked in (("KXT-OLD", NOW - timedelta(days=9)),
                                ("KXT-NEW", NOW - timedelta(days=8))):  # fmt: skip
            _settled(sdb, contract, NOW - timedelta(days=21))
            _cap(sdb, contract, NOW - timedelta(days=20), *first)
            if arm == "review":
                _cap(sdb, contract, inside, "disputed", "")
            _cap(sdb, contract, asked, *again)
        # another domain asked OLD after NEW's last ask here: no ask of THIS domain
        _cap(sdb, "KXT-OLD", NOW - timedelta(days=7, hours=12), "determined", "yes",
             domain="crypto")  # fmt: skip
        assert _arms(sdb)[arm] == ["KXT-OLD", "KXT-NEW"]


def _opened(sdb: _SchemaDb, contract: str, *, domain: str = "economics",
            backtest: bool = False) -> None:  # fmt: skip
    """An OPEN (unsettled) ledger row: the settler still owes it a resolution."""
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "contract_id, predicted_prob, predicted_at, quarantined, is_backtest) VALUES "
            "(%s, 'economics_bayesian_v3', 1, %s, %s, 0.5, %s, FALSE, %s)",
            (str(uuid.uuid4()), domain, contract, NOW - timedelta(days=1), backtest),
        )  # fmt: skip


def _orphans(sdb: _SchemaDb, domain: str) -> set[str]:
    from unit.scripts import test_check_determination_agreement as agreement_seam

    sql = agreement_seam._mod()._VENUE_SETTLED_SQL
    return {r["requested_ticker"] for r in sdb.fetch_all_dicts(sql, (domain, SINCE))}


def test_the_orphan_count_reads_only_markets_our_ledger_holds() -> None:
    """verify_semantics F3 (2026-10-18): the caveat says "our settler is not resolving
    markets the venue has resolved". A market we never traded (the live trader's
    configured arm asks those since 2026-10-18) has no ledger row, so there is nothing
    for the settler to resolve: it is not an orphan. An OPEN row the venue settled is;
    a SETTLED row is not; a backtest-only row is not (a backtest is not our book)."""
    with _schema() as sdb:
        for t in ("KXCPI-26SEP-T0.2", "KXCPI-26OCT-T0.2", "KXGDP-26JUL30-T1.5", "KXBT-ONLY"):
            _captured(sdb, t, NOW - timedelta(days=1), domain="economics")
        _opened(sdb, "KXCPI-26OCT-T0.2")  # open: the venue settled it, we have not
        _settled(sdb, "KXGDP-26JUL30-T1.5", NOW - timedelta(days=2), domain="economics")
        _opened(sdb, "KXBT-ONLY", backtest=True)
        assert _orphans(sdb, "economics") == {"KXCPI-26OCT-T0.2"}


def test_control_an_open_row_beside_a_settled_one_is_not_an_orphan() -> None:
    """Must-survive control: the settled-row exclusion is unchanged (a contract with any
    settled non-backtest row is resolved, whatever else it carries)."""
    with _schema() as sdb:
        _captured(sdb, "KXT-A", NOW - timedelta(days=1), domain="economics")
        _opened(sdb, "KXT-A")
        _settled(sdb, "KXT-A", NOW - timedelta(days=1), domain="economics")
        assert _orphans(sdb, "economics") == set()
