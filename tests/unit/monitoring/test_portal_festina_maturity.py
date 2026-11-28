"""#2515 — the Festina panels tell "accruing" from "pipeline off", and the IC
trend plots runs whose horizon has elapsed.

gmk, 2026-10-09 (read-only): ``festina_shadow_pnl`` held 23,196 rows, 0
matured, 14,806 past their horizon; ``sibyl-festina-mature.timer`` was
disabled and had never fired. The P&L panel still said "empirical excess is
accruing until the cohort matures". ``festina_composite_stats`` held 32 runs,
19 with a rank IC (all 19 older than 90 d), yet the trend took the newest 8 —
weekly runs spanning 49 days, so none could be measured — and rendered each
``n_tickers = 0`` row as a green 0.00 %.

Fold 1 of the review: every count the card shows is the card's own (cohort,
horizon); a running sweep that prices nothing reads ``stalled``, not ``ok``;
``/api/festina/pnl``'s ``mature_n`` excludes rows closed without a price; the IC
trend is the card's own (90 d, SPY) series and counts pending RUNS.

Fold 2: the stall cutoff is ``priced_through`` (a due date, not a processing
time), and every branch of the card's note is pinned by a static check that
cannot skip.

Static page checks here are Python reads of ``festina.html``; every branch of
the card's note is pinned there, condition and text. The note is also executed
under node when node is on PATH. The rendered DOM (badge colour) needs a
browser (``--panels`` capture).
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.civil import Basis, civil_day
from sibyl.trading.festina import shadow_pnl as sp

NOW = datetime(2026, 10, 9, 17, 41, tzinfo=UTC)


# ── the liveness rule ───────────────────────────────────────────────────────


def _state(
    *, due: int = 10, oldest: date | None = date(2026, 6, 25), last: datetime | None = None
) -> str:
    return sp.maturity_sweep_state(
        due_unmatured=due, oldest_due_date=oldest, last_swept_at=last, now=NOW
    )


class TestMaturitySweepState:
    def test_window_is_twenty_six_hours(self) -> None:
        assert timedelta(hours=26) == sp.SWEEP_STALE_AFTER

    def test_gmk_on_2026_10_09_is_not_running(self) -> None:
        """14,806 due since 2026-06-25, never swept."""
        assert _state(due=14_806, oldest=date(2026, 6, 25), last=None) == "not_running"

    def test_nothing_due_is_idle(self) -> None:
        assert _state(due=0, oldest=None, last=None) == "idle"
        assert _state(due=0, oldest=date(2026, 6, 25), last=None) == "idle"

    def test_a_sweep_inside_the_window_is_ok(self) -> None:
        assert _state(last=NOW - sp.SWEEP_STALE_AFTER) == "ok"

    def test_a_sweep_just_outside_the_window_is_not_running(self) -> None:
        assert _state(last=NOW - sp.SWEEP_STALE_AFTER - timedelta(seconds=1)) == "not_running"

    def test_rows_due_less_than_the_window_ago_wait_for_the_next_sweep(self) -> None:
        """Rows fall due at 00:00 UTC; the timer fires ~07:00 UTC. Not an alarm."""
        assert _state(oldest=NOW.date(), last=None) == "ok"

    def test_stall_window_is_seven_days(self) -> None:
        assert sp.PRICING_STALL_DAYS == 7

    def test_a_running_sweep_that_priced_nothing_for_eight_days_is_stalled(self) -> None:
        recent = NOW - timedelta(hours=2)
        awaiting = NOW.date() - timedelta(days=sp.PRICING_STALL_DAYS + 1)
        st = sp.maturity_sweep_state(
            due_unmatured=400,
            oldest_due_date=date(2026, 6, 25),
            last_swept_at=recent,
            now=NOW,
            oldest_awaiting_price=awaiting,
        )
        assert st == "stalled"

    def test_seven_days_unpriced_is_still_ok(self) -> None:
        """A Saturday exit before a Monday holiday prices on D+5."""
        st = sp.maturity_sweep_state(
            due_unmatured=400,
            oldest_due_date=date(2026, 6, 25),
            last_swept_at=NOW - timedelta(hours=2),
            now=NOW,
            oldest_awaiting_price=NOW.date() - timedelta(days=sp.PRICING_STALL_DAYS),
        )
        assert st == "ok"

    def test_dead_ticker_retries_alone_never_stall(self) -> None:
        """Rows due before the newest priced row (its batch-mates priced) are
        not awaiting a price: the SQL leaves oldest_awaiting_price NULL."""
        st = sp.maturity_sweep_state(
            due_unmatured=125,
            oldest_due_date=date(2026, 6, 25),
            last_swept_at=NOW - timedelta(hours=2),
            now=NOW,
            oldest_awaiting_price=None,
        )
        assert st == "ok"

    def test_not_running_wins_over_stalled(self) -> None:
        st = sp.maturity_sweep_state(
            due_unmatured=400,
            oldest_due_date=date(2026, 6, 25),
            last_swept_at=None,
            now=NOW,
            oldest_awaiting_price=date(2026, 6, 25),
        )
        assert st == "not_running"

    def test_the_due_since_bound_is_inclusive(self) -> None:
        now = datetime(2026, 10, 10, 2, tzinfo=UTC)  # 26 h after 10-09 00:00 UTC
        st = sp.maturity_sweep_state(
            due_unmatured=1, oldest_due_date=date(2026, 10, 9), last_swept_at=None, now=now
        )
        assert st == "ok"
        st = sp.maturity_sweep_state(
            due_unmatured=1,
            oldest_due_date=date(2026, 10, 9),
            last_swept_at=None,
            now=now + timedelta(seconds=1),
        )
        assert st == "not_running"


# ── the shadow-pnl route (driven, with a fake PG) ───────────────────────────


class _Cur:
    def __init__(self, answers: list[tuple[str, Any]]) -> None:
        self.answers = answers
        self.executed: list[tuple[str, Any]] = []
        self._rows: list[Any] = []

    def __enter__(self) -> _Cur:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        for needle, rows in self.answers:
            if needle in sql:
                self._rows = list(rows)
                return
        self._rows = []

    def fetchall(self) -> list[Any]:
        return self._rows

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _DB:
    def __init__(self, cur: _Cur) -> None:
        self.cur = cur

    def transaction(self) -> Any:
        return self.get_connection()

    def get_connection(self) -> Any:
        cur = self.cur

        class _Conn:
            def __enter__(self) -> _Conn:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def cursor(self) -> _Cur:
                return cur

        return _Conn()


# (due_unmatured, oldest_due_date, last_swept_at, no_price_closed, matured_n,
#  last_priced_at, oldest_awaiting_price, priced_through)
_GMK_20261009 = (14_806, date(2026, 6, 25), None, 0, 0, None, date(2026, 6, 25), None)


# The two reads the route makes: the per-run P&L (grouped by run) and the
# maturity status (its ``scope`` CTE).
_RUNS_SQL = "GROUP BY run_id"
_STATUS_SQL = "WITH scope AS"


def _pnl_db(status_row: tuple[Any, ...], runs: list[tuple[Any, ...]] | None = None) -> _DB:
    return _DB(_Cur([(_RUNS_SQL, runs or []), (_STATUS_SQL, [status_row])]))


class TestShadowPnlRoute:
    def test_reader_reports_sweep_not_running(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        monkeypatch.setattr("sibyl.db.get_db", lambda: _pnl_db(_GMK_20261009))
        out = _read_festina_shadow_pnl(90, "SPY", 180)
        m = out["maturity"]
        assert m["state"] == "not_running"
        assert m["due_unmatured"] == 14_806
        assert m["oldest_due_date"] == "2026-06-25"
        assert m["last_swept_at"] is None
        assert m["stale_after_hours"] == 26
        assert out["matured_n"] == 0

    def test_reader_reports_ok_after_a_recent_sweep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        recent = datetime.now(UTC) - timedelta(hours=2)
        row = (125, date(2026, 7, 9), recent, 114, 3_200, recent, None, date(2026, 10, 5))
        monkeypatch.setattr("sibyl.db.get_db", lambda: _pnl_db(row))
        out = _read_festina_shadow_pnl(90, "SPY", 180)
        assert out["maturity"]["state"] == "ok"
        assert out["maturity"]["no_price_closed"] == 114
        assert out["maturity"]["last_swept_at"] == recent.isoformat()
        assert out["maturity"]["last_priced_at"] == recent.isoformat()
        assert out["maturity"]["priced_through"] == "2026-10-05"
        assert out["matured_n"] == 3_200

    def test_reader_reports_a_stalled_price_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The backlog shape (round 2): a sweep 2 h ago priced 3,200 old rows,
        but nothing due after priced_through, and the oldest such row has waited
        10 days."""
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        now = datetime.now(UTC)
        swept = now - timedelta(hours=2)
        awaiting = now.date() - timedelta(days=10)
        through = awaiting - timedelta(days=7)
        row = (900, date(2026, 6, 25), swept, 0, 3_200, swept, awaiting, through)
        monkeypatch.setattr("sibyl.db.get_db", lambda: _pnl_db(row))
        out = _read_festina_shadow_pnl(90, "SPY", 180)
        assert out["maturity"]["state"] == "stalled"
        assert out["maturity"]["last_priced_at"] == swept.isoformat()
        assert out["maturity"]["priced_through"] == through.isoformat()
        assert out["maturity"]["oldest_awaiting_price_date"] == awaiting.isoformat()
        assert out["maturity"]["stall_after_days"] == 7

    def test_status_counts_share_the_cards_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every aggregate reads one (cohort, horizon) scope — the card's."""
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        db = _pnl_db(_GMK_20261009)
        monkeypatch.setattr("sibyl.db.get_db", lambda: db)
        _read_festina_shadow_pnl(60, "SPY", 180)
        sql, params = next((s, p) for s, p in db.cur.executed if _STATUS_SQL in s)
        scope = sql[sql.index("WITH scope AS") : sql.index("priced AS")]
        assert "WHERE cohort = %(cohort)s AND horizon_days = %(horizon)s" in scope
        assert sql.count("FROM festina_shadow_pnl") == 1  # nothing reads the table unscoped
        assert params["cohort"] == "festina_composite"
        assert params["horizon"] == 60

    def test_status_query_counts_due_against_today_utc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        db = _pnl_db(_GMK_20261009)
        monkeypatch.setattr("sibyl.db.get_db", lambda: db)
        before = civil_day(datetime.now(UTC), Basis.INTERNAL_UTC)
        _read_festina_shadow_pnl(90, "SPY", 180)
        after = civil_day(datetime.now(UTC), Basis.INTERNAL_UTC)
        sql, params = next((s, p) for s, p in db.cur.executed if _STATUS_SQL in s)
        assert "updated_at > created_at" in sql  # the sweep's heartbeat
        assert sp.NO_PRICE_CLOSED_SQL in sql
        # The read happened between the two clock reads; a run straddling
        # 00:00 UTC sees either day, never a third.
        assert params["today"] in {before, after}
        assert params["horizon"] == 90

    def test_http_route_carries_the_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _client(tmp_path, monkeypatch, _pnl_db(_GMK_20261009))
        r = client.get("/api/portal/festina/shadow-pnl")
        assert r.status_code == 200
        body = r.json()
        assert body["maturity"]["state"] == "not_running"
        assert body["maturity"]["due_unmatured"] == 14_806
        assert body["n_rows"] == 0


