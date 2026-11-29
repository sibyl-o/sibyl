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

Round 1 of the review (fold 1) narrowed the give-up to positive evidence that a
series ENDED: an exception, a benchmark hole, a ticker that trades past its
exit, or a row never retried is retried, never closed. 9,327 of gmk's 14,806
due rows were already 30+ days past their exit when the timer was enabled.

These tests drive ``mature()`` / ``sweep()`` against a STATEFUL fake table, so
a retry is observable across two sweeps (a SQL-recording stub cannot show it).
Price fixtures carry NYSE trading-day bars only, as the store does.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from sibyl.trading.festina import shadow_pnl as sp
from sibyl.trading.festina.nyse_calendar import is_trading_day
from sibyl.trading.festina.shadow_pnl import COHORT_FESTINA, FestinaShadowPnL

ENTRY = date(2026, 5, 26)  # a Tuesday, as Festina runs are
H = 30
DUE = ENTRY + timedelta(days=H)  # 2026-06-25, a Thursday
# BK's last bar on gmk: it became BNY on 2026-05-21 and still trades as BNY.
BK_LAST = date(2026, 5, 20)
# CTRA's last bar on gmk.
CTRA_LAST = date(2026, 5, 6)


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
            # The retry evidence column, when the SELECT asks for it.
            retried_col = "updated_at > created_at" in sql
            self._rows = [
                (k[0], k[1], k[2], k[3], r["entry_date"], r["entry_price_cents"], r["verdict"])
                + ((r["updated_at"] > r["created_at"],) if retried_col else ())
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
                assert "entry_price_cents      = COALESCE(%s, entry_price_cents)" in sql
                row.update(
                    matured=True,
                    exit_price_cents=params[0],
                    benchmark_return_pct=params[1],
                    excess_return_pct=params[2],
                    hypothetical_pnl_cents=params[3],
                    net_pnl_cents=params[4],
                    turnover_cost_cents=params[5],
                    entry_price_cents=(
                        row["entry_price_cents"] if params[6] is None else params[6]
                    ),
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
        # The sweep's write time; after every seed, as on gmk.
        self.now = datetime(2026, 10, 9, 7, tzinfo=UTC)

    def seed(
        self,
        run_id: int,
        ticker: str,
        horizon: int = H,
        verdict: str = "HOLD",
        *,
        retried: bool = False,
        entry_price_cents: int | None = 15000,
    ) -> None:
        """``retried``: an earlier sweep already stamped the row.
        ``entry_price_cents=None`` is what every seed on gmk stored (2026-11-28)."""
        created = datetime(2026, 5, 26, 13, tzinfo=UTC)
        self.rows[(run_id, ticker, COHORT_FESTINA, horizon)] = {
            "entry_date": ENTRY,
            "entry_price_cents": entry_price_cents,
            "verdict": verdict,
            "matured": False,
            "exit_price_cents": None,
            "benchmark_return_pct": None,
            "excess_return_pct": None,
            "hypothetical_pnl_cents": None,
            "net_pnl_cents": None,
            "turnover_cost_cents": None,
            "created_at": created,
            "updated_at": created + timedelta(days=60) if retried else created,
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


class _RaisingStore(_Store):
    """``load_prices`` serves ``ticker`` ``after`` times, then raises ``times``
    times, then serves it again."""

    def __init__(
        self, frames: dict[str, pd.DataFrame], ticker: str, times: int, after: int = 0
    ) -> None:
        super().__init__(frames)
        self.ticker, self.left, self.after = ticker, times, after

    def load_prices(self, ticker: str) -> pd.DataFrame:
        if ticker == self.ticker and self.after:
            self.after -= 1
        elif ticker == self.ticker and self.left:
            self.left -= 1
            raise OSError("parquet being rewritten by the ingest")
        return super().load_prices(ticker)


def _series(
    start: date, end: date, close: float, holes: Iterable[tuple[date, date]] = ()
) -> pd.DataFrame:
    """NYSE trading-day bars over [start, end], minus each inclusive hole."""
    days = [
        d
        for d in pd.date_range(start, end, freq="D")
        if is_trading_day(d.date()) and not any(a <= d.date() <= b for a, b in holes)
    ]
    dates = pd.DatetimeIndex(days).tz_localize("UTC")
    return pd.DataFrame({"date": dates, "close": [close] * len(dates)})


def _store(
    *,
    aapl_through: date,
    spy_through: date = date(2026, 12, 31),
    spy_holes: Iterable[tuple[date, date]] = (),
    aapl_holes: Iterable[tuple[date, date]] = (),
) -> _Store:
    """AAPL +10% over SPY from 06-01; BK and CTRA end where they ended on gmk."""
    aapl = pd.concat(
        [
            _series(date(2026, 5, 1), date(2026, 5, 31), 150.0, aapl_holes),
            _series(date(2026, 6, 1), aapl_through, 165.0, aapl_holes),
        ]
    )
    return _Store(
        {
            "AAPL": aapl,
            "SPY": _series(date(2026, 5, 1), spy_through, 500.0, spy_holes),
            "BK": _series(date(2026, 1, 2), BK_LAST, 90.0),
            "CTRA": _series(date(2026, 1, 2), CTRA_LAST, 27.0),
        }
    )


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
        t.seed(1, "BK")  # BK's series ended before the entry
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

    def test_a_saturday_exit_prices_from_the_next_session(self) -> None:
        """Tue + 60 d is a Saturday: the pricing snaps to Monday's bar."""
        t = _Table()
        t.seed(1, "AAPL", horizon=60)
        exit_date = ENTRY + timedelta(days=60)
        assert exit_date.weekday() == 5
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(as_of=exit_date)
        assert res.priced == 1
        assert t.row(1, "AAPL", horizon=60)["excess_return_pct"] == pytest.approx(10.0)


# ── the entry price and the net are filled at maturity (2026-11-28) ─────────


class TestNetAtMaturity:
    """gmk: entry_price_cents NULL on every row, so no row ever carried a net."""

    def test_a_retried_row_matures_with_its_entry_price_and_net(self) -> None:
        t = _Table()
        t.seed(1, "AAPL", entry_price_cents=None)
        store = _store(aapl_through=DUE - timedelta(days=3))
        assert _shadow(t, store).mature(as_of=DUE) == 0
        assert t.row(1, "AAPL")["entry_price_cents"] is None  # a retry fills nothing

        store.frames["AAPL"] = _store(aapl_through=date(2026, 12, 31)).frames["AAPL"]
        assert _shadow(t, store).mature(as_of=DUE + timedelta(days=1)) == 1
        row = t.row(1, "AAPL")
        assert row["entry_price_cents"] == 15000  # the 2026-05-26 close, the excess's T bar
        assert row["benchmark_return_pct"] == pytest.approx(0.0)
        assert row["hypothetical_pnl_cents"] == 100_000
        assert row["exit_price_cents"] == 16500  # the excess's exit bar, 2026-06-25
        assert row["turnover_cost_cents"] == 1_000  # 5 bp a side of $10k
        assert row["net_pnl_cents"] == 100_000 - 1_000

    def test_the_legs_entry_replaces_a_seeded_price(self) -> None:
        t = _Table()
        t.seed(1, "AAPL", entry_price_cents=14_900)
        _shadow(t, _store(aapl_through=date(2026, 12, 31))).mature(as_of=DUE + timedelta(days=1))
        assert t.row(1, "AAPL")["entry_price_cents"] == 15000

    def test_a_row_closed_without_a_price_fills_nothing(self) -> None:
        t = _Table()
        t.seed(1, "BK", retried=True, entry_price_cents=None)
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS)
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(as_of=as_of)
        assert dict(res.gave_up) == {"BK": 1}
        row = t.row(1, "BK")
        assert row["matured"] is True
        assert row["entry_price_cents"] is None
        assert row["benchmark_return_pct"] is None
        assert row["turnover_cost_cents"] is None
        assert row["net_pnl_cents"] is None


# ── the bounded give-up: only an ENDED series, only after a retry ───────────


class TestNoPriceGiveUp:
    def test_give_up_window_is_thirty_days(self) -> None:
        assert sp.NO_PRICE_GIVE_UP_DAYS == 30

    def test_one_day_before_the_give_up_the_row_is_still_retried(self) -> None:
        t = _Table()
        t.seed(1, "BK", retried=True)
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS - 1)
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(as_of=as_of)
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.unpriced) == {"BK": 1}
        assert dict(res.retry_reasons) == {"awaiting_exit_bar": 1}
        assert dict(res.gave_up) == {}

    def test_on_the_give_up_day_the_row_closes_without_a_price(self) -> None:
        t = _Table()
        t.seed(1, "BK", retried=True)
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS)
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(as_of=as_of)
        row = t.row(1, "BK")
        assert row["matured"] is True
        assert row["excess_return_pct"] is None
        assert row["hypothetical_pnl_cents"] is None
        assert row["net_pnl_cents"] is None
        assert dict(res.gave_up) == {"BK": 1}
        assert res.last_bar == {"BK": BK_LAST}
        assert dict(res.unpriced) == {}
        assert res.matured == 1
        assert res.priced == 0

    def test_mature_counts_a_give_up_as_a_transition(self) -> None:
        t = _Table()
        t.seed(1, "BK", retried=True)
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS)
        assert _shadow(t, _store(aapl_through=date(2026, 12, 31))).mature(as_of=as_of) == 1

    def test_no_give_up_while_the_benchmark_itself_has_no_exit_price(self) -> None:
        """Stale SPY is OUR outage, not the ticker's: never close rows on it."""
        t = _Table()
        t.seed(1, "BK", retried=True)
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS + 10)
        store = _store(aapl_through=date(2026, 12, 31), spy_through=DUE - timedelta(days=1))
        res = _shadow(t, store).sweep(as_of=as_of)
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.unpriced) == {"BK": 1}
        assert dict(res.retry_reasons) == {"benchmark_gap": 1}

    def test_no_give_up_when_the_benchmark_has_no_prices_at_all(self) -> None:
        """An empty/misconfigured store must not mass-close every due row."""
        t = _Table()
        t.seed(1, "BK", retried=True)
        as_of = DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS + 10)
        res = _shadow(t, _Store({"BK": _store(aapl_through=DUE).frames["BK"]})).sweep(as_of=as_of)
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.retry_reasons) == {"benchmark_gap": 1}

    def test_a_ticker_with_no_prices_at_all_is_never_closed(self) -> None:
        """No bars is no evidence that a series ended (a missing file is ours)."""
        t = _Table()
        t.seed(1, "NOFILE", retried=True)
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=90)
        )
        assert t.row(1, "NOFILE")["matured"] is False
        assert dict(res.retry_reasons) == {"no_ticker_prices": 1}


