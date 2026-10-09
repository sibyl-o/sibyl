"""#2515 — ``maturity_status``'s aggregate, executed by real Postgres.

The unit tests answer the status query from a needle-matching fake, which
cannot see a FILTER or a WHERE. Here a TEMP ``festina_shadow_pnl`` holds rows in
the card's scope (festina_composite, 90 d) and in two others, and the real SQL
runs over it. A temp table shadows the real one for this session only, and
``SibylDatabase.get_connection`` rolls back on exit, so no real row is read or
written. The session zone is set to New York so no day boundary is shown to
depend on it. ``/api/festina/pnl`` is driven over HTTP on the same connection,
so its counts are Postgres's too.

Round 2 of the review: the stall rule keys on DATA, not processing time. Its
cutoff is ``priced_through``, the newest priced row's DUE date; the old cutoff
(the newest priced row's ``updated_at`` day) let a first sweep that priced an
old backlog hide a store whose last bar was weeks old. The timelines below
replay the reviewer's simulations (backlog_sim, stall_sim) day by day: rows due
weekly, a sweep at 03:00 New York that prices what the store holds, and the real
status query read at 17:00 UTC.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from sibyl.trading.festina.nyse_calendar import is_trading_day
from sibyl.trading.festina.shadow_pnl import PRICING_STALL_DAYS, maturity_status

NOW = datetime(2026, 10, 9, 17, tzinfo=UTC)
NY = ZoneInfo("America/New_York")


@pytest.fixture
def cur() -> Iterator[Any]:
    try:
        from sibyl.db import get_db

        db = get_db()
        with db.get_connection() as conn, conn.cursor() as c:
            c.execute("SET LOCAL TIME ZONE 'America/New_York'")
            c.execute(
                """
                CREATE TEMP TABLE festina_shadow_pnl (
                    run_id BIGINT, ticker TEXT, cohort TEXT, horizon_days INT,
                    entry_date DATE, verdict TEXT, matured BOOLEAN NOT NULL DEFAULT FALSE,
                    excess_return_pct NUMERIC(12, 6), hypothetical_pnl_cents BIGINT,
                    created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
                ) ON COMMIT DROP
                """
            )
            yield c
    except pytest.skip.Exception:
        raise
    except Exception as exc:  # noqa: BLE001 - no DB substrate here
        pytest.skip(f"postgres not available: {exc}")


def _row(
    c: Any,
    ticker: str,
    due: date,
    *,
    cohort: str = "festina_composite",
    horizon: int = 90,
    priced: bool | None = None,
    swept_at: datetime | None = None,
    verdict: str = "HOLD",
    run_id: int = 1,
) -> None:
    """``priced``: None unmatured, True matured with a P&L, False closed without one."""
    entry = due - timedelta(days=horizon)
    created = datetime(entry.year, entry.month, entry.day, 17, tzinfo=UTC)
    c.execute(
        "INSERT INTO festina_shadow_pnl VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            run_id,
            ticker,
            cohort,
            horizon,
            entry,
            verdict,
            priced is not None,
            1.5 if priced else None,
            150 if priced else None,
            created,
            swept_at or created,
        ),
    )


def test_every_count_is_the_cards_own_scope(cur: Any) -> None:
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 10, 5), priced=True, swept_at=datetime(2026, 10, 7, 7, tzinfo=UTC))
    _row(cur, "BK", date(2026, 8, 1), swept_at=swept)  # a dead ticker, retried daily
    _row(cur, "MMC", date(2026, 7, 1), priced=False, swept_at=swept)
    _row(cur, "MSFT", date(2026, 10, 8), swept_at=swept)  # due after the newest price
    # Other scopes: none of these may reach the card.
    _row(cur, "AAPL", date(2026, 7, 2), horizon=30)
    _row(cur, "AAPL", date(2026, 10, 7), horizon=30, priced=True, swept_at=NOW)
    _row(cur, "EA", date(2026, 7, 1), cohort="equities_v7_baseline", priced=False)
    _row(cur, "IPG", date(2026, 6, 1), cohort="equities_v7_baseline", swept_at=NOW)
    _row(cur, "NVDA", date(2026, 10, 8), cohort="equities_v7_baseline", priced=True)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["due_unmatured"] == 2
    assert st["oldest_due_date"] == "2026-08-01"
    # An instant, rendered in the session's zone: compare instants.
    assert datetime.fromisoformat(st["last_swept_at"]) == swept
    assert datetime.fromisoformat(st["last_priced_at"]) == datetime(2026, 10, 7, 7, tzinfo=UTC)
    assert st["priced_through"] == "2026-10-05"
    assert st["oldest_awaiting_price_date"] == "2026-10-08"
    assert st["no_price_closed"] == 1
    assert st["matured_n"] == 1
    assert st["state"] == "ok"


def test_a_running_sweep_that_prices_nothing_is_stalled(cur: Any) -> None:
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 9, 15), priced=True, swept_at=datetime(2026, 9, 17, 7, tzinfo=UTC))
    _row(cur, "MSFT", date(2026, 9, 21), swept_at=swept)
    _row(cur, "BK", date(2026, 8, 1), swept_at=swept)
    # Closed without a price, due after the newest price: no evidence of data.
    _row(cur, "EA", date(2026, 9, 28), priced=False, swept_at=swept)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "stalled"
    assert st["priced_through"] == "2026-09-15"
    assert st["oldest_awaiting_price_date"] == "2026-09-21"


def test_with_no_row_ever_priced_every_due_row_awaits(cur: Any) -> None:
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "MSFT", date(2026, 10, 2), swept_at=swept)
    _row(cur, "AAPL", date(2026, 10, 1), swept_at=swept)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "stalled"  # 8 days > PRICING_STALL_DAYS
    assert st["last_priced_at"] is None
    assert st["priced_through"] is None
    assert st["oldest_awaiting_price_date"] == "2026-10-01"


# ── the cutoff, pinned from both sides ──────────────────────────────────────


def test_a_dead_ticker_due_on_the_priced_through_date_never_awaits(cur: Any) -> None:
    """BK shares its due date with AAPL, which priced: a batch-mate's retry,
    not a stale store, however long it waits."""
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 8, 31), priced=True, swept_at=datetime(2026, 9, 2, 7, tzinfo=UTC))
    _row(cur, "BK", date(2026, 8, 31), swept_at=swept)
    # Seeded runs not yet due, as the real table always holds: never awaiting.
    _row(cur, "AAPL", date(2026, 10, 12))
    _row(cur, "BK", date(2026, 10, 12))

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["priced_through"] == "2026-08-31"
    assert st["oldest_awaiting_price_date"] is None
    assert st["state"] == "ok"


def test_a_row_closed_without_a_price_never_awaits(cur: Any) -> None:
    """A run whose only ticker ended, closed after priced_through: no row of it
    is waiting for a price, so it cannot stall the card."""
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 8, 31), priced=True, swept_at=datetime(2026, 9, 2, 7, tzinfo=UTC))
    _row(cur, "BK", date(2026, 8, 31), swept_at=swept)
    _row(cur, "EA", date(2026, 9, 7), priced=False, swept_at=swept, run_id=2)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["no_price_closed"] == 1
    assert st["oldest_awaiting_price_date"] is None
    assert st["state"] == "ok"


def test_a_row_due_the_day_after_priced_through_awaits(cur: Any) -> None:
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 8, 31), priced=True, swept_at=datetime(2026, 9, 2, 7, tzinfo=UTC))
    _row(cur, "MSFT", date(2026, 9, 1), swept_at=swept)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "stalled"
    assert st["oldest_awaiting_price_date"] == "2026-09-01"


def test_an_awaiting_row_is_stalled_on_the_eighth_day_not_the_seventh(cur: Any) -> None:
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 9, 28), priced=True, swept_at=datetime(2026, 9, 30, 7, tzinfo=UTC))
    _row(cur, "MSFT", date(2026, 10, 2), swept_at=swept)  # 7 days before 10-09

    assert maturity_status(cur, now=NOW, horizon=90)["state"] == "ok"
    eighth = NOW + timedelta(days=1)
    assert (eighth.date() - date(2026, 10, 2)).days == PRICING_STALL_DAYS + 1
    cur.execute("UPDATE festina_shadow_pnl SET updated_at = %s WHERE ticker = 'MSFT'", (eighth,))
    assert maturity_status(cur, now=eighth, horizon=90)["state"] == "stalled"


def test_the_processing_time_of_a_price_does_not_move_the_cutoff(cur: Any) -> None:
    """A row due 08-31 priced today (an old hole backfilled): the store still
    reaches only 08-31, so the row due 09-07 is awaited from its own due date."""
    _row(cur, "AAPL", date(2026, 8, 31), priced=True, swept_at=NOW - timedelta(hours=10))
    _row(cur, "MSFT", date(2026, 9, 7), swept_at=NOW - timedelta(hours=10))

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "stalled"
    assert st["oldest_awaiting_price_date"] == "2026-09-07"
    assert datetime.fromisoformat(st["last_priced_at"]) == NOW - timedelta(hours=10)
    assert st["priced_through"] == "2026-08-31"


# ── timelines (the reviewer's backlog_sim and stall_sim, replayed) ─────────


def _first_session(d: date) -> date:
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def _seed_weekly(
    c: Any, first_due: date, last_due: date, tickers: tuple[str, ...], run_id: int = 0
) -> int:
    """One run's rows per due date, every 7 days, created at the run (due - 90)."""
    due = first_due
    while due <= last_due:
        run_id += 1
        entry = due - timedelta(days=90)
        created = datetime.combine(entry, time(14), tzinfo=UTC)
        for t in tickers:
            c.execute(
                "INSERT INTO festina_shadow_pnl VALUES "
                "(%s, %s, 'festina_composite', 90, %s, 'HOLD', FALSE, NULL, NULL, %s, %s)",
                (run_id, t, entry, created, created),
            )
        due += timedelta(days=7)
    return run_id


