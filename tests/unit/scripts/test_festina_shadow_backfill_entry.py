"""``scripts/festina_shadow_backfill_entry.py`` (2026-11-28).

gmk, read-only: ``entry_price_cents`` was NULL on 29,934 of 29,934
``festina_shadow_pnl`` rows, so ``net_pnl_cents`` and ``turnover_cost_cents`` were
NULL on all 21,162 matured rows and ``benchmark_return_pct`` everywhere. The
backfill fills them on matured priced rows through the sweep's own pricing.

The fake table below models the statements both writers issue, including
Postgres's refusal of a write inside a READ ONLY transaction, so "the dry run
changes nothing" is checked against the transaction mode, not just the absence
of an UPDATE.
"""

from __future__ import annotations

import copy
import importlib.util
import sys
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from sibyl.trading.festina.nyse_calendar import is_trading_day
from sibyl.trading.festina.shadow_pnl import COHORT_FESTINA, FestinaShadowPnL

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "festina_shadow_backfill_entry.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("festina_shadow_backfill_entry", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve their module through sys.modules.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bf = _load()

ENTRY = date(2026, 5, 26)  # a Tuesday, as Festina runs are
H = 30
_COLS = (
    "entry_date",
    "entry_price_cents",
    "verdict",
    "matured",
    "exit_price_cents",
    "benchmark_return_pct",
    "excess_return_pct",
    "hypothetical_pnl_cents",
    "net_pnl_cents",
    "turnover_cost_cents",
    "updated_at",
)
_CREATED = datetime(2026, 5, 26, 13, tzinfo=UTC)


class ReadOnlyViolation(Exception):
    """Postgres: cannot execute UPDATE in a read-only transaction."""


class _Cursor:
    def __init__(self, t: _Table) -> None:
        self._t = t
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self._t.statements.append(sql)
        if sql.strip() == "SET TRANSACTION READ ONLY":
            self._t.read_only = True
            return
        if sql.strip().startswith("SET LOCAL"):
            return
        if sql == bf.SELECT_SQL:
            self._rows = [
                (*k, r["entry_date"], r["entry_price_cents"], r["verdict"])
                + (r["excess_return_pct"], r["hypothetical_pnl_cents"])
                + (r["benchmark_return_pct"], r["turnover_cost_cents"], r["net_pnl_cents"])
                for k, r in sorted(self._t.rows.items())
                if r["matured"] and r["excess_return_pct"] is not None
            ]
            return
        if "matured = FALSE" in sql:  # the sweep's pending read
            as_of = params[0]
            self._rows = [
                (*k, r["entry_date"], r["entry_price_cents"], r["verdict"], False)
                for k, r in sorted(self._t.rows.items())
                if not r["matured"] and r["entry_date"] + timedelta(days=k[3]) <= as_of
            ]
            return
        raise AssertionError(f"unmodelled statement: {sql}")

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> None:
        self._t.statements.append(sql)
        if self._t.read_only:
            raise ReadOnlyViolation(sql)
        for params in seq:
            row = self._t.rows[tuple(params[-4:])]
            if sql == bf.UPDATE_SQL:
                assert row["matured"] and row["excess_return_pct"] is not None
                for col, val in zip(bf.FILLED, params[:4], strict=True):
                    if row[col] is None:
                        row[col] = val
            elif "matured                = TRUE" in sql:
                row.update(
                    matured=True,
                    exit_price_cents=params[0],
                    benchmark_return_pct=params[1],
                    excess_return_pct=params[2],
                    hypothetical_pnl_cents=params[3],
                    net_pnl_cents=params[4],
                    turnover_cost_cents=params[5],
                    updated_at="sweep",
                )
                if row["entry_price_cents"] is None:
                    row["entry_price_cents"] = params[6]
            else:
                raise AssertionError(f"unmodelled UPDATE: {sql}")

    def fetchall(self) -> list[tuple[Any, ...]]:
        rows, self._rows = self._rows, []
        return rows


class _Conn:
    def __init__(self, t: _Table) -> None:
        self._t = t

    def cursor(self) -> _Cursor:
        return _Cursor(self._t)

    def rollback(self) -> None:
        self._t.read_only = False


