"""#2515 — a due row whose excess return cannot be computed stays unmatured.

Before the fix ``FestinaShadowPnL.mature`` flipped ``matured = TRUE`` on every
due row, writing a NULL excess when no price was available. The sweep only
selects ``matured = FALSE`` rows, so a missing price became a permanent NULL
with no retry. On gmk (2026-10-09, read-only probe reproduced from gmk's own
price parquets) 239 of 14,806 due rows had no computable excess: 209 of them
across 7 tickers whose series ended (BK, EA, AVB, MMC, CTRA, IPG, K) and 30
whose exit bar simply had not been ingested yet. The daily timer fires at
03:00 New York, before the 06:00 equity-price ingest, so on its own schedule
the old sweep would have NULLed every row on the day it fell due.

These tests drive ``mature()`` / ``sweep()`` against a STATEFUL fake table, so
a retry is observable across two sweeps (a SQL-recording stub cannot show it).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from sibyl.trading.festina import shadow_pnl as sp
from sibyl.trading.festina.shadow_pnl import COHORT_FESTINA, FestinaShadowPnL

ENTRY = date(2026, 5, 26)
H = 30
DUE = ENTRY + timedelta(days=H)  # 2026-06-25


# ── stateful fake festina_shadow_pnl ────────────────────────────────────────


class _TableCursor:
    def __init__(self, table: _Table) -> None:
        self._t = table
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _TableCursor:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self._t.statements.append(sql)
        if "FROM festina_shadow_pnl" in sql and "matured = FALSE" in sql:
            as_of = params[0]
            self._rows = [
                (k[0], k[1], k[2], k[3], r["entry_date"], r["entry_price_cents"], r["verdict"])
                for k, r in sorted(self._t.rows.items())
                if not r["matured"] and r["entry_date"] + timedelta(days=k[3]) <= as_of
            ]
        else:
            self._rows = []

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> None:
        self._t.statements.append(sql)
        assert "UPDATE festina_shadow_pnl" in sql
        for params in seq:
            key = tuple(params[-4:])
            row = self._t.rows[key]
            if "matured                = TRUE" in sql:
                row.update(
                    matured=True,
                    exit_price_cents=params[0],
                    excess_return_pct=params[2],
                    hypothetical_pnl_cents=params[3],
                    net_pnl_cents=params[4],
                    updated_at=self._t.now,
                )
            elif "SET updated_at = now()" in sql:
                row["updated_at"] = self._t.now
            else:  # pragma: no cover - an unmodelled UPDATE must fail loudly
                raise AssertionError(f"unmodelled UPDATE: {sql}")

    def fetchall(self) -> list[tuple[Any, ...]]:
        rows, self._rows = self._rows, []
        return rows


class _Table:
    """``festina_shadow_pnl`` as a dict keyed by its primary key."""

    def __init__(self) -> None:
        self.rows: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.statements: list[str] = []
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def seed(self, run_id: int, ticker: str, horizon: int = H, verdict: str = "HOLD") -> None:
        created = datetime(2026, 5, 26, 13, tzinfo=UTC)
        self.rows[(run_id, ticker, COHORT_FESTINA, horizon)] = {
            "entry_date": ENTRY,
            "entry_price_cents": 15000,
            "verdict": verdict,
            "matured": False,
            "exit_price_cents": None,
            "excess_return_pct": None,
            "hypothetical_pnl_cents": None,
            "net_pnl_cents": None,
            "created_at": created,
            "updated_at": created,
        }

    def row(self, run_id: int, ticker: str, horizon: int = H) -> dict[str, Any]:
        return self.rows[(run_id, ticker, COHORT_FESTINA, horizon)]

    def transaction(self) -> Any:
        table = self

        class _Conn:
            def cursor(self) -> _TableCursor:
                return _TableCursor(table)

        class _Ctx:
            def __enter__(self) -> _Conn:
                return _Conn()

            def __exit__(self, *_a: Any) -> None:
                return None

        return _Ctx()


class _Store:
    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames

    def load_prices(self, ticker: str) -> pd.DataFrame:
        return self.frames.get(ticker, pd.DataFrame(columns=["date", "close"]))


def _series(start: date, end: date, close: float) -> pd.DataFrame:
    dates = pd.date_range(start, end, freq="D", tz="UTC")
    return pd.DataFrame({"date": dates, "close": [close] * len(dates)})


def _store(*, aapl_through: date, spy_through: date = date(2026, 12, 31)) -> _Store:
    """AAPL +10% over SPY from 06-01; ``*_through`` truncates each series."""
    aapl = pd.concat(
        [
            _series(date(2026, 5, 1), date(2026, 5, 31), 150.0),
            _series(date(2026, 6, 1), aapl_through, 165.0),
        ]
    )
    return _Store({"AAPL": aapl, "SPY": _series(date(2026, 5, 1), spy_through, 500.0)})


def _shadow(table: _Table, store: _Store) -> FestinaShadowPnL:
    return FestinaShadowPnL(db=table, store=store, horizons=(H,))  # type: ignore[arg-type]


# ── the defect: a no-price row must stay unmatured (red at 8aef907cc) ────────


class TestNoPriceRowStaysUnmatured:
    def test_mature_with_excess_none_leaves_the_row_unmatured(self) -> None:
        """AAPL's series ends before its exit bar → excess None → NOT matured."""
        t = _Table()
        t.seed(1, "AAPL")
        n = _shadow(t, _store(aapl_through=date(2026, 6, 10))).mature(as_of=DUE + timedelta(days=1))
        assert n == 0
        assert t.row(1, "AAPL")["matured"] is False
        assert t.row(1, "AAPL")["excess_return_pct"] is None

    def test_a_no_price_row_is_retried_and_matures_once_the_price_lands(self) -> None:
        """Sweep 1 (exit bar not ingested yet) leaves it; sweep 2 matures it."""
        t = _Table()
        t.seed(1, "AAPL")
        store = _store(aapl_through=DUE - timedelta(days=3))
        assert _shadow(t, store).mature(as_of=DUE) == 0
        assert t.row(1, "AAPL")["matured"] is False

        store.frames["AAPL"] = _store(aapl_through=date(2026, 12, 31)).frames["AAPL"]
        assert _shadow(t, store).mature(as_of=DUE + timedelta(days=1)) == 1
        row = t.row(1, "AAPL")
        assert row["matured"] is True
        assert row["excess_return_pct"] == pytest.approx(10.0, rel=1e-6)
        assert row["hypothetical_pnl_cents"] == 100_000

    def test_a_priced_row_beside_a_no_price_row_still_matures(self) -> None:
        t = _Table()
        t.seed(1, "AAPL")
        t.seed(1, "BK")  # no BK series at all
        n = _shadow(t, _store(aapl_through=date(2026, 12, 31))).mature(
            as_of=DUE + timedelta(days=1)
        )
        assert n == 1
        assert t.row(1, "AAPL")["matured"] is True
        assert t.row(1, "BK")["matured"] is False

    def test_a_retried_row_is_stamped_so_the_panel_can_see_the_sweep_ran(self) -> None:
        """The liveness rule reads max(updated_at) over swept rows; a sweep that
        only retries must still leave that heartbeat."""
        t = _Table()
        t.seed(1, "BK")
        t.now = datetime(2026, 6, 26, 7, tzinfo=UTC)
        _shadow(t, _store(aapl_through=date(2026, 12, 31))).mature(as_of=DUE + timedelta(days=1))
        assert t.row(1, "BK")["matured"] is False
        assert t.row(1, "BK")["updated_at"] == t.now


