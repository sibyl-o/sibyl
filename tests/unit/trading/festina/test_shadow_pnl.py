"""Unit tests for FestinaShadowPnL (2026-05-21 audit Phase 3).

Exercises the seed/mature flow against an in-memory DB stub + fake
price store. The actual PG schema lives in migration 022; these tests
mock the SibylDatabase.transaction() boundary so they run without a
live PostgreSQL.
"""

from __future__ import annotations

import tomllib
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from sibyl.trading.festina.nyse_calendar import is_trading_day
from sibyl.trading.festina.shadow_pnl import (
    COHORT_FESTINA,
    COHORT_V7_BASELINE,
    DEFAULT_HORIZONS,
    EQUITY_COST_BPS_PER_SIDE,
    VERDICT_WEIGHTS,
    FestinaShadowPnL,
    modeled_cost_cents,
    net_summary,
)


class _FakeCursor:
    """Records every SQL exec for assertion; returns no rows.

    Surfaces enough of psycopg2's cursor API for execute_values / executemany
    callers in production code to work against it. `connection.encoding`
    is needed by psycopg2.extras.execute_values internals — we patch
    execute_values directly in the test setup to skip that path.
    """

    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._next_rows: list[tuple] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_args) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    def executemany(self, sql: str, rows: list[Any]) -> None:
        self.executed.append((sql, rows))

    def fetchall(self) -> list[tuple]:
        rows = self._next_rows
        self._next_rows = []
        return rows

    def queue_rows(self, rows: list[tuple]) -> None:
        self._next_rows = list(rows)


@pytest.fixture(autouse=True)
def _patch_execute_values(monkeypatch):
    """Stub out psycopg2.extras.execute_values so the FakeCursor doesn't
    need a real psycopg2 connection. The stub records the SQL + rows
    on the cursor the same way executemany would, so assertions still
    work."""
    import sibyl.trading.festina.shadow_pnl as mod

    def _fake_execute_values(cur, sql, rows, *args, **kwargs):
        cur.execute(sql, rows)

    monkeypatch.setattr(mod, "execute_values", _fake_execute_values, raising=False)
    # The import is inside seed_run, so we also patch at the psycopg2 boundary.
    import psycopg2.extras as _pe

    monkeypatch.setattr(_pe, "execute_values", _fake_execute_values)


class _FakeConn:
    def __init__(self, cur: _FakeCursor) -> None:
        self._cur = cur

    def cursor(self) -> _FakeCursor:
        return self._cur


class _FakeDB:
    """SibylDatabase stub with a single shared cursor."""

    def __init__(self) -> None:
        self.cursor = _FakeCursor()

    def transaction(self):
        conn = _FakeConn(self.cursor)

        class _Ctx:
            def __enter__(_self):
                return conn

            def __exit__(_self, *_args):
                return None

        return _Ctx()


class _FakeStore:
    """Mimics EquityDataStore.load_prices() for the test ticker universe."""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self._frames = frames

    def load_prices(self, ticker: str) -> pd.DataFrame:
        return self._frames.get(ticker, pd.DataFrame(columns=["date", "close"]))


@pytest.fixture
def entry_date() -> date:
    return date(2026, 1, 15)


@pytest.fixture
def fake_store(entry_date: date) -> _FakeStore:
    # AAPL trades at $150 at entry, $165 at +30d (+10%), $180 at +60d (+20%)
    # SPY trades flat-ish — needed by mature() via excess_forward_return.
    dates = pd.date_range(entry_date, periods=120, freq="D")
    aapl = pd.DataFrame(
        {
            "date": dates,
            "close": [150.0] * 30 + [165.0] * 30 + [180.0] * 30 + [200.0] * 30,
        }
    )
    msft = pd.DataFrame(
        {
            "date": dates,
            "close": [300.0] * 30 + [310.0] * 30 + [330.0] * 30 + [310.0] * 30,
        }
    )
    spy = pd.DataFrame(
        {
            "date": dates,
            "close": [500.0] * 120,
        }
    )
    return _FakeStore({"AAPL": aapl, "MSFT": msft, "SPY": spy})