class TestGiveUpNeedsPositiveEvidence:
    """MUST 2 (fold 1): every one of these closed the row at 558a64e3b."""

    def test_an_exception_is_retried_and_the_row_prices_when_the_read_recovers(self) -> None:
        t = _Table()
        t.seed(1, "AAPL", retried=True)
        frames = _store(aapl_through=date(2026, 12, 31)).frames
        store = _RaisingStore(frames, "AAPL", times=1)
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert t.row(1, "AAPL")["matured"] is False
        assert dict(res.retry_reasons) == {"read_error": 1}
        assert dict(res.gave_up) == {}

        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=41))
        assert res.priced == 1
        assert t.row(1, "AAPL")["excess_return_pct"] == pytest.approx(10.0)

    def test_an_unreadable_file_of_an_ended_series_is_never_closed(self) -> None:
        """A corrupt parquet raises on every read: retried for as long as it does."""
        t = _Table()
        t.seed(1, "BK", retried=True)
        store = _RaisingStore(_store(aapl_through=DUE).frames, "BK", times=10**6)
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=90))
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.retry_reasons) == {"read_error": 1}

    def test_an_unreadable_file_on_the_evidence_read_is_retried(self) -> None:
        """The pricing read succeeded (BK has no exit bar); the sweep's second
        read, for the last bar, raised. Still an exception: retried."""
        t = _Table()
        t.seed(1, "BK", retried=True)
        store = _RaisingStore(_store(aapl_through=DUE).frames, "BK", times=1, after=1)
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.retry_reasons) == {"read_error": 1}

    def test_a_read_error_on_an_ended_series_is_retried_not_closed(self) -> None:
        """The pricing read raised; a second read in the same sweep would show
        an ended series. An exception is never evidence: retried, closed only
        by a later sweep that reads cleanly."""
        t = _Table()
        t.seed(1, "BK", retried=True)
        store = _RaisingStore(_store(aapl_through=DUE).frames, "BK", times=1)
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.retry_reasons) == {"read_error": 1}

        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=41))
        assert dict(res.gave_up) == {"BK": 1}

    def test_an_ended_series_never_retried_waits_one_sweep(self) -> None:
        """A backlog row first swept 40 d after its exit gets one retry first."""
        t = _Table()
        t.seed(1, "BK")  # never swept: updated_at == created_at
        t.now = datetime(2026, 8, 4, 7, tzinfo=UTC)
        store = _store(aapl_through=date(2026, 12, 31))
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.retry_reasons) == {"ended_not_yet_retried": 1}

        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=41))
        assert t.row(1, "BK")["matured"] is True
        assert dict(res.gave_up) == {"BK": 1}

    def test_a_ticker_that_trades_past_its_exit_is_never_closed(self) -> None:
        """A hole over AAPL's exit window, AAPL trading after it: an ingest gap
        an ingest can fill, so retried however long it lasts."""
        t = _Table()
        t.seed(1, "AAPL", retried=True)
        store = _store(aapl_through=date(2026, 12, 31), aapl_holes=[(DUE, DUE + timedelta(days=5))])
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=90))
        assert t.row(1, "AAPL")["matured"] is False
        assert dict(res.retry_reasons) == {"ticker_gap": 1}

    def test_a_zero_entry_close_is_retried_as_a_bad_price(self) -> None:
        """Round 2: a corrupt close at T, AAPL trading on: retried, and the
        report says why (it was labelled a ticker gap)."""
        t = _Table()
        t.seed(1, "AAPL", retried=True)
        store = _store(aapl_through=date(2026, 12, 31))
        aapl = store.frames["AAPL"]
        aapl.loc[aapl["date"] == pd.Timestamp(ENTRY, tz="UTC"), "close"] = 0.0
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=90))
        assert t.row(1, "AAPL")["matured"] is False
        assert dict(res.retry_reasons) == {"bad_price": 1}
        assert "(bad_price 1)" in res.summary()

    def test_the_last_bar_is_logged_with_each_give_up(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """BK became BNY on 2026-05-21: the warning must make a rename visible."""
        t = _Table()
        t.seed(1, "BK", retried=True)
        with caplog.at_level("WARNING", logger="sibyl.trading.festina.shadow_pnl"):
            _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
                as_of=DUE + timedelta(days=40)
            )
        assert "BK 1 (last bar 2026-05-20)" in caplog.text

    def test_every_given_up_ticker_is_logged_with_its_last_bar(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Round 2: a rename wave must show every last bar, not the top 10,
        on log lines of bounded length."""
        t = _Table()
        frames = {"SPY": _series(date(2026, 5, 1), date(2026, 12, 31), 500.0)}
        ended = [f"R{k:03d}" for k in range(150)]
        for k, ticker in enumerate(ended):
            frames[ticker] = _series(date(2026, 1, 2), BK_LAST - timedelta(days=k % 3), 9.0)
            t.seed(1, ticker, retried=True)
        with caplog.at_level("WARNING", logger="sibyl.trading.festina.shadow_pnl"):
            res = _shadow(t, _Store(frames)).sweep(as_of=DUE + timedelta(days=40))
        assert sum(res.gave_up.values()) == 150
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) > 1
        text = "\n".join(warnings)
        for ticker in ended:
            assert f"{ticker} 1 (last bar {res.last_bar[ticker]})" in text, ticker
        prefix = len(warnings[0]) - len(warnings[0].split("[", 1)[1])
        assert all(len(w) <= prefix + sp.GIVE_UP_LOG_LINE_CHARS + 1 for w in warnings)
        assert all(f"({i}/{len(warnings)})" in w for i, w in enumerate(warnings, 1))


class TestLastBarLines:
    ENTRIES = Counter({"AAA": 2, "BBB": 1})
    BARS = {"AAA": date(2026, 5, 20), "BBB": None}
    A = "AAA 2 (last bar 2026-05-20)"
    B = "BBB 1 (last bar none)"

    def test_two_entries_that_fit_share_a_line(self) -> None:
        width = len(self.A) + 2 + len(self.B)
        assert sp._last_bar_lines(self.ENTRIES, self.BARS, width) == [f"{self.A}, {self.B}"]

    def test_one_character_less_splits_them(self) -> None:
        width = len(self.A) + 2 + len(self.B) - 1
        assert sp._last_bar_lines(self.ENTRIES, self.BARS, width) == [self.A, self.B]

    def test_an_entry_wider_than_the_line_is_never_cut_or_dropped(self) -> None:
        assert sp._last_bar_lines(self.ENTRIES, self.BARS, 5) == [self.A, self.B]

    def test_nothing_given_up_logs_nothing(self) -> None:
        assert sp._last_bar_lines(Counter(), {}, 100) == []


class TestGiveUpEvidenceBounds:
    """Each bound of the rule pinned from both sides. Saturday exit (Tue + 60):
    the exit bar key is 07-25 and the evidence date 08-24, a Monday."""

    EXIT = ENTRY + timedelta(days=60)  # 2026-07-25, a Saturday
    EVIDENCE = EXIT + timedelta(days=30)  # 2026-08-24, a Monday

    def _sweep(self, *, as_of: date, spy_through: date) -> tuple[_Table, sp.MaturitySweep]:
        t = _Table()
        t.seed(1, "BK", horizon=60, retried=True)
        store = _store(aapl_through=date(2026, 12, 31), spy_through=spy_through)
        return t, _shadow(t, store).sweep(as_of=as_of)

    def test_benchmark_bars_through_the_evidence_date_allow_the_give_up(self) -> None:
        t, res = self._sweep(as_of=self.EVIDENCE, spy_through=self.EVIDENCE)
        assert t.row(1, "BK", horizon=60)["matured"] is True
        assert dict(res.gave_up) == {"BK": 1}

    def test_benchmark_bars_ending_the_session_before_hold_it(self) -> None:
        t, res = self._sweep(as_of=self.EVIDENCE + timedelta(days=5), spy_through=date(2026, 8, 21))
        assert t.row(1, "BK", horizon=60)["matured"] is False
        assert dict(res.retry_reasons) == {"awaiting_exit_bar": 1}

    def test_as_of_the_day_before_the_evidence_date_holds_it(self) -> None:
        """A backdated ``--as-of`` must not close on bars after its own day."""
        t, res = self._sweep(
            as_of=self.EVIDENCE - timedelta(days=1), spy_through=date(2026, 12, 31)
        )
        assert t.row(1, "BK", horizon=60)["matured"] is False
        assert dict(res.retry_reasons) == {"awaiting_exit_bar": 1}


class TestBenchmarkWindow:
    """MUST 1 (fold 1): the benchmark must have a bar in the row's OWN snap
    windows, not merely a last bar after the exit."""

    def test_a_benchmark_hole_over_the_exit_window_is_retried(self) -> None:
        """AAPL fully priced, SPY missing 06-25..06-30 with later bars: at
        558a64e3b this closed the row with a NULL excess."""
        t = _Table()
        t.seed(1, "AAPL", retried=True)
        store = _store(aapl_through=date(2026, 12, 31), spy_holes=[(DUE, date(2026, 6, 30))])
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=30))
        assert t.row(1, "AAPL")["matured"] is False
        assert dict(res.retry_reasons) == {"benchmark_gap": 1}
        assert dict(res.gave_up) == {}

    def test_control_without_the_hole_the_row_prices(self) -> None:
        t = _Table()
        t.seed(1, "AAPL", retried=True)
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=30)
        )
        assert res.priced == 1

    def test_an_ended_series_waits_while_the_benchmark_lacks_its_exit_window(self) -> None:
        t = _Table()
        t.seed(1, "BK", retried=True)
        store = _store(aapl_through=DUE, spy_holes=[(DUE, date(2026, 6, 30))])
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.retry_reasons) == {"benchmark_gap": 1}

    def test_an_ended_series_waits_while_the_benchmark_lacks_its_entry_window(self) -> None:
        t = _Table()
        t.seed(1, "BK", retried=True)
        store = _store(aapl_through=DUE, spy_holes=[(ENTRY, ENTRY + timedelta(days=5))])
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert t.row(1, "BK")["matured"] is False
        assert dict(res.retry_reasons) == {"benchmark_gap": 1}

    def test_a_benchmark_bar_at_the_last_snap_day_covers_the_window(self) -> None:
        """06-30 is exit + 5, the pricing's own snap limit: no gap."""
        t = _Table()
        t.seed(1, "BK", retried=True)
        store = _store(aapl_through=DUE, spy_holes=[(DUE, date(2026, 6, 29))])
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert dict(res.gave_up) == {"BK": 1}

    def test_a_benchmark_hole_outside_the_windows_does_not_hold_an_ended_series(self) -> None:
        t = _Table()
        t.seed(1, "BK", retried=True)
        store = _store(aapl_through=DUE, spy_holes=[(date(2026, 7, 6), date(2026, 7, 10))])
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=40))
        assert dict(res.gave_up) == {"BK": 1}

    def test_a_one_day_benchmark_hole_on_the_exit_date_still_prices(self) -> None:
        """Mistral's round-1 input (refuted): the snap lands on 06-26."""
        t = _Table()
        t.seed(1, "AAPL")
        store = _store(aapl_through=date(2026, 12, 31), spy_holes=[(DUE, DUE)])
        res = _shadow(t, store).sweep(as_of=DUE + timedelta(days=30))
        assert res.priced == 1


