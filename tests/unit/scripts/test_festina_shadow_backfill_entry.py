"""``scripts/festina_shadow_backfill_entry.py`` (2026-11-28).

gmk, read-only: ``entry_price_cents`` was NULL on 29,934 of 29,934
``festina_shadow_pnl`` rows, so ``net_pnl_cents`` and ``turnover_cost_cents`` were
NULL on every matured row and ``benchmark_return_pct`` everywhere; on the weekend
and holiday runs (86, 87, 89) the stored exit price came from another bar than
the excess. The backfill brings matured rows to what today's sweep writes.

The fake table below models the statements both writers issue, including
Postgres's refusal of a write inside a READ ONLY transaction, so "the dry run
changes nothing" is checked against the transaction mode, not just the absence
of an UPDATE.
"""

from __future__ import annotations

import copy
import importlib.util
import json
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
SUNDAY = date(2026, 6, 28)  # run 89's entry date: T is Friday 06-26's close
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
                (*k, r["entry_date"], r["entry_price_cents"], r["exit_price_cents"], r["verdict"])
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
            if sql == bf.FILL_SQL:
                row = self._t.rows[tuple(params[4:8])]
                assert row["matured"] and row["excess_return_pct"] is not None
                for col, val in zip(bf.FILLED, params[:4], strict=True):
                    if row[col] is None:
                        row[col] = val
            elif sql == bf.EXIT_FIX_SQL:
                row = self._t.rows[tuple(params[1:5])]
                if row["exit_price_cents"] == params[5]:  # compare-and-set
                    row["exit_price_cents"] = params[0]
            elif "matured                = TRUE" in sql:
                row = self._t.rows[tuple(params[-4:])]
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
                if params[6] is not None:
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

    def add(
        self,
        run_id: int,
        ticker: str,
        verdict: str = "HOLD",
        *,
        entry: date = ENTRY,
        h: int = H,
        **cols: Any,
    ) -> None:
        row: dict[str, Any] = dict.fromkeys(_COLS)
        row.update(entry_date=entry, verdict=verdict, matured=False, updated_at=_CREATED)
        row.update(cols)
        self.rows[(run_id, ticker, COHORT_FESTINA, h)] = row

    def row(self, run_id: int, ticker: str, h: int = H) -> dict[str, Any]:
        return self.rows[(run_id, ticker, COHORT_FESTINA, h)]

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
    def __init__(self, frames: dict[str, pd.DataFrame], raises: set[str] | None = None) -> None:
        self.frames = frames
        self.raises = raises or set()

    def load_prices(self, ticker: str) -> pd.DataFrame:
        if ticker in self.raises:
            raise OSError(f"{ticker}.parquet being rewritten by the ingest")
        return self.frames.get(ticker, pd.DataFrame(columns=["date", "close"]))


def _days(start: date, end: date) -> list[date]:
    return [d.date() for d in pd.date_range(start, end, freq="D") if is_trading_day(d.date())]


def _bars(start: date, end: date, close: float) -> pd.DataFrame:
    idx = pd.DatetimeIndex(_days(start, end)).tz_localize("UTC")
    return pd.DataFrame({"date": idx, "close": close})


def _two_step(may: float, june_on: float) -> pd.DataFrame:
    return pd.concat(
        [
            _bars(date(2026, 5, 1), date(2026, 5, 31), may),
            _bars(date(2026, 6, 1), date(2026, 12, 31), june_on),
        ]
    )


# UNP rises $1 a session from $200 on 2026-06-01: every bar has its own close,
# so a row priced off the wrong bar shows.
_UNP_DAYS = _days(date(2026, 6, 1), date(2026, 12, 31))


def _unp_close(d: date) -> float:
    return 200.0 + _UNP_DAYS.index(d)


def _store(raises: set[str] | None = None) -> _Store:
    """AAPL $150 -> $165 (+10%), MSFT $300 -> $294 (-2%), SPY $500 -> $505 (+1%)."""
    unp_idx = pd.DatetimeIndex(_UNP_DAYS).tz_localize("UTC")
    return _Store(
        {
            "AAPL": _two_step(150.0, 165.0),
            "MSFT": _two_step(300.0, 294.0),
            "SPY": _two_step(500.0, 505.0),
            "UNP": pd.DataFrame({"date": unp_idx, "close": [_unp_close(d) for d in _UNP_DAYS]}),
        },
        raises,
    )


