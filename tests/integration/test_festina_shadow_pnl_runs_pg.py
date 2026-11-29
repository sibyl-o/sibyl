"""The shadow-pnl route's per-run aggregate, executed by real Postgres (2026-11-28).

The unit tests answer the route's queries from a needle-matching fake, which
cannot see a GROUP BY or a FILTER. Here a TEMP ``festina_shadow_pnl`` holds
per-ticker rows across runs, cohorts and horizons, and the route's real SQL runs
over it. As in ``test_festina_maturity_status_pg.py``, the temp table shadows the
real one for this session only and ``get_connection`` rolls back on exit, so no
real row is read or written.

gmk, 2026-11-28: the route took ``ORDER BY entry_date DESC LIMIT 180`` per-ticker
rows, so the newest matured run's tickers filled the window and the chart showed
one run.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest


@pytest.fixture
def cur() -> Iterator[Any]:
    try:
        from sibyl.db import get_db

        db = get_db()
        with db.get_connection() as conn, conn.cursor() as c:
            c.execute(
                """
                CREATE TEMP TABLE festina_shadow_pnl (
                    run_id BIGINT, ticker TEXT, cohort TEXT, horizon_days INT,
                    entry_date DATE, verdict TEXT, matured BOOLEAN NOT NULL DEFAULT FALSE,
                    excess_return_pct NUMERIC(12, 6), hypothetical_pnl_cents BIGINT,
                    net_pnl_cents BIGINT, turnover_cost_cents BIGINT,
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
    run_id: int,
    ticker: str,
    *,
    excess: float | None = None,
    pnl: int | None = None,
    net: int | None = None,
    cost: int | None = None,
    matured: bool | None = None,
    cohort: str = "festina_composite",
    horizon: int = 90,
) -> None:
    """``matured`` defaults to "has a P&L"; ``matured=True`` with no P&L is a
    row closed without a price."""
    entry = date(2026, 5, 26) + timedelta(weeks=run_id)
    created = datetime(entry.year, entry.month, entry.day, 17, tzinfo=UTC)
    c.execute(
        "INSERT INTO festina_shadow_pnl VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            run_id,
            ticker,
            cohort,
            horizon,
            entry,
            "HOLD",
            pnl is not None if matured is None else matured,
            excess,
            pnl,
            net,
            cost,
            created,
            created,
        ),
    )


class _OneConnDB:
    def __init__(self, cur: Any) -> None:
        self._cur = cur

    @contextmanager
    def get_connection(self) -> Iterator[Any]:
        yield self._cur.connection


def _read(cur: Any, monkeypatch: pytest.MonkeyPatch, limit: int = 180) -> dict[str, Any]:
    from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

    monkeypatch.setattr("sibyl.db.get_db", lambda: _OneConnDB(cur))
    return _read_festina_shadow_pnl(90, "SPY", limit)


def test_one_point_per_run_whatever_its_ticker_count(
    cur: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Run 1: two priced tickers, one with a net. Run 2: 200 priced tickers, more
    # than a 180-row cap would have let any other run in. Run 3: not yet due.
    _row(cur, 1, "AAPL", excess=10.0, pnl=100_000, net=99_867, cost=133)
    _row(cur, 1, "MSFT", excess=-4.0, pnl=-40_000)
    _row(cur, 1, "BK", matured=True)  # closed without a price
    for i in range(200):
        _row(cur, 2, f"T{i:03d}", excess=1.0, pnl=100)
    _row(cur, 3, "AAPL")
    # Other scopes never reach the card.
    _row(cur, 1, "AAPL", excess=50.0, pnl=500_000, horizon=30)
    _row(cur, 1, "NVDA", excess=50.0, pnl=500_000, cohort="equities_v7_baseline")

    out = _read(cur, monkeypatch, limit=180)

    assert [p["run_id"] for p in out["series"]] == [1, 2]
    one, two = out["series"]
    assert (one["n_rows"], one["matured_n"], one["priced_n"]) == (3, 3, 2)
    assert one["pnl_cents"] == 60_000
    assert one["mean_excess_return_pct"] == pytest.approx(3.0)
    assert (one["net_n"], one["net_pnl_cents"], one["turnover_cost_cents"]) == (1, 99_867, 133)
    assert (two["n_rows"], two["priced_n"], two["pnl_cents"]) == (200, 200, 20_000)
    assert two["net_pnl_cents"] is None
    assert two["cumulative_pnl_cents"] == 80_000
    assert out["cumulative_weighted_pnl_cents"] == out["cumulative_excess_cents"] == 80_000
    assert out["pending_runs_n"] == 1
    assert out["n_rows"] == 202
    assert [p["run_id"] for p in out["net_series"]] == [1]
    assert out["cumulative_net_cents"] == 99_867
    # cost over the gross of the rows that carry a net: 133 / 100_000.
    assert out["cost_drag_pct"] == pytest.approx(0.133)


def test_the_limit_keeps_the_newest_runs(cur: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for run_id in range(1, 6):
        _row(cur, run_id, "AAPL", excess=1.0, pnl=run_id)
    out = _read(cur, monkeypatch, limit=2)
    assert [p["run_id"] for p in out["series"]] == [4, 5]
    assert out["cumulative_weighted_pnl_cents"] == 9
