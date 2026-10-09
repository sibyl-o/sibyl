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
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import pnl_history
from sibyl.monitoring.books import BOOKS

REPO = Path(__file__).resolve().parents[3]
DAY = 86_400.0
NOW_S = datetime(2026, 10, 9, 22, 0, 0, tzinfo=UTC).timestamp()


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
        value, cov = pnl_history.covered_window_pnl_cents(hist, 200_000, 30 * DAY, NOW_S)
        assert value is None
        assert cov["covered"] is False and cov["truncated"] is True
        assert cov["label"] == "6.9 d of 30"
        assert cov["n_points"] == 10_000
        assert cov["first_ts"] == hist[0]["ts"]

    def test_nor_a_week(self):
        hist = _rows(10_000, 6.9 * DAY)
        value, cov = pnl_history.covered_window_pnl_cents(hist, 200_000, 7 * DAY, NOW_S)
        assert value is None and cov["label"] == "6.9 d of 7"

    def test_thirty_days_of_hourly_points_are_unchanged(self):
        hist = _rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0)
        equity = hist[-1]["equity_cents"]
        value, cov = pnl_history.covered_window_pnl_cents(hist, equity, 30 * DAY, NOW_S)
        assert cov["covered"] is True and cov["truncated"] is False
        assert cov["label"] == "30 d"
        # 722 hourly samples: the first is an hour before the window, the second AT
        # its start (counted), so 721 are in it.
        assert cov["n_points"] == 721
        assert value == pnl_history.pnl_window_cents(hist, equity, 30 * DAY, NOW_S)

    def test_a_book_younger_than_the_window_is_covered_by_its_whole_life(self):
        hist = _rows(500, 5 * DAY)
        equity = hist[-1]["equity_cents"]
        value, cov = pnl_history.covered_window_pnl_cents(hist, equity, 30 * DAY, NOW_S)
        assert cov["covered"] is True and cov["truncated"] is False
        assert value == equity - hist[0]["equity_cents"]
        assert cov["label"] == "5.0 d of 30"

    def test_the_bound_is_the_window_start_exactly(self):
        hist = _rows(10_000, 30 * DAY)  # capped, first sample AT the cutoff
        _, cov = pnl_history.covered_window_pnl_cents(hist, 1, 30 * DAY, NOW_S)
        assert cov["covered"] is True
        later = _rows(10_000, 30 * DAY - 1)  # one second short of it
        _, cov = pnl_history.covered_window_pnl_cents(later, 1, 30 * DAY, NOW_S)
        assert cov["covered"] is False

    def test_truncation_is_the_cap_exactly(self):
        _, cov = pnl_history.covered_window_pnl_cents(_rows(9_999, 6.9 * DAY), 1, 30 * DAY, NOW_S)
        assert cov["truncated"] is False and cov["covered"] is True
        _, cov = pnl_history.covered_window_pnl_cents(_rows(10_000, 6.9 * DAY), 1, 30 * DAY, NOW_S)
        assert cov["truncated"] is True

    def test_no_samples_is_null_never_zero(self):
        value, cov = pnl_history.covered_window_pnl_cents([], 500_000, 7 * DAY, NOW_S)
        assert value is None and cov["n_points"] == 0 and cov["first_ts"] is None

    def test_the_cap_is_the_trackers_own(self):
        """The cap lives in pnl_tracker.py as a literal (a weather import path, not
        edited here); this pins the dashboard's copy to it."""
        src = (REPO / "src" / "sibyl" / "monitoring" / "pnl_tracker.py").read_text()
        assert "if len(self._pnl_history) > 10000:" in src
        assert "self._pnl_history = self._pnl_history[-10000:]" in src
        assert pnl_history.PNL_HISTORY_CAP == 10_000

    def test_a_retained_history_metric_states_its_span(self):
        cov = pnl_history.history_coverage(_rows(10_000, 6.9 * DAY), NOW_S)
        assert cov["label"] == "6.9 d, older samples dropped"
        assert cov["truncated"] is True and cov["n_points"] == 10_000
        cov = pnl_history.history_coverage(_rows(100, 3 * DAY), NOW_S)
        assert cov["label"] == "3.0 d" and cov["truncated"] is False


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
        _write(root, "nhl", _tracker(hist))
        rows = {r["domain"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}
        nhl = rows["nhl"]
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
        _write(root, "nhl", _tracker(_now_rows(10_000, 6.9 * DAY)))
        _write(root, "economics", _tracker(_now_rows(30 * 24 + 2, (30 * 24 + 1) * 3_600.0)))
        summary = client.get("/api/portal/paper_trading").json()["summary"]
        assert summary["total_mo_pnl_cents"] is None
        assert summary["mo_uncovered"] == ["NHL"]
        assert summary["total_wk_pnl_cents"] is None

    def test_max_dd_and_sharpe_state_their_span(self, client: Any, root: Path):
        _write(root, "nhl", _tracker(_now_rows(10_000, 6.9 * DAY)))
        nhl = {r["domain"]: r for r in client.get("/api/portal/paper_trading").json()["rows"]}[
            "nhl"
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


class TestRelabel:
    def test_the_span_is_re_derived_at_each_read_not_frozen_at_the_parse(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Parsed state is cached per file mtime; a once-a-day writer's span must still
        grow between its writes."""
        from sibyl.monitoring import ops_dashboard
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        _write(root, "nhl", _tracker(_now_rows(100, 3 * DAY)))
        reader = DashboardDataReader(root, cache_ttl_s=3_600.0)
        first = {s["book"]: s for s in reader.read_paper_states()}["nhl"]["metrics_coverage"]
        real = time.time
        monkeypatch.setattr(ops_dashboard.time, "time", lambda: real() + DAY)
        later = {s["book"]: s for s in reader.read_paper_states()}["nhl"]["metrics_coverage"]
        assert first["label"] == "3.0 d" and later["label"] == "4.0 d"


class TestRiskSeries:
    def test_the_30d_sortino_is_null_when_the_window_is_uncovered(self, root: Path):
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        hist = _now_rows(10_000, 6.9 * DAY)
        # A dip so a Sortino would exist if the window were covered.
        hist[5_000]["equity_cents"] -= 5_000
        _write(root, "nhl", _tracker(hist))
        _reset_risk_series_cache()
        row = {e["strategy"]: e for e in _compute_risk_series(root, days=30)["strategies"]}["nhl"]
        assert row["sortino_30d"] is None
        assert row["coverage"]["label"] == "6.9 d of 30"
        assert row["coverage"]["truncated"] is True

    def test_a_covered_30d_window_keeps_its_sortino(self, root: Path):
        from sibyl.monitoring.portal_routes import _compute_risk_series, _reset_risk_series_cache

        hist = _now_rows(9_000, 29 * DAY)  # under the cap: the book's whole life
        for i in range(0, 9_000, 7):
            hist[i]["equity_cents"] -= 3  # downside, so the ratio is defined
        _write(root, "nhl", _tracker(hist))
        _reset_risk_series_cache()
        row = {e["strategy"]: e for e in _compute_risk_series(root, days=30)["strategies"]}["nhl"]
        assert row["coverage"]["covered"] is True
        assert row["sortino_30d"] is not None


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