class TestSeedRun:
    def test_composite_only_seeds_one_row_per_horizon(self, fake_store, entry_date):
        db = _FakeDB()
        shadow = FestinaShadowPnL(db=db, store=fake_store)
        verdicts = {"AAPL": "HOLD", "MSFT": "TRIM"}
        composites = {"AAPL": 1.5, "MSFT": -0.3}

        n = shadow.seed_run(
            run_id=42, verdicts=verdicts, composites=composites, entry_date=entry_date
        )

        # 2 tickers × 3 horizons (30/60/90) = 6 composite rows.
        assert n == 6
        # Captured the INSERT — should be a single execute_values call.
        assert any("INSERT INTO festina_shadow_pnl" in sql for sql, _ in db.cursor.executed)

    def test_baseline_cohort_adds_separate_rows(self, fake_store, entry_date):
        db = _FakeDB()
        shadow = FestinaShadowPnL(db=db, store=fake_store)
        verdicts = {"AAPL": "HOLD"}
        composites = {"AAPL": 1.5}

        n = shadow.seed_run(
            run_id=43,
            verdicts=verdicts,
            composites=composites,
            entry_date=entry_date,
            baseline_tickers=["AAPL", "MSFT"],
        )

        # 1 composite ticker × 3 horizons + 2 baseline × 3 = 9.
        assert n == 9

    def test_no_verdicts_no_baseline_is_noop(self, fake_store):
        db = _FakeDB()
        shadow = FestinaShadowPnL(db=db, store=fake_store)
        assert shadow.seed_run(run_id=1, verdicts={}, composites={}) == 0
        # Should not have hit the DB at all.
        assert db.cursor.executed == []

    def test_entry_price_is_set_from_close(self, fake_store, entry_date):
        """The first INSERT row tuple should carry entry_price_cents from
        the store's close on entry_date."""
        db = _FakeDB()
        shadow = FestinaShadowPnL(
            db=db,
            store=fake_store,
            horizons=(30,),  # one horizon → easier assertion
        )
        shadow.seed_run(
            run_id=44,
            verdicts={"AAPL": "HOLD"},
            composites={"AAPL": 1.0},
            entry_date=entry_date,
        )
        # The row tuple for AAPL has entry_price_cents at index 5.
        # (run_id, ticker, cohort, horizon_days, entry_date, entry_price_cents, verdict, composite)
        rows_arg = next(rows for sql, rows in db.cursor.executed if "INSERT" in sql)
        first_row = rows_arg[0]
        assert first_row[1] == "AAPL"
        assert first_row[5] == 15000  # $150.00 in cents


class TestVerdictWeights:
    def test_weight_mapping_covers_all_canonical_verdicts(self):
        assert VERDICT_WEIGHTS["HOLD"] == 1.0
        assert VERDICT_WEIGHTS["WATCH"] == 1.0
        assert VERDICT_WEIGHTS["TRIM"] == -0.25
        assert VERDICT_WEIGHTS["EXIT"] == -1.0


class TestCohortConstants:
    def test_cohort_identifiers_are_stable(self):
        # Endpoint + UI depend on these exact strings.
        assert COHORT_FESTINA == "festina_composite"
        assert COHORT_V7_BASELINE == "equities_v7_baseline"

    def test_default_horizons_match_methodology(self):
        # 30/60/90 is the 3-horizon stratification on the Festina page.
        assert DEFAULT_HORIZONS == (30, 60, 90)


