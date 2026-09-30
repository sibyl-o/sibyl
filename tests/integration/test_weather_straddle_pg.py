"""The straddle probe (#2436) on real Postgres: the round's own loader through the probe's
read-only transaction, the ledger read's SQL semantics (its filters, the event bound,
the join), and the database refusing a write through the probe's handle.

ISOLATION. Every test runs in ONE transaction on one borrowed connection, ALWAYS rolled
back, so no row survives (``venue_determination`` is append-only). The guard admits
exactly the two test databases, by the configured name AND the connected one. The seeded
events are synthetic (Denver, February 2027, standard time: the 10:00 MST forecast cutoff
is 17:00Z), and a test first requires that none of its tickers exist. Rollback does not
reset a sequence; these tables key by uuid or text, so none moves.

The probe runs ON the seeding transaction (a shim hands it the test's connection), so it
sees the uncommitted rows; its ``SET TRANSACTION READ ONLY`` then makes that transaction
read-only, which is what the write test asserts. Seeded legs settle relative to the
database's now (``now()`` is the transaction's start, the same instant the probe reads).
The round's calendar is pinned relative to that now, and the timer answers with a last
trigger a minute after the pinned previous start and an inactive round service, so the
probe's windows hold the seeded legs on any day of the week and none of its refusals
(all unit-tested) applies here.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest

from sibyl.doctor.probe import Severity
from sibyl.doctor.probes import weather_straddle as ws
from sibyl.doctor.probes.units import CommandResult

pytestmark = pytest.mark.integration

TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})
PREFIX = "KXHIGHDEN-27FEB"


def _event(day: int) -> tuple[str, str]:
    return f"WX:DAILY_HIGH:2027-02-{day:02d}:DEN", f"{PREFIX}{day:02d}"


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
    yield database
    database.close()


class _Shim:
    """Hands the probe the test's own connection (no pool, no rollback on exit: the test
    rolls back), so the probe reads the uncommitted seed."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    @contextmanager
    def get_connection(self) -> Iterator[Any]:
        yield self.conn


@contextmanager
def _transaction(sibyl_db: Any) -> Iterator[Any]:
    """One guarded transaction, ALWAYS rolled back. Yields the raw connection."""
    why = _not_a_test_database(os.environ.get("DB_NAME"))
    assert why is None, why
    with sibyl_db.get_connection() as conn:
        try:
            cur = conn.cursor()
            cur.execute("SELECT current_database()")
            connected = _not_a_test_database(cur.fetchone()[0])
            assert connected is None, f"connected database: {connected}"
            yield conn
        finally:
            conn.rollback()