class _Table:
    """``festina_shadow_pnl`` keyed by its primary key, behind a SibylDatabase face."""

    def __init__(self) -> None:
        self.rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.statements: list[str] = []
        self.read_only = False
        self.commits = 0

    def add(self, run_id: int, ticker: str, verdict: str = "HOLD", **cols: Any) -> None:
        row: dict[str, Any] = dict.fromkeys(_COLS)
        row.update(entry_date=ENTRY, verdict=verdict, matured=False, updated_at=_CREATED)
        row.update(cols)
        self.rows[(run_id, ticker, COHORT_FESTINA, H)] = row

    def row(self, run_id: int, ticker: str) -> dict[str, Any]:
        return self.rows[(run_id, ticker, COHORT_FESTINA, H)]

    @contextmanager
    def get_connection(self) -> Any:
        conn = _Conn(self)
        try:
            yield conn
        finally:
            conn.rollback()

    @contextmanager
    def transaction(self) -> Any:
        yield _Conn(self)
        self.commits += 1


class _Store:
    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames

    def load_prices(self, ticker: str) -> pd.DataFrame:
        return self.frames.get(ticker, pd.DataFrame(columns=["date", "close"]))


def _bars(start: date, end: date, close: float) -> pd.DataFrame:
    days = [d for d in pd.date_range(start, end, freq="D") if is_trading_day(d.date())]
    return pd.DataFrame({"date": pd.DatetimeIndex(days).tz_localize("UTC"), "close": close})


def _store() -> _Store:
    """AAPL $150 -> $165 (+10%), MSFT $300 -> $294 (-2%), SPY $500 -> $505 (+1%)."""
    return _Store(
        {
            "AAPL": pd.concat(
                [
                    _bars(date(2026, 5, 1), date(2026, 5, 31), 150.0),
                    _bars(date(2026, 6, 1), date(2026, 12, 31), 165.0),
                ]
            ),
            "MSFT": pd.concat(
                [
                    _bars(date(2026, 5, 1), date(2026, 5, 31), 300.0),
                    _bars(date(2026, 6, 1), date(2026, 12, 31), 294.0),
                ]
            ),
            "SPY": pd.concat(
                [
                    _bars(date(2026, 5, 1), date(2026, 5, 31), 500.0),
                    _bars(date(2026, 6, 1), date(2026, 12, 31), 505.0),
                ]
            ),
        }
    )


def _swept_today(run_id: int, ticker: str, verdict: str) -> dict[str, Any]:
    """The row as today's maturity sweep writes it, from an unpriced seed."""
    ref = _Table()
    ref.add(run_id, ticker, verdict)
    shadow = FestinaShadowPnL(db=ref, store=_store())  # type: ignore[arg-type]
    assert shadow.sweep(as_of=ENTRY + timedelta(days=H + 1)).priced == 1
    return ref.row(run_id, ticker)


def _matured_before_the_fix(t: _Table, run_id: int, ticker: str, verdict: str) -> None:
    """A row as the old sweep left it: excess and weighted P&L, no entry,
    benchmark, cost or net. Its excess and P&L are the sweep's own."""
    swept = _swept_today(run_id, ticker, verdict)
    t.add(
        run_id,
        ticker,
        verdict,
        matured=True,
        exit_price_cents=swept["exit_price_cents"],
        excess_return_pct=swept["excess_return_pct"],
        hypothetical_pnl_cents=swept["hypothetical_pnl_cents"],
        updated_at="old sweep",
    )


def _gmk_like() -> _Table:
    t = _Table()
    _matured_before_the_fix(t, 1, "AAPL", "HOLD")
    _matured_before_the_fix(t, 1, "MSFT", "EXIT")
    _matured_before_the_fix(t, 2, "AAPL", "TRIM")
    t.add(3, "AAPL")  # not yet due: not the backfill's
    t.add(2, "BK", matured=True)  # closed without a price: no excess, not in scope
    return t


def _shadow(t: _Table) -> FestinaShadowPnL:
    return FestinaShadowPnL(db=t, store=bf._CachedStore(_store()))  # type: ignore[arg-type]