def _replay(
    c: Any,
    start: date,
    end: date,
    *,
    last_bar: date | None = None,
    dead: frozenset[str] = frozenset(),
    backfill: dict[str, date] | None = None,
) -> list[tuple[date, dict[str, Any]]]:
    """One sweep a day at 03:00 New York, then the status at 17:00 UTC.

    The store holds a session's bar from ~06:04 New York the next day, so the
    sweep on ``d`` sees sessions up to ``d - 2``, and none after ``last_bar``.
    A live row prices once its exit session (the first on or after its due
    date) is held; a ``dead`` ticker's row never prices and is closed, after one
    retry, once the store holds bars 30 days past its exit. A ``backfill``
    ticker's rows price only from the given day (an old hole filled late).
    """
    backfill = backfill or {}
    out = []
    d = start
    while d <= end:
        swept = datetime.combine(d, time(3), tzinfo=NY).astimezone(UTC)
        held = d - timedelta(days=2) if last_bar is None else min(d - timedelta(days=2), last_bar)
        c.execute(
            "SELECT run_id, ticker, entry_date + horizon_days, updated_at > created_at "
            "FROM festina_shadow_pnl WHERE NOT matured AND entry_date + horizon_days <= %s",
            (d,),
        )
        priced: list[str] = []
        closed: list[str] = []
        for run_id, ticker, due, was_retried in c.fetchall():
            key = f"{run_id}:{ticker}"
            if ticker in backfill:
                if d >= backfill[ticker]:
                    priced.append(key)
            elif ticker not in dead and _first_session(due) <= held:
                priced.append(key)
            elif ticker in dead and was_retried and held >= due + timedelta(days=30):
                closed.append(key)
        # The sweep stamps every due row it examines: priced, closed or retried.
        c.execute(
            """
            UPDATE festina_shadow_pnl SET
                matured = (run_id || ':' || ticker) = ANY(%(done)s),
                excess_return_pct = CASE WHEN (run_id || ':' || ticker) = ANY(%(priced)s)
                                         THEN 1 END,
                hypothetical_pnl_cents = CASE WHEN (run_id || ':' || ticker) = ANY(%(priced)s)
                                              THEN 150 END,
                updated_at = %(swept)s
            WHERE NOT matured AND entry_date + horizon_days <= %(d)s
            """,
            {"done": priced + closed, "priced": priced, "swept": swept, "d": d},
        )
        out.append(
            (d, maturity_status(c, now=datetime.combine(d, time(17), tzinfo=UTC), horizon=90))
        )
        d += timedelta(days=1)
    return out