# ── one P&L point per run (2026-11-28) ──────────────────────────────────────
#
# gmk, 2026-11-28 (read-only): festina_composite at 90 d held runs 82-112. The
# route took ``ORDER BY entry_date DESC LIMIT 180`` per-ticker rows, and run 99
# alone has 291 priced rows, so the chart showed run 99 only. Runs 100-112 are
# not yet 90 days old.


def _run(
    run_id: int,
    *,
    n: int = 300,
    matured: int = 300,
    priced: int | None = None,
    pnl: int = 0,
    excess: float | None = 1.0,
    net_n: int = 0,
    net: int = 0,
    cost: int = 0,
) -> tuple[Any, ...]:
    """One row of the route's per-run aggregate, in its column order."""
    priced = matured if priced is None else priced
    gross_for_net = pnl if net_n else 0
    entry = date(2026, 5, 26) + timedelta(weeks=run_id - 82)
    return (run_id, entry, n, matured, priced, pnl, excess, net_n, net, cost, gross_for_net)


# Newest first, as the SQL orders them: 112..100 not yet due, 99..82 matured.
_GMK_RUNS = [_run(r, matured=0, priced=0, excess=None) for r in range(112, 99, -1)] + [
    _run(r, matured=291 if r == 99 else 297, pnl=1_000 * (r - 80)) for r in range(99, 81, -1)
]