def _seed(conn: Any) -> dict[str, str]:
    """Six synthetic events; returns label -> event key.

    avoidable  two legs settled a second ago, one open; every leg captured finalized, so
               the round's loader scores it now, with a leg still open.
    pending    one leg settled, one open whose only capture is 'active' with no result:
               the loader EXCLUDES it now (event_undecided).
    old_and_open  as pending, but its settled leg is 8 days old: the event is read only
               because a leg is open (the event bound's IS NULL branch).
    quarantined, backtest, not_record_only, other_strategy: one leg settled and captured,
               the other leg open but in a row the round's cohort does not admit, so the
               event has NO open leg in the round's population.
    """
    cur = conn.cursor()
    cur.execute(
        "SELECT (SELECT count(*) FROM alpha_event_ledger WHERE contract_id LIKE %s)"
        " + (SELECT count(*) FROM venue_determination WHERE requested_ticker LIKE %s)",
        (f"{PREFIX}%", f"{PREFIX}%"),
    )
    assert cur.fetchone()[0] == 0, f"rows for {PREFIX}* already exist; this test needs its own"
    model_id = f"__itest_wxstraddle_{uuid.uuid4().hex[:10]}"
    cur.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/dev/null', 'candidate')",
        (model_id,),
    )

    def ledger(event: str, leg: str, *, settled: bool, quarantined=False, is_backtest=False,
               record_only=True, strategy="weather_baseline", days_ago: int = 0) -> None:  # fmt: skip
        cur.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "contract_id, predicted_prob, predicted_at, settled_at, outcome, quarantined, "
            "is_backtest, strategy, record_only, side, event_ticker) VALUES "
            "(%s, %s, 1, 'weather', %s, 0.3, now() - make_interval(days => %s, hours => 2), "
            " CASE WHEN %s THEN now() - make_interval(days => %s, secs => 1) END, NULL, "
            " %s, %s, %s, %s, 'yes', %s)",
            (str(uuid.uuid4()), model_id, leg, days_ago, settled, days_ago, quarantined,
             is_backtest, strategy, record_only, event),
        )  # fmt: skip

    def capture(leg: str, *, result: str | None) -> None:
        final = result is not None
        cur.execute(
            "INSERT INTO venue_determination (determination_id, venue_ticker, requested_ticker, "
            "domain, venue, venue_result, venue_status, fetched_at, http_status, fetch_error, "
            "attachment, source_url) VALUES (%s, %s, %s, 'weather', 'kalshi', %s, %s, "
            "now() - interval '1 hour', 200, NULL, 'confirmed', 'https://example.invalid')",
            (str(uuid.uuid4()), leg, leg, result or "", "finalized" if final else "active"),
        )

    labels: dict[str, str] = {}
    avoidable, venue = _event(10)
    labels["avoidable"] = avoidable
    for leg, res, settled in (("B30.5", "no", True), ("B32.5", "yes", True), ("T34", "no", False)):
        ledger(avoidable, f"{venue}-{leg}", settled=settled)
        capture(f"{venue}-{leg}", result=res)

    # Live ONLY through its open leg: its settled leg is 8 days old, before the pinned
    # window start (a day before now).
    old_and_open, venue = _event(16)
    labels["old_and_open"] = old_and_open
    ledger(old_and_open, f"{venue}-B30.5", settled=True, days_ago=8)
    capture(f"{venue}-B30.5", result="no")
    ledger(old_and_open, f"{venue}-T34", settled=False, days_ago=8)
    capture(f"{venue}-T34", result=None)

    pending, venue = _event(11)
    labels["pending"] = pending
    ledger(pending, f"{venue}-B30.5", settled=True)
    capture(f"{venue}-B30.5", result="no")
    ledger(pending, f"{venue}-T34", settled=False)
    capture(f"{venue}-T34", result=None)

    for day, label, kw in (
        (12, "quarantined", {"quarantined": True}),
        (13, "backtest", {"is_backtest": True}),
        (14, "not_record_only", {"record_only": False}),
        (15, "other_strategy", {"strategy": "weather_ensemble"}),
    ):
        key, venue = _event(day)
        labels[label] = key
        ledger(key, f"{venue}-B30.5", settled=True)
        capture(f"{venue}-B30.5", result="no")
        ledger(key, f"{venue}-T34", settled=False, **kw)
        capture(f"{venue}-T34", result="yes")
    return labels


def _pinned_clock(monkeypatch: Any, next_in: timedelta, previous_ago: timedelta) -> Any:
    """The calendar relative to the database's now, and a runner answering like gmk: the
    round timer last fired a minute after the pinned previous start, its service is
    inactive."""
    starts: dict[str, Any] = {}

    def calendar(now: Any) -> tuple[Any, Any]:
        starts["previous"] = now - previous_ago
        return now + next_in, now - previous_ago

    monkeypatch.setattr(ws, "calendar_window", calendar)

    def runner(argv: list[str], timeout: float) -> CommandResult:
        if "show" in argv:
            return CommandResult(0, "inactive\n")
        last = starts["previous"] + timedelta(minutes=1)
        usec = int(last.timestamp()) * 1_000_000 + last.microsecond
        entry = {"unit": ws.ROUND_TIMER, "next": 0, "last": usec}
        return CommandResult(0, json.dumps([entry]))

    return runner


