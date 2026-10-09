"""#2515 fold 1 — ``maturity_status``'s aggregate, executed by real Postgres.

The unit tests answer the status query from a needle-matching fake, which
cannot see a FILTER or a WHERE. Here a TEMP ``festina_shadow_pnl`` holds rows in
the card's scope (festina_composite, 90 d) and in two others, and the real SQL
runs over it. A temp table shadows the real one for this session only, and
``SibylDatabase.get_connection`` rolls back on exit, so no real row is read or
written. The session zone is set to New York so the stall rule's day boundary
is shown not to depend on it. ``/api/festina/pnl`` is driven over HTTP on the
same connection, so its counts are Postgres's too.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.trading.festina.shadow_pnl import maturity_status

NOW = datetime(2026, 10, 9, 17, tzinfo=UTC)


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
) -> None:
    """``priced``: None unmatured, True matured with a P&L, False closed without one."""
    entry = due - timedelta(days=horizon)
    created = datetime(entry.year, entry.month, entry.day, 17, tzinfo=UTC)
    c.execute(
        "INSERT INTO festina_shadow_pnl VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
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
    _row(cur, "EA", date(2026, 7, 1), cohort="equities_v7_baseline", priced=False)
    _row(cur, "IPG", date(2026, 6, 1), cohort="equities_v7_baseline", swept_at=NOW)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["due_unmatured"] == 2
    assert st["oldest_due_date"] == "2026-08-01"
    # An instant, rendered in the session's zone: compare instants.
    assert datetime.fromisoformat(st["last_swept_at"]) == swept
    assert datetime.fromisoformat(st["last_priced_at"]) == datetime(2026, 10, 7, 7, tzinfo=UTC)
    assert st["oldest_awaiting_price_date"] == "2026-10-08"
    assert st["no_price_closed"] == 1
    assert st["matured_n"] == 1
    assert st["state"] == "ok"


def test_a_running_sweep_that_prices_nothing_is_stalled(cur: Any) -> None:
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 9, 15), priced=True, swept_at=datetime(2026, 9, 17, 7, tzinfo=UTC))
    _row(cur, "MSFT", date(2026, 9, 21), swept_at=swept)
    _row(cur, "BK", date(2026, 8, 1), swept_at=swept)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "stalled"
    assert st["oldest_awaiting_price_date"] == "2026-09-21"


def test_with_no_row_ever_priced_every_due_row_awaits(cur: Any) -> None:
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "MSFT", date(2026, 10, 2), swept_at=swept)
    _row(cur, "AAPL", date(2026, 10, 1), swept_at=swept)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "stalled"  # 8 days > PRICING_STALL_DAYS
    assert st["last_priced_at"] is None
    assert st["oldest_awaiting_price_date"] == "2026-10-01"


def test_the_newest_priced_rows_utc_day_bounds_the_wait(cur: Any) -> None:
    """Priced 2026-10-02 01:30 UTC — still 10-01 in New York. A row due 10-01
    was due before that price's UTC day, so it is not awaiting a price."""
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(
        cur,
        "AAPL",
        date(2026, 9, 30),
        priced=True,
        swept_at=datetime(2026, 10, 2, 1, 30, tzinfo=UTC),
    )
    _row(cur, "BK", date(2026, 10, 1), swept_at=swept)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "ok"
    assert st["oldest_awaiting_price_date"] is None


def test_a_row_due_on_the_newest_priced_day_still_awaits(cur: Any) -> None:
    """Priced 09-25 07:00 UTC; a row due that same day never priced: stalled."""
    swept = datetime(2026, 10, 9, 7, tzinfo=UTC)
    _row(cur, "AAPL", date(2026, 9, 23), priced=True, swept_at=datetime(2026, 9, 25, 7, tzinfo=UTC))
    _row(cur, "MSFT", date(2026, 9, 25), swept_at=swept)

    st = maturity_status(cur, now=NOW, horizon=90)

    assert st["state"] == "stalled"
    assert st["oldest_awaiting_price_date"] == "2026-09-25"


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
