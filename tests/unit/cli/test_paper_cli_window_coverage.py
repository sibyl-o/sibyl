"""R1 fold-2 MUST 3: ``sibyl paper status`` states Wk / Mo by the portal's covered rule.

``_state_to_row`` ("Same shape as the /api/portal/paper_trading row") ran the uncovered
``pnl_window_cents``, on a value ledger's 64-point sparkline. The workflow critic's
``cli_vs_route.py``: a capped live book (6.9 d of samples) printed Wk == Mo == 9999 where
the route reads None ("6.9 d of 7"), and a book whose data ended 35 d ago printed
Wk == Mo == 0 where the route reads None ("data ends 35.0 d ago").
"""

from __future__ import annotations

import io
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

from sibyl.cli import paper_cli
from sibyl.cli.paper_cli import paper_app
from sibyl.monitoring.books import BOOKS

DAY = 86_400.0
runner = CliRunner()


def _rows(n: int, span_s: float, *, end_s: float) -> list[dict[str, Any]]:
    step = span_s / (n - 1)
    return [
        {
            "ts": datetime.fromtimestamp(end_s - span_s + i * step, UTC).isoformat(),
            "equity_cents": 100_000 + i,
        }
        for i in range(n)
    ]


def _tracker(history: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "initial_equity_cents": 100_000,
        "cash_cents": 100_000,
        "realized_pnl_cents": 0,
        "unrealized_pnl_cents": history[-1]["equity_cents"] - 100_000,
        "trade_count": 1,
        "winning_trades": 0,
        "positions": {},
        "pnl_history": history,
        "kill_switch": {"triggered": False},
        "start_time": "2026-08-01T00:00:00+00:00",
    }


def _write(root: Path, key: str, payload: dict[str, Any]) -> None:
    book = next(b for b in BOOKS if b.key == key)
    path = book.path(root)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`sibyl paper status` reads the books under the current directory."""
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path / "data"))
    return tmp_path


@pytest.fixture()
def out(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    """The CLI's own console, wide enough that no cell is cut."""
    buf = io.StringIO()
    monkeypatch.setattr(paper_cli, "console", Console(file=buf, width=400, color_system=None))
    return buf


def _status_json(out: io.StringIO) -> dict[str, dict[str, Any]]:
    result = runner.invoke(paper_app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    return {r["domain"]: r for r in json.loads(out.getvalue())["rows"]}


def test_a_capped_live_book_prints_no_week_or_month_number(root: Path, out: io.StringIO):
    _write(root, "economics", _tracker(_rows(10_000, 6.9 * DAY, end_s=time.time() - 30)))
    nhl = _status_json(out)["economics"]
    assert nhl["wk_pnl_cents"] is None and nhl["mo_pnl_cents"] is None
    assert nhl["wk_coverage"]["label"] == "6.9 d of 7"
    assert nhl["mo_coverage"]["label"] == "6.9 d of 30"


def test_a_dead_book_prints_no_zero(root: Path, out: io.StringIO):
    _write(root, "economics", _tracker(_rows(500, 20 * DAY, end_s=time.time() - 35 * DAY)))
    nhl = _status_json(out)["economics"]
    assert nhl["wk_pnl_cents"] is None and nhl["mo_pnl_cents"] is None
    assert nhl["wk_coverage"]["label"] == "data ends 35.0 d ago"
    assert nhl["mo_coverage"]["label"] == "data ends 35.0 d ago"


def test_a_ledgers_week_and_month_run_on_its_whole_nav_series_by_its_own_cadence(
    root: Path, out: io.StringIO
):
    """Written 3 h ago: fresh for a once-a-session ledger, stopped for an hourly book;
    and its month runs on the whole NAV series, never the 64-point sparkline."""
    from sibyl.monitoring.pnl_history import pnl_window_cents

    end = time.time() - 3 * 3_600
    step = 40 * DAY / 199
    navs = [
        {
            "date": "d",
            "ts": datetime.fromtimestamp(end - (199 - i) * step, UTC).isoformat(),
            "nav": 25_000.0 + i,
        }
        for i in range(200)
    ]
    ledger = {
        "cash": 1_000.0,
        "holdings": {},
        "nav_history": navs,
        "realized_cents": 0,
        "model_dir": "models/equities_v7",
    }
    _write(root, "equities_30d", ledger)
    row = _status_json(out)["equities"]
    full = [{"ts": h["ts"], "equity_cents": int(h["nav"] * 100)} for h in navs]
    assert row["mo_pnl_cents"] == pnl_window_cents(
        full, full[-1]["equity_cents"], 30 * DAY, time.time()
    )
    assert row["wk_coverage"]["label"] == "7 d" and row["mo_coverage"]["label"] == "30 d"


def test_the_table_prints_the_coverage_never_a_number(root: Path, out: io.StringIO):
    _write(root, "economics", _tracker(_rows(10_000, 6.9 * DAY, end_s=time.time() - 30)))
    _write(root, "futures", _tracker(_rows(500, 20 * DAY, end_s=time.time() - 35 * DAY)))
    result = runner.invoke(paper_app, ["status"])
    assert result.exit_code == 0, result.output
    lines = {
        line.split("│")[1].strip(): line for line in out.getvalue().splitlines() if "│" in line
    }
    nhl, mlb = lines["Economics"], lines["Futures"]  # NHL, MLB until 11-28
    assert "— 6.9 d of 7" in nhl and "— 6.9 d of 30" in nhl
    assert "$99.99" not in nhl  # the capped book's Wk == Mo, the defect R1 exists to fix
    assert mlb.count("— data ends 35.0 d ago") == 2
