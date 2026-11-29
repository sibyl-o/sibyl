"""R1 (#2516, paper-trading-03, risk-07): every windowed metric says what it covers.

PnLTracker keeps the last 10,000 ``pnl_history`` samples (``pnl_tracker.py``, a weather
import path, so the cap is NOT touched here). At ~60 s per checkpoint that is ~6.9 days,
so every "Mo", "30D", "Max DD" and "Sharpe" on the dashboard silently covered ~6.9 days,
and Wk == Mo for every intraday book (both fell back to the same first sample).

Now every windowed metric carries ``coverage{first_ts, n_points, truncated, ...}``:
- a metric with a declared window (Wk, Mo, the risk page's 30D Sortino) is null when
  the history does not reach back over it, and its label states the real span
  ("6.9 d of 30");
- a metric over the retained history (Max DD, Sharpe) keeps its value and states its
  span, flagged when older samples were dropped;
- a book younger than the window is NOT uncovered: its whole life is inside it.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import pnl_history
from sibyl.monitoring.books import (
    BOOKS,
    CONTINUOUS,
    WEEKDAY_DAILY,
    required_books,
    writer_stopped,
)

from ._book_registry import seed_registry

REPO = Path(__file__).resolve().parents[3]
DAY = 86_400.0
NOW_DT = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC)  # a Friday
NOW_S = NOW_DT.timestamp()


def _stopped(last_s: float) -> bool:
    """A continuous book's writer at NOW (books.writer_stopped: no sample for an hour)."""
    return writer_stopped(CONTINUOUS, last_s, NOW_DT)


def _never(_last_s: float) -> bool:
    return False