# ── the bounded give-up ─────────────────────────────────────────────────────


class TestNoPriceGiveUp:
    def test_give_up_window_is_thirty_days(self) -> None:
        assert sp.NO_PRICE_GIVE_UP_DAYS == 30

    def test_one_day_before_the_give_up_the_row_is_still_retried(self) -> None:
        t = _Table()
        t.seed(1, "BK")
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS - 1)
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(as_of=as_of)
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.unpriced) == {"BK": 1}
        assert dict(res.gave_up) == {}

    def test_on_the_give_up_day_the_row_closes_without_a_price(self) -> None:
        t = _Table()
        t.seed(1, "BK")
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS)
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(as_of=as_of)
        row = t.row(1, "BK")
        assert row["matured"] is True
        assert row["excess_return_pct"] is None
        assert row["hypothetical_pnl_cents"] is None
        assert row["net_pnl_cents"] is None
        assert dict(res.gave_up) == {"BK": 1}
        assert dict(res.unpriced) == {}
        assert res.matured == 1
        assert res.priced == 0

    def test_mature_counts_a_give_up_as_a_transition(self) -> None:
        t = _Table()
        t.seed(1, "BK")
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS)
        assert _shadow(t, _store(aapl_through=date(2026, 12, 31))).mature(as_of=as_of) == 1

    def test_no_give_up_while_the_benchmark_itself_has_no_exit_price(self) -> None:
        """Stale SPY is OUR outage, not the ticker's: never close rows on it."""
        t = _Table()
        t.seed(1, "BK")
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS + 10)
        store = _store(aapl_through=date(2026, 12, 31), spy_through=DUE - timedelta(days=1))
        res = _shadow(t, store).sweep(as_of=as_of)
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.unpriced) == {"BK": 1}

    def test_benchmark_bar_on_the_exit_date_allows_the_give_up(self) -> None:
        t = _Table()
        t.seed(1, "BK")
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS + 10)
        store = _store(aapl_through=date(2026, 12, 31), spy_through=DUE)
        res = _shadow(t, store).sweep(as_of=as_of)
        assert t.row(1, "BK")["matured"] is True
        assert dict(res.gave_up) == {"BK": 1}

    def test_no_give_up_when_the_benchmark_has_no_prices_at_all(self) -> None:
        """An empty/misconfigured store must not mass-close every due row."""
        t = _Table()
        t.seed(1, "BK")
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS + 10)
        res = _shadow(t, _Store({})).sweep(as_of=as_of)
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.unpriced) == {"BK": 1}