class TestShadowPnlPerRun:
    @staticmethod
    def _read(
        monkeypatch: pytest.MonkeyPatch, runs: list[tuple[Any, ...]], limit: int = 180
    ) -> tuple[dict[str, Any], _DB]:
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        db = _pnl_db(_GMK_20261009, runs)
        monkeypatch.setattr("sibyl.db.get_db", lambda: db)
        return _read_festina_shadow_pnl(90, "SPY", limit), db

    def test_every_matured_run_is_a_point_oldest_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out, _ = self._read(monkeypatch, _GMK_RUNS)
        assert [p["run_id"] for p in out["series"]] == list(range(82, 100))
        assert out["n_runs"] == 18
        assert out["pending_runs_n"] == 13  # runs 100..112, never plotted
        last = out["series"][-1]
        assert (last["n_rows"], last["matured_n"], last["priced_n"]) == (300, 291, 291)
        assert out["n_rows"] == 17 * 297 + 291  # priced rows behind the plotted runs

    def test_the_limit_counts_runs_not_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out, db = self._read(monkeypatch, _GMK_RUNS, limit=5)
        assert [p["run_id"] for p in out["series"]] == [95, 96, 97, 98, 99]
        sql, params = next((s, p) for s, p in db.cur.executed if _RUNS_SQL in s)
        assert "LIMIT" not in sql  # no row cap: one run's tickers cannot crowd out the rest
        assert params == ("festina_composite", 90)

    def test_the_cumulative_runs_over_the_points(self, monkeypatch: pytest.MonkeyPatch) -> None:
        runs = [_run(3, pnl=-500), _run(2, pnl=2_000), _run(1, pnl=1_000)]
        out, _ = self._read(monkeypatch, runs)
        assert [p["pnl_cents"] for p in out["series"]] == [1_000, 2_000, -500]
        assert [p["cumulative_pnl_cents"] for p in out["series"]] == [1_000, 3_000, 2_500]
        assert out["cumulative_weighted_pnl_cents"] == 2_500
        assert out["profitable"] is True

    def test_the_legacy_field_is_the_weighted_sum(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``cumulative_excess_cents`` keeps its name and is the weighted P&L: a
        run whose EXIT names fell (positive weighted P&L, negative mean excess)
        counts positive."""
        runs = [_run(2, pnl=40_000, excess=-3.5), _run(1, pnl=-10_000, excess=2.0)]
        out, _ = self._read(monkeypatch, runs)
        assert out["cumulative_excess_cents"] == out["cumulative_weighted_pnl_cents"] == 30_000
        assert [p["mean_excess_return_pct"] for p in out["series"]] == [2.0, -3.5]

    def test_a_run_with_no_priced_row_has_no_mean_excess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out, _ = self._read(monkeypatch, [_run(1, matured=4, priced=0, excess=None)])
        (p,) = out["series"]
        assert p["mean_excess_return_pct"] is None
        assert p["pnl_cents"] == 0

    def test_net_is_reported_only_where_rows_carry_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runs = [
            _run(3, pnl=10_000, net_n=300, net=9_600, cost=400),
            _run(2, pnl=5_000),  # matured before the net existed
            _run(1, pnl=1_000, net_n=300, net=900, cost=100),
        ]
        out, _ = self._read(monkeypatch, runs)
        assert [p["net_pnl_cents"] for p in out["series"]] == [900, None, 9_600]
        assert [p["run_id"] for p in out["net_series"]] == [1, 3]
        assert [p["cumulative_net_cents"] for p in out["net_series"]] == [900, 10_500]
        assert out["cumulative_net_cents"] == 10_500
        assert out["cost_drag_pct"] == pytest.approx(500 / 11_000 * 100)

    def test_nothing_matured_has_no_verdict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out, _ = self._read(monkeypatch, [_run(1, matured=0, priced=0, excess=None)])
        assert out["series"] == []
        assert out["profitable"] is None
        assert out["pending_runs_n"] == 1

    def test_the_cost_assumption_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out, _ = self._read(monkeypatch, [_run(1, pnl=1_000)])
        assert out["cost_model"]["bps_per_side"] == sp.EQUITY_COST_BPS_PER_SIDE == 5.0
        assert out["cost_model"]["round_trip_bps"] == 10.0
        body = _fn(_html(), "renderShadowPnl")
        assert "data.cost_model" in body
        assert '" bp a side, "' in body

    def test_runs_are_ordered_by_entry_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, db = self._read(monkeypatch, [_run(1, pnl=1_000)])
        sql = next(s for s, _ in db.cur.executed if _RUNS_SQL in s)
        assert "ORDER BY min(entry_date) DESC, run_id DESC" in sql


# ── the IC trend ────────────────────────────────────────────────────────────


def _gmk_trend_rows(now: datetime) -> list[tuple[Any, ...]]:
    """32 weekly runs, newest first, shaped like gmk on 2026-10-09: runs older
    than 90 d were measured; newer ones carry n_tickers 0 / mean_excess 0.0."""
    rows = []
    for k in range(32):
        run_at = now - timedelta(days=3 + 7 * k)
        measured = run_at <= now - timedelta(days=90)
        rows.append(
            (
                105 - k,
                run_at,
                0.05 if measured else None,
                0.55 if measured else None,
                450 if measured else 0,
                -0.04 if measured else 0.0,
                90,
            )
        )
    return rows


class TestCompositeTrend:
    def test_selects_elapsed_runs_newest_first(self) -> None:
        from sibyl.monitoring.portal_routes import _festina_elapsed_trend

        trend, pending = _festina_elapsed_trend(_gmk_trend_rows(NOW), NOW)
        assert pending == 13
        assert len(trend) == 19
        assert all(r["n_tickers"] == 450 for r in trend)
        assert trend[0]["run_id"] == 92
        assert trend[0]["run_at"] > trend[-1]["run_at"]

    def test_the_horizon_bound_is_inclusive(self) -> None:
        from sibyl.monitoring.portal_routes import _festina_elapsed_trend

        row = (1, NOW - timedelta(days=90), 0.1, 0.5, 400, 0.01, 90)
        assert len(_festina_elapsed_trend([row], NOW)[0]) == 1
        row = (1, NOW - timedelta(days=90) + timedelta(seconds=1), 0.1, 0.5, 400, 0.01, 90)
        trend, pending = _festina_elapsed_trend([row], NOW)
        assert trend == []
        assert pending == 1

    def test_the_horizon_is_the_rows_own(self) -> None:
        from sibyl.monitoring.portal_routes import _festina_elapsed_trend

        row = (1, NOW - timedelta(days=40), 0.1, 0.5, 400, 0.01, 30)
        assert len(_festina_elapsed_trend([row], NOW)[0]) == 1

    def test_limit_bounds_the_series(self) -> None:
        from sibyl.monitoring.portal_routes import _FESTINA_TREND_LIMIT, _festina_elapsed_trend

        rows = [(k, NOW - timedelta(days=100 + 7 * k), 0.1, 0.5, 400, 0.01, 90) for k in range(60)]
        trend, _ = _festina_elapsed_trend(rows, NOW)
        assert len(trend) == _FESTINA_TREND_LIMIT == 26

    def test_n_zero_has_no_mean_excess(self) -> None:
        """mean_excess is NOT NULL in the schema; an unmeasured run stores 0.0."""
        from sibyl.monitoring.portal_routes import _festina_elapsed_trend

        row = (1, NOW - timedelta(days=120), None, None, 0, 0.0, 90)
        (only,), _ = _festina_elapsed_trend([row], NOW)
        assert only["n_tickers"] == 0
        assert only["mean_excess"] is None

    def test_details_reader_plots_measured_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Drive the details PG block: the gmk-shaped table yields the 19."""
        from sibyl.monitoring import portal_routes as pr

        rows = _gmk_trend_rows(datetime.now(UTC))
        db = _DB(_Cur([("FROM festina_composite_stats", rows)]))
        monkeypatch.setattr(pr, "_try_pg", lambda: db)
        out = pr._festina_details_pg_queries(None)
        assert len(out["composite_trend"]) == 19
        assert out["composite_trend_pending_n"] == 13
        assert all(r["rank_ic"] is not None for r in out["composite_trend"])
        sql, params = next((s, p) for s, p in db.cur.executed if "festina_composite_stats" in s)
        assert "LIMIT 8" not in sql
        # The card's own series: the table is keyed (run_id, horizon, benchmark).
        assert "WHERE horizon_days = %s AND benchmark = %s" in sql
        assert params == (90, "SPY", pr._FESTINA_TREND_FETCH)

    def test_pending_counts_runs_not_stats_rows(self) -> None:
        """One run persisted at three horizons is one pending run."""
        from sibyl.monitoring.portal_routes import _festina_elapsed_trend

        rows = [(7, NOW - timedelta(days=10), None, None, 0, 0.0, h) for h in (90, 60, 30)]
        assert _festina_elapsed_trend(rows, NOW) == ([], 1)


# ── festina.html (static: Python reads of the page source) ─────────────────


def _html() -> str:
    return pathlib.Path("src/sibyl/monitoring/static/portal/pages/festina.html").read_text()


def _fn(html: str, name: str) -> str:
    start = html.index(f"function {name}(")
    nxt = html.find("\n  function ", start + 1)
    nxt_async = html.find("\n  async function ", start + 1)
    ends = [e for e in (nxt, nxt_async) if e != -1]
    return html[start : min(ends)] if ends else html[start:]


class TestFestinaPage:
    def test_the_false_accruing_claim_is_gone(self) -> None:
        assert "empirical excess is accruing until the cohort matures" not in _html()

    def test_pnl_panel_renders_the_not_running_state(self) -> None:
        body = _fn(_html(), "renderShadowPnl")
        assert 'state === "not_running"' in body
        assert "maturityNote(mat, maturedN" in body
        note = _fn(_html(), "maturityNote")
        assert "maturity sweep not running" in note
        assert "rows past horizon, 0 matured in the last day" in note

    def test_stalled_badge_is_a_fail_pill_and_wins_over_the_pnl_verdict(self) -> None:
        body = _fn(_html(), "renderShadowPnl")
        assert 'state === "stalled"' in body
        assert body.index("else if (stalled)") < body.index("prof === true")
        assert 'badge.className = "pu-pill fail"; badge.textContent = "PRICING STALLED"' in body
        assert "(notRunning || stalled)" in body  # the note turns red too

    def test_not_running_badge_is_a_fail_pill_and_wins(self) -> None:
        body = _fn(_html(), "renderShadowPnl")
        i_nr = body.index("if (notRunning)")
        i_prof = body.index("prof === true")
        assert i_nr < i_prof  # checked before profitable/underwater
        assert 'badge.className = "pu-pill fail"; badge.textContent = "SWEEP NOT RUNNING"' in body

    def test_matured_card_uses_the_uncapped_count(self) -> None:
        body = _fn(_html(), "renderShadowPnl")
        assert "data.matured_n" in body

    def test_trend_renders_n_zero_as_a_dash(self) -> None:
        body = _fn(_html(), "bootTrend")
        col = body[body.index('key: "mean_excess"') :]
        col = col[: col.index("},")]
        assert re.search(r"n_tickers\s*>\s*0", col), col
        assert '"—"' in col
        n_col = body[body.index('key: "n_tickers"') :]
        n_col = n_col[: n_col.index("},")]
        assert '"—"' in n_col

    def test_trend_says_which_runs_it_plots(self) -> None:
        body = _fn(_html(), "bootTrend")
        assert "composite_trend_pending_n" in body
        assert "horizon has elapsed" in body


class TestShadowPnlStatusDegrades:
    def test_a_failing_status_read_keeps_the_series(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        class _BoomCur(_Cur):
            def execute(self, sql: str, params: Any = None) -> None:
                if _STATUS_SQL in sql:
                    raise RuntimeError("status query failed")
                super().execute(sql, params)

        runs = [(88, date(2026, 6, 8), 1, 1, 1, 50_000, 2.0, 1, 49_800, 200, 50_000)]
        cur = _BoomCur([(_RUNS_SQL, runs)])
        monkeypatch.setattr("sibyl.db.get_db", lambda: _DB(cur))
        out = _read_festina_shadow_pnl(90, "SPY", 180)
        assert "error" not in out
        assert out["n_rows"] == 1
        assert out["maturity"]["state"] == "unknown"
        assert out["matured_n"] is None

    def test_page_reads_unknown_as_unavailable(self) -> None:
        body = _fn(_html(), "maturityNote")
        assert 'mat.state === "unknown") return head + "maturity status unavailable"' in body


# ── the card's note, every branch pinned statically (never skips) ──────────

# ``maturityNote``'s if/else-if chain, in order: (condition, what the branch
# says), whitespace-normalised. ``None`` is the final ``else``. Round 2: the
# node tests below skip without node, so these are the pins that always run.
_NOTE_BRANCHES: list[tuple[str | None, str]] = [
    (
        'mat.state === "not_running"',
        'note = "maturity sweep not running: " + fmtN(mat.due_unmatured) + " rows past horizon,'
        ' 0 matured in the last day · last sweep " + at(mat.last_swept_at);',
    ),
    (
        'mat.state === "stalled"',
        'note = "pricing stalled: " + fmtN(mat.due_unmatured) + " rows past horizon, " +'
        ' (mat.priced_through ? "none due after " + mat.priced_through + " priced"'
        ' : "never priced") + ", oldest waiting since " + mat.oldest_awaiting_price_date +'
        ' " while the sweep runs · check the equity price store";',
    ),
    (
        "mat.due_unmatured > 0",
        'note = fmtN(mat.due_unmatured) + " rows past horizon awaiting a price (retried daily)";',
    ),
    ("maturedN > 0", 'note = "matured with a computed excess";'),
    ("closed", 'return head + closed + " · 0 priced";'),
    (None, 'note = "no cohort has reached its horizon yet";'),
]
_BRANCH_IDS = ["not_running", "stalled", "awaiting", "priced", "closed_only", "no_cohort"]


def _note_src() -> str:
    return " ".join(_fn(_html(), "maturityNote").split())


def _note_branches() -> list[tuple[str | None, str]]:
    body = _note_src()
    chain = body[body.index("let note; ") + len("let note; ") : body.rindex(" return head + note")]
    return [
        (m.group(1), m.group(2))
        for m in re.finditer(r"(?:if \((.+?)\) \{|else \{) (.+?) \}", chain)
    ]


class TestMaturityNoteStatic:
    @pytest.mark.parametrize("i", range(len(_NOTE_BRANCHES)), ids=_BRANCH_IDS)
    def test_each_branch_has_its_condition_and_text(self, i: int) -> None:
        branches = _note_branches()
        assert len(branches) > i, branches
        assert branches[i] == _NOTE_BRANCHES[i]

    def test_the_chain_has_exactly_these_branches_in_this_order(self) -> None:
        """Order is meaning: stalled after not_running, closed-only before
        "no cohort has reached its horizon yet" (OpenAI round 1)."""
        assert _note_branches() == _NOTE_BRANCHES

    def test_the_frame_around_the_chain(self) -> None:
        src = _note_src()
        assert 'const head = horizonDays + "d horizon · ";' in src
        assert (
            "const closed = mat.no_price_closed > 0 ? fmtN(mat.no_price_closed) +"
            ' " closed without a price" : "";'
        ) in src
        assert src.index('mat.state === "unknown"') < src.index("let note;")
        assert src.endswith('return head + note + (closed ? " · " + closed : ""); }')

    def test_times_are_read_with_their_offset(self) -> None:
        """OpenAI round 2: ``03:00-04:00`` is 07:00Z, not 03:00Z."""
        src = _note_src()
        assert 'const t = new Date(String(iso).replace(/(\\.\\d{3})\\d+/, "$1"));' in src
        assert 't.toISOString().slice(0, 16).replace("T", " ") + "Z"' in src
        assert "iso.slice(" not in src

    def test_never_priced_is_said_plainly(self) -> None:
        assert "since never" not in _html()
        assert "since " + "at(mat.last_priced_at)" not in _note_src()


# ── the card's note, executed (node) ───────────────────────────────────────


def _notes(cases: list[tuple[Any, int]]) -> list[str]:
    """Run festina.html's own ``maturityNote`` over (maturity, matured_n) cases."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = (
        _fn(_html(), "maturityNote")
        + "\nconst cases = JSON.parse(process.argv[1]);"
        + "\nconsole.log(JSON.stringify(cases.map(([m, n]) => maturityNote(m, n, 90))));"
    )
    out = subprocess.run(
        [node, "-e", script, json.dumps(cases)], capture_output=True, text=True, check=True
    )
    return list(json.loads(out.stdout))


def _mat(state: str, **kw: Any) -> dict[str, Any]:
    return {"state": state, "due_unmatured": 0, "no_price_closed": 0, **kw}


class TestMaturityNoteExecuted:
    def test_every_row_closed_without_a_price_never_reads_as_not_reached(self) -> None:
        """OpenAI round 1: one 90 d row closed without a price, none priced."""
        (note,) = _notes([(_mat("idle", no_price_closed=1), 0)])
        assert note == "90d horizon · 1 closed without a price · 0 priced"
        assert "no cohort has reached its horizon yet" not in note

    def test_nothing_due_and_nothing_closed_has_not_reached_its_horizon(self) -> None:
        (note,) = _notes([(_mat("idle"), 0)])
        assert note == "90d horizon · no cohort has reached its horizon yet"

    def test_priced_rows_beside_closed_ones(self) -> None:
        (note,) = _notes([(_mat("idle", no_price_closed=114), 3_200)])
        assert note == "90d horizon · matured with a computed excess · 114 closed without a price"

    def test_awaiting_rows(self) -> None:
        (note,) = _notes([(_mat("ok", due_unmatured=1_250, no_price_closed=3), 9)])
        assert note == (
            "90d horizon · 1,250 rows past horizon awaiting a price (retried daily)"
            " · 3 closed without a price"
        )

    def test_not_running(self) -> None:
        (note,) = _notes([(_mat("not_running", due_unmatured=14_806), 0)])
        assert note == (
            "90d horizon · maturity sweep not running: 14,806 rows past horizon,"
            " 0 matured in the last day · last sweep never"
        )

    def test_stalled(self) -> None:
        """The backlog shape: priced minutes ago, but nothing due after 08-31."""
        m = _mat(
            "stalled",
            due_unmatured=900,
            last_priced_at="2026-10-09T07:00:12.345678+00:00",
            priced_through="2026-08-31",
            oldest_awaiting_price_date="2026-09-07",
        )
        (note,) = _notes([(m, 3_200)])
        assert note == (
            "90d horizon · pricing stalled: 900 rows past horizon, none due after 2026-08-31"
            " priced, oldest waiting since 2026-09-07 while the sweep runs"
            " · check the equity price store"
        )

    def test_stalled_with_nothing_ever_priced(self) -> None:
        m = _mat("stalled", due_unmatured=12, oldest_awaiting_price_date="2026-10-01")
        (note,) = _notes([(m, 0)])
        assert note == (
            "90d horizon · pricing stalled: 12 rows past horizon, never priced, oldest"
            " waiting since 2026-10-01 while the sweep runs · check the equity price store"
        )

    def test_times_render_in_utc_whatever_the_offset(self) -> None:
        stamps = [
            "2026-10-01T03:00:12.123456-04:00",
            "2026-10-01T07:00:12+00:00",
            "2026-10-01T07:00:12Z",
        ]
        notes = _notes([(_mat("not_running", due_unmatured=1, last_swept_at=s), 0) for s in stamps])
        assert {n.rsplit("last sweep ", 1)[1] for n in notes} == {"2026-10-01 07:00Z"}

    def test_unknown_and_missing(self) -> None:
        assert (
            _notes([(_mat("unknown"), 0), (None, 0)])
            == ["90d horizon · maturity status unavailable"] * 2
        )


# ── /api/festina/pnl (driven over HTTP) ────────────────────────────────────


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: Any) -> Any:
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.monitoring.auth import reload_keys

    reload_keys()
    from sibyl.monitoring.ops_dashboard import create_app

    monkeypatch.setattr("sibyl.db.get_db", lambda: db)
    return TestClient(create_app(tmp_path))


class TestFestinaPnlRoute:
    def test_mature_n_excludes_rows_closed_without_a_price(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The dry-run's numbers: 14,567 priced + 114 closed = 14,681 matured."""
        cur = _Cur(
            [
                (
                    "GROUP BY cohort, horizon_days",
                    [("festina_composite", 90, 14_567, 0.4, 9.0, 1, 1, 1)],
                ),
                ("GROUP BY verdict", [("HOLD", 8_000, 6_567)]),
                ("WHERE matured = FALSE", [(125,)]),
                # the pre-fold query: every matured row, the closed ones too
                ("SELECT count(*) FROM festina_shadow_pnl WHERE matured = TRUE", [(14_681,)]),
                ("excess_return_pct IS NOT NULL), ", [(14_567, 114)]),
            ]
        )
        r = _client(tmp_path, monkeypatch, _DB(cur)).get("/api/festina/pnl")
        assert r.status_code == 200
        body = r.json()
        assert body["mature_n"] == 14_567
        assert body["no_price_closed_n"] == 114
        assert body["pending_n"] == 125
        verdict_sql = next(s for s, _ in cur.executed if "GROUP BY verdict" in s)
        assert "excess_return_pct IS NOT NULL" in verdict_sql
