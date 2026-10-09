"""#2515 — the Festina panels tell "accruing" from "pipeline off", and the IC
trend plots runs whose horizon has elapsed.

gmk, 2026-10-09 (read-only): ``festina_shadow_pnl`` held 23,196 rows, 0
matured, 14,806 past their horizon; ``sibyl-festina-mature.timer`` was
disabled and had never fired. The P&L panel still said "empirical excess is
accruing until the cohort matures". ``festina_composite_stats`` held 32 runs,
19 with a rank IC (all 19 older than 90 d), yet the trend took the newest 8 —
weekly runs spanning 49 days, so none could be measured — and rendered each
``n_tickers = 0`` row as a green 0.00 %.

Static page checks here are Python reads of ``festina.html``; the rendered
DOM (badge colour, note text) needs a browser (``--panels`` capture).
"""

from __future__ import annotations

import pathlib
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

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


# (due_unmatured, oldest_due_date, last_swept_at, no_price_closed, matured_n)
_GMK_20261009 = (14_806, date(2026, 6, 25), None, 0, 0)


def _pnl_db(status_row: tuple[Any, ...]) -> _DB:
    return _DB(
        _Cur(
            [
                ("count(*) FILTER", [status_row]),
                ("FROM festina_shadow_pnl", []),
            ]
        )
    )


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
        row = (125, date(2026, 7, 9), recent, 114, 3_200)
        monkeypatch.setattr("sibyl.db.get_db", lambda: _pnl_db(row))
        out = _read_festina_shadow_pnl(90, "SPY", 180)
        assert out["maturity"]["state"] == "ok"
        assert out["maturity"]["no_price_closed"] == 114
        assert out["maturity"]["last_swept_at"] == recent.isoformat()
        assert out["matured_n"] == 3_200

    def test_status_query_counts_due_against_today_utc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sibyl.monitoring.portal_routes import _read_festina_shadow_pnl

        db = _pnl_db(_GMK_20261009)
        monkeypatch.setattr("sibyl.db.get_db", lambda: db)
        _read_festina_shadow_pnl(90, "SPY", 180)
        sql, params = next((s, p) for s, p in db.cur.executed if "count(*) FILTER" in s)
        assert "updated_at > created_at" in sql  # the sweep's heartbeat
        assert sp.NO_PRICE_CLOSED_SQL in sql
        assert params["today"] == datetime.now(UTC).date()
        assert params["horizon"] == 90

    def test_http_route_carries_the_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

        monkeypatch.setattr("sibyl.db.get_db", lambda: _pnl_db(_GMK_20261009))
        r = TestClient(create_app(tmp_path)).get("/api/portal/festina/shadow-pnl")
        assert r.status_code == 200
        body = r.json()
        assert body["maturity"]["state"] == "not_running"
        assert body["maturity"]["due_unmatured"] == 14_806
        assert body["n_rows"] == 0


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
        sql = next(s for s, _ in db.cur.executed if "festina_composite_stats" in s)
        assert "LIMIT 8" not in sql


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
        assert "maturity sweep not running" in body
        assert "rows past horizon, 0 matured in the last day" in body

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
                if "count(*) FILTER" in sql:
                    raise RuntimeError("status query failed")
                super().execute(sql, params)

        series = [(88, "MSFT", date(2026, 6, 8), 50_000, 2.0, 49_800, 200)]
        cur = _BoomCur([("FROM festina_shadow_pnl", series)])
        monkeypatch.setattr("sibyl.db.get_db", lambda: _DB(cur))
        out = _read_festina_shadow_pnl(90, "SPY", 180)
        assert "error" not in out
        assert out["n_rows"] == 1
        assert out["maturity"]["state"] == "unknown"
        assert out["matured_n"] is None

    def test_page_reads_unknown_as_unavailable(self) -> None:
        body = _fn(_html(), "renderShadowPnl")
        assert 'mat.state === "unknown") matNote += "maturity status unavailable"' in body
