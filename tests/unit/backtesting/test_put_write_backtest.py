"""Tests for the put-write historical backtest (Track B)."""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.backtesting.put_write_backtest import (
    BacktestConfig,
    BacktestResult,
    _norm_cdf,
    _norm_ppf,
    bs_put_price,
    simulate,
    strike_for_target_put_delta,
    third_friday_next_month,
)

# ── Mathematical correctness ─────────────────────────────────────────


class TestNormal:
    def test_cdf_at_zero(self):
        assert _norm_cdf(0.0) == pytest.approx(0.5)

    def test_ppf_inverse(self):
        # Round-trip: ppf(cdf(x)) ≈ x for a few probe points.
        for x in [-2.0, -0.5, 0.0, 1.0, 2.33]:
            p = _norm_cdf(x)
            assert _norm_ppf(p) == pytest.approx(x, abs=1e-3)

    def test_ppf_90_percent(self):
        # Φ⁻¹(0.90) ≈ 1.2816
        assert _norm_ppf(0.9) == pytest.approx(1.2816, abs=1e-3)


class TestBlackScholes:
    def test_put_price_positive(self):
        p = bs_put_price(S=100, K=100, T=0.25, r=0.05, sigma=0.20)
        assert p > 0

    def test_deep_itm_put_near_intrinsic(self):
        # Very deep ITM: S=80, K=100, negligible time → price ≈ 20.
        p = bs_put_price(S=80, K=100, T=0.001, r=0.0, sigma=0.01)
        assert p == pytest.approx(20.0, abs=0.1)

    def test_oom_put_small_premium(self):
        # Far OTM: S=100, K=70, short time → tiny premium.
        p = bs_put_price(S=100, K=70, T=0.1, r=0.05, sigma=0.20)
        assert 0 < p < 1.0

    def test_zero_vol_oom_is_zero(self):
        # σ=0, OTM → intrinsic (negative → clamped to 0).
        p = bs_put_price(S=100, K=90, T=0.1, r=0.0, sigma=0.0)
        assert p == pytest.approx(10.0, abs=1e-6) or p == 0.0


class TestStrikeSolver:
    def test_10_delta_strike_is_below_spot(self):
        K = strike_for_target_put_delta(
            S=500, T=30 / 365, r=0.04, sigma=0.18, target_abs_delta=0.10
        )
        # A 10-delta put on SPY should be ~5-8% below spot for 30d / 18% IV.
        assert K < 500
        assert K > 440  # not unreasonably far

    def test_higher_iv_moves_strike_further_below(self):
        K_low = strike_for_target_put_delta(
            S=500, T=30 / 365, r=0.04, sigma=0.12, target_abs_delta=0.10
        )
        K_high = strike_for_target_put_delta(
            S=500, T=30 / 365, r=0.04, sigma=0.30, target_abs_delta=0.10
        )
        assert K_high < K_low

    def test_returns_spot_on_zero_vol(self):
        K = strike_for_target_put_delta(S=500, T=30 / 365, r=0.0, sigma=0.0, target_abs_delta=0.10)
        assert K == 500


# ── Calendar ─────────────────────────────────────────────────────────


class TestThirdFriday:
    def test_typical_case(self):
        # 2026-04-27 (Mon) → 3rd Friday of May = 2026-05-15
        assert third_friday_next_month(date(2026, 4, 27)) == date(2026, 5, 15)

    def test_december_rollover(self):
        # 2026-12-15 → 3rd Friday of Jan 2027 = 2027-01-15
        assert third_friday_next_month(date(2026, 12, 15)) == date(2027, 1, 15)

    def test_when_first_of_month_is_friday(self):
        # 2027-01-01 is a Friday. 3rd Friday = 2027-01-15.
        assert third_friday_next_month(date(2026, 12, 20)) == date(2027, 1, 15)


# ── Simulation end-to-end ────────────────────────────────────────────