@pytest.mark.parametrize("last_due", [date(2026, 10, 5), date(2026, 12, 28)], ids=["stop", "go_on"])
def test_a_first_sweep_that_prices_an_old_backlog_shows_the_stale_store(
    cur: Any, last_due: date
) -> None:
    """OpenAI round 2 (backlog_sim): the store's last bar is 08-31 and the timer
    is first enabled 10-09. That sweep prices every row due through 08-31 and
    stamps them 10-09, yet nothing due after 08-31 can ever price. Read ``ok``
    10-09..11-20 before the fix (``stop``: no new rows fall due after 10-05)."""
    _seed_weekly(cur, date(2026, 6, 29), last_due, ("A", "B", "C"))

    days = _replay(cur, date(2026, 10, 9), date(2026, 11, 20), last_bar=date(2026, 8, 31))

    assert [d for d, st in days if st["state"] != "stalled"] == []
    first_day, first = days[0]
    assert datetime.fromisoformat(first["last_priced_at"]).date() == first_day  # priced today
    assert first["matured_n"] == 30  # the 10 runs due 06-29..08-31
    assert {st["oldest_awaiting_price_date"] for _, st in days} == {"2026-09-07"}
    assert {st["priced_through"] for _, st in days} == {"2026-08-31"}


def test_a_daily_trickle_of_old_prices_does_not_hide_a_stale_store(cur: Any) -> None:
    """Kimi round 2: the store's last bar is 08-31, but an old hole (due 07-06)
    is backfilled one ticker a day, so a row prices every day."""
    _seed_weekly(cur, date(2026, 6, 29), date(2026, 10, 5), ("A", "B"))
    holes = tuple(f"H{k}" for k in range(1, 15))
    for k, t in enumerate(holes):
        _row(cur, t, date(2026, 7, 6), run_id=100 + k)
    backfill = {t: date(2026, 10, 10) + timedelta(days=k) for k, t in enumerate(holes)}

    days = _replay(
        cur, date(2026, 10, 9), date(2026, 10, 23), last_bar=date(2026, 8, 31), backfill=backfill
    )

    assert [d for d, st in days if st["state"] != "stalled"] == []
    priced_days = {datetime.fromisoformat(st["last_priced_at"]).date() for _, st in days[1:]}
    assert priced_days == {d for d, _ in days[1:]}  # a price landed every day


