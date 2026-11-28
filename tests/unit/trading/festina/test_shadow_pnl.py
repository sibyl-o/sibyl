"""Unit tests for FestinaShadowPnL (2026-05-21 audit Phase 3).

Exercises the seed/mature flow against an in-memory DB stub + fake
price store. The actual PG schema lives in migration 022; these tests
mock the SibylDatabase.transaction() boundary so they run without a
live PostgreSQL.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pandas as pd
import pytest

from sibyl.trading.festina.shadow_pnl import (
    COHORT_FESTINA,
    COHORT_V7_BASELINE,
    DEFAULT_HORIZONS,
    VERDICT_WEIGHTS,
    FestinaShadowPnL,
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

        AAPL entry $150.00 (15000¢), HOLD (weight 1.0), +10% excess vs
        flat SPY → gross 100_000¢. The us_equity cost preset is 1bp
        one-way per share; sized as a fraction of the $10k position
        notional and applied round-trip gives 133¢, so net = 99_867."""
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
        assert turnover == 133
        assert net == 100_000 - 133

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


# ── entry price, benchmark and net filled at maturity (2026-11-28) ─────────
#
# On gmk every row's entry_price_cents was NULL (the run seeds before its entry
# close exists), so the net-of-cost guard left net_pnl_cents and
# turnover_cost_cents NULL on every matured row; benchmark_return_pct was
# hard-coded NULL. Update tuple: (exit, benchmark%, excess%, gross, net, cost,
# entry, run_id, ticker, cohort, horizon).


def _spy_up_2pct(entry_date: date) -> pd.DataFrame:
    """SPY flat at $500 for 30 days, then $510 (+2%)."""
    dates = pd.date_range(entry_date, periods=120, freq="D")
    return pd.DataFrame({"date": dates, "close": [500.0] * 30 + [510.0] * 90})


def _mature_one(store: _FakeStore, entry_date: date, verdict: str, entry_cents: int | None):
    db = _FakeDB()
    db.cursor.queue_rows(
        [(99, "AAPL", COHORT_FESTINA, 30, entry_date, entry_cents, verdict, False)]
    )
    FestinaShadowPnL(db=db, store=store).mature(as_of=entry_date + timedelta(days=40))
    sql, rows = db.cursor.executed[-1]
    assert "UPDATE festina_shadow_pnl" in sql
    return sql, rows[0]


class TestEntryPriceFilledAtMaturity:
    def test_a_null_entry_price_is_filled_from_the_t_bar(self, fake_store, entry_date):
        sql, row = _mature_one(fake_store, entry_date, "HOLD", None)
        assert row[6] == 15000  # AAPL's $150.00 close on the entry bar
        # Only a NULL is filled: a price the seed stored is never overwritten.
        assert "entry_price_cents      = COALESCE(entry_price_cents, %s)" in sql

    def test_net_and_cost_are_computed_without_a_seeded_entry_price(self, fake_store, entry_date):
        _, row = _mature_one(fake_store, entry_date, "HOLD", None)
        gross, net, cost = row[3], row[4], row[5]
        assert gross == 100_000
        assert cost == 133  # 2 x (1c / 15000c) x $10k, the us_equity preset
        assert net == 100_000 - 133

    def test_a_seeded_entry_price_still_drives_the_cost(self, fake_store, entry_date):
        """A seed that found its close keeps it (and its cost)."""
        _, row = _mature_one(fake_store, entry_date, "HOLD", 5000)
        assert row[6] == 5000
        assert row[5] == 400  # 2 x (1c / 5000c) x $10k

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
            "AAPL", entry_date, 30, "TRIM", None
        )
        assert econ is not None
        assert (
            econ.benchmark_return_pct,
            econ.excess_return_pct,
            econ.hypothetical_pnl_cents,
            econ.net_pnl_cents,
            econ.turnover_cost_cents,
            econ.entry_price_cents,
        ) == tuple(row[1:7])

    def test_an_unpriceable_row_has_no_economics(self, fake_store, entry_date):
        shadow = FestinaShadowPnL(db=_FakeDB(), store=fake_store)
        assert shadow.price_row("ZZZZ", entry_date, 30, "HOLD", None) is None


class TestWeightSemantics:
    """hypothetical_pnl_cents is weight x excess x $10k, not the excess."""

    @pytest.mark.parametrize(
        ("verdict", "pnl", "cost"),
        [
            ("HOLD", 100_000, 133),
            ("WATCH", 100_000, 133),
            ("TRIM", -25_000, 33),
            ("EXIT", -100_000, 133),
            ("UNKNOWN", 0, 0),
        ],
    )
    def test_each_verdict_scales_the_same_excess(self, fake_store, entry_date, verdict, pnl, cost):
        _, row = _mature_one(fake_store, entry_date, verdict, None)
        assert row[2] == pytest.approx(10.0)  # the excess is the verdict's, unweighted
        assert row[3] == pnl
        assert row[5] == cost  # |weight| scales the cost
        assert row[4] == pnl - cost


# ── net_summary (Lever 1, piece b — gross→net attribution) ───────────────


class _FetchoneCursor(_FakeCursor):
    """Adds fetchone() — net_summary reads a single aggregate row."""

    def fetchone(self) -> tuple | None:
        return self._next_rows[0] if self._next_rows else None


class _ConnNetDB:
    """SibylDatabase stub exposing get_connection() with a single cursor."""

    def __init__(self) -> None:
        self.cursor = _FetchoneCursor()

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
    def test_computes_gross_net_and_cost_drag(self):
        db = _ConnNetDB()
        # Aggregate row: (n_net, gross_cents, net_cents, cost_cents).
        db.cursor.queue_rows([(3, 100_000, 99_700, 300)])
        out = net_summary(db=db)
        assert out["n_net"] == 3
        assert out["gross_cents"] == 100_000
        assert out["net_cents"] == 99_700
        assert out["cost_cents"] == 300
        assert out["cost_drag_pct"] == pytest.approx(0.3)
        # Filters on the composite cohort + matured.
        sql, params = db.cursor.executed[-1]
        assert "matured = TRUE" in sql
        assert params == (COHORT_FESTINA,)

    def test_zero_gross_avoids_div_by_zero(self):
        db = _ConnNetDB()
        db.cursor.queue_rows([(0, 0, 0, 0)])
        out = net_summary(db=db)
        assert out["cost_drag_pct"] == 0.0
        assert out["n_net"] == 0

    def test_fail_open_on_db_error(self):
        class _BoomDB:
            def get_connection(self):
                raise RuntimeError("relation does not exist")

        out = net_summary(db=_BoomDB())
        assert out == {
            "n_net": 0,
            "gross_cents": 0,
            "net_cents": 0,
            "cost_cents": 0,
            "cost_drag_pct": 0.0,
        }