def _synthetic_history(
    start: date,
    n_days: int,
    *,
    trend: float = 0.0,
    vol: float = 0.15,
    vix_level: float = 18.0,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Generate a synthetic daily history for deterministic tests."""
    rng = np.random.default_rng(42)
    rets = rng.normal(trend / 252, vol / math.sqrt(252), n_days)
    closes = 500.0 * np.exp(np.cumsum(rets))
    dates = [start + timedelta(days=i) for i in range(n_days)]
    prices = pd.DataFrame({"date": dates, "close": closes})
    vix = pd.DataFrame({"date": dates, "close": [vix_level] * n_days})
    return prices, vix


class TestSimulateE2E:
    def test_synthetic_drifting_market_net_positive(self):
        # Gentle upward drift: most puts expire worthless → positive PnL.
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=365 * 2,
            trend=0.08,
            vol=0.15,
            vix_level=16.0,
        )
        result = simulate(prices, vix, config=BacktestConfig())
        # ~monthly cadence, NOT weekly. This asserted `> 50` (every Monday)
        # when the engine sized each Monday against the full bankroll with no
        # memory of open trades — weekly stacking was only affordable with
        # capital that did not exist (panel audit 2026-08-19). Under honest
        # aggregate reservation the first Monday of a cycle consumes ~the
        # whole 70% budget until its expiry settles: ~1 trade per expiry
        # cycle, ~24 over two years.
        assert 18 <= result.n_trades <= 30
        assert result.total_pnl > 0
        # Hit rate on 10-delta puts in a calm drifting market should be very high.
        assert result.hit_rate > 0.85

    def test_synthetic_crash_period_has_losses(self):
        # Downward trend: many puts end ITM → losses despite premium collection.
        prices, vix = _synthetic_history(
            start=date(2023, 1, 1),
            n_days=365,
            trend=-0.20,
            vol=0.25,
            vix_level=22.0,
        )
        result = simulate(prices, vix, config=BacktestConfig())
        assert result.n_trades > 10
        # Assignment rate materially higher than normal.
        assert result.assignment_rate > 0.10

    def test_vix_gate_blocks_high_vix(self):
        # Synthetic high-VIX regime: gate should block every entry.
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=180,
            vix_level=40.0,
        )
        result = simulate(prices, vix, config=BacktestConfig(vix_max=30.0))
        assert result.n_trades == 0

    def test_monday_only_entry(self):
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=30,
            vix_level=16.0,
        )
        result = simulate(prices, vix, config=BacktestConfig())
        assert all(t.entry_date.weekday() == 0 for t in result.trades)

    def test_iv_override_from_prices_df(self):
        """If prices has iv_30d, it overrides VIX as the sigma input."""
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=30,
            vix_level=16.0,
        )
        prices["iv_30d"] = 0.10  # 10% — very low IV pinned
        # VIX stays at 16% so base IV would be 0.16; our override is 0.10.
        result = simulate(prices, vix, config=BacktestConfig())
        if result.trades:
            t = result.trades[0]
            assert t.iv_at_entry == pytest.approx(0.10)


class TestBacktestResultMetrics:
    def test_empty_result_metrics_zero(self):
        r = BacktestResult()
        assert r.n_trades == 0
        assert r.hit_rate == 0.0
        assert r.total_pnl == 0.0
        assert r.max_drawdown_pct() == 0.0
        assert r.annualized_sharpe() == 0.0

    def test_summary_has_all_keys(self):
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=180,
            vix_level=16.0,
            trend=0.05,
        )
        r = simulate(prices, vix, config=BacktestConfig())
        s = r.summary()
        for key in [
            "n_trades",
            "hit_rate",
            "assignment_rate",
            "total_pnl_usd",
            "sharpe_annualized",
            "max_drawdown_pct",
            "avg_pnl_per_trade",
        ]:
            assert key in s

    def test_weekly_pnl_series_indexed_by_expiry(self):
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=120,
            vix_level=16.0,
        )
        r = simulate(prices, vix)
        s = r.weekly_pnl_series()
        if len(s) > 0:
            assert isinstance(s.index, pd.DatetimeIndex)
            assert len(s) == r.n_trades


# ── Capital honesty (panel review of Wave-3b Decision 2, 2026-08-19) ─────────
#
# The engine had THREE forms of lookahead, found by panel audit (OpenAI leg)
# and confirmed against source; the third was found reading the fix in:
#
#   1. `bankroll += realized` ran inside the ENTRY iteration — the future
#      expiry P&L of a trade opened today compounded into the sizing of next
#      Monday's trade, ~40 days before that P&L existed;
#   2. every Monday reserved up to max_bankroll_pct of bankroll with NO
#      accounting for the collateral of still-open overlapping trades — the
#      aggregate committed capital could reach several times the bankroll;
#   3. `recent_pnl_events` was appended (expiry_date, pnl) at ENTRY time and
#      the DD-kill window keeps future-dated events, so the drawdown gate on
#      date d could see a crash that had not happened yet.
#
# All 587 rows of the benchmark this engine feeds rode a capital path that
# could not have existed. These tests pin the honest semantics; the series
# produced by the repaired engine is REGISTERED UNDER A NEW NAME, because a
# yardstick whose history silently changes identity is not a yardstick.


def _crash_history(
    *,
    start: date,
    n_days: int,
    crash_on: date,
    pre: float = 500.0,
    post: float = 100.0,
    vix_level: float = 16.0,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Flat at ``pre`` until the day before ``crash_on``, flat at ``post`` after."""
    dates = [start + timedelta(days=i) for i in range(n_days)]
    closes = [pre if d < crash_on else post for d in dates]
    prices = pd.DataFrame({"date": dates, "close": closes})
    vix = pd.DataFrame({"date": dates, "close": [vix_level] * n_days})
    return prices, vix


def _open_collateral_violations(result: BacktestResult, cfg: BacktestConfig) -> list[str]:
    """Replay the trade list date-by-date; report every date where the sum of
    OPEN collateral exceeded the cap on capital that had actually SETTLED."""
    mult = cfg.contract_multiplier
    events = [(t.expiry_date, t.realized_pnl) for t in result.trades]
    violations: list[str] = []
    for d in sorted({t.entry_date for t in result.trades}):
        settled = sum(p for ed, p in events if ed < d)
        bankroll_d = cfg.bankroll_usd + settled
        open_collateral = sum(
            t.strike * mult * t.n_contracts
            for t in result.trades
            if t.entry_date <= d < t.expiry_date
        )
        cap = bankroll_d * cfg.max_bankroll_pct
        if open_collateral > cap + 1e-6:
            violations.append(
                f"{d}: open collateral {open_collateral:,.0f} > cap {cap:,.0f} "
                f"({cfg.max_bankroll_pct:.0%} of settled bankroll {bankroll_d:,.0f})"
            )
    return violations


class TestCapitalHonesty:
    def test_aggregate_open_collateral_never_exceeds_the_cap(self):
        """Defects 1+2 jointly, as an invariant over the OBSERVABLE trade list:
        on every entry date, the collateral of all open trades fits inside
        max_bankroll_pct of the capital that had actually settled by that date.
        The old engine stacked weekly 70% cohorts and sized them with future
        P&L; on a two-year drifting history it violates this on most dates."""
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1), n_days=365 * 2, trend=0.08, vol=0.15, vix_level=16.0
        )
        result = simulate(prices, vix, config=BacktestConfig())
        violations = _open_collateral_violations(result, BacktestConfig())
        assert not violations, "committed capital that never existed:\n" + "\n".join(violations[:8])

    def test_the_dd_gate_cannot_see_a_crash_that_has_not_happened(self):
        """Defect 3 isolated. Entry Mon 2024-01-01 (spot 500, ~10-delta strike
        ~466, expiry Fri 2024-02-16). The market crashes to 100 BEFORE the
        second Monday. That trade's eventual loss (~$36k on a $100k bankroll,
        ~37% DD) was appended to the DD window AT ENTRY, dated at expiry — so
        on Jan 8 the old gate read a Feb 16 loss and refused to trade. Nothing
        observable on Jan 8 justifies that refusal: the position is open, the
        loss does not exist yet.

        At spot 100 a second entry (~$9.3k collateral) fits the remaining
        headroom, so the honest engine trades on Jan 8; only the DD lookahead
        (or reading this trade's own future) can block it."""
        prices, vix = _crash_history(start=date(2024, 1, 1), n_days=120, crash_on=date(2024, 1, 6))
        result = simulate(prices, vix, config=BacktestConfig())
        jan8 = [t for t in result.trades if t.entry_date == date(2024, 1, 8)]
        assert jan8, (
            "no trade on 2024-01-08: the DD gate refused based on a loss dated "
            "2024-02-16 — knowledge of the future changed a present decision"
        )

    def test_the_dd_gate_DOES_trip_after_the_loss_actually_settles(self):
        """The control for the test above: once Feb 16 passes and the ~37% loss
        is real, the 12%/90d gate must refuse the next Monday. Removing the
        lookahead must not remove the kill."""
        prices, vix = _crash_history(start=date(2024, 1, 1), n_days=120, crash_on=date(2024, 1, 6))
        result = simulate(prices, vix, config=BacktestConfig())
        post_settle = [
            t for t in result.trades if date(2024, 2, 19) <= t.entry_date <= date(2024, 3, 31)
        ]
        assert post_settle == [], f"the DD kill did not fire on the SETTLED loss: {post_settle}"

    def test_a_single_settled_trade_prices_exactly_as_before(self):
        """Parity control: with one non-overlapping trade the repaired engine
        must reproduce the analytic values — same strike selection, same
        net-premium arithmetic, realized == full premium when OTM."""
        prices, vix = _crash_history(
            start=date(2024, 1, 1), n_days=75, crash_on=date(2099, 1, 1)
        )  # never crashes: flat 500 throughout
        cfg = BacktestConfig(dd_reset_days=0)
        result = simulate(prices, vix, config=cfg)
        first = result.trades[0]
        assert first.entry_date == date(2024, 1, 1)
        expiry = third_friday_next_month(date(2024, 1, 1))
        assert first.expiry_date == expiry
        T = (expiry - date(2024, 1, 1)).days / 365.0
        strike = strike_for_target_put_delta(500.0, T, cfg.risk_free_rate, 0.16, 0.10)
        assert first.strike == pytest.approx(strike)
        prem_net = (
            bs_put_price(500.0, strike, T, cfg.risk_free_rate, 0.16) * (1 - cfg.slippage_pct)
            - cfg.commission_per_contract / cfg.contract_multiplier
        )
        n = int((cfg.bankroll_usd * cfg.max_bankroll_pct) // (strike * cfg.contract_multiplier))
        assert first.n_contracts == n
        assert first.realized_pnl == pytest.approx(prem_net * cfg.contract_multiplier * n)
        assert not first.assigned

    def test_dd_events_are_dated_when_the_pnl_became_KNOWN(self):
        """Panel round 2 (5 of 7 legs): events were stamped with the NOMINAL
        expiry even when settlement landed on a later bar, so a weekend-gap
        loss entered the DD window already aged and fell out early — and the
        code's comment claimed settle-dating it did not do. Events are dated
        at the settlement BAR: the day the number became knowable.

        Construction: crash loss expires Sat 2024-02-17, settles Mon 02-19.
        Probe Monday is 02-26 with dd_reset_days=8 (cutoff 02-18): dated at
        settlement (02-19) the loss is IN the window and the gate must refuse;
        dated at nominal expiry (02-17) it has already aged out and the gate
        would wrongly re-arm."""
        days = [date(2024, 1, 1) + timedelta(days=i) for i in range(90)]
        # Remove Sat 02-17 and Sun 02-18 so settlement lands Mon 02-19.
        days = [d for d in days if d not in (date(2024, 2, 17), date(2024, 2, 18))]
        closes = [500.0 if d < date(2024, 2, 10) else 100.0 for d in days]
        prices = pd.DataFrame({"date": days, "close": closes})
        vix = pd.DataFrame({"date": days, "close": [16.0] * len(days)})

        # Force the expiry onto Sat 02-17 by entering Mon 2024-01-15
        # (third_friday_next_month(2024-01-15) = 2024-02-16, a Friday — so
        # drop 02-16 too, pushing settlement past the weekend to 02-19).
        days2 = [d for d in days if d != date(2024, 2, 16)]
        closes2 = [500.0 if d < date(2024, 2, 10) else 100.0 for d in days2]
        prices = pd.DataFrame({"date": days2, "close": closes2})
        vix = pd.DataFrame({"date": days2, "close": [16.0] * len(days2)})

        cfg = BacktestConfig(dd_reset_days=8)
        result = simulate(prices, vix, config=cfg)
        crash_losses = [t for t in result.trades if t.realized_pnl < 0]
        assert crash_losses, "the crash loss must settle"
        feb26 = [t for t in result.trades if t.entry_date == date(2024, 2, 26)]
        assert feb26 == [], (
            "2024-02-26 traded: the settled loss (known 02-19, 7 days prior, "
            "inside the 8-day window) was dated at nominal expiry 02-16/17 and "
            "aged out of the DD window early"
        )

    def test_a_settlement_gap_beyond_the_bound_REFUSES_loudly(self):
        """Panel round 2 (OpenAI HIGH): the old engine's 10-day settlement scan
        bounded how stale a settlement price could be; the rewrite silently
        settled at ANY later bar. A vendor hole would quietly mark an expired
        option weeks late in a frozen comparator. Restored as a REFUSAL —
        loud, never a quiet stale mark."""
        days = [date(2024, 1, 1) + timedelta(days=i) for i in range(46)]
        # Hole: 12 days of missing bars starting the day before expiry (Feb 16).
        days = [d for d in days if not (date(2024, 2, 15) <= d <= date(2024, 2, 27))]
        more = [date(2024, 2, 28) + timedelta(days=i) for i in range(20)]
        all_days = days + more
        prices = pd.DataFrame({"date": all_days, "close": [500.0] * len(all_days)})
        vix = pd.DataFrame({"date": all_days, "close": [16.0] * len(all_days)})
        with pytest.raises(ValueError, match="settlement"):
            simulate(prices, vix, config=BacktestConfig())

    def test_dropped_unsettled_trades_are_COUNTED(self):
        """No silent caps: the tail entries the data cannot settle are dropped
        from `trades`, and the drop is REPORTED (panel: silent truncation reads
        as coverage)."""
        prices, vix = _crash_history(start=date(2024, 1, 1), n_days=20, crash_on=date(2099, 1, 1))
        result = simulate(prices, vix, config=BacktestConfig())
        assert result.trades == []
        assert result.dropped_unsettled >= 1

    def test_an_unsettled_open_trade_is_not_in_the_result(self):
        """A trade whose expiry lies beyond the data must not appear: the
        realized-step NAV series can only step on settlements, and an
        unsettled trade has nothing honest to contribute."""
        prices, vix = _crash_history(
            start=date(2024, 1, 1), n_days=20, crash_on=date(2099, 1, 1)
        )  # entries possible, but the Feb 16 expiry is beyond the 20-day data
        result = simulate(prices, vix, config=BacktestConfig())
        assert result.trades == []