# ── reporting: per-ticker counts in the log, the result and the CLI ────────


class TestSweepReport:
    def _table(self) -> _Table:
        t = _Table()
        for run_id in (1, 2, 3):
            t.seed(run_id, "BK")
        t.seed(1, "EA")
        t.seed(1, "AAPL")
        return t

    def test_result_counts_unpriced_per_ticker_top_first(self) -> None:
        t = self._table()
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=1)
        )
        assert res.due == 5
        assert res.priced == 1
        assert res.unpriced.most_common() == [("BK", 3), ("EA", 1)]
        assert res.matured == 1

    def test_summary_names_the_unpriced_tickers(self) -> None:
        t = self._table()
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=1)
        )
        line = res.summary(top_n=1)
        assert "left unmatured for lack of price 4" in line
        assert "BK 3" in line
        assert "EA 1" not in line  # top_n bounds the list
        assert "+1 more ticker" in line

    def test_sweep_logs_the_per_ticker_report(self, caplog: pytest.LogCaptureFixture) -> None:
        t = self._table()
        with caplog.at_level("INFO", logger="sibyl.trading.festina.shadow_pnl"):
            _shadow(t, _store(aapl_through=date(2026, 12, 31))).mature(
                as_of=DUE + timedelta(days=1)
            )
        text = caplog.text
        assert "left unmatured for lack of price 4" in text
        assert "BK 3" in text

    def test_give_ups_are_logged_as_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        t = self._table()
        with caplog.at_level("INFO", logger="sibyl.trading.festina.shadow_pnl"):
            _shadow(t, _store(aapl_through=date(2026, 12, 31))).mature(
                as_of=DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS)
            )
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert any("closed 4 rows without a price" in r.getMessage() for r in warnings)
        assert any("BK 3" in r.getMessage() for r in warnings)

    def test_dry_run_reports_without_writing(self) -> None:
        t = self._table()
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS), write=False
        )
        assert res.priced == 1
        assert dict(res.gave_up) == {"BK": 3, "EA": 1}
        assert not any("UPDATE" in s for s in t.statements)
        assert all(not r["matured"] for r in t.rows.values())


class TestMatureCli:
    def test_dry_run_prints_the_per_ticker_report(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from typer.testing import CliRunner

        from sibyl.cli.festina_cli import festina_app

        t = TestSweepReport()._table()
        store = _store(aapl_through=date(2026, 12, 31))
        calls: list[bool] = []

        class _Patched(FestinaShadowPnL):
            def __init__(self, **_kw: Any) -> None:
                super().__init__(db=t, store=store, horizons=(H,))  # type: ignore[arg-type]

            def sweep(self, as_of: date | None = None, *, write: bool = True) -> sp.MaturitySweep:
                calls.append(write)
                return super().sweep(as_of, write=write)

        monkeypatch.setattr(sp, "FestinaShadowPnL", _Patched)
        as_of = (DUE + timedelta(days=1)).isoformat()
        result = CliRunner().invoke(festina_app, ["mature", "--dry-run", "--as-of", as_of])
        assert result.exit_code == 0, result.output
        assert calls == [False]
        assert "left unmatured for lack of price 4" in result.output
        assert "BK 3" in result.output
        assert not any("UPDATE" in s for s in t.statements)