def _swept_today(run_id: int, ticker: str, verdict: str, entry: date = ENTRY) -> dict[str, Any]:
    """The row as today's maturity sweep writes it, from an unpriced seed."""
    ref = _Table()
    ref.add(run_id, ticker, verdict, entry=entry)
    shadow = FestinaShadowPnL(db=ref, store=_store())  # type: ignore[arg-type]
    assert shadow.sweep(as_of=entry + timedelta(days=H + 1)).priced == 1
    return ref.row(run_id, ticker)


def _matured_before_the_fix(
    t: _Table, run_id: int, ticker: str, verdict: str, entry: date = ENTRY
) -> None:
    """A row as the old sweep left it: today's excess and weighted P&L (the
    pricing did not change), the exit from the old first-close-on-or-after path,
    and no entry, benchmark, cost or net."""
    swept = _swept_today(run_id, ticker, verdict, entry)
    old_exit = FestinaShadowPnL(store=_store())._close_price_cents(
        ticker, entry + timedelta(days=H)
    )
    t.add(
        run_id,
        ticker,
        verdict,
        entry=entry,
        matured=True,
        exit_price_cents=old_exit,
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


def _shadow(t: _Table, store: _Store | None = None) -> FestinaShadowPnL:
    return FestinaShadowPnL(db=t, store=bf._CachedStore(store or _store()))  # type: ignore[arg-type]


def _revise(t: _Table, run_id: int, ticker: str, drift_pct: float) -> None:
    """The row matured on a ticker history that has since been revised: its
    stored excess and weighted P&L are ``drift_pct`` above today's."""
    row = t.row(run_id, ticker)
    row["excess_return_pct"] += drift_pct
    row["hypothetical_pnl_cents"] += round(drift_pct * 10_000)  # HOLD: 1 pp = $100


def _provenance(directory: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for f in sorted(directory.iterdir())
        for line in f.read_text(encoding="utf-8").splitlines()
    ]


class TestDryRun:
    def test_changes_nothing_inside_a_read_only_transaction(self, tmp_path: Path) -> None:
        t = _gmk_like()
        before = copy.deepcopy(t.rows)
        p, lines = bf.run(t, _shadow(t), apply=False, provenance_dir=tmp_path)
        assert t.rows == before
        assert t.statements[0] == "SET TRANSACTION READ ONLY"
        assert not any("UPDATE" in s for s in t.statements)
        assert t.commits == 0
        assert len(p.changes) == 3
        assert "would change: 3 of 3" in lines
        assert "  entry_price_cents     filled on 3 of 3" in lines
        assert p.classes == {"exact": 3}

    def test_reports_three_sample_recomputations(self) -> None:
        t = _gmk_like()
        _, lines = bf.run(t, _shadow(t), apply=False)
        i = lines.index("sample recomputations (3):")
        assert len(lines[i + 1 :]) == 3
        assert lines[i + 1].startswith("  exact run 1 AAPL festina_composite 30d HOLD")
        assert "entry_price_cents None -> 15000" in lines[i + 1]
        assert "exit/entry-1 10.0000% vs stored ticker leg 10.0000%" in lines[i + 1]

    def test_a_write_would_be_refused(self) -> None:
        """The fake enforces READ ONLY the way Postgres does."""
        t = _gmk_like()
        with t.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            with pytest.raises(ReadOnlyViolation):
                cur.executemany(bf.FILL_SQL, [(1, 1.0, 1, 1, 1, "AAPL", COHORT_FESTINA, H)])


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
            for col in (*bf.FILLED, "exit_price_cents"):
                assert got[col] == want[col], (ticker, col)

    def test_the_numbers(self) -> None:
        t = _gmk_like()
        bf.run(t, _shadow(t), apply=True)
        aapl, msft, trim = t.row(1, "AAPL"), t.row(1, "MSFT"), t.row(2, "AAPL")
        assert aapl["entry_price_cents"] == 15000
        assert aapl["benchmark_return_pct"] == pytest.approx(1.0)  # SPY +1%
        assert aapl["hypothetical_pnl_cents"] == 90_000  # +1 x (10% - 1%) x $10k
        assert aapl["turnover_cost_cents"] == 1_000  # 5 bp a side of $10k
        assert aapl["net_pnl_cents"] == 90_000 - 1_000
        # EXIT is weight -1: MSFT's -3% excess is a +$300 weighted P&L.
        assert msft["hypothetical_pnl_cents"] == 30_000
        assert msft["entry_price_cents"] == 30_000
        assert msft["turnover_cost_cents"] == 1_000
        assert msft["net_pnl_cents"] == 30_000 - 1_000
        assert trim["turnover_cost_cents"] == 250  # |-0.25| x $10

    def test_is_idempotent(self, tmp_path: Path) -> None:
        t = _gmk_like()
        _matured_before_the_fix(t, 89, "UNP", "HOLD", entry=SUNDAY)
        _matured_before_the_fix(t, 4, "AAPL", "HOLD")
        _revise(t, 4, "AAPL", 0.05)
        bf.run(t, _shadow(t), apply=True)
        after = copy.deepcopy(t.rows)
        p, lines = bf.run(t, _shadow(t), apply=False)
        assert p.changes == []
        assert "would change: 0 of 5" in lines
        t.statements.clear()
        bf.run(t, _shadow(t), apply=True, provenance_dir=tmp_path)
        assert t.rows == after
        assert not any("UPDATE" in s for s in t.statements)

    def test_never_touches_the_sweep_heartbeat_or_the_pnl(self) -> None:
        """``updated_at`` is the dashboard's evidence the sweep runs."""
        assert "updated_at" not in bf.FILL_SQL and "updated_at" not in bf.EXIT_FIX_SQL
        t = _gmk_like()
        _matured_before_the_fix(t, 89, "UNP", "HOLD", entry=SUNDAY)
        before = copy.deepcopy(t.rows)
        bf.run(t, _shadow(t), apply=True)
        for k, row in t.rows.items():
            for col in ("updated_at", "excess_return_pct", "hypothetical_pnl_cents", "matured"):
                assert row[col] == before[k][col]

    def test_a_stored_value_is_never_overwritten(self) -> None:
        t = _gmk_like()
        t.row(1, "AAPL")["entry_price_cents"] = 14_990
        t.row(1, "MSFT")["turnover_cost_cents"] = 999
        bf.run(t, _shadow(t), apply=True)
        assert t.row(1, "AAPL")["entry_price_cents"] == 14_990
        assert t.row(1, "MSFT")["turnover_cost_cents"] == 999
        assert t.row(1, "MSFT")["net_pnl_cents"] == 30_000 - 999  # net of the STORED cost


class TestExitFromTheExcessBars:
    """S1: run 89 (Sunday 06-28) priced its excess Friday 06-26 -> Monday 07-27,
    while the old sweep took the exit at the first close on or after 07-28."""

    def test_the_wrong_bar_exit_is_corrected_and_the_ratio_reproduces(self, tmp_path: Path) -> None:
        t = _gmk_like()
        _matured_before_the_fix(t, 89, "UNP", "HOLD", entry=SUNDAY)
        row = t.row(89, "UNP")
        wrong = row["exit_price_cents"]
        assert wrong == round(_unp_close(date(2026, 7, 28)) * 100)
        p, _ = bf.run(t, _shadow(t), apply=True, provenance_dir=tmp_path)
        assert row["exit_price_cents"] == round(_unp_close(date(2026, 7, 27)) * 100)
        assert row["entry_price_cents"] == round(_unp_close(date(2026, 6, 26)) * 100)
        ticker_leg = row["excess_return_pct"] + row["benchmark_return_pct"]
        ratio = (row["exit_price_cents"] / row["entry_price_cents"] - 1) * 100
        assert ratio == pytest.approx(ticker_leg)
        assert [a.row.key for a in p.exit_fixes] == [(89, "UNP", COHORT_FESTINA, H)]
        (prov,) = _provenance(tmp_path)
        assert prov["class"] == "exit_fixed"
        assert prov["stored_exit_price_cents"] == wrong
        assert prov["exit_price_cents_set_to"] == row["exit_price_cents"]

    def test_an_exit_of_unknown_provenance_is_left_and_the_entry_too(self) -> None:
        """Neither the excess's bar nor the old path's: no basis to correct on."""
        t = _gmk_like()
        _matured_before_the_fix(t, 89, "UNP", "HOLD", entry=SUNDAY)
        t.row(89, "UNP")["exit_price_cents"] = 12_345
        p, _ = bf.run(t, _shadow(t), apply=True)
        assert p.classes["rebased"] == 1
        assert t.row(89, "UNP")["exit_price_cents"] == 12_345
        assert t.row(89, "UNP")["entry_price_cents"] is None
        assert t.row(89, "UNP")["net_pnl_cents"] is not None

    def test_the_correction_is_compare_and_set(self) -> None:
        assert "AND exit_price_cents = %s" in bf.EXIT_FIX_SQL


class TestRevisedHistory:
    """gmk, 2026-11-28: 6,514 of 21,154 rows no longer reproduce exactly, on 105
    tickers, by at most 0.13 pp: their closes were revised after maturity."""

    def test_a_revised_row_keeps_a_null_entry_and_gets_benchmark_cost_and_net(
        self, tmp_path: Path
    ) -> None:
        t = _gmk_like()
        _revise(t, 1, "AAPL", 0.05)
        p, lines = bf.run(t, _shadow(t), apply=True, provenance_dir=tmp_path)
        aapl = t.row(1, "AAPL")
        assert aapl["entry_price_cents"] is None  # today's T close is on another basis
        assert aapl["exit_price_cents"] == 16500  # untouched
        assert aapl["hypothetical_pnl_cents"] == 90_500  # stored, untouched
        assert aapl["benchmark_return_pct"] == pytest.approx(1.0)  # verified by the window
        assert aapl["turnover_cost_cents"] == 1_000
        assert aapl["net_pnl_cents"] == 90_500 - 1_000  # reconciles with the stored gross
        assert p.classes == {"exact": 2, "revised": 1}
        (prov,) = _provenance(tmp_path)
        assert (prov["run_id"], prov["ticker"], prov["class"]) == (1, "AAPL", "revised")
        assert prov["excess_drift_pp"] == pytest.approx(0.05)
        assert prov["filled"] == ["benchmark_return_pct", "turnover_cost_cents", "net_pnl_cents"]
        assert any(line.startswith("provenance: 1 rows -> ") for line in lines)

    def test_the_provenance_is_written_before_any_update(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t = _gmk_like()
        _revise(t, 1, "AAPL", 0.05)
        written: list[bool] = []
        real = bf.write_provenance

        def _spy(*a: Any, **k: Any) -> Path:
            written.append(not any("UPDATE" in s for s in t.statements))
            return real(*a, **k)

        monkeypatch.setattr(bf, "write_provenance", _spy)
        bf.run(t, _shadow(t), apply=True, provenance_dir=tmp_path)
        assert written == [True]
        assert any("UPDATE" in s for s in t.statements)

    def test_a_large_revision_is_filed_apart(self) -> None:
        t = _gmk_like()
        _revise(t, 1, "AAPL", 1.5)
        p, _ = bf.run(t, _shadow(t), apply=True)
        assert p.classes["bars_changed"] == 1
        assert t.row(1, "AAPL")["entry_price_cents"] is None

    def test_no_reproducing_row_in_the_window_leaves_the_benchmark_null(self) -> None:
        """A benchmark revision moves every row of its window: none reproduces.
        Another window still reproduces, so the pass is not refused."""
        t = _gmk_like()
        _matured_before_the_fix(t, 89, "UNP", "HOLD", entry=SUNDAY)
        _revise(t, 89, "UNP", 0.05)
        bf.run(t, _shadow(t), apply=True)
        unp = t.row(89, "UNP")
        assert unp["benchmark_return_pct"] is None
        assert unp["entry_price_cents"] is None
        assert unp["net_pnl_cents"] is not None  # the cost needs no price
        assert t.row(1, "AAPL")["benchmark_return_pct"] == pytest.approx(1.0)

    def test_a_revised_weekend_row_keeps_its_exit_and_is_listed(self, tmp_path: Path) -> None:
        """Its stored exit is from another bar, but it does not reproduce, so
        nothing proves which basis it is on: left, and named."""
        t = _gmk_like()
        _matured_before_the_fix(t, 89, "UNP", "HOLD", entry=SUNDAY)
        _matured_before_the_fix(t, 90, "UNP", "HOLD", entry=SUNDAY)
        _revise(t, 90, "UNP", 0.05)
        wrong = t.row(90, "UNP")["exit_price_cents"]
        _, lines = bf.run(t, _shadow(t), apply=True, provenance_dir=tmp_path)
        assert t.row(90, "UNP")["exit_price_cents"] == wrong
        assert t.row(89, "UNP")["exit_price_cents"] != wrong  # the reproducing one is fixed
        prov = {(r["run_id"], r["class"]): r for r in _provenance(tmp_path)}
        assert prov[(90, "revised")]["stored_exit_from_other_bar"] is True
        assert prov[(89, "exit_fixed")]["stored_exit_from_other_bar"] is True
        assert any("another bar than the excess: 1 of 5" in line for line in lines)

    def test_samples_show_one_row_of_each_class(self) -> None:
        t = _gmk_like()
        _matured_before_the_fix(t, 89, "UNP", "HOLD", entry=SUNDAY)
        _revise(t, 1, "MSFT", 0.05)
        _, lines = bf.run(t, _shadow(t), apply=False)
        assert lines[-3].startswith("  exact run 1 AAPL")
        assert lines[-2].startswith("  exit_fixed run 89 UNP")
        assert lines[-1].startswith("  revised run 1 MSFT")


class TestFailures:
    def test_a_code_error_propagates_and_nothing_is_written(self) -> None:
        """A bug is not a read error (an import of an older ``sibyl`` without
        ``legs`` once read as ``read_error`` on every row and exited 0)."""
        t = _gmk_like()
        before = copy.deepcopy(t.rows)

        class _Old(FestinaShadowPnL):
            def legs(self, *a: Any, **k: Any) -> Any:
                raise AttributeError("'FestinaShadowPnL' object has no attribute 'legs'")

        with pytest.raises(AttributeError):
            bf.run(t, _Old(db=t, store=_store()), apply=True)  # type: ignore[arg-type]
        assert t.rows == before
        assert t.commits == 0

    def test_a_store_error_marks_the_row_and_the_pass_goes_on(self) -> None:
        t = _gmk_like()
        p, _ = bf.run(t, _shadow(t, _store(raises={"MSFT"})), apply=True)
        assert p.classes == {"exact": 2, "read_error": 1}
        msft = t.row(1, "MSFT")
        assert msft["entry_price_cents"] is None
        assert msft["net_pnl_cents"] == 30_000 - 1_000  # cost and net need no price

    def test_nothing_readable_refuses(self) -> None:
        t = _gmk_like()
        before = copy.deepcopy(t.rows)
        with pytest.raises(bf.BackfillBroken, match="no row could be read"):
            bf.run(t, _shadow(t, _store(raises={"AAPL", "MSFT"})), apply=True)
        assert t.rows == before

    def test_nothing_reproducing_refuses(self) -> None:
        """A wrong --data-dir or --benchmark reproduces no row."""
        t = _gmk_like()
        before = copy.deepcopy(t.rows)
        wrong = FestinaShadowPnL(db=t, store=_store(), benchmark="AAPL")  # type: ignore[arg-type]
        with pytest.raises(bf.BackfillBroken, match="0 of 3 rows reproduce"):
            bf.run(t, wrong, apply=True)
        assert t.rows == before

    def test_refuses_without_a_price_store(self, tmp_path: Path) -> None:
        assert bf.main(["--data-dir", str(tmp_path / "missing")]) == 1


def test_spread_picks_first_middle_last() -> None:
    assert bf._spread(10, 3) == [0, 4, 9]
    assert bf._spread(21_000, 3) == [0, 10_499, 20_999]
    assert bf._spread(2, 3) == [0, 1]
    assert bf._spread(0, 3) == []