class TestDryRun:
    def test_changes_nothing_inside_a_read_only_transaction(self) -> None:
        t = _gmk_like()
        before = copy.deepcopy(t.rows)
        p, lines = bf.run(t, _shadow(t), apply=False)
        assert t.rows == before
        assert t.statements[0] == "SET TRANSACTION READ ONLY"
        assert not any("UPDATE" in s for s in t.statements)
        assert t.commits == 0
        assert len(p.changes) == 3
        assert "would change: 3 of 3" in lines
        assert "  entry_price_cents     filled on 3 of 3" in lines

    def test_reports_three_sample_recomputations(self) -> None:
        t = _gmk_like()
        _, lines = bf.run(t, _shadow(t), apply=False)
        i = lines.index("sample recomputations (3):")
        assert len(lines[i + 1 :]) == 3
        assert lines[i + 1].startswith("  exact run 1 AAPL festina_composite 30d HOLD")
        assert "entry_price_cents None -> 15000" in lines[i + 1]

    def test_a_write_would_be_refused(self) -> None:
        """The fake enforces READ ONLY the way Postgres does."""
        t = _gmk_like()
        with t.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            with pytest.raises(ReadOnlyViolation):
                cur.executemany(bf.UPDATE_SQL, [(1, 1.0, 1, 1, 1, "AAPL", COHORT_FESTINA, H)])


class TestApply:
    def test_fills_exactly_what_the_sweep_now_writes(self) -> None:
        """Each backfilled row equals the same row matured by today's sweep."""
        t = _gmk_like()
        bf.run(t, _shadow(t), apply=True)
        assert t.commits == 1
        for run_id, ticker, verdict in [
            (1, "AAPL", "HOLD"),
            (1, "MSFT", "EXIT"),
            (2, "AAPL", "TRIM"),
        ]:
            want, got = _swept_today(run_id, ticker, verdict), t.row(run_id, ticker)
            for col in bf.FILLED:
                assert got[col] == want[col], (ticker, col)
            assert got["entry_price_cents"] is not None and got["net_pnl_cents"] is not None

    def test_the_numbers(self) -> None:
        t = _gmk_like()
        bf.run(t, _shadow(t), apply=True)
        aapl, msft = t.row(1, "AAPL"), t.row(1, "MSFT")
        assert aapl["entry_price_cents"] == 15000
        assert aapl["benchmark_return_pct"] == pytest.approx(1.0)  # SPY +1%
        assert aapl["hypothetical_pnl_cents"] == 90_000  # +1 x (10% - 1%) x $10k
        assert aapl["turnover_cost_cents"] == 133
        assert aapl["net_pnl_cents"] == 90_000 - 133
        # EXIT is weight -1: MSFT's -3% excess is a +$300 weighted P&L.
        assert msft["hypothetical_pnl_cents"] == 30_000
        assert msft["entry_price_cents"] == 30_000
        assert msft["turnover_cost_cents"] == 200  # 2 x (3c / 30000c) x $10k
        assert msft["net_pnl_cents"] == 30_000 - 200

    def test_is_idempotent(self) -> None:
        t = _gmk_like()
        bf.run(t, _shadow(t), apply=True)
        after = copy.deepcopy(t.rows)
        p, lines = bf.run(t, _shadow(t), apply=False)
        assert p.changes == []
        assert "would change: 0 of 3" in lines
        assert "already complete: 3 of 3" in lines
        t.statements.clear()
        bf.run(t, _shadow(t), apply=True)
        assert t.rows == after
        assert not any("UPDATE" in s for s in t.statements)

    def test_never_touches_the_sweep_heartbeat_or_the_pnl(self) -> None:
        """``updated_at`` is the dashboard's evidence the sweep runs."""
        assert "updated_at" not in bf.UPDATE_SQL
        t = _gmk_like()
        before = copy.deepcopy(t.rows)
        bf.run(t, _shadow(t), apply=True)
        for k, row in t.rows.items():
            for col in ("updated_at", "excess_return_pct", "hypothetical_pnl_cents", "matured"):
                assert row[col] == before[k][col]

    def test_a_stored_value_is_never_overwritten(self) -> None:
        t = _gmk_like()
        t.row(1, "AAPL")["entry_price_cents"] = 14_990
        bf.run(t, _shadow(t), apply=True)
        assert t.row(1, "AAPL")["entry_price_cents"] == 14_990
        assert t.row(1, "AAPL")["turnover_cost_cents"] == 133  # 2 x (1c / 14990c) x $10k