def _run(
    conn: Any,
    tmp_path: Any,
    monkeypatch: Any,
    before_load: Any = None,
    *,
    next_in: timedelta = timedelta(days=6),
    previous_ago: timedelta = timedelta(days=1),
    db: Any = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """The probe on the seeding transaction (or on ``db``), with the round's REAL loader
    and verdict lookup; returns the findings and each loader call (its handle and window).
    """
    from sibyl.research import weather_fitness as wf

    monkeypatch.setattr(ws, "_NAMED", 10_000)  # name every event, real rows included
    runner = _pinned_clock(monkeypatch, next_in, previous_ago)
    calls: list[dict[str, Any]] = []

    def loader(handle: Any, **kw: Any) -> Any:
        calls.append({"db": handle, **kw})
        if before_load is not None:
            before_load(handle)
        return wf.load_weather_fitness_rows(handle, **kw)

    state = tmp_path / "state.json"
    state.write_text('{"rounds": []}')
    probe = ws.WeatherStraddleProbe(
        db if db is not None else _Shim(conn),
        runner=runner,
        state_path=state,
        load_population=loader,
    )
    return probe.run(), calls


def _named(findings: list[Any], severity: Severity, key: str) -> set[str]:
    for f in findings:
        if f.severity is severity:
            return {e["event"] for e in f.measured.get(key, [])}
    return set()


def test_the_rounds_loader_through_the_read_only_transaction_names_what_it_should(
    sibyl_db, tmp_path, monkeypatch
):
    with _transaction(sibyl_db) as conn:
        labels = _seed(conn)
        findings, calls = _run(conn, tmp_path, monkeypatch)
    avoidable = _named(findings, Severity.CRITICAL, "avoidable_events")
    pending = _named(findings, Severity.NOTE, "pending_events")
    assert labels["avoidable"] in avoidable
    assert labels["pending"] in pending and labels["pending"] not in avoidable
    assert labels["old_and_open"] in pending, "an event live only through its open leg"
    for canary in ("quarantined", "backtest", "not_record_only", "other_strategy"):
        assert labels[canary] not in avoidable | pending, canary
    # At least the two ends (real rows in the test database may add breakpoints), each
    # with the round's own window for its as_of.
    ends = [c["window_end"] for c in calls]
    assert len(ends) >= 2 and ends == sorted(ends) and ends[-1] - ends[0] == timedelta(minutes=35)
    assert all(c["window_start"] == c["window_end"] - timedelta(days=7) for c in calls)


def test_the_database_refuses_a_write_through_the_probes_handle(sibyl_db, tmp_path, monkeypatch):
    """The write is attempted through the very handle the probe passes to the round's
    loader, on every one of its calls, WHILE the probe's transaction is open (behind a
    savepoint, so the refusal does not abort the probe's own reads); Postgres refuses it
    each time, and the probe still finishes."""
    import psycopg2

    refused: list[Exception] = []

    def attempt_write(handle: Any) -> None:
        cur = handle._cur  # the probe's cursor, inside its SET TRANSACTION READ ONLY
        cur.execute("SAVEPOINT straddle_write")
        try:
            cur.execute(
                "UPDATE alpha_event_ledger SET predicted_prob = predicted_prob "
                "WHERE contract_id LIKE %s RETURNING 1",
                (f"{PREFIX}%",),
            )
        except psycopg2.errors.ReadOnlySqlTransaction as exc:
            refused.append(exc)
        finally:
            cur.execute("ROLLBACK TO SAVEPOINT straddle_write")

    with _transaction(sibyl_db) as conn:
        labels = _seed(conn)
        findings, calls = _run(conn, tmp_path, monkeypatch, before_load=attempt_write)
    assert len(calls) >= 2 and len(refused) == len(calls), (len(refused), len(calls))
    assert labels["avoidable"] in _named(findings, Severity.CRITICAL, "avoidable_events")


def test_the_read_only_mode_ends_with_the_probes_transaction(sibyl_db, tmp_path, monkeypatch):
    """The page's incident record is written in another transaction; the probe's READ
    ONLY is transaction-scoped. The probe borrows from the REAL pool here, and the next
    borrow is proven to be the SAME physical connection (its backend pid), which then
    writes (a temp table, rolled back)."""
    why = _not_a_test_database(os.environ.get("DB_NAME"))
    assert why is None, why
    pids: list[int] = []

    def remember_pid(handle: Any) -> None:
        pids.append(handle.fetch_all_dicts("SELECT pg_backend_pid() AS pid")[0]["pid"])

    _run(None, tmp_path, monkeypatch, before_load=remember_pid, db=sibyl_db)
    assert pids and len(set(pids)) == 1, pids
    with _transaction(sibyl_db) as conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_backend_pid()")
        assert cur.fetchone()[0] == pids[0], "the pool handed out another connection"
        cur.execute("SHOW transaction_read_only")
        assert cur.fetchone()[0] == "off"
        cur.execute("CREATE TEMP TABLE _straddle_write_probe (x int)")
        cur.execute("INSERT INTO _straddle_write_probe VALUES (1) RETURNING x")
        assert cur.fetchone()[0] == 1


def test_control_without_the_open_rows_the_avoidable_event_is_not_named(
    sibyl_db, tmp_path, monkeypatch
):
    """The avoidable event is named because of its OPEN leg: settle it (in the same
    rolled-back transaction) and it is scored whole, not avoidable."""
    with _transaction(sibyl_db) as conn:
        labels = _seed(conn)
        conn.cursor().execute(
            "UPDATE alpha_event_ledger SET settled_at = now() - interval '1 second' "
            "WHERE event_ticker = %s AND settled_at IS NULL",
            (labels["avoidable"],),
        )
        findings, _ = _run(conn, tmp_path, monkeypatch)
    assert labels["avoidable"] not in _named(findings, Severity.CRITICAL, "avoidable_events")


def _seed_legs(conn: Any, day: int, legs: list[tuple[str, str | None, str | None, str | None]]):
    """One synthetic event of ``day``: per leg, (suffix, settled_at offset from now() as an
    interval or None for open, capture status or None for uncaptured, venue result)."""
    cur = conn.cursor()
    cur.execute(
        "SELECT (SELECT count(*) FROM alpha_event_ledger WHERE contract_id LIKE %s)"
        " + (SELECT count(*) FROM venue_determination WHERE requested_ticker LIKE %s)",
        (f"{PREFIX}%", f"{PREFIX}%"),
    )
    assert cur.fetchone()[0] == 0, f"rows for {PREFIX}* already exist; this test needs its own"
    model_id = f"__itest_wxstraddle_{uuid.uuid4().hex[:10]}"
    cur.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/dev/null', 'candidate')",
        (model_id,),
    )
    key, venue = _event(day)
    for suffix, settled, status, fetched in legs:
        leg = f"{venue}-{suffix}"
        cur.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "contract_id, predicted_prob, predicted_at, settled_at, outcome, quarantined, "
            "is_backtest, strategy, record_only, side, event_ticker) VALUES "
            "(%s, %s, 1, 'weather', %s, 0.3, now() - interval '8 days', "
            " now() + %s::interval, NULL, FALSE, FALSE, 'weather_baseline', TRUE, 'yes', %s)",
            (str(uuid.uuid4()), model_id, leg, settled, key),
        )  # a NULL interval leaves settled_at NULL: an open row
        if status is not None:
            result, _, at = (fetched or "").partition("@")
            cur.execute(
                "INSERT INTO venue_determination (determination_id, venue_ticker, "
                "requested_ticker, domain, venue, venue_result, venue_status, fetched_at, "
                "http_status, fetch_error, attachment, source_url) VALUES (%s, %s, %s, "
                "'weather', 'kalshi', %s, %s, now() + %s::interval, 200, NULL, 'confirmed', "
                "'https://example.invalid')",
                (str(uuid.uuid4()), leg, leg, result, status, at or "-1 hour"),
            )
    return key


