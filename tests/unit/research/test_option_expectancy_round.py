"""Wiring test: CSP per-trade expectancy → StrategyTournament RoundResult."""

from __future__ import annotations

from sibyl.execution.csp_executor.expectancy import (
    ASSIGNED,
    EXPIRED_WORTHLESS,
    CSPTrade,
    expectancy_report,
)
from sibyl.research.strategy_tournament import score_round_for_option_expectancy


def _trade(pnl):
    return CSPTrade(
        ticker="AAPL",
        festina_run_id=90,
        strike_cents=9200,
        quantity=1,
        premium_cents=12000,
        outcome=EXPIRED_WORTHLESS if pnl > 0 else ASSIGNED,
        realized_pnl_cents=pnl,
        iv_rank=60.0,
    )


def test_round_result_carries_fitness_in_ic_and_tail_in_pred_std():
    # 18 wins +200, 2 losses -100 → positive expectancy
    trades = [_trade(200) for _ in range(18)] + [_trade(-100) for _ in range(2)]
    report = expectancy_report(trades)
    rr = score_round_for_option_expectancy(
        challenger_name="csp_default", as_of="2026-06-29", report=report, n_trials=1
    )
    assert rr.ic is not None and 0.5 < rr.ic <= 1.0  # net-positive → above coin-flip
    assert rr.n_observations == 20
    assert rr.pred_std == abs(report.cvar5_cents)  # tail is the degeneracy guard
    assert "per-trade expectancy" in rr.notes


def test_round_result_ic_none_below_min_trades():
    report = expectancy_report([_trade(120) for _ in range(5)])
    rr = score_round_for_option_expectancy(
        challenger_name="csp_default", as_of="2026-06-29", report=report
    )
    assert rr.ic is None  # too few trades → not promotable, not theater


def test_losing_book_scores_below_coin_flip():
    trades = [_trade(100) for _ in range(10)] + [_trade(-900) for _ in range(10)]
    rr = score_round_for_option_expectancy(
        challenger_name="csp_bad", as_of="2026-06-29", report=expectancy_report(trades)
    )
    assert rr.ic is not None and rr.ic < 0.5