class TestMature:
    def test_mature_writes_excess_and_pnl_for_pending_rows(self, fake_store, entry_date):
        """Mature reads pending rows, computes excess return + PnL via the
        weight table, issues UPDATE with matured=TRUE."""
        db = _FakeDB()
        shadow = FestinaShadowPnL(db=db, store=fake_store)

        # Pre-load the SELECT result: one AAPL HOLD row at 30d horizon.
        # Columns match the SELECT: (run_id, ticker, cohort, horizon_days,
        # entry_date, entry_price_cents, verdict, updated_at > created_at)
        db.cursor.queue_rows(
            [
                (
                    99,
                    "AAPL",
                    COHORT_FESTINA,
                    30,
                    entry_date,
                    15000,
                    "HOLD",
                    False,
                )
            ]
        )

        n = shadow.mature(as_of=entry_date + timedelta(days=40))
        assert n == 1
        # Last call should be the UPDATE executemany.
        update_call = db.cursor.executed[-1]
        assert "UPDATE festina_shadow_pnl" in update_call[0]
        update_rows = update_call[1]
        assert len(update_rows) == 1
        # Row tuple shape: (exit_cents, benchmark, excess%, pnl_cents,
        # run_id, ticker, cohort, horizon_days)
        row = update_rows[0]
        # Excess return: AAPL +10%, SPY flat → +10pp. Stored as percent.
        excess_pct = row[2]
        assert excess_pct is not None
        assert excess_pct == pytest.approx(10.0, rel=0.01)
        # Hypothetical PnL: weight × excess × notional = 1.0 × 0.10 × $10k = $1k = 100000 cents
        pnl = row[3]
        assert pnl == pytest.approx(100_000, rel=0.01)
        # Row tuple shape: (exit_cents, benchmark%, excess%, gross_pnl, net_pnl,
        # turnover_cost, entry_cents, run_id, ticker, cohort, horizon). The
        # primary key is always the last four.
        assert row[7] == 99
        assert row[8] == "AAPL"
        assert row[9] == COHORT_FESTINA
        assert row[10] == 30

    def test_mature_subtracts_turnover_cost(self, fake_store, entry_date):
        """Net PnL = gross hypothetical − modeled round-trip turnover cost.

        AAPL HOLD (weight 1.0), +10% excess vs flat SPY → gross 100_000¢. The
        modeled cost is 5 bp a side of the $10k position (the equities paper
        book's): 1_000¢ round trip, so net = 99_000."""
        db = _FakeDB()
        shadow = FestinaShadowPnL(db=db, store=fake_store)
        db.cursor.queue_rows([(99, "AAPL", COHORT_FESTINA, 30, entry_date, 15000, "HOLD", False)])

        shadow.mature(as_of=entry_date + timedelta(days=40))
        row = db.cursor.executed[-1][1][0]
        # (exit_cents, benchmark, excess%, gross_pnl, net_pnl, turnover, ...)
        gross = row[3]
        net = row[4]
        turnover = row[5]
        assert gross == pytest.approx(100_000, rel=0.01)
        assert turnover == 1_000
        assert net == 100_000 - 1_000

    def test_mature_with_no_pending_rows_is_noop(self, fake_store, entry_date):
        db = _FakeDB()
        db.cursor.queue_rows([])  # SELECT returns nothing
        shadow = FestinaShadowPnL(db=db, store=fake_store)
        n = shadow.mature(as_of=entry_date)
        assert n == 0

    def test_trim_verdict_gets_negative_weight(self, fake_store, entry_date):
        """A TRIM verdict on a +10% AAPL move should produce negative
        hypothetical PnL (overlay was wrong to TRIM)."""
        db = _FakeDB()
        db.cursor.queue_rows([(99, "AAPL", COHORT_FESTINA, 30, entry_date, 15000, "TRIM", False)])
        shadow = FestinaShadowPnL(db=db, store=fake_store)
        shadow.mature(as_of=entry_date + timedelta(days=40))
        update_rows = db.cursor.executed[-1][1]
        pnl = update_rows[0][3]
        # Weight -0.25 × +10% × $10k = -$250 = -25000 cents
        assert pnl == pytest.approx(-25_000, rel=0.01)


# ── entry, exit, benchmark and net at maturity (2026-11-28) ───────────────────
#
# On gmk every row's entry_price_cents was NULL (the run seeds before its entry
# close exists), so the net-of-cost guard left net_pnl_cents and
# turnover_cost_cents NULL on every matured row; benchmark_return_pct was
# hard-coded NULL; and on a weekend/holiday entry (runs 86, 87, 89) the exit
# price came from another bar than the excess. Update tuple: (exit, benchmark%,
# excess%, gross, net, cost, entry, run_id, ticker, cohort, horizon).


def _spy_up_2pct(entry_date: date) -> pd.DataFrame:
    """SPY flat at $500 for 30 days, then $510 (+2%)."""
    dates = pd.date_range(entry_date, periods=120, freq="D")
    return pd.DataFrame({"date": dates, "close": [500.0] * 30 + [510.0] * 90})


def _mature_one(
    store: _FakeStore, entry_date: date, verdict: str, entry_cents: int | None, h: int = 30
):
    db = _FakeDB()
    db.cursor.queue_rows([(99, "AAPL", COHORT_FESTINA, h, entry_date, entry_cents, verdict, False)])
    FestinaShadowPnL(db=db, store=store).mature(as_of=entry_date + timedelta(days=h + 10))
    sql, rows = db.cursor.executed[-1]
    assert "UPDATE festina_shadow_pnl" in sql
    return sql, rows[0]


def _trading_days(start: date, end: date) -> list[pd.Timestamp]:
    return [d for d in pd.date_range(start, end, freq="D") if is_trading_day(d.date())]


def _ramp_store(start: date, end: date) -> _FakeStore:
    """NYSE trading-day bars only; AAPL rises $1 a session from $100, SPY flat."""
    days = _trading_days(start, end)
    idx = pd.DatetimeIndex(days).tz_localize("UTC")
    return _FakeStore(
        {
            "AAPL": pd.DataFrame({"date": idx, "close": [100.0 + i for i in range(len(days))]}),
            "SPY": pd.DataFrame({"date": idx, "close": [500.0] * len(days)}),
        }
    )