def test_an_event_scored_only_between_two_leg_exits_is_caught_by_the_real_loader(
    sibyl_db, tmp_path, monkeypatch
):
    """OpenAI's A/B/C on the round's own loader. B (settled 5 min into the earliest
    window, never captured) keeps the event undecided until it LEAVES the window; A
    (settled at 20 min, finalized NO) is the row the round scores; C (open, finalized
    YES) is the open leg. Scored only between B's exit and A's: at neither end."""
    with _transaction(sibyl_db) as conn:
        key = _seed_legs(conn, 20, [
            ("B30.5", "-23 hours -55 minutes", None, None),  # now - 1 d + 5 min
            ("B32.5", "-23 hours -40 minutes", "finalized", "no@-1 hour"),  # now - 1 d + 20 min
            ("T34", None, "finalized", "yes@-1 hour"),
        ])  # fmt: skip
        findings, calls = _run(conn, tmp_path, monkeypatch)
    avoidable = {
        e["event"]: e for f in findings if f.severity is Severity.CRITICAL
        for e in f.measured["avoidable_events"]
    }  # fmt: skip
    assert key in avoidable and avoidable[key].get("only_if_the_round_draws_late") is True
    assert len(calls) >= 4  # both ends, and both exits


def test_a_determined_verdict_ripening_mid_window_is_caught_by_the_real_loader(
    sibyl_db, tmp_path, monkeypatch
):
    """C's only capture is DETERMINED, first fetched 23 h 50 min before the earliest as_of:
    settleable (the store's 24 h rule) 10 min into the as_of window. A, the scored row,
    leaves the window at 20 min. Scored only in between."""
    with _transaction(sibyl_db) as conn:
        key = _seed_legs(conn, 21, [
            # the earliest as_of is now + 1 h: A settles 20 min into its window
            ("B32.5", "-6 days -22 hours -40 minutes", "finalized", "no@-1 hour"),
            ("T34", None, "determined", "yes@-22 hours -50 minutes"),
        ])  # fmt: skip
        findings, calls = _run(
            conn, tmp_path, monkeypatch,
            next_in=timedelta(hours=1), previous_ago=timedelta(days=7) - timedelta(hours=1),
        )  # fmt: skip
    avoidable = {
        e["event"]: e for f in findings if f.severity is Severity.CRITICAL
        for e in f.measured["avoidable_events"]
    }  # fmt: skip
    assert key in avoidable and avoidable[key].get("only_if_the_round_draws_late") is True
    ends = [c["window_end"] for c in calls]
    assert ends[0] + timedelta(minutes=10) in ends, ends  # the ripening instant