def _rows(n: int, span_s: float, *, end_s: float = NOW_S, start_eq: int = 100_000) -> list[dict]:
    """``n`` samples evenly over ``span_s`` seconds ending at ``end_s``; equity rises 1c each."""
    step = span_s / (n - 1) if n > 1 else 0.0
    t0 = end_s - span_s
    return [
        {
            "ts": datetime.fromtimestamp(t0 + i * step, UTC).isoformat(),
            "equity_cents": start_eq + i,
        }
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# The coverage rule itself
# ---------------------------------------------------------------------------


class TestCoverage:
    def test_the_capped_history_cannot_answer_a_month(self):
        """10,000 points over 6.9 d: mo = null, labelled '6.9 d of 30'."""
        hist = _rows(10_000, 6.9 * DAY)
        value, cov = pnl_history.covered_window_pnl_cents(
            hist, 200_000, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert value is None
        assert cov["covered"] is False and cov["truncated"] is True
        assert cov["label"] == "6.9 d of 30"
        assert cov["n_points"] == 10_000
        assert cov["first_ts"] == hist[0]["ts"]

    def test_nor_a_week(self):
        hist = _rows(10_000, 6.9 * DAY)
        value, cov = pnl_history.covered_window_pnl_cents(
            hist, 200_000, 7 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert value is None and cov["label"] == "6.9 d of 7"

    def test_thirty_days_of_hourly_points_are_unchanged(self):
        hist = _rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0)
        equity = hist[-1]["equity_cents"]
        value, cov = pnl_history.covered_window_pnl_cents(
            hist, equity, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert cov["covered"] is True and cov["truncated"] is False
        assert cov["label"] == "30 d" and cov["whole_window"] is True
        # 722 hourly samples: the first is an hour before the window, the second AT
        # its start (counted), so 721 are in it.
        assert cov["n_points"] == 721
        assert value == pnl_history.pnl_window_cents(hist, equity, 30 * DAY, NOW_S)

    def test_a_book_younger_than_the_window_is_covered_by_its_whole_life(self):
        hist = _rows(500, 5 * DAY)
        equity = hist[-1]["equity_cents"]
        value, cov = pnl_history.covered_window_pnl_cents(
            hist, equity, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert cov["covered"] is True and cov["truncated"] is False
        assert value == equity - hist[0]["equity_cents"]
        assert cov["label"] == "5.0 d of 30" and cov["whole_window"] is False

    def test_the_bound_is_the_window_start_exactly(self):
        hist = _rows(10_000, 30 * DAY)  # capped, first sample AT the cutoff
        _, cov = pnl_history.covered_window_pnl_cents(
            hist, 1, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert cov["covered"] is True
        later = _rows(10_000, 30 * DAY - 1)  # one second short of it
        _, cov = pnl_history.covered_window_pnl_cents(
            later, 1, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert cov["covered"] is False

    def test_truncation_is_the_cap_exactly(self):
        _, cov = pnl_history.covered_window_pnl_cents(
            _rows(9_999, 6.9 * DAY), 1, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert cov["truncated"] is False and cov["covered"] is True
        _, cov = pnl_history.covered_window_pnl_cents(
            _rows(10_000, 6.9 * DAY), 1, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert cov["truncated"] is True

    def test_no_samples_is_null_never_zero(self):
        value, cov = pnl_history.covered_window_pnl_cents(
            [], 500_000, 7 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert value is None and cov["n_points"] == 0 and cov["first_ts"] is None

    def test_the_cap_is_the_trackers_own(self):
        """The cap lives in pnl_tracker.py as a literal (a weather import path, not
        edited here); this pins the dashboard's copy to it."""
        src = (REPO / "src" / "sibyl" / "monitoring" / "pnl_tracker.py").read_text()
        assert "if len(self._pnl_history) > 10000:" in src
        assert "self._pnl_history = self._pnl_history[-10000:]" in src
        assert pnl_history.PNL_HISTORY_CAP == 10_000

    def test_a_retained_history_metric_states_its_span(self):
        cov = pnl_history.history_coverage(_rows(10_000, 6.9 * DAY))
        assert cov["label"] == "6.9 d, older samples dropped"
        assert cov["truncated"] is True and cov["n_points"] == 10_000
        cov = pnl_history.history_coverage(_rows(100, 3 * DAY))
        assert cov["label"] == "3.0 d" and cov["truncated"] is False


# ---------------------------------------------------------------------------
# The right edge (R1 fold-1): a history whose data has ended covers no window
# ---------------------------------------------------------------------------


class TestRightEdge:
    def test_a_stale_book_is_not_a_covered_zero(self):
        """tau's repro (a): 300 samples over [now-40d, now-35d]. Both windows read
        covered "7 d" / "30 d" with value 0 and n_points 0, a fake $0 the hero added."""
        hist = _rows(300, 5 * DAY, end_s=NOW_S - 35 * DAY)
        for window in (7 * DAY, 30 * DAY):
            value, cov = pnl_history.covered_window_pnl_cents(
                hist, hist[-1]["equity_cents"], window, NOW_S, writer_stopped=_stopped
            )
            assert value is None
            assert cov["covered"] is False and cov["whole_window"] is False
            assert cov["label"] == "data ends 35.0 d ago"
            assert cov["n_points"] == 0 and cov["last_ts"] == hist[-1]["ts"]

    def test_a_capped_dead_book_answers_no_month(self):
        """tau's repro (b): 10,000 samples over 6.9 d ending 25 d ago. The month read
        covered "30 d" with the P&L of 5 stale days (7246 in the panel's probe)."""
        hist = _rows(10_000, 6.9 * DAY, end_s=NOW_S - 25 * DAY)
        value, cov = pnl_history.covered_window_pnl_cents(
            hist, hist[-1]["equity_cents"], 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert value is None
        assert cov["covered"] is False and cov["label"] == "data ends 25.0 d ago"
        # The data's own span, never measured to now.
        assert cov["span_s"] == pytest.approx(6.9 * DAY, abs=1)

    def test_no_sample_inside_the_window_is_uncovered_whatever_the_writer(self):
        """The newest sample must lie inside the window even for a writer that has
        not stopped (a cadence longer than the window)."""
        hist = _rows(300, 5 * DAY, end_s=NOW_S - 8 * DAY)
        _, cov = pnl_history.covered_window_pnl_cents(
            hist, 1, 7 * DAY, NOW_S, writer_stopped=_never
        )
        assert cov["covered"] is False and cov["label"] == "data ends 8.0 d ago"
        _, cov = pnl_history.covered_window_pnl_cents(
            hist, 1, 30 * DAY, NOW_S, writer_stopped=_never
        )
        assert cov["covered"] is True and cov["label"] == "5.0 d of 30"
        at_cutoff = _rows(300, 5 * DAY, end_s=NOW_S - 7 * DAY)
        _, cov = pnl_history.covered_window_pnl_cents(
            at_cutoff, 1, 7 * DAY, NOW_S, writer_stopped=_never
        )
        assert cov["covered"] is True and cov["n_points"] == 1

    def test_a_continuous_book_stops_at_its_cadence_exactly(self):
        hist = _rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0, end_s=NOW_S - 3_600)
        _, cov = pnl_history.covered_window_pnl_cents(
            hist, 1, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert cov["covered"] is True and cov["label"] == "30 d"
        hist = _rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0, end_s=NOW_S - 3_601)
        value, cov = pnl_history.covered_window_pnl_cents(
            hist, 1, 30 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert value is None and cov["covered"] is False
        assert cov["label"] == "data ends 1.0 h ago"

    def test_a_weekday_ledger_is_not_stopped_over_a_weekend(self):
        """A once-a-session writer (the value ledgers) is judged by the NYSE calendar:
        Friday's write still covers Monday morning, and is stopped by Tuesday."""
        fri_write = datetime(2026, 10, 9, 13, 45, tzinfo=UTC).timestamp()
        hist = _rows(200, 40 * DAY, end_s=fri_write)
        for now_dt, covered in (
            (datetime(2026, 10, 12, 12, 0, tzinfo=UTC), True),  # Mon, before the wake
            (datetime(2026, 10, 13, 12, 0, tzinfo=UTC), False),  # Tue: Monday's missed
        ):
            _, cov = pnl_history.covered_window_pnl_cents(
                hist,
                1,
                30 * DAY,
                now_dt.timestamp(),
                writer_stopped=lambda last, now_dt=now_dt: writer_stopped(
                    WEEKDAY_DAILY, last, now_dt
                ),
            )
            assert cov["covered"] is covered, now_dt

    def test_a_retained_history_span_is_the_datas_own(self):
        """Max DD / Sharpe: the span is first to last sample, and where the data ends
        is said at each read."""
        hist = _rows(10_000, 6.9 * DAY, end_s=NOW_S - 25 * DAY)
        cov = pnl_history.history_coverage(hist)
        assert cov["label"] == "6.9 d, older samples dropped"
        later = pnl_history.relabel_history_coverage(cov, NOW_S, writer_stopped=_stopped)
        assert later["stopped"] is True
        assert later["label"] == "6.9 d, older samples dropped, data ends 25.0 d ago"
        fresh = pnl_history.history_coverage(_rows(100, 3 * DAY))
        fresh = pnl_history.relabel_history_coverage(fresh, NOW_S, writer_stopped=_stopped)
        assert fresh["stopped"] is False and fresh["label"] == "3.0 d"


# ---------------------------------------------------------------------------
# The readers
# ---------------------------------------------------------------------------


def _tracker(history: list[dict], *, equity: int | None = None) -> dict[str, Any]:
    return {
        "initial_equity_cents": 100_000,
        "cash_cents": 100_000,
        "realized_pnl_cents": 0,
        "unrealized_pnl_cents": (equity or history[-1]["equity_cents"]) - 100_000 if history else 0,
        "trade_count": 1,
        "winning_trades": 0,
        "positions": {},
        "pnl_history": history,
        "kill_switch": {"triggered": False},
        "start_time": "2026-08-01T00:00:00+00:00",
    }


def _write(root: Path, key: str, payload: dict) -> Path:
    book = next(b for b in BOOKS if b.key == key)
    path = book.path(root)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    for sub in ("audit", "kill_switches", "recommendations"):
        (tmp_path / "data" / sub).mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(root: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.db import SibylDatabase

    def _no_pg(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("unit isolation: PG disabled")

    monkeypatch.setattr(SibylDatabase, "get_connection", _no_pg)
    monkeypatch.setattr(SibylDatabase, "transaction", _no_pg)
    from sibyl.monitoring.auth import reload_keys

    reload_keys()
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import _reset_risk_series_cache

    _reset_risk_series_cache()
    return TestClient(create_app(root))


def _now_rows(n: int, span_s: float) -> list[dict]:
    return _rows(n, span_s, end_s=time.time() - 1)


class TestPaperTradingRows:
    def test_a_capped_book_has_no_week_or_month_and_says_why(self, client: Any, root: Path):
        hist = _now_rows(10_000, 6.9 * DAY)
        _write(root, "futures", _tracker(hist))
        rows = {r["domain"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}
        nhl = rows["futures"]
        assert nhl["wk_pnl_cents"] is None and nhl["mo_pnl_cents"] is None
        assert nhl["mo_coverage"]["label"] == "6.9 d of 30"
        assert nhl["wk_coverage"]["label"] == "6.9 d of 7"
        # Reality: the coverage starts at the state file's own first sample.
        assert nhl["mo_coverage"]["first_ts"] == hist[0]["ts"]

    def test_a_covered_book_keeps_its_numbers(self, client: Any, root: Path):
        hist = _now_rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0)
        _write(root, "economics", _tracker(hist))
        econ = {r["domain"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}[
            "economics"
        ]
        assert isinstance(econ["mo_pnl_cents"], int)
        assert econ["mo_coverage"]["label"] == "30 d"

    def test_the_hero_totals_never_add_an_uncovered_book_as_zero(self, client: Any, root: Path):
        _write(root, "futures", _tracker(_now_rows(10_000, 6.9 * DAY)))
        _write(root, "economics", _tracker(_now_rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0)))
        summary = client.get("/api/portal/paper_trading").json()["summary"]
        assert summary["total_mo_pnl_cents"] is None
        assert summary["mo_uncovered"] == ["Futures"]
        assert summary["total_wk_pnl_cents"] is None

    def test_a_dead_book_is_named_never_added_as_zero(self, client: Any, root: Path):
        """Repro (a) through the route: a book whose data ended 35 d ago read
        covered with Wk = Mo = 0 and entered both hero totals."""
        _write(root, "futures", _tracker(_rows(300, 5 * DAY, end_s=time.time() - 35 * DAY)))
        _write(root, "economics", _tracker(_now_rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0)))
        body = client.get("/api/portal/paper_trading").json()
        nhl = {r["domain"]: r for r in body["rows"]}["futures"]
        assert nhl["wk_pnl_cents"] is None and nhl["mo_pnl_cents"] is None
        assert nhl["mo_coverage"]["label"] == "data ends 35.0 d ago"
        assert body["summary"]["total_wk_pnl_cents"] is None
        assert body["summary"]["total_mo_pnl_cents"] is None
        assert body["summary"]["wk_uncovered"] == ["Futures"]
        assert body["summary"]["mo_uncovered"] == ["Futures"]
        assert nhl["metrics_coverage"]["label"] == "5.0 d, data ends 35.0 d ago"

    def test_a_capped_dead_book_has_no_month(self, client: Any, root: Path):
        """Repro (b) through the route."""
        _write(root, "futures", _tracker(_rows(10_000, 6.9 * DAY, end_s=time.time() - 25 * DAY)))
        nhl = {r["domain"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}[
            "futures"
        ]
        assert nhl["mo_pnl_cents"] is None
        assert nhl["mo_coverage"]["label"] == "data ends 25.0 d ago"

    def test_max_dd_and_sharpe_state_their_span(self, client: Any, root: Path):
        _write(root, "futures", _tracker(_now_rows(10_000, 6.9 * DAY)))
        nhl = {r["domain"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}[
            "futures"
        ]
        assert nhl["metrics_coverage"]["label"] == "6.9 d, older samples dropped"
        assert nhl["metrics_coverage"]["truncated"] is True


class TestLedgerMetrics:
    def test_a_ledgers_max_dd_spans_its_whole_nav_history(self, root: Path):
        """The ledger parser kept only the last 64 NAV points and computed Max DD and
        Sharpe over them; a dip older than 64 days vanished."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        navs = [25_000.0] * 100
        navs[10] = 20_000.0  # a 20% dip, 90 points back
        now = datetime.now(UTC)
        ledger = {
            "cash": 1_000.0,
            "holdings": {},
            "nav_history": [
                {"date": "d", "ts": (now - timedelta(days=100 - i)).isoformat(), "nav": nav}
                for i, nav in enumerate(navs)
            ],
            "realized_cents": 0,
            "model_dir": "models/equities_v7",
        }
        _write(root, "equities_30d", ledger)
        row = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}["equities_30d"]
        assert row["max_drawdown_pct"] == 20.0
        assert row["metrics_coverage"]["n_points"] == 100
        assert row["metrics_coverage"]["first_ts"] == ledger["nav_history"][0]["ts"]

    def test_a_ledgers_week_and_month_run_on_its_whole_nav_series(self, client: Any, root: Path):
        """Fold-1, item 3: Wk / Mo ran on the 64-point sparkline, so a ledger written ~5
        times a day read "12.8 d of 30" with 40 d on file."""
        from sibyl.monitoring.pnl_history import pnl_window_cents

        # Last written 3 h ago: fresh for a once-a-session writer, stopped for an hourly one.
        now = time.time() - 3 * 3_600
        step = 40 * DAY / 199
        ledger = {
            "cash": 1_000.0,
            "holdings": {},
            "nav_history": [
                {
                    "date": "d",
                    "ts": datetime.fromtimestamp(now - (199 - i) * step, UTC).isoformat(),
                    "nav": 25_000.0 + i,
                }
                for i in range(200)
            ],
            "realized_cents": 0,
            "model_dir": "models/equities_v7",
        }
        _write(root, "equities_30d", ledger)
        row = {r["book"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}[
            "Equities 30d"
        ]
        full = [{"ts": h["ts"], "equity_cents": int(h["nav"] * 100)} for h in ledger["nav_history"]]
        assert row["mo_coverage"]["label"] == "30 d" and row["wk_coverage"]["label"] == "7 d"
        assert row["mo_pnl_cents"] == pnl_window_cents(
            full, full[-1]["equity_cents"], 30 * DAY, time.time()
        )
        assert row["metrics_coverage"]["stopped"] is False
        assert len(row["sparkline"]) <= 64


class TestRelabel:
    def test_where_the_data_ends_is_re_derived_at_each_read_not_frozen_at_the_parse(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Parsed state is cached per file mtime; whether the book has stopped writing
        must still be judged at each read (the span is the data's own, fold-1)."""
        from sibyl.monitoring import ops_dashboard
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _write(root, "futures", _tracker(_now_rows(100, 3 * DAY)))
        reader = DashboardDataReader(root, cache_ttl_s=3_600.0)
        first = {s["book"]: s for s in reader.read_paper_states()}["futures"]["metrics_coverage"]
        real = time.time
        monkeypatch.setattr(ops_dashboard.time, "time", lambda: real() + DAY)
        later = {s["book"]: s for s in reader.read_paper_states()}["futures"]["metrics_coverage"]
        assert first["label"] == "3.0 d" and first["stopped"] is False
        assert later["label"] == "3.0 d, data ends 1.0 d ago" and later["stopped"] is True


class TestRiskSeries:
    def test_the_30d_sortino_is_null_when_the_window_is_uncovered(self, root: Path):
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        hist = _now_rows(10_000, 6.9 * DAY)
        # A dip so a Sortino would exist if the window were covered.
        hist[5_000]["equity_cents"] -= 5_000
        _write(root, "futures", _tracker(hist))
        _reset_risk_series_cache()
        row = {e["strategy"]: e for e in _compute_risk_series(root, days=30)["strategies"]}[
            "futures"
        ]
        assert row["sortino_30d"] is None
        assert row["coverage"]["label"] == "6.9 d of 30"
        assert row["coverage"]["truncated"] is True

    def test_a_covered_30d_window_keeps_its_sortino(self, root: Path):
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        hist = _now_rows(9_000, 29 * DAY)  # under the cap: the book's whole life
        for i in range(0, 9_000, 7):
            hist[i]["equity_cents"] -= 3  # downside, so the ratio is defined
        _write(root, "futures", _tracker(hist))
        _reset_risk_series_cache()
        row = {e["strategy"]: e for e in _compute_risk_series(root, days=30)["strategies"]}[
            "futures"
        ]
        assert row["coverage"]["covered"] is True
        assert row["sortino_30d"] is not None

    def test_a_short_covered_window_states_its_span(self, root: Path):
        """Fold-1, item 2: a 29 d book's Sortino is a number over 29 d, and its coverage
        says so (the page appends the label when the window is not whole)."""
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        hist = _now_rows(9_000, 29 * DAY)
        for i in range(0, 9_000, 7):
            hist[i]["equity_cents"] -= 3
        _write(root, "futures", _tracker(hist))
        _reset_risk_series_cache()
        row = {e["strategy"]: e for e in _compute_risk_series(root, days=30)["strategies"]}[
            "futures"
        ]
        assert row["sortino_30d"] is not None
        assert row["coverage"]["label"] == "29.0 d of 30"
        assert row["coverage"]["whole_window"] is False

    def test_a_dead_books_30d_sortino_is_null_and_says_where_its_data_ends(self, root: Path):
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        hist = _rows(10_000, 6.9 * DAY, end_s=time.time() - 25 * DAY)
        for i in range(0, 10_000, 7):
            hist[i]["equity_cents"] -= 3
        _write(root, "futures", _tracker(hist))
        _reset_risk_series_cache()
        row = {e["strategy"]: e for e in _compute_risk_series(root, days=30)["strategies"]}[
            "futures"
        ]
        assert row["sortino_30d"] is None
        assert row["coverage"]["label"] == "data ends 25.0 d ago"


# ---------------------------------------------------------------------------
# The pages render the server's coverage (static checks over page source)
# ---------------------------------------------------------------------------

PAGES = REPO / "src" / "sibyl" / "monitoring" / "static" / "portal" / "pages"


class TestPages:
    def test_paper_trading_labels_wk_and_mo_with_their_coverage(self):
        text = (PAGES / "paper-trading.html").read_text()
        assert "    if (cents == null) {" in text
        assert 'text: "— " + label' in text
        assert "r.mo_coverage" in text and "r.wk_coverage" in text
        assert "r.metrics_coverage" in text
        assert "r.wk_pnl_cents || 0" not in text and "r.mo_pnl_cents || 0" not in text

    def test_the_paper_trading_hero_reads_the_server_totals(self):
        text = (PAGES / "paper-trading.html").read_text()
        assert "summ.total_mo_pnl_cents" in text and "summ.total_wk_pnl_cents" in text
        assert "        patchWeekMonth(summ);" in text
        assert (
            "for (const r of rows) { wk += r.wk_pnl_cents || 0; mo += r.mo_pnl_cents || 0; }"
            not in text
        )

    def test_the_risk_page_labels_its_30d_metrics_with_their_coverage(self):
        text = (PAGES / "risk.html").read_text()
        assert "st.coverage" in text and "r.coverage" in text
        # Each tile states its window's real span.
        assert '      el("span", { cls: "muted", text: cov.label || "" }),' in text

    def test_the_risk_table_states_a_short_window_beside_its_numbers(self):
        text = (PAGES / "risk.html").read_text()
        assert (
            "    const shortSpan = r => (r.coverage && !r.coverage.whole_window && r.coverage.label)"
            in text
        )
        assert text.count("+ shortSpan(r);") == 2  # Window worst and Sortino 30d

    def test_the_paper_trading_hero_names_the_books_it_leaves_out(self):
        text = (PAGES / "paper-trading.html").read_text()
        assert '"wk — (not covered: " + _verdict.wkUncovered.join(", ") + ")"' in text
        assert '"mo — (not covered: " + _verdict.moUncovered.join(", ") + ")"' in text
        assert "wkUncovered: [], moUncovered: []," in text
        assert "books' history <" not in text


# ---------------------------------------------------------------------------
# Fold-2 MUST 1: a ts no datetime can show is unparseable, and never raises
# ---------------------------------------------------------------------------

#: The epochs a datetime can show, a day inside its own range at each end.
LO = datetime(1, 1, 2, tzinfo=UTC).timestamp()
HI = datetime(9999, 12, 30, tzinfo=UTC).timestamp()
#: The workflow critic's row: an epoch-MILLISECOND ts, which reads as the year 57755.
EPOCH_MS = 1_760_436_000_000

BAD_VARIANTS = ("epoch_ms_last", "epoch_ms_mid", "nan_first", "inf_str_last", "huge_int_last")


def _with_bad(hist: list[dict], variant: str) -> list[dict]:
    """``hist`` with one row a datetime cannot show, where the workflow critic put it."""
    last_s = pnl_history.row_ts_epoch(hist[-1])
    mid_s = pnl_history.row_ts_epoch(hist[len(hist) // 2])
    assert last_s is not None and mid_s is not None
    at, row = {
        "epoch_ms_last": (len(hist), {"ts": (last_s + 30) * 1000.0, "equity_cents": 1}),
        "epoch_ms_mid": (len(hist) // 2, {"ts": mid_s * 1000.0, "equity_cents": 1}),
        "nan_first": (0, {"ts": float("nan"), "equity_cents": 1}),
        "inf_str_last": (len(hist), {"ts": "inf", "equity_cents": 1}),
        "huge_int_last": (len(hist), {"ts": 10**400, "equity_cents": 1}),
    }[variant]
    out = list(hist)
    out.insert(at, row)
    return out


class TestUnrepresentableTs:
    @pytest.mark.parametrize(
        "raw",
        [
            EPOCH_MS,
            float(EPOCH_MS),
            str(EPOCH_MS),
            float("nan"),
            "nan",
            float("inf"),
            "-inf",
            10**400,
            math.nextafter(HI, math.inf),
            math.nextafter(LO, -math.inf),
        ],
    )
    def test_a_ts_no_datetime_can_show_is_unparseable(self, raw: Any):
        assert pnl_history.row_ts_epoch({"ts": raw, "equity_cents": 1}) is None

    def test_the_representable_range_is_pinned_at_both_ends(self):
        """Each end parses AND formats: the oldest / newest sample is shown as a date."""
        assert pnl_history.row_ts_epoch({"ts": HI}) == HI
        assert pnl_history.row_ts_epoch({"ts": LO}) == LO
        cov = pnl_history.history_coverage(
            [{"ts": LO, "equity_cents": 1}, {"ts": HI, "equity_cents": 2}]
        )
        assert cov["first_ts"] == "0001-01-02T00:00:00+00:00"
        assert cov["last_ts"] == "9999-12-30T00:00:00+00:00"
        # The legacy numeric shape, epoch SECONDS, still parses.
        assert pnl_history.row_ts_epoch({"ts": 1_760_436_000}) == 1_760_436_000.0

    @pytest.mark.parametrize("variant", BAD_VARIANTS)
    def test_one_bad_row_changes_no_coverage(self, variant: str):
        """The fold-1 regression: _sample_bounds formatted every newer row, so one
        epoch-ms ts raised "year 57755 is out of range" out of every reader."""
        hist = _rows(300, 12 * DAY, end_s=NOW_S - 60)
        bad = _with_bad(hist, variant)
        for window in (7 * DAY, 30 * DAY):
            assert pnl_history.window_coverage(
                bad, window, NOW_S, writer_stopped=_stopped
            ) == pnl_history.window_coverage(hist, window, NOW_S, writer_stopped=_stopped)
        assert pnl_history.history_coverage(bad) == pnl_history.history_coverage(hist)
        assert pnl_history.covered_window_pnl_cents(
            bad, 5, 7 * DAY, NOW_S, writer_stopped=_stopped
        ) == pnl_history.covered_window_pnl_cents(hist, 5, 7 * DAY, NOW_S, writer_stopped=_stopped)


ROUTE_BAD_VARIANTS = ("epoch_ms_mid", "epoch_ms_last", "nan_first", "huge_int_last")

#: Fold-3 MUST 3: fold-2's own route test read the wall clock. At time.time() ==
#: 1792010072 (2026-10-14T20:34:32Z) its epoch_ms_last row's ts, 1792010101000.0, is a
#: basic-format ISO date to datetime.fromisoformat (1792-01-01T10:00, naive), and
#: /api/trading's day-open compared that with an aware datetime and raised. At NOW_S
#: the same digits are no date. Both instants are pinned.
CLOCKS = {"bad_ts_reads_as_1792": 1_792_010_072.0, "bad_ts_reads_as_nothing": NOW_S}


@pytest.fixture(params=sorted(CLOCKS))
def frozen_clock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> float:
    """``time.time()`` at one instant, and the risk series' clock with it (it reads
    ``datetime.now`` unless ``now`` is injected; the tree carries no freezegun)."""
    import functools

    from sibyl.monitoring import portal_routes

    t = CLOCKS[request.param]
    monkeypatch.setattr(time, "time", lambda: t)
    monkeypatch.setattr(
        portal_routes,
        "_compute_risk_series",
        functools.partial(portal_routes._compute_risk_series, now=datetime.fromtimestamp(t, UTC)),
    )
    return t


class TestABadTsTakesNoReaderDown:
    @pytest.mark.parametrize("variant", ROUTE_BAD_VARIANTS)
    def test_a_halted_book_stays_listed_when_another_books_history_has_a_bad_ts(
        self, client: Any, root: Path, variant: str
    ):
        """The workflow critic's drive_halt.py, through the route: one epoch-ms ts in
        NHL's history made /api/portal/halts/active answer no halts while a kill
        switch was TRIGGERED (the fold-1 regression, fail-open on a safety surface)."""
        # A healthy fleet beside them (#2583: a required book with no checkpoint is unread,
        # so only a fully read set has a count).
        seed_registry(root)
        _write(root, "futures", _tracker(_with_bad(_now_rows(300, 12 * DAY), variant)))
        econ = _tracker(_now_rows(300, 12 * DAY))
        econ["kill_switch"] = {"triggered": True, "reason": "test halt"}
        _write(root, "economics", econ)
        body = client.get("/api/portal/halts/active").json()
        assert [(h["strategy"], h["halt_type"]) for h in body["halts"]] == [("Economics", "auto")]
        assert body["count"] == 1

    # The critic's three rows, and the 401-digit int: /api/trading shipped the last row's
    # raw ts as last_pnl_ts, which orjson cannot encode (fold-3 MUST 3 ships it parsed).
    @pytest.mark.parametrize(
        "variant", ("epoch_ms_mid", "epoch_ms_last", "nan_first", "huge_int_last")
    )
    def test_every_reader_of_the_states_keeps_both_books(
        self, frozen_clock: float, client: Any, root: Path, variant: str
    ):
        """drive_badts.py / drive_badts2.py: paper_trading answered rows=[], /api/trading
        and /api/portal/risk/series 500'd, and /metrics dropped every heartbeat gauge.

        At a pinned clock (fold-3 MUST 3): the rows are built from it, so whether a bad
        ts reads as a date depends on the instant, never on when the suite runs."""
        clean = _rows(300, 12 * DAY, end_s=frozen_clock - 1)
        _write(
            root, "futures", _tracker(_with_bad(clean, variant), equity=clean[-1]["equity_cents"])
        )
        _write(root, "economics", _tracker(_rows(300, 12 * DAY, end_s=frozen_clock - 1)))
        body = client.get("/api/portal/paper_trading").json()
        assert "error" not in body
        rows = {r["domain"]: r for r in body["rows"]}
        assert sorted(rows) == ["economics", "futures"]
        # The bad row is unparseable: NHL's week reads as its clean history's.
        assert rows["futures"]["wk_coverage"]["label"] == "7 d"
        assert isinstance(rows["futures"]["wk_pnl_cents"], int)
        trading = client.get("/api/trading")
        assert trading.status_code == 200
        assert sorted(s["domain"] for s in trading.json()) == ["economics", "futures"]
        series = client.get("/api/portal/risk/series?days=30")
        assert series.status_code == 200
        assert sorted(s["strategy"] for s in series.json()["strategies"]) == [
            "economics",
            "futures",
        ]
        metrics = client.get("/metrics")
        assert set(re.findall(r'heartbeat_age_seconds\{[^}]*book="([^"]+)"', metrics.text)) == {
            "economics",
            "futures",
        }


# ---------------------------------------------------------------------------
# Fold-2 MUST 2: a ledger's whole NAV series stays on the server
# ---------------------------------------------------------------------------


def _ledger(n: int, span_s: float, *, end_s: float) -> dict[str, Any]:
    """A value ledger: ``n`` NAV points over ``span_s`` ending at ``end_s``."""
    step = span_s / (n - 1)
    return {
        "cash": 1_000.0,
        "holdings": {},
        "nav_history": [
            {
                "date": "d",
                "ts": datetime.fromtimestamp(end_s - (n - 1 - i) * step, UTC).isoformat(),
                "nav": 25_000.0 + i,
            }
            for i in range(n)
        ],
        "realized_cents": 0,
        "model_dir": "models/equities_v7",
    }


class TestFullSeriesStaysOnTheServer:
    def test_no_client_payload_ships_a_ledgers_whole_nav_series(self, client: Any, root: Path):
        """/api/trading and /api/portal/live shipped every value ledger's whole NAV
        series (up to 512 rows); no client code reads it."""
        from sibyl.monitoring.portal_routes import _reset_live_composite_cache

        _write(root, "equities_30d", _ledger(200, 40 * DAY, end_s=time.time() - 3 * 3_600))
        _reset_live_composite_cache()
        trading = {s["book"]: s for s in client.get("/api/trading").json()}
        assert "equities_30d" in trading
        assert "full_series" not in trading["equities_30d"]
        live = {s["book"]: s for s in client.get("/api/portal/live").json()["trading"]}
        assert "equities_30d" in live
        assert "full_series" not in live["equities_30d"]
        for path in ("/api/trading", "/api/portal/live", "/api/portal/paper_trading"):
            assert "full_series" not in client.get(path).text, path
        # The server still reads it: the ledger's month runs on its whole series.
        row = {r["book"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}[
            "Equities 30d"
        ]
        assert row["mo_coverage"]["label"] == "30 d"


# ---------------------------------------------------------------------------
# Fold-2 MUST 3: `sibyl paper status` is the portal's row
# ---------------------------------------------------------------------------


class TestCliRowIsThePortalRow:
    def test_the_cli_row_states_wk_and_mo_as_the_portal_does(self, client: Any, root: Path):
        """`cli/paper_cli._state_to_row` says "Same shape as the /api/portal/paper_trading
        row"; it ran the uncovered window on a ledger's 64-point sparkline, so a capped
        live book read Wk == Mo == 9999 and a dead one Wk == Mo == 0."""
        from sibyl.cli.paper_cli import _state_to_row
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _write(root, "futures", _tracker(_rows(10_000, 6.9 * DAY, end_s=time.time() - 30)))
        _write(root, "vrp", _tracker(_rows(500, 20 * DAY, end_s=time.time() - 35 * DAY)))
        _write(root, "economics", _tracker(_now_rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0)))
        _write(root, "equities_30d", _ledger(200, 40 * DAY, end_s=time.time() - 3 * 3_600))
        portal = {r["book"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}
        cli = {
            r["book"]: r for r in map(_state_to_row, DashboardDataReader(root).read_paper_states())
        }
        assert sorted(cli) == sorted(portal)
        values = ("wk_pnl_cents", "mo_pnl_cents")
        assert {b: [r[k] for k in values] for b, r in cli.items()} == {
            b: [r[k] for k in values] for b, r in portal.items()
        }
        for book, row in portal.items():
            for key in ("wk", "mo"):
                for field in ("label", "covered", "whole_window", "first_ts", "last_ts"):
                    assert cli[book][f"{key}_coverage"][field] == row[f"{key}_coverage"][field], (
                        book,
                        key,
                        field,
                    )
        assert portal["Futures"]["wk_coverage"]["label"] == "6.9 d of 7"
        assert portal["VRP Harvest"]["mo_coverage"]["label"] == "data ends 35.0 d ago"
        assert portal["Equities 30d"]["mo_coverage"]["label"] == "30 d"


# ---------------------------------------------------------------------------
# Fold-2 SHOULD 5: a span short of its window never reads as the whole of it
# ---------------------------------------------------------------------------


class TestShortSpanLabel:
    def test_a_span_short_of_the_window_never_reads_as_the_whole_of_it(self):
        """economics' Wk read covered=False labelled "7.0 d of 7" (6.97 d rounded up)."""
        value, cov = pnl_history.covered_window_pnl_cents(
            _rows(10_000, 6.97 * DAY), 1, 7 * DAY, NOW_S, writer_stopped=_stopped
        )
        assert value is None and cov["covered"] is False
        assert cov["label"] == "6.9 d of 7"

    def test_the_floor_is_at_the_tenth_exactly(self):
        for span_s, label in ((6.9 * DAY, "6.9 d of 30"), (6.9 * DAY - 1, "6.8 d of 30")):
            cov = pnl_history.window_coverage(
                _rows(10_000, span_s), 30 * DAY, NOW_S, writer_stopped=_stopped
            )
            assert cov["label"] == label, span_s

    def test_a_retained_history_span_has_no_window_and_is_rounded(self):
        """Max DD / Sharpe state the data's own span; there is no window to fall short of."""
        assert pnl_history.history_coverage(_rows(100, 6.97 * DAY))["label"] == "7.0 d"


# ---------------------------------------------------------------------------
# Fold-3 MUST 1: an ISO ts is bounded as a numeric one is
# ---------------------------------------------------------------------------


class TestIsoTsIsBounded:
    @pytest.mark.parametrize(
        "raw",
        [
            "9999-12-31T23:59:59+00:00",
            "9999-12-31T23:59:59-12:00",
            "9999-12-31T23:59:59",
            "0001-01-01T00:00:00+00:00",
            "0001-01-01T00:00:00+14:00",
        ],
    )
    def test_an_iso_ts_no_datetime_can_show_is_unparseable(self, raw: str):
        """A weekday book's newest sample at '9999-12-31T23:59:59+00:00' parsed, and its
        NYSE civil day + 1 overflowed out of read_paper_states (every halt was lost)."""
        assert pnl_history.row_ts_epoch({"ts": raw}) is None

    def test_the_iso_range_is_the_numeric_range_at_both_ends(self):
        assert pnl_history.row_ts_epoch({"ts": "9999-12-30T00:00:00+00:00"}) == HI
        assert pnl_history.row_ts_epoch({"ts": "0001-01-02T00:00:00+00:00"}) == LO
        assert pnl_history.row_ts_epoch({"ts": "9999-12-30T00:00:01+00:00"}) is None
        assert pnl_history.row_ts_epoch({"ts": "0001-01-01T23:59:59+00:00"}) is None
        # The weekday writer rule takes the NYSE day + 1 of either end without raising.
        assert writer_stopped(WEEKDAY_DAILY, HI, NOW_DT) is False
        assert writer_stopped(WEEKDAY_DAILY, LO, NOW_DT) is True

    def test_a_weekday_writer_is_judged_at_the_newest_sample_a_date_can_show(self):
        hist = _rows(60, 40 * DAY, end_s=NOW_S - 3_600)
        bad = [*hist, {"ts": "9999-12-31T23:59:59+00:00", "equity_cents": 1}]
        cov = pnl_history.history_coverage(bad)
        assert cov == pnl_history.history_coverage(hist)
        stopped = pnl_history.relabel_history_coverage(
            cov, NOW_S, writer_stopped=lambda last: writer_stopped(WEEKDAY_DAILY, last, NOW_DT)
        )
        assert stopped["stopped"] is False


# ---------------------------------------------------------------------------
# Fold-3 MUST 2: one book's unreadable state takes no other book down
# ---------------------------------------------------------------------------


#: One malformed value in one book, as the fold-2 fuzz found them (fuzz/repro.py): each
#: made read_paper_states raise, so /api/portal/halts/active answered no halts at all,
#: kill switches and halt files alike. (book key, field, value, the parse's error class)
UNREADABLE: dict[str, tuple[str, str | None, Any, str]] = {
    "tracker_equity_none": ("futures", "equity_cents", None, "TypeError"),
    "tracker_equity_str": ("futures", "equity_cents", "123", "TypeError"),
    "tracker_equity_nan": ("futures", "equity_cents", float("nan"), "ValueError"),
    "ledger_nav_not_a_number": ("equities_30d", "nav", "abc", "ValueError"),
    "ledger_row_not_a_dict": ("equities_30d", None, "x", "AttributeError"),
    # Fold-4 F3 (m01): an error class outside TypeError / ValueError / AttributeError.
    "ledger_nav_overflow": ("equities_30d", "nav", 1e308, "OverflowError"),
}
BOOK_KEYS = ["economics", "equities_30d", "futures"]
HALTED = ["Economics", "manual_test"]


def _books_with(root: Path, variant: str | None, *, nhl_halted: bool = False) -> None:
    """Futures (a tracker; NHL until its 2026-11-28 retirement), Economics (a tracker, its
    kill switch TRIGGERED), Equities 30d (a value ledger) and a manual halt file;
    ``variant`` puts one bad value in one book."""
    now = time.time()
    hist = _rows(300, 12 * DAY, end_s=now - 60)
    ledger = _ledger(200, 40 * DAY, end_s=now - 3 * 3_600)
    if variant is not None:
        key, field, value, _cls = UNREADABLE[variant]
        rows = hist if key == "futures" else ledger["nav_history"]
        mid = len(rows) // 2
        rows[mid] = value if field is None else {**rows[mid], field: value}
    nhl = _tracker(hist, equity=hist[-1]["equity_cents"])
    nhl["kill_switch"] = {"triggered": nhl_halted}
    _write(root, "futures", nhl)
    econ = _tracker(_rows(300, 12 * DAY, end_s=now - 60))
    econ["kill_switch"] = {"triggered": True, "reason": "test halt"}
    _write(root, "economics", econ)
    _write(root, "equities_30d", ledger)
    (root / "data" / "kill_switches" / "manual_test.halted").write_text(
        json.dumps(
            {
                "strategy": "manual_test",
                "halted_at": "2026-10-14T00:00:00+00:00",
                "reason": "manual: test",
            }
        )
    )


def _halted(body: dict[str, Any]) -> list[str]:
    return sorted(h["strategy"] for h in body["halts"])


class TestOneUnreadableBookTakesNoOtherDown:
    @pytest.mark.parametrize("variant", sorted(UNREADABLE))
    def test_every_halt_stays_listed_and_every_route_answers(
        self, client: Any, root: Path, variant: str
    ):
        """One book's parse raised out of read_paper_states, so halts/active answered
        {"halts": [], "count": 0} (94 of 543 fuzz cases) and /api/status, /api/trading
        500'd. The book is now a row marked unreadable; every other book is untouched."""
        from sibyl.monitoring.portal_routes import _reset_live_composite_cache

        key, _field, _value, cls = UNREADABLE[variant]
        _books_with(root, variant)
        _reset_live_composite_cache()
        body = client.get("/api/portal/halts/active").json()
        assert _halted(body) == HALTED
        # #2582: the unreadable book's own latch reads armed, not tripped, so its halt
        # state is unknown: the known halts stay listed and the set is unread (count
        # None), never the count 2 this pin used to assert as a full read.
        assert body["count"] is None and body["available"] is False
        # The unreadable book, and (#2583) every required book this three-book fixture
        # writes no checkpoint for (equities_30d's LiveTrader checkpoint included): each
        # named, never read as no halt.
        no_file = [b.key for b in required_books() if b.key not in BOOK_KEYS]
        assert body["unread_books"] == sorted({key, "equities_30d", *no_file})
        for path in (
            "/api/status",
            "/api/trading",
            "/api/portal/live",
            "/api/portal/paper_trading",
        ):
            assert client.get(path).status_code == 200, path
        live = client.get("/api/portal/live").json()
        assert _halted(live["halts_active"]) == HALTED
        assert sorted(s["book"] for s in live["trading"]) == BOOK_KEYS
        trading = {s["book"]: s for s in client.get("/api/trading").json()}
        assert sorted(trading) == BOOK_KEYS
        # The reason CLASS, never the exception's text (it can carry the file's data).
        assert trading[key]["state_unreadable"] == f"state unreadable ({cls})"
        assert [b for b, s in trading.items() if s.get("state_unreadable")] == [key]
        assert client.get("/api/status").json()["paper_versions"] == 3
        paper = client.get("/api/portal/paper_trading").json()
        rows = {r["domain"] + ":" + r["book"]: r for r in paper["rows"]}
        assert len(rows) == 3
        assert [r["book"] for r in rows.values() if r["state_unreadable"]] == [
            next(b.label for b in BOOKS if b.key == key)
        ]
        assert paper["summary"]["unreadable"] == [next(b.label for b in BOOKS if b.key == key)]
        for path in ("/api/trading", "/api/portal/paper_trading", "/api/portal/live"):
            text = client.get(path).text
            assert "could not convert" not in text and "unsupported operand" not in text, path

    @pytest.mark.parametrize("variant", ["tracker_equity_none", "tracker_equity_nan"])
    def test_an_unreadable_tracker_keeps_its_own_kill_switch(
        self, client: Any, root: Path, variant: str
    ):
        """Its latch is in the file and is read without the history that failed."""
        _books_with(root, variant, nhl_halted=True)
        assert _halted(client.get("/api/portal/halts/active").json()) == [
            "Economics",
            "Futures",
            "manual_test",
        ]
        nhl = {s["book"]: s for s in client.get("/api/trading").json()}["futures"]
        assert nhl["state_unreadable"]
        assert nhl["kill_switch_status"] == "HALTED"

    def test_an_unreadable_ledger_keeps_its_traders_kill_switch(self, client: Any, root: Path):
        """A value ledger's latch is its LiveTrader's checkpoint, a file of its own."""
        _books_with(root, "ledger_nav_not_a_number")
        (root / "data" / "equities_value_30d_checkpoint.json").write_text(
            json.dumps({"kill_switch": {"triggered": True}})
        )
        assert _halted(client.get("/api/portal/halts/active").json()) == [
            "Economics",
            "Equities 30d",
            "manual_test",
        ]
        row = {s["book"]: s for s in client.get("/api/trading").json()}["equities_30d"]
        assert row["state_unreadable"] == "state unreadable (ValueError)"
        assert row["kill_switch_status"] == "HALTED"

    def test_a_latch_that_cannot_be_read_is_unknown(self, client: Any, root: Path):
        _books_with(root, "tracker_equity_none")
        state = json.loads((root / "data" / "paper_futures_state.json").read_text())
        del state["kill_switch"]
        (root / "data" / "paper_futures_state.json").write_text(json.dumps(state))
        nhl = {s["book"]: s for s in client.get("/api/trading").json()}["futures"]
        assert nhl["kill_switch_status"] == "unknown"
        assert nhl["kill_switch_latch"] is None
        row = {r["book"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}[
            "Futures"
        ]
        assert row["kill_switch_status"] == "unknown"
        assert row["state_unreadable"] == "state unreadable (TypeError)"

    def test_an_unreadable_book_claims_no_number(self, root: Path):
        """Unknown is absent, never a 0 a total would add: the row carries its identity,
        its latch and why it is unreadable, and no P&L, equity or count."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, "tracker_equity_str")
        nhl = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}["futures"]
        for field in ("equity_cents", "total_pnl_cents", "trade_count", "open_positions"):
            assert field not in nhl, field
        assert nhl["pnl_history"] == []
        assert (
            nhl["domain"] == "futures"
            and nhl["label"] == "Futures"
            and nhl["cadence"] == CONTINUOUS
        )
        assert nhl["metrics_coverage"]["label"] == "no samples"

    def test_paper_trading_names_an_unreadable_book_and_never_adds_it(
        self, client: Any, root: Path
    ):
        """The rollup's casts made an unreadable book's NAV / Day / counts a 0, and its
        totals added that 0. Its row claims no number, and the NAV / Day totals are None
        with the book named (the Wk / Mo rule); its kill-switch status is still its own."""
        _books_with(root, "tracker_equity_none")
        body = client.get("/api/portal/paper_trading").json()
        rows = {r["book"]: r for r in body["rows"]}
        nhl = rows["Futures"]
        for key in (
            "bankroll_cents",
            "nav_cents",
            "realized_pnl_cents",
            "cumulative_fees_cents",
            "gross_pnl_cents",
            "unrealized_pnl_cents",
            "day_pnl_cents",
            "wk_pnl_cents",
            "mo_pnl_cents",
            "n_positions",
            "trade_count",
        ):
            assert nhl[key] is None, key
        assert nhl["kill_switch_status"] == "ARMED"
        for book in ("Economics", "Equities 30d"):
            assert rows[book]["state_unreadable"] is None
            assert isinstance(rows[book]["nav_cents"], int) and rows[book]["nav_cents"] > 0
        summary = body["summary"]
        assert summary["unreadable"] == ["Futures"]
        assert summary["total_nav_cents"] is None
        assert summary["total_day_pnl_cents"] is None
        assert summary["n_books"] == 3
        assert summary["n_halted"] == 1

    def test_paper_trading_totals_every_readable_book(self, client: Any, root: Path):
        """The control: no book unreadable, so the totals are numbers over every row."""
        _books_with(root, None)
        body = client.get("/api/portal/paper_trading").json()
        summary = body["summary"]
        assert summary["unreadable"] == []
        assert summary["total_nav_cents"] == sum(r["nav_cents"] for r in body["rows"])
        assert summary["total_day_pnl_cents"] == sum(r["day_pnl_cents"] for r in body["rows"])
        assert all(r["state_unreadable"] is None for r in body["rows"])

    def test_an_unreadable_copy_trader_keeps_its_daily_loss_cutout(self, client: Any, root: Path):
        """The copy trader's cutout is its state's top-level flag, read without the history
        that failed: an unreadable book still says it is halted by its cutout."""
        from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL

        _books_with(root, None)
        hist = _rows(300, 12 * DAY, end_s=time.time() - 60)
        hist[150] = {**hist[150], "equity_cents": None}
        state = _tracker(hist, equity=hist[-1]["equity_cents"])
        state["kill_switch_active"] = True
        _write(root, "copy_trader", state)
        row = {s["book"]: s for s in client.get("/api/trading").json()}["copy_trader"]
        assert row["state_unreadable"] == "state unreadable (TypeError)"
        assert row["daily_loss_cutout"] is True
        assert row["kill_switch_status"] == DAILY_LOSS_CUTOUT_LABEL
        assert row["halt_label"] == DAILY_LOSS_CUTOUT_LABEL

    def test_a_readable_book_is_never_marked(self, root: Path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None)
        states = DashboardDataReader(root).read_paper_states()
        assert sorted(s["book"] for s in states) == BOOK_KEYS
        assert [s["book"] for s in states if "state_unreadable" in s] == []

    @pytest.mark.parametrize(
        ("at", "ts"),
        [
            ("last", "9999-12-31T23:59:59+00:00"),
            ("last", "9999-12-31T23:59:59-12:00"),
            ("only", "0001-01-01T00:00:00+05:00"),
        ],
    )
    def test_a_ledger_dated_past_the_calendar_still_reads(
        self, client: Any, root: Path, at: str, ts: str
    ):
        """F1: a WEEKDAY_DAILY ledger whose newest ts is past the datetime range raised
        out of read_paper_states (fine at 9e39e3861). The row is unparseable, so the
        book reads, its halts are listed and its routes answer (MUST 1, not MUST 2)."""
        from sibyl.monitoring.portal_routes import _reset_live_composite_cache

        _books_with(root, None)
        ledger = _ledger(200, 40 * DAY, end_s=time.time() - 3 * 3_600)
        extra = {"date": "d", "ts": ts, "nav": 30_000.0}
        ledger["nav_history"] = [extra] if at == "only" else [*ledger["nav_history"], extra]
        _write(root, "equities_30d", ledger)
        _reset_live_composite_cache()
        assert _halted(client.get("/api/portal/halts/active").json()) == HALTED
        for path in ("/api/status", "/api/trading", "/api/portal/live", "/api/portal/risk/series"):
            assert client.get(path).status_code == 200, path
        row = {s["book"]: s for s in client.get("/api/trading").json()}["equities_30d"]
        assert "state_unreadable" not in row
        assert row["equity_cents"] == 3_000_000


# ---------------------------------------------------------------------------
# Fold-3 MUST 3: the scalars /api/trading ships are parsed once, by row_ts_epoch
# ---------------------------------------------------------------------------


class TestTradingScalarsAreParsedOnce:
    @pytest.mark.parametrize(
        ("last", "shown"),
        [
            ({"ts": "2026-10-09T21:59:00+00:00"}, "2026-10-09T21:59:00+00:00"),
            ({"ts": "2026-10-09T21:59:00Z"}, "2026-10-09T21:59:00+00:00"),
            ({"ts": "2026-10-09T17:59:00-04:00"}, "2026-10-09T21:59:00+00:00"),
            # tz-naive: read as UTC (row_ts_epoch's rule), never by the browser's zone.
            ({"ts": "2026-10-09T21:59:00"}, "2026-10-09T21:59:00+00:00"),
            ({"ts": NOW_S - 60}, "2026-10-09T21:59:00+00:00"),
            ({"timestamp": "2026-10-09T21:59:00+00:00"}, "2026-10-09T21:59:00+00:00"),
            # Epoch milliseconds that fromisoformat reads as 1792-01-01T10:00 (R2).
            ({"ts": 1_792_010_101_000.0}, None),
            ({"ts": "1792010101000.0"}, None),
            # orjson cannot encode it (F2/R3).
            ({"ts": 10**400}, None),
            ({"ts": "9999-12-31T23:59:59+00:00"}, None),
            ("not a row", None),
        ],
    )
    def test_last_pnl_ts_is_the_last_samples_epoch_as_utc_iso(self, last: Any, shown: Any):
        from sibyl.monitoring.ops_dashboard import _summarize_trading_pnl_history

        hist = [{"ts": "2026-10-09T03:00:00+00:00", "equity_cents": 100}, last]
        (out,) = _summarize_trading_pnl_history([{"pnl_history": hist}], now=NOW_DT)
        assert out["last_pnl_ts"] == shown

    @pytest.mark.parametrize(
        "bad",
        [
            {"ts": 1_792_010_101_000.0, "equity_cents": 1},
            {"ts": "1792010101000.0", "equity_cents": 1},
            {"ts": "2026-10-09T21:00:00", "equity_cents": 150},
            {"ts": 10**400, "equity_cents": 1},
            "not a row",
        ],
    )
    def test_day_open_never_compares_a_naive_date(self, bad: Any):
        """R2 / R4: a sample fromisoformat reads as a NAIVE date (an epoch-ms ts, a
        tz-naive ISO) made the day-open compare naive with aware, and /api/trading 500'd."""
        from sibyl.monitoring.ops_dashboard import _day_open_equity_cents

        hist = [{"ts": "2026-10-09T03:00:00+00:00", "equity_cents": 100}, bad]
        assert _day_open_equity_cents(hist, NOW_DT) == 100

    def test_a_naive_day_open_sample_is_read_as_utc(self):
        from sibyl.monitoring.ops_dashboard import _day_open_equity_cents

        hist = [{"ts": "2026-10-09T03:00:00", "equity_cents": 100}]
        assert _day_open_equity_cents(hist, NOW_DT) == 100
        # The 36 h staleness bound before NOW's 04:00 UTC day boundary still holds.
        old = [{"ts": "2026-10-08T03:00:00", "equity_cents": 100}]
        assert _day_open_equity_cents(old, NOW_DT) == 100
        older = [{"ts": "2026-10-07T15:59:59", "equity_cents": 100}]
        assert _day_open_equity_cents(older, NOW_DT) is None

    @pytest.mark.parametrize(
        ("first_ts", "started_at"),
        [
            # The writer's own shape (equities_value.py: datetime.now(UTC).isoformat()).
            ("2026-07-08T13:45:00+00:00", 1_783_518_300.0),
            ("2026-07-08T13:45:00Z", 1_783_518_300.0),
            (1_783_518_300.0, 1_783_518_300.0),
            (10**400, None),
            ("9999-12-31T23:59:59+00:00", None),
        ],
    )
    def test_a_ledgers_started_at_is_its_first_samples_epoch(
        self, tmp_path: Path, first_ts: Any, started_at: Any
    ):
        """paper-trading.html reads started_at as epoch SECONDS (Number.isFinite); the raw
        ISO string the writer stores read as no start, and a 401-digit int 500'd orjson."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        ledger = _ledger(5, 4 * DAY, end_s=NOW_S)
        ledger["nav_history"][0]["ts"] = first_ts
        path = tmp_path / "equities_value_30d_ledger.json"
        path.write_text(json.dumps(ledger))
        parsed = DashboardDataReader._parse_equities_value_ledger(path)
        assert parsed is not None
        assert parsed["started_at"] == started_at

    @pytest.mark.parametrize("bad", [{"ts": 10**400}, {"ts": -(2**63) - 1}])
    def test_a_huge_int_ts_takes_no_route_down(self, client: Any, root: Path, bad: dict):
        """F2/R3: a 401-digit int as NHL's last ts, and as a ledger's first or last, made
        /api/trading, /api/portal/live and /api/portal/equities-horizons 500 (orjson
        cannot encode it): through last_pnl_ts, started_at, and the ledger's sparkline,
        which carried each row's raw ts."""
        from sibyl.monitoring.portal_routes import _reset_live_composite_cache

        hist = _now_rows(300, 12 * DAY)
        _write(
            root, "futures", _tracker([*hist, {**bad, "equity_cents": hist[-1]["equity_cents"]}])
        )
        ledger = _ledger(60, 40 * DAY, end_s=time.time() - 3 * 3_600)
        navs = ledger["nav_history"]
        navs[0] = {**navs[0], **bad}
        navs.append({**navs[-1], **bad})
        _write(root, "equities_30d", ledger)
        _reset_live_composite_cache()
        for path in ("/api/trading", "/api/portal/live", "/api/portal/equities-horizons"):
            assert client.get(path).status_code == 200, path
        trading = {s["book"]: s for s in client.get("/api/trading").json()}
        assert trading["futures"]["last_pnl_ts"] is None
        assert trading["equities_30d"]["started_at"] is None
        (horizon,) = client.get("/api/portal/equities-horizons").json()["horizons"]
        assert horizon["started_at"] is None
        # The unparseable rows keep their place and equity; their ts is None.
        assert [p["ts"] for p in horizon["pnl_history"]][::60] == [None, None]
        assert all(isinstance(p["ts"], str) for p in horizon["pnl_history"][1:-1])

    def test_a_ledgers_parseable_ts_ships_as_the_writer_wrote_it(self, tmp_path: Path):
        """Only an unparseable ts is replaced: a parseable one stays byte-identical."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        ledger = _ledger(5, 4 * DAY, end_s=NOW_S)
        raw = [h["ts"] for h in ledger["nav_history"]]
        path = tmp_path / "equities_value_30d_ledger.json"
        path.write_text(json.dumps(ledger))
        parsed = DashboardDataReader._parse_equities_value_ledger(path)
        assert parsed is not None
        assert [p["ts"] for p in parsed["pnl_history"]] == raw
        assert [p["ts"] for p in parsed["full_series"]] == raw


# ---------------------------------------------------------------------------
# Fold-3 SHOULD 4: a sample dated ahead of now is labelled so
# ---------------------------------------------------------------------------


class TestFutureDatedSample:
    def test_a_sample_dated_ahead_covers_nothing_and_says_so(self):
        """F5: a last row at 2100-01-01 labelled the week "26748.1 d of 7"; and a writer
        whose last sample is in the future can never read as stopped."""
        hist = _rows(300, 12 * DAY, end_s=NOW_S - 60) + [{"ts": 4_102_444_800, "equity_cents": 1}]
        for window in (7 * DAY, 30 * DAY):
            value, cov = pnl_history.covered_window_pnl_cents(
                hist, 5, window, NOW_S, writer_stopped=_stopped
            )
            assert value is None
            assert cov["covered"] is False and cov["whole_window"] is False
            assert cov["label"] == "data dated 26746.1 d ahead"

    def test_the_skew_is_bounded_at_both_sides(self):
        hist = _rows(300, 12 * DAY, end_s=NOW_S - 60)
        skew = pnl_history.FUTURE_SKEW_S
        # The approved value, pinned: 5 min of host clock skew, not a symbol.
        assert skew == 300.0
        at = pnl_history.window_coverage(
            [*hist, {"ts": NOW_S + skew, "equity_cents": 1}],
            30 * DAY,
            NOW_S,
            writer_stopped=_stopped,
        )
        assert at["covered"] is True and at["label"] == "12.0 d of 30"
        past = pnl_history.window_coverage(
            [*hist, {"ts": NOW_S + skew + 1, "equity_cents": 1}],
            30 * DAY,
            NOW_S,
            writer_stopped=_stopped,
        )
        assert past["covered"] is False and past["label"] == "data dated 0.1 h ahead"


# ---------------------------------------------------------------------------
# Fold-4 F3: the unreadable row is itself isolated
# ---------------------------------------------------------------------------

#: Past the recursion limit: the parse raises RecursionError, and the latch re-read
#: raised it again, out of read_paper_states (P3 / P3b: halts/active answered none).
DEEP_NEST = '{"a":' * 200_000 + "1" + "}" * 200_000


class TestTheUnreadableRowIsIsolated:
    def test_a_state_nested_past_the_recursion_limit_is_its_own_row(self, client: Any, root: Path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None)
        (root / "data" / "paper_futures_state.json").write_text(DEEP_NEST)
        states = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}
        assert sorted(states) == BOOK_KEYS
        nhl = states["futures"]
        assert nhl["state_unreadable"] == "state unreadable (RecursionError)"
        # The latch re-read reads what it can (the file's age), never raises again.
        assert isinstance(nhl["state_age_s"], float) and 0 <= nhl["state_age_s"] < 600
        assert nhl["file"] == "paper_futures_state.json"
        assert nhl["kill_switch_status"] == "unknown"
        assert _halted(client.get("/api/portal/halts/active").json()) == HALTED

    def test_an_unreadable_books_age_is_its_files(self, root: Path):
        """m03: the row's state_age_s is the file's own age, never dropped to None."""
        import os

        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, "tracker_equity_str")
        path = root / "data" / "paper_futures_state.json"
        then = time.time() - 4_000
        os.utime(path, (then, then))
        nhl = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}["futures"]
        assert nhl["state_unreadable"] == "state unreadable (TypeError)"
        assert 3_990 <= nhl["state_age_s"] <= 4_100

    def test_a_raising_latch_re_read_still_yields_the_books_row(
        self, client: Any, root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The fallback itself raised: the book is still a row (unknown latch, no
        number), and every other book and halt is untouched."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        def _boom(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("the re-read raised")

        monkeypatch.setattr(DashboardDataReader, "_unreadable_book_state", _boom)
        _books_with(root, "tracker_equity_str", nhl_halted=True)
        states = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}
        assert sorted(states) == BOOK_KEYS
        nhl = states["futures"]
        assert nhl["state_unreadable"] == "state unreadable (TypeError)"
        assert nhl["kill_switch_latch"] is None and nhl["kill_switch_status"] == "unknown"
        assert nhl["state_age_s"] is None and nhl["pnl_history"] == []
        for field in ("equity_cents", "total_pnl_cents", "trade_count", "open_positions"):
            assert field not in nhl, field
        assert states["economics"]["kill_switch_status"] == "HALTED"
        assert _halted(client.get("/api/portal/halts/active").json()) == HALTED

    def test_an_unreadable_ocaml_checkpoint_keeps_its_own_kill_switch(self, root: Path):
        """m05: the OCaml engine's latch (kill_switch_state.killed) is read on the
        unreadable path as on the readable one."""
        from sibyl.monitoring.books import BROKER_PAPER, PAPER
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None)
        (root / "data" / "dx_paper_alpaca_checkpoint.json").write_text(
            json.dumps(
                {"kill_switch_state": {"killed": True}, "total_equity_cents": 100, "positions": 5}
            )
        )
        states = DashboardDataReader(root).read_paper_states(venues=(PAPER, BROKER_PAPER))
        dx = {s["book"]: s for s in states}["dx"]
        assert dx["state_unreadable"] == "state unreadable (TypeError)"
        assert dx["kill_switch_latch"] is True
        assert dx["kill_switch_status"] == "HALTED"


# ---------------------------------------------------------------------------
# Fold-4 F2: an unreadable book is never a 0, nor silently dropped, anywhere
# ---------------------------------------------------------------------------

NUMBERS = (
    "bankroll_cents",
    "nav_cents",
    "realized_pnl_cents",
    "unrealized_pnl_cents",
    "day_pnl_cents",
    "n_positions",
    "trade_count",
)


class TestNoConsumerCountsAnUnreadableBookAsZero:
    @pytest.mark.parametrize("variant", [None, "tracker_equity_str", "ledger_nav_not_a_number"])
    def test_the_cli_row_and_summary_are_the_routes(
        self, client: Any, root: Path, variant: str | None
    ):
        """P1: `sibyl paper status` printed an unreadable NHL as nav 0 and added it to a
        numeric total, where the route reads None and names the book."""
        from sibyl.cli.paper_cli import _state_to_row, _summarize
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, variant)
        body = client.get("/api/portal/paper_trading").json()
        portal = {r["book"]: r for r in body["rows"]}
        cli_rows = [_state_to_row(s) for s in DashboardDataReader(root).read_paper_states()]
        cli = {r["book"]: r for r in cli_rows}
        assert sorted(cli) == sorted(portal)
        fields = (*NUMBERS, "state_unreadable", "kill_switch_status", "kill_switch_active")
        fields = tuple(f for f in fields if f != "day_pnl_cents")  # the CLI's day is rolling
        for book, row in portal.items():
            for field in fields:
                assert cli[book][field] == row[field], (book, field)
            assert (cli[book]["day_pnl_cents"] is None) == (row["day_pnl_cents"] is None), book
        summary = _summarize(cli_rows)
        assert summary["unreadable"] == body["summary"]["unreadable"]
        assert summary["total_nav_cents"] == body["summary"]["total_nav_cents"]
        if variant is None:
            assert summary["unreadable"] == [] and isinstance(summary["total_nav_cents"], int)
        else:
            assert len(summary["unreadable"]) == 1
            assert summary["total_nav_cents"] is None and summary["total_day_pnl_cents"] is None

    def test_the_cli_table_says_unreadable_never_zero(self, root: Path, monkeypatch):
        import io

        from rich.console import Console
        from typer.testing import CliRunner

        from sibyl.cli import paper_cli

        _books_with(root, "tracker_equity_str")
        # A READABLE book at $0 with no position (fold-6): its cells are $0.00 and 0,
        # never "unreadable" or a dash (the inverse failure).
        econ = json.loads((root / "data" / "paper_economics_state.json").read_text())
        econ["equity_cents"] = 0
        (root / "data" / "paper_economics_state.json").write_text(json.dumps(econ))
        monkeypatch.chdir(root)
        buf = io.StringIO()
        monkeypatch.setattr(paper_cli, "console", Console(file=buf, width=400, color_system=None))
        result = CliRunner().invoke(paper_cli.paper_app, ["status"])
        assert result.exit_code == 0, result.output
        text = buf.getvalue()
        nhl = next(line for line in text.splitlines() if "│ Futures" in line)
        assert "unreadable" in nhl and "$0.00" not in nhl
        # The Pos cell of an unreadable book is a dash: never "None", never a 0 (fold-5 P3).
        header = next(
            line for line in text.splitlines() if "Pos" in [c.strip() for c in line.split("┃")]
        )
        cols = [c.strip() for c in header.split("┃")]
        pos = [c.strip() for c in nhl.split("│")][cols.index("Pos")]
        assert pos == "—", pos
        econ_line = next(line for line in text.splitlines() if "│ Economics" in line)
        econ_cells = [c.strip() for c in econ_line.split("│")]
        assert econ_cells[cols.index("Pos")] == "0", econ_line
        assert "$0.00" in econ_line and "unreadable" not in econ_line, econ_line
        assert "Total NAV: — (unreadable: Futures)" in text

    def test_a_partial_nav_is_marked_and_never_recorded(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """P2: the unified NAV counted the unreadable book as 0 and positions_reconcile
        PERSISTED that understated total; day_open_nav_cents then read it as a loss."""
        import sibyl.db
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
        from sibyl.positions import nav as navmod

        monkeypatch.setattr(navmod, "_live_aggregates", lambda: (0, 0, 0, 0, {}, 0, 0))
        inserts = _record_inserts(monkeypatch, sibyl.db)
        _books_with(root, None)
        whole = navmod.compute_snapshot(DashboardDataReader(root).read_paper_states())
        assert whole.unreadable_books == [] and whole.partial is False
        assert navmod.record_snapshot(whole) is True and len(inserts) == 1  # the control
        _books_with(root, "tracker_equity_str")
        part = navmod.compute_snapshot(DashboardDataReader(root).read_paper_states())
        assert part.unreadable_books == ["Futures"] and part.partial is True
        assert part.to_dict()["partial"] is True
        assert "Futures" not in part.breakdown["paper"]
        assert part.paper_equity_cents < whole.paper_equity_cents
        assert navmod.record_snapshot(part) is False
        assert len(inserts) == 1

    def test_the_reconcile_cron_never_persists_a_partial_nav(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        import importlib.util
        import sys

        import sibyl.db
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
        from sibyl.positions import nav as navmod

        spec = importlib.util.spec_from_file_location(
            "positions_reconcile_f4", REPO / "scripts" / "positions_reconcile.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["positions_reconcile_f4"] = mod
        spec.loader.exec_module(mod)
        monkeypatch.setattr(navmod, "_live_aggregates", lambda: (0, 0, 0, 0, {}, 0, 0))
        inserts = _record_inserts(monkeypatch, sibyl.db)
        real = DashboardDataReader.read_paper_states
        monkeypatch.setattr(
            DashboardDataReader,
            "read_paper_states",
            lambda self, **k: real(DashboardDataReader(root)),
        )
        _books_with(root, None)
        assert mod._record_nav_snapshot() is True and len(inserts) == 1  # the control
        _books_with(root, "tracker_equity_str")
        assert mod._record_nav_snapshot() is False
        assert len(inserts) == 1
        assert "[nav] snapshot skipped: partial (unreadable: Futures)" in capsys.readouterr().out

    def test_a_partial_total_is_never_a_days_loss(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A partial total less a whole day-open NAV read the missing book's equity as
        the day's P&L, on /api/portal/portfolio/nav and the topbar push alike."""
        from sibyl.monitoring import portal_routes
        from sibyl.monitoring.ops_dashboard import DashboardDataReader, _compute_topbar_snapshot
        from sibyl.positions import nav as navmod

        monkeypatch.setattr(navmod, "_live_aggregates", lambda: (0, 0, 0, 0, {}, 0, 0))
        _books_with(root, None)
        reader = DashboardDataReader(root)
        whole = navmod.compute_snapshot(reader.read_paper_states()).total_nav_cents
        monkeypatch.setattr(navmod, "day_open_nav_cents", lambda **_k: whole)
        portal_routes._reset_nav_cache()
        ok = portal_routes._read_portfolio_nav(reader, curve=False)
        assert ok["day_pnl_source"] == "total" and ok["day_pnl_cents"] == 0  # the control
        assert ok["partial"] is False
        _books_with(root, "tracker_equity_str")
        reader = DashboardDataReader(root)
        portal_routes._reset_nav_cache()
        part = portal_routes._read_portfolio_nav(reader, curve=False)
        assert part["partial"] is True and part["unreadable_books"] == ["Futures"]
        assert part["day_pnl_source"] == "paper"
        assert part["day_pnl_cents"] == part["paper_day_pnl_cents"]
        portal_routes._reset_nav_cache()
        top = _compute_topbar_snapshot(reader)
        assert top is not None and top["nav_partial"] is True
        assert top["day_pnl_cents"] == part["paper_day_pnl_cents"]

    def test_the_horizons_and_book_summary_carry_unknown_never_zero(self, client: Any, root: Path):
        """P5: an unreadable Equities 30d read equity_cents 0 with no marker on both."""
        _books_with(root, "ledger_nav_not_a_number")
        horizons = client.get("/api/portal/equities-horizons").json()["horizons"]
        h30 = next(h for h in horizons if h["horizon_days"] == 30)
        assert h30["equity_cents"] is None and h30["open_positions"] is None
        assert h30["state_unreadable"] == "state unreadable (ValueError)"
        traders = {
            t["label"]: t for t in client.get("/api/portal/paper-book/summary").json()["traders"]
        }
        eq = traders["Equities 30d"]
        assert eq["state_unreadable"] == "state unreadable (ValueError)"
        for key in (
            "equity_cents",
            "realized_pnl_cents",
            "cumulative_fees_cents",
            "gross_pnl_cents",
            "unrealized_pnl_cents",
            "open_positions",
        ):
            assert eq[key] is None, key
        assert traders["Futures"]["state_unreadable"] is None
        assert (
            isinstance(traders["Futures"]["equity_cents"], int)
            and traders["Futures"]["equity_cents"] > 0
        )

    def test_a_readable_horizon_keeps_its_numbers(self, client: Any, root: Path):
        _books_with(root, None)
        horizons = client.get("/api/portal/equities-horizons").json()["horizons"]
        h30 = next(h for h in horizons if h["horizon_days"] == 30)
        assert h30["state_unreadable"] is None
        assert h30["equity_cents"] == 2_519_900 and h30["open_positions"] == 0

    def test_status_and_the_digest_name_the_unreadable_book(self, client: Any, root: Path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
        from sibyl.push.pnl_digest import build_message

        _books_with(root, "tracker_equity_str")
        assert client.get("/api/status").json()["unreadable_books"] == ["futures"]
        msg = build_message(DashboardDataReader(root).read_paper_states())
        assert msg is not None
        _title, body = msg
        assert "across 2 books (partial: 1 unreadable)" in body
        assert "unreadable: Futures" in body.splitlines()
        _books_with(root, None)
        assert client.get("/api/status").json()["unreadable_books"] == []

    def test_a_partial_digest_says_so_in_its_title(self):
        """Fold-5: the push title is all a lock screen shows; a total short of a book
        is marked there too, and a whole digest carries no marker (the control)."""
        from sibyl.push.pnl_digest import build_message

        ok = {"label": "Crypto", "equity_cents": 100_000, "total_pnl_cents": 250}
        bad = {"label": "Futures", "state_unreadable": "state unreadable (TypeError)"}
        whole = build_message([ok])
        assert whole is not None and whole[0] == "📊 Sibyl P&L: +$2.50"
        part = build_message([ok, bad])
        assert part is not None
        title, body = part
        assert title == "📊 Sibyl P&L: +$2.50 (partial)"
        assert body.splitlines()[0] == "NAV $1,000.00 across 1 books (partial: 1 unreadable)"

    def test_an_all_unreadable_digest_is_unknown_never_zero(self):
        """Fold-5 P1: every book unreadable printed "+$0.00" / "NAV $0.00". It is sent
        (never silently dropped), and no figure in it is a number."""
        from sibyl.push.pnl_digest import build_message

        msg = build_message(
            [
                {"label": "Futures", "state_unreadable": "state unreadable (TypeError)"},
                {"book": "mlb", "state_unreadable": "state unreadable (ValueError)"},
            ]
        )
        assert msg is not None
        title, body = msg
        assert title == "📊 Sibyl P&L: unknown (2 unreadable)"
        assert body.splitlines() == [
            "NAV unknown: every book unreadable (2)",
            "unreadable: Futures, mlb",
        ]
        assert "$" not in title and "$" not in body

    def test_the_topbar_cache_hit_carries_partial(self):
        """Fold-5 P2: the topbar push read nav_partial off the NAV cache on a hit, and
        only the miss branch was pinned. Prime the cache, then read it back."""
        from sibyl.monitoring import portal_routes
        from sibyl.monitoring.ops_dashboard import _compute_topbar_snapshot

        class _NoPaperReader:
            def read_paper_states(self) -> list[Any]:
                raise AssertionError("cache hit must not read the books")

            def read_risk_state(self) -> dict[str, Any]:
                return {"kill_switches": []}

        for partial in (True, False):
            portal_routes._reset_nav_cache()
            portal_routes._NAV_CACHE.set(
                (False, 168),
                {"total_nav_cents": 123_456, "day_pnl_cents": -7, "partial": partial},
            )
            top = _compute_topbar_snapshot(_NoPaperReader())
            assert top is not None
            assert top["nav_partial"] is partial
            assert top["total_nav_cents"] == 123_456 and top["day_pnl_cents"] == -7
        portal_routes._reset_nav_cache()


def _record_inserts(monkeypatch: pytest.MonkeyPatch, db_module: Any) -> list[tuple[Any, ...]]:
    """Stand in for PG under ``record_snapshot``: every INSERT it would run."""
    from contextlib import contextmanager

    inserts: list[tuple[Any, ...]] = []

    class _Cur:
        def execute(self, _sql: str, params: tuple[Any, ...]) -> None:
            inserts.append(params)

        def __enter__(self) -> _Cur:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    class _Conn:
        def cursor(self) -> _Cur:
            return _Cur()

    class _Db:
        @contextmanager
        def transaction(self) -> Any:
            yield _Conn()

    monkeypatch.setattr(db_module, "get_db", lambda: _Db())
    return inserts


# ---------------------------------------------------------------------------
# Fold-4 F1: the paper-trading page, EXECUTED (node) on the route's own payload
# ---------------------------------------------------------------------------

#: The page's inline script under a stand-in DOM: every fetch but paper_trading and
#: equities-horizons fails (its panel says so), and the result is the hero's text and
#: each table's rendered cells.
_PAGE_HARNESS = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[1], "utf8");
const payloads = JSON.parse(fs.readFileSync(0, "utf8"));
const start = html.indexOf("<script>\n(function () {");
const script = html.slice(start + "<script>".length, html.indexOf("</script>", start));
const mounts = {};
function node(tag, o, ch) {
  o = o || {};
  const n = { tag, cls: o.cls || "", text: o.text == null ? "" : String(o.text),
    title: o.title || (o.attrs && o.attrs.title) || "", ch: [], dataset: {},
    appendChild(c) { this.ch.push(c); return c; }, replaceChildren(...c) { this.ch = c; },
    addEventListener() {} };
  (ch || []).forEach(c => n.ch.push(c));
  return n;
}
const txt = n => n == null ? "" : (n.text || "") + (n.ch || []).map(txt).join("");
global.document = { getElementById: id => (mounts[id] = mounts[id] || node("div")),
  createTextNode: t => ({ text: String(t), ch: [] }) };
const App = { fmtUSD: x => "$" + x.toFixed(2),
  fmtUSDDelta: x => (x < 0 ? "-" : "+") + "$" + Math.abs(x).toFixed(2),
  renderEmpty(n, m) { n.empty = m; }, renderLoading() {}, renderError(n, m) { n.error = m; },
  fetchJSON: url => url in payloads ? Promise.resolve(payloads[url]) : Promise.reject(new Error("no fixture")) };
global.window = { SibylPortal: App, SibylWidgets: { dom: { el: node },
  DenseTable: { render(root, spec) { root.table = spec; } } } };
global.setInterval = () => 0;
eval(script);
function hero() {
  const h = mounts["pt-hero"];
  const [left, money] = h.ch;
  return { state: left.ch[0].ch[1].text, sub: left.ch[1].text,
    pills: left.ch[2].ch.map(txt), nav: txt(money.ch[0]), navTitle: money.ch[0].title };
}
function cells(mountId, keys) {
  const t = mounts[mountId] && mounts[mountId].table;
  if (!t) return null;
  return t.rows.map(r => Object.fromEntries(keys.map(k => {
    const col = t.columns.find(c => c.key === k);
    return [k, col.render ? txt(col.render(r)) : (r[k] == null ? "" : String(r[k]))];
  })));
}
(async () => {
  const out = {};
  App.pages["paper-trading"]();
  out.before = hero();
  for (let i = 0; i < 20; i++) await new Promise(r => setTimeout(r, 0));
  out.after = hero();
  out.books = cells("paper-trading-books-mount", ["book", "nav_cents", "day_pnl_cents", "n_positions", "trade_count"]);
  out.horizons = cells("paper-trading-horizons-mount", ["horizon_days", "equity_cents", "open_positions"]);
  console.log(JSON.stringify(out));
})();
"""

_NODE = __import__("shutil").which("node")


def _run_page(payloads: dict[str, Any]) -> dict[str, Any]:
    import subprocess

    proc = subprocess.run(  # noqa: S603 — fixed argv, no shell, our own script
        [
            str(_NODE),
            "-e",
            _PAGE_HARNESS,
            str(PAGES / "paper-trading.html"),
        ],
        input=json.dumps(payloads),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    out: dict[str, Any] = json.loads(proc.stdout)
    return out


@pytest.mark.skipif(_NODE is None, reason="node not available — executed page tests skipped")
class TestThePaperTradingPageExecuted:
    def _payloads(self, client: Any) -> dict[str, Any]:
        return {
            "/api/portal/paper_trading": client.get("/api/portal/paper_trading").json(),
            "/api/portal/equities-horizons": client.get("/api/portal/equities-horizons").json(),
        }

    def test_a_halt_is_a_breach_while_another_book_is_unreadable(self, client: Any, root: Path):
        """F1 / P4: Economics TRIGGERED and Equities 30d unreadable nulled the total, and
        the hero sat at READING… with the breach hidden."""
        _books_with(root, "ledger_nav_not_a_number")
        out = _run_page(self._payloads(client))
        assert out["before"]["state"] == "READING…"
        hero = out["after"]
        assert hero["state"] == "BREACH"
        assert "1 unreadable" in hero["pills"] and "1 halted" in hero["pills"]
        assert hero["nav"] == "—"
        assert hero["navTitle"] == "1 book unreadable (Equities 30d) — total unknown"

    def test_an_unreadable_book_alone_is_degraded_never_reading(self, client: Any, root: Path):
        _books_with(root, "ledger_nav_not_a_number")
        econ = json.loads((root / "data" / "paper_economics_state.json").read_text())
        econ["kill_switch"] = {"triggered": False}
        (root / "data" / "paper_economics_state.json").write_text(json.dumps(econ))
        (root / "data" / "kill_switches" / "manual_test.halted").unlink()
        hero = _run_page(self._payloads(client))["after"]
        assert hero["state"] == "DEGRADED"
        assert hero["sub"].startswith("1 book unreadable (Equities 30d) — total unknown")
        assert "1 unreadable" in hero["pills"]
        assert hero["nav"] == "—"

    def test_every_book_readable_reads_its_total(self, client: Any, root: Path):
        """The control: the same page, no book unreadable, states a number."""
        _books_with(root, None)
        hero = _run_page(self._payloads(client))["after"]
        assert hero["state"] == "BREACH"
        assert not any("unreadable" in p for p in hero["pills"])
        assert hero["nav"].startswith("$") and hero["navTitle"] == ""

    def test_the_tables_render_an_unreadable_book_as_unknown_never_zero(
        self, client: Any, root: Path
    ):
        """m11 / m12: the NAV cell's pill and the Day / Pos / Trades / horizon cells."""
        _books_with(root, "ledger_nav_not_a_number")
        out = _run_page(self._payloads(client))
        books = {r["book"]: r for r in out["books"]}
        eq = books["Equities 30d"]
        assert eq["nav_cents"] == "unreadable"
        assert eq["day_pnl_cents"] == "—"
        assert eq["n_positions"] == "—" and eq["trade_count"] == "—"
        assert (
            books["Futures"]["nav_cents"].startswith("+$")
            and books["Futures"]["n_positions"] == "0"
        )
        h30 = next(h for h in out["horizons"] if h["horizon_days"] == "30d")
        assert h30["equity_cents"] == "unreadable" and h30["open_positions"] == "—"


class TestAReadableZeroIsZero:
    def test_a_readable_book_at_zero_equity_counts_zero(self, monkeypatch: pytest.MonkeyPatch):
        """m07 / m08: the readable path's casts are 0 for a 0, never a placeholder."""
        from sibyl.cli.paper_cli import _state_to_row
        from sibyl.positions import nav as navmod

        monkeypatch.setattr(navmod, "_live_aggregates", lambda: (0, 0, 0, 0, {}, 0, 0))
        state = {"label": "Futures", "equity_cents": 0, "pnl_history": []}
        assert navmod.compute_snapshot([state]).paper_equity_cents == 0
        assert _state_to_row(state)["nav_cents"] == 0

    def test_an_unreadable_book_is_logged_by_its_error_class(
        self, root: Path, caplog: pytest.LogCaptureFixture
    ):
        """m13: the operator's trace of an unreadable book is the reader's warning."""
        import logging

        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, "tracker_equity_str")
        with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.ops_dashboard"):
            DashboardDataReader(root).read_paper_states()
        assert any(
            r.getMessage().startswith("read_paper_states: futures state unreadable (TypeError)")
            for r in caplog.records
        )


# ---------------------------------------------------------------------------
# Fold-6 (fold-5 panel finding 1): a state file that exists but does not decode
# ---------------------------------------------------------------------------

#: A file that exists and cannot be decoded, as a torn (half-written) write leaves it.
#: Each was silently dropped (no row, no marker), so the recorded NAV was partial and a
#: ledger book's own halt vanished. (book key, the file's bytes, the reader's error class)
TORN: dict[str, tuple[str, str, str]] = {
    "tracker_truncated": ("futures", "half", "StateUndecodable"),
    "ledger_truncated": ("equities_30d", "half", "StateUndecodable"),
    "tracker_empty": ("futures", "empty", "StateUndecodable"),
    "tracker_not_utf8": ("futures", "not_utf8", "UnicodeDecodeError"),
    "tracker_not_a_dict": ("futures", "list", "StateUndecodable"),
    "ledger_not_a_dict": ("equities_30d", "list", "StateUndecodable"),
}


def _tear(root: Path, key: str, how: str) -> Path:
    book = next(b for b in BOOKS if b.key == key)
    path = book.path(root)
    assert path is not None and path.is_file()
    raw = path.read_bytes()
    path.write_bytes(
        {
            "half": raw[: len(raw) // 2],
            "empty": b"",
            "not_utf8": b"\xff\xfe" + raw[2:],
            "list": b"[1, 2]",
        }[how]
    )
    return path


#: A JSON document nested deeper than the decoder recurses: ``json.loads`` raises
#: RecursionError, a class outside ValueError (the fold-6 panel's probe).
NESTED = b"[" * 200_000 + b"]" * 200_000


def _edit(root: Path, key: str, change: Any) -> None:
    path = next(b for b in BOOKS if b.key == key).path(root)
    assert path is not None and path.is_file()
    raw = json.loads(path.read_text())
    change(raw)
    path.write_text(json.dumps(raw))  # allow_nan: NaN / Infinity literals, as Python writes them


def _nav(value: float) -> Any:
    def change(ledger: dict[str, Any]) -> None:
        rows = ledger["nav_history"]
        rows[len(rows) // 2]["nav"] = value

    return change


#: Fold-6 panel C1: a value ledger (or a tracker) that decodes to something the risk
#: report's own loop cannot use. Each answered /api/risk-report with a 500 at 5ce656e01.
#: The holdings variants list an unpriced (unknown) holding BEFORE the one that raises.
RISK_BAD_FILE: dict[str, tuple[str, Any]] = {
    "ledger_not_a_dict": ("equities_30d", b"[1, 2]"),
    "ledger_null": ("equities_30d", b"null"),
    "ledger_not_utf8": ("equities_30d", "not_utf8"),
    "ledger_nested": ("equities_30d", NESTED),
    "ledger_nav_nan": ("equities_30d", _nav(float("nan"))),
    "ledger_nav_inf": ("equities_30d", _nav(float("inf"))),
    "ledger_nav_history_not_a_list": (
        "equities_30d",
        lambda ledger: ledger.__setitem__("nav_history", 7),
    ),
    "ledger_holding_marked_inf": (
        "equities_30d",
        lambda ledger: ledger.__setitem__(
            "holdings",
            {"AAA": {"shares": 10}, "ZZZ": {"shares": 10, "mark": float("inf")}},
        ),
    ),
    "tracker_position_valued_inf": (
        "futures",
        lambda st: st.__setitem__(
            "positions", {"AAA": 3, "ZZZ": {"market_value_cents": float("inf")}}
        ),
    ),
    # Fold-7 panel X10: the tracker boundary is of any class, not only OverflowError.
    "tracker_position_fills_not_a_list": (  # TypeError
        "futures",
        lambda st: st.__setitem__("positions", {"ZZZ": {"quantity": 1, "fills_fifo": 7}}),
    ),
    "tracker_position_quantity_nan": (  # ValueError
        "futures",
        lambda st: st.__setitem__(
            "positions", {"ZZZ": {"quantity": float("nan"), "price_cents": 5}}
        ),
    ),
}

#: Fold-6 panel C2 (and the J3 / P4 survivors): a file whose failure is not a
#: StateUndecodable, a nested LiveTrader checkpoint beside a readable ledger, a torn
#: OCaml checkpoint, and a non-finite number the row's arithmetic cannot convert.
LLM_BAD_FILE: dict[str, tuple[str, Any]] = {
    "tracker_not_utf8": ("futures", "not_utf8"),
    "tracker_nested": ("futures", NESTED),
    "tracker_realized_inf": (
        "futures",
        lambda st: st.__setitem__("realized_pnl_cents", float("inf")),
    ),
    "ledger_checkpoint_nested": ("equities_30d", ("checkpoint", NESTED)),
    "ocaml_torn": ("dx", ("dx", json.dumps({"kill_switch_state": {"killed": False}})[:20])),
}


def _bad_file(root: Path, variant: str) -> str:
    """The books of :func:`_books_with`, one of them made bad by ``variant``; its key."""
    key, how = {**RISK_BAD_FILE, **LLM_BAD_FILE}[variant]
    _books_with(root, None)
    if how == "not_utf8":
        _tear(root, key, how)
    elif isinstance(how, bytes):
        path = next(b for b in BOOKS if b.key == key).path(root)
        assert path is not None
        path.write_bytes(how)
    elif isinstance(how, tuple):
        target, payload = how
        name = {
            "checkpoint": "equities_value_30d_checkpoint.json",
            "dx": "dx_paper_alpaca_checkpoint.json",
        }[target]
        out = root / "data" / name
        out.write_bytes(payload if isinstance(payload, bytes) else payload.encode())
    else:
        _edit(root, key, how)
    return key


class TestATornStateFileIsUnreadable:
    @pytest.mark.parametrize("variant", sorted(TORN))
    def test_a_torn_file_is_its_own_unreadable_row(self, client: Any, root: Path, variant: str):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        key, how, cls = TORN[variant]
        _books_with(root, None)
        _tear(root, key, how)
        states = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}
        assert sorted(states) == BOOK_KEYS
        row = states[key]
        assert row["state_unreadable"] == f"state unreadable ({cls})"
        for field in ("equity_cents", "total_pnl_cents", "trade_count", "open_positions"):
            assert field not in row, field
        assert [b for b, s in states.items() if s.get("state_unreadable")] == [key]
        label = next(b.label for b in BOOKS if b.key == key)
        paper = client.get("/api/portal/paper_trading").json()
        assert paper["summary"]["unreadable"] == [label]
        assert paper["summary"]["total_nav_cents"] is None
        assert _halted(client.get("/api/portal/halts/active").json()) == HALTED

    def test_a_torn_tracker_keeps_no_latch_it_cannot_read(self, root: Path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None, nhl_halted=True)
        _tear(root, "futures", "half")
        nhl = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}["futures"]
        assert nhl["state_unreadable"] == "state unreadable (StateUndecodable)"
        assert nhl["kill_switch_status"] == "unknown" and nhl["kill_switch_latch"] is None

    def test_a_torn_ledger_keeps_its_traders_halt(self, client: Any, root: Path):
        """The panel's probe: the ledger torn, its LiveTrader checkpoint TRIGGERED. The
        book vanished from halts/active although its checkpoint was readable."""
        _books_with(root, None)
        (root / "data" / "equities_value_30d_checkpoint.json").write_text(
            json.dumps({"kill_switch": {"triggered": True}})
        )
        _tear(root, "equities_30d", "half")
        assert _halted(client.get("/api/portal/halts/active").json()) == [
            "Economics",
            "Equities 30d",
            "manual_test",
        ]
        row = {s["book"]: s for s in client.get("/api/trading").json()}["equities_30d"]
        assert row["state_unreadable"] == "state unreadable (StateUndecodable)"
        assert row["kill_switch_status"] == "HALTED"

    def test_a_torn_ledger_never_shows_its_residual_snapshot_as_healthy(self, root: Path):
        """An unpriced ledger falls back to the residual snapshot; a torn one is not
        unpriced, it is unreadable."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None)
        _write_fallback = root / "data" / "paper_equities_30d_state.json"
        _write_fallback.write_text(json.dumps(_tracker(_rows(10, DAY, end_s=time.time() - 60))))
        _tear(root, "equities_30d", "half")
        row = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}["equities_30d"]
        assert row["state_unreadable"] == "state unreadable (StateUndecodable)"
        assert "equity_cents" not in row

    def test_a_torn_residual_snapshot_is_unreadable(self, root: Path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None)
        (root / "data" / "equities_value_30d_ledger.json").unlink()
        fallback = root / "data" / "paper_equities_30d_state.json"
        fallback.write_text(json.dumps(_tracker(_rows(10, DAY, end_s=time.time() - 60)))[:40])
        row = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}["equities_30d"]
        assert row["state_unreadable"] == "state unreadable (StateUndecodable)"

    def test_a_torn_ocaml_checkpoint_is_unreadable(self, root: Path):
        from sibyl.monitoring.books import BROKER_PAPER, PAPER
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None)
        path = root / "data" / "dx_paper_alpaca_checkpoint.json"
        path.write_text(json.dumps({"kill_switch_state": {"killed": False}})[:20])
        states = DashboardDataReader(root).read_paper_states(venues=(PAPER, BROKER_PAPER))
        dx = {s["book"]: s for s in states}["dx"]
        assert dx["state_unreadable"] == "state unreadable (StateUndecodable)"

    @pytest.mark.parametrize("key", ["futures", "equities_30d"])
    def test_a_torn_file_makes_the_nav_partial_and_never_recorded(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, key: str
    ):
        """The probe recorded 2620199 of a 2720498 NAV as whole (record_snapshot True)."""
        import sibyl.db
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
        from sibyl.positions import nav as navmod

        monkeypatch.setattr(navmod, "_live_aggregates", lambda: (0, 0, 0, 0, {}, 0, 0))
        inserts = _record_inserts(monkeypatch, sibyl.db)
        _books_with(root, None)
        whole = navmod.compute_snapshot(DashboardDataReader(root).read_paper_states())
        assert whole.partial is False and navmod.record_snapshot(whole) is True  # the control
        _tear(root, key, "half")
        part = navmod.compute_snapshot(DashboardDataReader(root).read_paper_states())
        label = next(b.label for b in BOOKS if b.key == key)
        assert part.partial is True and part.unreadable_books == [label]
        assert navmod.record_snapshot(part) is False
        assert len(inserts) == 1

    def test_a_file_that_cannot_be_opened_is_unreadable_never_absent(self, root: Path):
        """A read that fails for any reason but the file being gone (here: no read
        permission) is unreadable, never "no file"."""
        import os

        from sibyl.monitoring.ops_dashboard import DashboardDataReader, load_state_json

        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        _books_with(root, None)
        path = root / "data" / "paper_futures_state.json"
        path.chmod(0)
        try:
            nhl = {s["book"]: s for s in DashboardDataReader(root).read_paper_states()}["futures"]
            assert nhl["state_unreadable"] == "state unreadable (StateUndecodable)"
        finally:
            path.chmod(0o644)
        assert load_state_json(root / "data" / "gone.json") is None  # gone is gone

    def test_a_decode_failure_is_never_cached(self, root: Path):
        """The failure is not remembered as an absent file: the next good write reads."""
        import os

        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None)
        path = root / "data" / "paper_futures_state.json"
        good = path.read_bytes()
        reader = DashboardDataReader(root)
        reader._cache_ttl_s = 0.0
        _tear(root, "futures", "half")
        assert {s["book"]: s for s in reader.read_paper_states()}["futures"]["state_unreadable"]
        path.write_bytes(good)
        later = time.time() + 5
        os.utime(path, (later, later))
        nhl = {s["book"]: s for s in reader.read_paper_states()}["futures"]
        assert "state_unreadable" not in nhl and isinstance(nhl["equity_cents"], int)

    def test_the_llm_tool_says_unreadable_and_never_raises(self, client: Any, root: Path):
        from sibyl.monitoring import llm_tools

        _books_with(root, None)
        _tear(root, "equities_30d", "half")
        _tear(root, "futures", "half")
        rows = {r["name"]: r for r in llm_tools.list_active_strategies()}
        for key in ("equities_30d", "futures"):
            assert rows[key]["state"] == "state unreadable", key
            assert rows[key]["open_positions"] is None and rows[key]["day_pnl_usd"] is None
        assert rows["economics"]["armed"] is False and "state" not in rows["economics"]

    @pytest.mark.parametrize("variant", sorted(LLM_BAD_FILE))
    def test_the_llm_tool_never_raises_on_any_bad_file(self, client: Any, root: Path, variant: str):
        """Fold-6 panel C2: the per-book guard covered only the state read; the latch
        read (a value ledger's LiveTrader checkpoint) and the row's numbers sat outside
        it, so a nested checkpoint raised out of the tool. A failure of any class (not
        only StateUndecodable) is that one book's "state unreadable" row, never armed."""
        from sibyl.monitoring import llm_tools

        key = _bad_file(root, variant)
        rows = {r["name"]: r for r in llm_tools.list_active_strategies()}
        row = rows[key]
        assert row["state"] == "state unreadable", row
        assert row["open_positions"] is None and row["day_pnl_usd"] is None
        assert row["armed"] is not True and row["kill_switch_status"] != "ARMED", row
        # Fold-7 panel X1-X5: the failure row is the MUST-5 tri-state's UNKNOWN, exactly:
        # never read as halted (armed False, HALTED) nor given a cutout label.
        assert row["armed"] is None, row
        assert row["kill_switch_status"] == "unknown", row
        assert row["halt_label"] is None, row
        assert [k for k, r in rows.items() if r.get("state") == "state unreadable"] == [key]
        assert rows["economics"]["armed"] is False and "state" not in rows["economics"]

    def test_the_llm_row_boundary_is_of_any_class(
        self, client: Any, root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Fold-7 panel X11: a failure of a class other than RecursionError and
        OverflowError in the row's own reads (here the cutout read) is that one book's
        unknown, unreadable row, never a raise out of the tool."""
        from sibyl.monitoring import books as books_mod
        from sibyl.monitoring import llm_tools

        real = books_mod.daily_loss_cutout

        def _cutout(raw: Any) -> bool | None:
            if isinstance(raw, dict) and raw.get("probe_raise"):
                raise KeyError("the cutout read raised")
            return real(raw)

        monkeypatch.setattr(books_mod, "daily_loss_cutout", _cutout)
        _books_with(root, None)
        _edit(root, "futures", lambda st: st.__setitem__("probe_raise", True))
        rows = {r["name"]: r for r in llm_tools.list_active_strategies()}
        row = rows["futures"]
        assert row["state"] == "state unreadable", row
        assert row["armed"] is None and row["kill_switch_status"] == "unknown", row
        assert row["halt_label"] is None, row
        assert row["open_positions"] is None and row["day_pnl_usd"] is None
        assert [k for k, r in rows.items() if r.get("state") == "state unreadable"] == ["futures"]
        assert rows["economics"]["armed"] is False and "state" not in rows["economics"]


# ---------------------------------------------------------------------------
# Fold-6 (fold-5 panel finding 2): no other surface reads an unreadable book as 0
# ---------------------------------------------------------------------------


def _series(body: str, family: str, label: str, value: str) -> list[str]:
    return [
        line
        for line in body.splitlines()
        if line.startswith(family + "{") and f'{label}="{value}"' in line
    ]


class TestNoOtherSurfaceReadsAnUnreadableBookAsZero:
    @pytest.mark.parametrize("variant", ["tracker_equity_str", "torn"])
    def test_metrics_omit_an_unreadable_books_series(self, root: Path, variant: str):
        """Absent means unknown (as on main, where the whole read raised): never a 0.0
        drawdown, position count or exposure a dashboard charts as flat."""
        from sibyl.monitoring import metrics as metrics_mod
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _books_with(root, None if variant == "torn" else variant)
        if variant == "torn":
            _tear(root, "futures", "half")
        body, _ = metrics_mod.render_metrics(DashboardDataReader(root), root)
        text = body.decode()
        for family, label in (
            ("sibyl_drawdown_pct", "strategy"),
            ("sibyl_drawdown_usd", "strategy"),
            ("sibyl_open_positions_count", "book"),
            ("sibyl_gross_exposure_usd", "book"),
            ("sibyl_unsized_positions_count", "book"),
        ):
            assert _series(text, family, label, "futures") == [], family
            assert _series(text, family, label, "economics"), family  # the control

    @pytest.mark.parametrize("variant", [None, "ledger_nav_not_a_number"])
    def test_equities_performance_is_unknown_for_an_unreadable_ledger(
        self, client: Any, root: Path, variant: str | None
    ):
        """The MCP tool sibyl_equities_performance read an unreadable ledger as
        equity_cents 0, pnl_pct 0. (One read per client: the reader caches a parse.)"""
        _books_with(root, variant)
        if variant is None:
            ok = client.get("/api/equities/performance").json()
            assert ok["equity_cents"] == 2_519_900 and ok["state_unreadable"] is None
            assert ok["positions"] == 0  # a readable 0 stays 0
            return
        bad = client.get("/api/equities/performance").json()
        assert bad["state_unreadable"] == "state unreadable (ValueError)"
        assert bad["equity_cents"] is None and bad["pnl_pct"] is None
        assert bad["positions"] is None

    @pytest.mark.parametrize(
        ("variant", "excluded"),
        [(None, []), ("tracker_equity_str", ["futures"]), ("ledger_truncated", ["equities_30d"])],
    )
    def test_the_risk_report_names_a_book_left_out_of_var(
        self, client: Any, root: Path, variant: str | None, excluded: list[str]
    ):
        _books_with(root, variant if variant in UNREADABLE else None)
        if variant == "ledger_truncated":
            _tear(root, "equities_30d", "half")
        body = client.get("/api/risk-report").json()
        assert body["excluded_from_var"] == excluded

    @pytest.mark.parametrize("variant", sorted(RISK_BAD_FILE))
    def test_one_bad_file_never_takes_down_the_risk_report(
        self, client: Any, root: Path, variant: str, caplog: pytest.LogCaptureFixture
    ):
        """Fold-6 panel C1: the ledger re-read caught only (OSError, ValueError) and its
        conversion was unguarded, so one file that decoded to something the loop could
        not use answered the whole report with a 500. That book is left out of VaR and
        named; the report still answers, and nothing of the book enters it (not even an
        unknown holding listed before the one that raised)."""
        import logging

        key = _bad_file(root, variant)
        with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.ops_dashboard"):
            resp = client.get("/api/risk-report")
        assert resp.status_code == 200, resp.text[:200]
        body = resp.json()
        assert body["excluded_from_var"] == [key]
        assert [u for u in body["unknown_exposure"] if u["book"] == key] == []
        # Fold-7 panel F5: the exclusion is logged at WARNING, naming the book.
        left_out = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "left out of VaR" in r.getMessage()
        ]
        assert [r.getMessage().split()[1] for r in left_out] == [key], left_out

    @pytest.mark.parametrize(
        ("key", "field", "priced", "raising", "domain", "cents"),
        [
            (
                "futures",
                "positions",
                {"AAA": {"market_value_cents": 500}},
                {"ZZZ": {"market_value_cents": float("inf")}},
                "futures",
                500,
            ),
            (
                "equities_30d",
                "holdings",
                {"AAA": {"shares": 10, "mark": 5}},
                {"ZZZ": {"shares": 10, "mark": float("inf")}},
                "equities",
                5_000,
            ),
        ],
    )
    @pytest.mark.parametrize("with_raise", [False, True], ids=["control", "raise"])
    def test_a_priced_position_before_the_raise_adds_no_partial_exposure(
        self,
        client: Any,
        root: Path,
        key: str,
        field: str,
        priced: dict[str, Any],
        raising: dict[str, Any],
        domain: str,
        cents: int,
        with_raise: bool,
    ):
        """Fold-7 panel A2/A3: a book is in VaR whole or not at all. A PRICED position
        listed before the one that raises adds no exposure of the excluded book; the
        control (the same priced position alone) shows it would have counted. (One
        read per client: the reader caches a parse, hence a case each.)"""
        _books_with(root, None)
        _edit(
            root,
            key,
            lambda raw: raw.__setitem__(
                field, {**priced, **raising} if with_raise else dict(priced)
            ),
        )
        body = client.get("/api/risk-report").json()
        if not with_raise:
            assert body["excluded_from_var"] == []
            assert body["domain_exposure"] == {domain: cents}
            return
        assert body["excluded_from_var"] == [key]
        assert body["domain_exposure"] == {}, body["domain_exposure"]

    def test_a_bad_book_that_is_not_the_last_leaves_every_later_book_in_var(
        self, client: Any, root: Path
    ):
        """Fold-7 panel X6/X7: production has 20 books, 6 of them value ledgers; the
        fixture's bad book was the last of its loop. Here a bad TRACKER (economics)
        precedes a priced one (nhl), and a bad LEDGER (equities_30d) precedes a priced
        one (equities_60d): each later book still enters VaR."""
        _books_with(root, None)
        _edit(
            root,
            "economics",
            lambda st: st.__setitem__("positions", {"ZZZ": {"market_value_cents": float("inf")}}),
        )
        _edit(
            root,
            "futures",
            lambda st: st.__setitem__("positions", {"AAA": {"market_value_cents": 500}}),
        )
        _edit(
            root,
            "equities_30d",
            lambda ledger: ledger.__setitem__(
                "holdings", {"ZZZ": {"shares": 1, "mark": float("inf")}}
            ),
        )
        later = _ledger(200, 40 * DAY, end_s=time.time() - 3 * 3_600)
        later["holdings"] = {"BBB": {"shares": 10, "mark": 5}}
        _write(root, "equities_60d", later)
        body = client.get("/api/risk-report").json()
        assert body["excluded_from_var"] == ["economics", "equities_30d"]
        assert body["domain_exposure"] == {"futures": 500, "equities": 5_000}

    @pytest.mark.parametrize(
        ("key", "field", "unpriced"),
        [
            ("futures", "positions", {"AAA": 3}),
            ("equities_30d", "holdings", {"AAA": {"shares": 10}}),
        ],
    )
    def test_a_readable_books_unpriced_positions_are_listed(
        self, client: Any, root: Path, key: str, field: str, unpriced: dict[str, Any]
    ):
        """Fold-7 panel X9: a readable book's unknown holdings are listed in
        unknown_exposure (a tracker's and a value ledger's alike), never dropped."""
        _books_with(root, None)
        _edit(root, key, lambda raw: raw.__setitem__(field, unpriced))
        body = client.get("/api/risk-report").json()
        assert body["excluded_from_var"] == []
        assert body["unknown_exposure"] == [{"book": key, "position": "AAA"}]

    def test_a_ledger_gone_after_is_file_is_named_never_silently_dropped(
        self,
        client: Any,
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """Fold-7 panel A5/X14/X15: the writer's rename racing the read (the file existed
        at is_file and is gone at the read) leaves the ledger out of VaR, named, as
        StateUndecodable: never a silent omission, never an empty book in VaR."""
        import logging

        from sibyl.monitoring import ops_dashboard

        real = ops_dashboard.load_state_json

        def _gone(path: Path) -> dict[str, Any] | None:
            return None if path.name == "equities_value_30d_ledger.json" else real(path)

        _books_with(root, None)
        _edit(
            root,
            "equities_30d",
            lambda ledger: ledger.__setitem__("holdings", {"AAA": {"shares": 10, "mark": 5}}),
        )
        monkeypatch.setattr(ops_dashboard, "load_state_json", _gone)
        with caplog.at_level(logging.WARNING, logger="sibyl.monitoring.ops_dashboard"):
            body = client.get("/api/risk-report").json()
        assert body["excluded_from_var"] == ["equities_30d"]
        assert body["domain_exposure"] == {}
        left_out = [r.getMessage() for r in caplog.records if "left out of VaR" in r.getMessage()]
        assert len(left_out) == 1 and "(StateUndecodable)" in left_out[0], left_out
        assert "gone after is_file" in left_out[0], left_out

    def test_the_ledger_boundary_is_of_any_class(
        self, client: Any, root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Fold-7 panel X12: a failure of a class outside those the file variants raise
        (here a KeyError from the holding's sizing) is that one ledger left out of VaR,
        never a 500 for the whole report."""
        from sibyl.monitoring import ops_dashboard

        real = ops_dashboard.position_exposure_cents

        def _size(pos: Any, **kw: Any) -> int | None:
            if isinstance(pos, dict) and pos.get("probe_raise"):
                raise KeyError("the sizing raised")
            return real(pos, **kw)

        monkeypatch.setattr(ops_dashboard, "position_exposure_cents", _size)
        _books_with(root, None)
        _edit(
            root,
            "equities_30d",
            lambda ledger: ledger.__setitem__(
                "holdings", {"ZZZ": {"shares": 1, "probe_raise": True}}
            ),
        )
        resp = client.get("/api/risk-report")
        assert resp.status_code == 200, resp.text[:200]
        assert resp.json()["excluded_from_var"] == ["equities_30d"]

    def test_the_topbar_except_path_never_claims_a_whole_total(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Kimi F1: a raise published total 0 with nav_partial False."""
        from sibyl.monitoring import portal_routes
        from sibyl.monitoring.ops_dashboard import _compute_topbar_snapshot

        class _Reader:
            def read_paper_states(self) -> list[Any]:
                raise RuntimeError("the reader raised")

            def read_risk_state(self) -> dict[str, Any]:
                return {"kill_switches": []}

        def _boom(_key: Any) -> Any:
            raise RuntimeError("the cache raised")

        from sibyl.positions import nav as navmod

        monkeypatch.setattr(navmod, "_live_aggregates", lambda: (0, 0, 0, 0, {}, 0, 0))
        # A whole day-open NAV less a total of no book read is not the day's P&L.
        monkeypatch.setattr(navmod, "day_open_nav_cents", lambda **_k: 500_000)
        portal_routes._reset_nav_cache()
        top = _compute_topbar_snapshot(_Reader())  # a cache miss whose read raises
        assert top is not None and top["nav_partial"] is True
        assert top["day_pnl_cents"] == 0, top["day_pnl_cents"]
        monkeypatch.setattr(portal_routes._NAV_CACHE, "get", _boom)
        top = _compute_topbar_snapshot(_Reader())
        assert top is not None and top["nav_partial"] is True
        portal_routes._reset_nav_cache()