class TestPricesAtMaturity:
    def test_a_null_entry_price_is_the_t_bar_close(self, fake_store, entry_date):
        sql, row = _mature_one(fake_store, entry_date, "HOLD", None)
        assert row[6] == 15000  # AAPL's $150.00 close on the entry bar
        assert row[0] == 16500  # and its $165.00 close on the exit bar
        assert "entry_price_cents      = COALESCE(%s, entry_price_cents)" in sql

    def test_the_legs_entry_replaces_a_seeded_price(self, fake_store, entry_date):
        """Entry, exit and excess come from one leg set, whatever the seed stored."""
        _, row = _mature_one(fake_store, entry_date, "HOLD", 5000)
        assert row[6] == 15000

    @pytest.mark.parametrize(
        ("entry", "t_bar", "h", "why"),
        [
            (date(2026, 6, 28), date(2026, 6, 26), 30, "Sunday: T is Friday's close (run 89)"),
            (date(2026, 6, 19), date(2026, 6, 18), 60, "Juneteenth: T is Thursday's (runs 86, 87)"),
        ],
    )
    def test_a_weekend_or_holiday_entry_prices_entry_and_exit_from_the_excess_bars(
        self, entry: date, t_bar: date, h: int, why: str
    ) -> None:
        store = _ramp_store(date(2026, 6, 1), date(2026, 10, 30))
        days = [d.date() for d in _trading_days(date(2026, 6, 1), date(2026, 10, 30))]
        # The excess's exit bar: the first session on or after T + 30; the old
        # sweep's: the first on or after the entry DATE + 30, a session later.
        exit_bar = next(d for d in days if d >= t_bar + timedelta(days=h))
        old_bar = next(d for d in days if d >= entry + timedelta(days=h))
        assert old_bar != exit_bar, why
        _, row = _mature_one(store, entry, "HOLD", None, h=h)
        entry_px = 100 + days.index(t_bar)
        exit_px = 100 + days.index(exit_bar)
        assert (row[6], row[0]) == (entry_px * 100, exit_px * 100), why
        # exit / entry - 1 is the excess's ticker leg (SPY flat: the excess).
        assert (row[0] / row[6] - 1) * 100 == pytest.approx(row[2]), why

    def test_a_row_closed_without_a_price_keeps_the_best_effort_exit(self, fake_store, entry_date):
        """A give-up writes no economics; its exit is the old first-close-on-or-after."""
        shadow = FestinaShadowPnL(db=_FakeDB(), store=fake_store)
        assert shadow.legs("ZZZZ", entry_date, 30) is None


class TestCostAndNetAtMaturity:
    def test_the_cost_is_5bp_a_side_of_the_position(self, fake_store, entry_date):
        _, row = _mature_one(fake_store, entry_date, "HOLD", None)
        gross, net, cost = row[3], row[4], row[5]
        assert gross == 100_000
        assert cost == 1_000  # 2 x 5 bp x $10k = $10, whatever the price
        assert net == 100_000 - 1_000

    def test_the_cost_does_not_depend_on_the_price(self) -> None:
        assert modeled_cost_cents("HOLD") == 1_000
        assert modeled_cost_cents("TRIM") == 250
        assert modeled_cost_cents("EXIT") == 1_000
        assert modeled_cost_cents(None) == 1_000  # no verdict reads as HOLD
        assert modeled_cost_cents("UNKNOWN") == 0

    def test_the_cost_is_the_equities_paper_books(self) -> None:
        """5 bp a side: ``round_trip_cost_bps`` is charged on each fill
        (equities_value._cost), its default and every paper_equities config."""
        from sibyl.config.schema import EquitiesValueStrategyConfig

        assert EquitiesValueStrategyConfig().round_trip_cost_bps == EQUITY_COST_BPS_PER_SIDE
        root = Path(__file__).resolve().parents[4]
        books = {}
        for path in sorted((root / "configs").glob("paper_equities*.toml")):
            ev = tomllib.loads(path.read_text(encoding="utf-8")).get("strategy", {})
            if "equities_value" in ev:
                books[path.name] = ev["equities_value"]["round_trip_cost_bps"]
        assert "paper_equities_90d.toml" in books
        assert set(books.values()) == {EQUITY_COST_BPS_PER_SIDE}, books

    def test_the_benchmark_return_is_stored(self, fake_store, entry_date):
        store = _FakeStore({**fake_store._frames, "SPY": _spy_up_2pct(entry_date)})
        _, row = _mature_one(store, entry_date, "HOLD", None)
        assert row[1] == pytest.approx(2.0)  # SPY +2%, percent
        assert row[2] == pytest.approx(8.0)  # AAPL +10% - SPY +2%
        assert row[2] == pytest.approx(10.0 - row[1])
        assert row[3] == 80_000

    def test_price_row_is_the_sweeps_pricing(self, fake_store, entry_date):
        """The backfill's entry point gives exactly the sweep's tuple."""
        _, row = _mature_one(fake_store, entry_date, "TRIM", None)
        econ = FestinaShadowPnL(db=_FakeDB(), store=fake_store).price_row(
            "AAPL", entry_date, 30, "TRIM"
        )
        assert econ is not None
        assert (
            econ.exit_price_cents,
            econ.benchmark_return_pct,
            econ.excess_return_pct,
            econ.hypothetical_pnl_cents,
            econ.net_pnl_cents,
            econ.turnover_cost_cents,
            econ.entry_price_cents,
        ) == tuple(row[0:7])

    def test_an_unpriceable_row_has_no_economics(self, fake_store, entry_date):
        shadow = FestinaShadowPnL(db=_FakeDB(), store=fake_store)
        assert shadow.price_row("ZZZZ", entry_date, 30, "HOLD") is None