class TestNoPriceReason:
    """The pure rule, one clause at a time."""

    WINDOW = (
        datetime(2026, 5, 26, tzinfo=UTC),
        datetime(2026, 6, 25, tzinfo=UTC),
    )

    def _bars(self, start: date, end: date) -> dict[datetime, float]:
        return {d.to_pydatetime(): 1.0 for d in _series(start, end, 1.0)["date"]}

    def _reason(self, **kw: Any) -> str:
        args: dict[str, Any] = {
            "window": self.WINDOW,
            "as_of": date(2026, 8, 10),
            "ticker_bars": self._bars(date(2026, 1, 2), BK_LAST),
            "benchmark_bars": self._bars(date(2026, 1, 2), date(2026, 12, 31)),
            "retried_before": True,
        }
        args.update(kw)
        return sp.no_price_reason(**args)

    def test_an_ended_retried_series_with_evidence_gives_up(self) -> None:
        assert self._reason() == sp.GIVE_UP

    def test_a_last_bar_on_the_exit_bar_is_a_hole_not_an_end(self) -> None:
        bars = self._bars(date(2026, 1, 2), date(2026, 6, 25))
        assert self._reason(ticker_bars=bars) == "ticker_gap"

    def test_a_last_bar_the_session_before_the_exit_is_an_end(self) -> None:
        bars = self._bars(date(2026, 1, 2), date(2026, 6, 24))
        assert self._reason(ticker_bars=bars) == sp.GIVE_UP

    def test_no_ticker_bars(self) -> None:
        assert self._reason(ticker_bars=None) == "no_ticker_prices"
        assert self._reason(ticker_bars={}) == "no_ticker_prices"

    def test_no_benchmark_bars(self) -> None:
        assert self._reason(benchmark_bars=None) == "benchmark_gap"
        assert self._reason(benchmark_bars={}) == "benchmark_gap"

    def test_never_retried(self) -> None:
        assert self._reason(retried_before=False) == "ended_not_yet_retried"

    # A non-positive close at T is what ``excess_forward_return`` rejects
    # (forward_returns.py, "non-positive price at T"): a bad price, not a gap.
    def _trading_on(self, entry_close: float) -> dict[datetime, float]:
        bars = self._bars(date(2026, 1, 2), date(2026, 12, 31))
        bars[datetime(2026, 5, 26, tzinfo=UTC)] = entry_close
        return bars

    def test_a_zero_entry_close_is_a_bad_price(self) -> None:
        assert self._reason(ticker_bars=self._trading_on(0.0)) == "bad_price"

    def test_a_negative_entry_close_is_a_bad_price(self) -> None:
        assert self._reason(ticker_bars=self._trading_on(-1.0)) == "bad_price"

    def test_the_smallest_positive_entry_close_is_a_gap(self) -> None:
        assert self._reason(ticker_bars=self._trading_on(1e-9)) == "ticker_gap"

    def test_a_non_positive_benchmark_entry_close_is_a_bad_price(self) -> None:
        spy = self._bars(date(2026, 1, 2), date(2026, 12, 31))
        spy[datetime(2026, 5, 26, tzinfo=UTC)] = 0.0
        trading = self._bars(date(2026, 1, 2), date(2026, 12, 31))
        assert self._reason(ticker_bars=trading, benchmark_bars=spy) == "bad_price"

    def test_the_bad_close_is_the_snapped_entry_bar(self) -> None:
        """Entry on Saturday 05-23 snaps to Tuesday 05-26 (Memorial Day 05-25):
        a zero on that bar is a bad price; a zero on any other bar is not."""
        window = (datetime(2026, 5, 23, tzinfo=UTC), datetime(2026, 6, 22, tzinfo=UTC))
        assert self._reason(window=window, ticker_bars=self._trading_on(0.0)) == "bad_price"
        bars = self._bars(date(2026, 1, 2), date(2026, 12, 31))
        bars[datetime(2026, 5, 22, tzinfo=UTC)] = 0.0  # the Friday before: not used
        bars[datetime(2026, 5, 27, tzinfo=UTC)] = 0.0  # the day after: not used
        assert self._reason(window=window, ticker_bars=bars) == "ticker_gap"

    def test_a_bad_close_on_an_ended_series_still_gives_up(self) -> None:
        """A series that ended before its exit is closed whatever its entry bar."""
        bars = self._bars(date(2026, 1, 2), BK_LAST)
        bars[datetime(2026, 5, 20, tzinfo=UTC)] = 0.0
        window = (datetime(2026, 5, 20, tzinfo=UTC), datetime(2026, 6, 19, tzinfo=UTC))
        assert self._reason(window=window, ticker_bars=bars) == sp.GIVE_UP


