"""Tests for the per-trade CSP expectancy scorer."""

from __future__ import annotations

import math

from sibyl.execution.csp_executor.expectancy import (
    ASSIGNED,
    EXPIRED_WORTHLESS,
    CSPTrade,
    expectancy_fitness,
    expectancy_report,
    iv_rank_quartile,
    realize_csp_outcome,
    regime_bucketed,
)


def test_realize_expired_worthless_keeps_premium():
    outcome, pnl = realize_csp_outcome(
        premium_cents=12000, strike_cents=9200, quantity=1, spot_at_settle_cents=9500
    )
    assert outcome == EXPIRED_WORTHLESS
    assert pnl == 12000  # full premium kept (spot above strike)


def test_realize_assigned_nets_premium_minus_intrinsic():
    # spot 9000 < strike 9200 → intrinsic = (9200-9000)*100*1 = 20000; premium 12000
    outcome, pnl = realize_csp_outcome(
        premium_cents=12000, strike_cents=9200, quantity=1, spot_at_settle_cents=9000
    )
    assert outcome == ASSIGNED
    assert pnl == 12000 - 20000  # -8000


def test_realize_assignment_scales_with_quantity():
    _, pnl = realize_csp_outcome(
        premium_cents=24000, strike_cents=9200, quantity=2, spot_at_settle_cents=9100
    )
    # intrinsic = (9200-9100)*100*2 = 20000; pnl = 24000 - 20000
    assert pnl == 4000


def _trade(pnl, premium=12000, iv_rank=60.0):
    return CSPTrade(
        ticker="AAPL",
        festina_run_id=90,
        strike_cents=9200,
        quantity=1,
        premium_cents=premium,
        outcome=EXPIRED_WORTHLESS if pnl > 0 else ASSIGNED,
        realized_pnl_cents=pnl,
        iv_rank=iv_rank,
    )


def test_expectancy_report_basic_stats():
    # 8 wins of +120, 2 losses of -800
    trades = [_trade(120) for _ in range(8)] + [_trade(-800) for _ in range(2)]
    r = expectancy_report(trades)
    assert r.n_trades == 10
    assert r.win_rate == 0.8
    assert r.avg_win_cents == 120
    assert r.avg_loss_cents == -800
    # PF = gross_win(960) / gross_loss(1600)
    assert math.isclose(r.profit_factor, 960 / 1600)
    assert r.expectancy_cents == (8 * 120 - 2 * 800) / 10  # -64
    # CVaR5: worst 5% of 10 = worst 1 = -800
    assert r.cvar5_cents == -800


def test_profit_factor_infinite_when_no_losses():
    r = expectancy_report([_trade(120) for _ in range(10)])
    assert math.isinf(r.profit_factor)
    assert r.cvar5_cents == 120  # even the "worst" is a win


def test_regime_bucketed_splits_by_iv_rank_quartile():
    trades = [_trade(120, iv_rank=80.0), _trade(120, iv_rank=30.0), _trade(-500, iv_rank=80.0)]
    buckets = regime_bucketed(trades, iv_rank_quartile)
    assert set(buckets) == {"ivr_q3", "ivr_q1"}
    assert buckets["ivr_q3"].n_trades == 2
    assert buckets["ivr_q1"].n_trades == 1


def test_fitness_breakeven_is_half():
    # PF = 1 exactly: 10 wins of +100, 10 losses of -100
    trades = [_trade(100) for _ in range(10)] + [_trade(-100) for _ in range(10)]
    r = expectancy_report(trades)
    assert math.isclose(r.profit_factor, 1.0)
    f = expectancy_fitness(r, n_trials=1)
    assert f is not None
    # base 0.5 minus a small sample haircut
    assert 0.3 < f < 0.5


def test_fitness_rewards_positive_expectancy():
    winners = [_trade(200) for _ in range(18)] + [_trade(-100) for _ in range(2)]
    f = expectancy_fitness(expectancy_report(winners), n_trials=1)
    assert f is not None and f > 0.6


def test_fitness_none_below_min_trades():
    assert expectancy_fitness(expectancy_report([_trade(120) for _ in range(5)])) is None


def test_fitness_n_trials_penalty_lowers_score():
    trades = [_trade(200) for _ in range(18)] + [_trade(-100) for _ in range(2)]
    r = expectancy_report(trades)
    f1 = expectancy_fitness(r, n_trials=1)
    f50 = expectancy_fitness(r, n_trials=50)
    assert f1 is not None and f50 is not None
    assert f50 < f1  # selecting from 50 variants must clear a higher bar