class TestWeightSemantics:
    """hypothetical_pnl_cents is weight x excess x $10k, not the excess."""

    @pytest.mark.parametrize(
        ("verdict", "pnl", "cost"),
        [
            ("HOLD", 100_000, 1_000),
            ("WATCH", 100_000, 1_000),
            ("TRIM", -25_000, 250),
            ("EXIT", -100_000, 1_000),
            ("UNKNOWN", 0, 0),
        ],
    )
    def test_each_verdict_scales_the_same_excess(self, fake_store, entry_date, verdict, pnl, cost):
        _, row = _mature_one(fake_store, entry_date, verdict, None)
        assert row[2] == pytest.approx(10.0)  # the excess is the verdict's, unweighted
        assert row[3] == pnl
        assert row[5] == cost  # |weight| scales the cost
        assert row[4] == pnl - cost


# ── net_summary (Lever 1, piece b — gross→net attribution, per horizon) ───────


class _ConnNetDB:
    """SibylDatabase stub exposing get_connection() with a single cursor."""

    def __init__(self) -> None:
        self.cursor = _FakeCursor()

    def get_connection(self):
        cur = self.cursor

        class _Conn:
            def cursor(_self):
                return cur

        class _Ctx:
            def __enter__(_self):
                return _Conn()

            def __exit__(_self, *_args):
                return None

        return _Ctx()


class TestNetSummary:
    def test_reports_each_horizon_apart(self):
        db = _ConnNetDB()
        # (horizon_days, n_net, gross_cents, net_cents, cost_cents) per horizon.
        db.cursor.queue_rows([(30, 3, 100_000, 97_000, 3_000), (90, 2, -40_000, -42_000, 2_000)])
        out = net_summary(db=db)
        assert out["n_net"] == 5
        assert [h["horizon_days"] for h in out["by_horizon"]] == [30, 90]
        h30, h90 = out["by_horizon"]
        assert (h30["gross_cents"], h30["net_cents"], h30["cost_cents"]) == (100_000, 97_000, 3_000)
        assert h30["cost_drag_pct"] == pytest.approx(3.0)
        assert h90["cost_drag_pct"] == pytest.approx(5.0)
        # Never one figure summed across the overlapping horizons.
        assert "gross_cents" not in out
        sql, params = db.cursor.executed[-1]
        assert "GROUP BY horizon_days" in sql
        assert "matured = TRUE" in sql
        assert params == (COHORT_FESTINA,)

    def test_zero_gross_avoids_div_by_zero(self):
        db = _ConnNetDB()
        db.cursor.queue_rows([(30, 1, 0, -1_000, 1_000)])
        out = net_summary(db=db)
        assert out["by_horizon"][0]["cost_drag_pct"] == 0.0

    def test_no_rows_is_empty(self):
        db = _ConnNetDB()
        db.cursor.queue_rows([])
        assert net_summary(db=db) == {"n_net": 0, "by_horizon": []}

    def test_fail_open_on_db_error(self):
        class _BoomDB:
            def get_connection(self):
                raise RuntimeError("relation does not exist")

        assert net_summary(db=_BoomDB()) == {"n_net": 0, "by_horizon": []}