# ── reporting: per-ticker counts in the log, the result and the CLI ────────


class TestSweepReport:
    def _table(self) -> _Table:
        t = _Table()
        for run_id in (1, 2, 3):
            t.seed(run_id, "BK", retried=True)
        t.seed(1, "CTRA", retried=True)
        t.seed(1, "AAPL", retried=True)
        return t

    def test_result_counts_unpriced_per_ticker_top_first(self) -> None:
        t = self._table()
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=1)
        )
        assert res.due == 5
        assert res.priced == 1
        assert res.unpriced.most_common() == [("BK", 3), ("CTRA", 1)]
        assert res.matured == 1

    def test_summary_names_the_unpriced_tickers_and_why(self) -> None:
        t = self._table()
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=1)
        )
        line = res.summary(top_n=1)
        assert "left unmatured for lack of price 4 (awaiting_exit_bar 4)" in line
        assert "BK 3" in line
        assert "CTRA 1" not in line  # top_n bounds the list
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
        assert any("BK 3 (last bar 2026-05-20)" in r.getMessage() for r in warnings)
        assert any("CTRA 1 (last bar 2026-05-06)" in r.getMessage() for r in warnings)

    def test_dry_run_reports_without_writing(self) -> None:
        t = self._table()
        res = _shadow(t, _store(aapl_through=date(2026, 12, 31))).sweep(
            as_of=DUE + timedelta(days=sp.NO_PRICE_GIVE_UP_DAYS), write=False
        )
        assert res.priced == 1
        assert dict(res.gave_up) == {"BK": 3, "CTRA": 1}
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