def test_a_healthy_weekly_cadence_with_a_dead_ticker_is_never_flagged(cur: Any) -> None:
    """stall_sim's healthy run: Tuesday runs (due Mondays, holidays included),
    four live tickers and one dead one, swept daily for 15 months."""
    _seed_weekly(cur, date(2026, 4, 6), date(2027, 3, 29), ("A", "B", "C", "D", "Z"))

    days = _replay(cur, date(2026, 4, 6), date(2027, 3, 31), dead=frozenset({"Z"}))

    assert [(d, st["state"]) for d, st in days if st["state"] not in ("ok", "idle")] == []
    # Not vacuous: the dead ticker's rows waited well past the stall window
    # while the card read ok, and were closed without a price.
    waits = [
        (d - date.fromisoformat(st["oldest_due_date"])).days
        for d, st in days
        if st["oldest_due_date"]
    ]
    assert max(waits) > 4 * PRICING_STALL_DAYS
    assert days[-1][1]["no_price_closed"] > 40
    assert days[-1][1]["matured_n"] > 4 * 40


def test_a_store_that_stops_is_flagged_six_to_twelve_days_later(cur: Any) -> None:
    """The stall latency on the weekly cadence (accepted as design, round 2),
    for a store whose last bar falls on each day of three weeks, Thanksgiving
    inside. Counted from the first sweep that runs without a bar a healthy store
    would hold: 6 days when the last bar is a Friday (the Monday rows wait 8
    days), 12 when it is a Monday (the next Monday's rows are the first to wait)."""
    _seed_weekly(cur, date(2026, 8, 3), date(2027, 1, 25), ("A", "B", "C"))
    cur.execute("SAVEPOINT clean")
    latencies = {}
    for k in range(21):
        last_bar = date(2026, 11, 13) + timedelta(days=k)
        cur.execute("ROLLBACK TO SAVEPOINT clean")
        days = _replay(
            cur, last_bar - timedelta(days=7), last_bar + timedelta(days=21), last_bar=last_bar
        )
        first_missed_sweep = _first_session(last_bar + timedelta(days=1)) + timedelta(days=2)
        assert [d for d, st in days if st["state"] == "stalled" and d < first_missed_sweep] == []
        first = next(d for d, st in days if st["state"] == "stalled")
        latencies[last_bar] = (first - first_missed_sweep).days
    assert min(latencies.values()) == 6, latencies
    assert max(latencies.values()) == 12, latencies


def test_pnl_route_counts_closed_rows_apart(
    cur: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MUST 5: ``mature_n`` is priced rows only; a verdict whose rows were all
    closed without a price has no hit-rate entry."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 9, 1), priced=True, swept_at=swept)
    _row(cur, "MMC", date(2026, 7, 1), priced=False, swept_at=swept, verdict="TRIM")
    _row(cur, "EA", date(2026, 7, 1), cohort="equities_v7_baseline", priced=False)
    _row(cur, "BK", date(2026, 8, 1), swept_at=swept)

    class _OneConnDB:
        @contextmanager
        def transaction(self) -> Iterator[Any]:
            yield cur.connection

    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.monitoring.auth import reload_keys

    reload_keys()
    from sibyl.monitoring.ops_dashboard import create_app

    monkeypatch.setattr("sibyl.db.get_db", lambda: _OneConnDB())
    body = TestClient(create_app(tmp_path)).get("/api/festina/pnl").json()

    assert body["mature_n"] == 1
    assert body["no_price_closed_n"] == 2
    assert body["pending_n"] == 1
    assert body["hit_rate_by_verdict"] == {"HOLD": {"wins": 1, "losses": 0}}
    assert body["cohorts"]["festina_composite"]["horizon_90d"]["n"] == 1