def _revise(t: _Table, run_id: int, ticker: str, drift_pct: float) -> None:
    """The row matured on a ticker history that has since been revised: its
    stored excess and weighted P&L are ``drift_pct`` above today's."""
    row = t.row(run_id, ticker)
    row["excess_return_pct"] += drift_pct
    row["hypothetical_pnl_cents"] += round(drift_pct * 10_000)  # HOLD: 1 pp = $100


class TestRevisedHistory:
    """gmk, 2026-11-28: 6,514 of 20,900 rows no longer reproduce exactly, on 105
    tickers, by at most 0.13 pp: their closes were revised after maturity."""

    def test_a_revised_row_is_filled_with_the_net_of_its_stored_gross(self) -> None:
        t = _gmk_like()
        _revise(t, 1, "AAPL", 0.05)
        p, lines = bf.run(t, _shadow(t), apply=True)
        aapl = t.row(1, "AAPL")
        assert aapl["hypothetical_pnl_cents"] == 90_500  # stored, untouched
        assert aapl["benchmark_return_pct"] == pytest.approx(1.0)  # verified by MSFT's window
        assert aapl["entry_price_cents"] == 15000
        assert aapl["turnover_cost_cents"] == 133
        assert aapl["net_pnl_cents"] == 90_500 - 133  # reconciles with the stored gross
        assert [c.row.key for c in p.revised] == [(1, "AAPL", COHORT_FESTINA, H)]
        assert any(line.startswith("  of which revised: 1 of 3") for line in lines)

    def test_the_last_sample_is_a_revised_row(self) -> None:
        t = _gmk_like()
        _revise(t, 1, "MSFT", 0.05)
        _, lines = bf.run(t, _shadow(t), apply=False)
        assert lines[-1].startswith("  revised run 1 MSFT")
        assert lines[-3].startswith("  exact run 1 AAPL")

    def test_a_revision_beyond_the_max_is_not_written(self) -> None:
        t = _gmk_like()
        _revise(t, 1, "AAPL", 1.5)
        before = copy.deepcopy(t.row(1, "AAPL"))
        p, lines = bf.run(t, _shadow(t), apply=True)
        assert t.row(1, "AAPL") == before
        assert p.skipped == {"revised_beyond_max": 1}
        assert "skipped: 1 of 3 (revised_beyond_max 1)" in lines

    def test_no_exact_row_in_the_window_leaves_the_benchmark_unverified(self) -> None:
        """A benchmark revision moves every row of its window: none reproduces."""
        t = _gmk_like()
        for ticker, run_id in [("AAPL", 1), ("MSFT", 1), ("AAPL", 2)]:
            _revise(t, run_id, ticker, 0.05)
        before = copy.deepcopy(t.rows)
        p, _ = bf.run(t, _shadow(t), apply=True)
        assert t.rows == before
        assert p.skipped == {"benchmark_unverified": 3}


class TestSkips:
    def test_a_row_with_no_price_today_is_not_written(self) -> None:
        t = _gmk_like()
        _matured_before_the_fix(t, 4, "AAPL", "HOLD")
        t.rows[(4, "ZZZZ", COHORT_FESTINA, H)] = {**t.row(4, "AAPL")}
        p, _ = bf.run(t, _shadow(t), apply=True)
        assert p.skipped == {"no_price_now": 1}
        assert t.rows[(4, "ZZZZ", COHORT_FESTINA, H)]["net_pnl_cents"] is None


def test_refuses_without_a_price_store(tmp_path: Path) -> None:
    assert bf.main(["--data-dir", str(tmp_path / "missing")]) == 1


def test_spread_picks_first_middle_last() -> None:
    assert bf._spread(10, 3) == [0, 4, 9]
    assert bf._spread(21_000, 3) == [0, 10_499, 20_999]
    assert bf._spread(2, 3) == [0, 1]
    assert bf._spread(0, 3) == []
