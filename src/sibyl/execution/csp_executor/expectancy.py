"""Per-trade realized-expectancy scorer for the CSP overlay.

Event-driven option strategies (CSP, condor, straddle) have LUMPY, path-dependent,
negative-skew P&L: theta-positive most of the time, then a gap-down erases weeks of
premium. A daily Probabilistic Sharpe (the continuous-strategy scorer) lies on this
distribution — it shows a beautiful number right up until the steamroller. The
expert panel (6/7) was unanimous: score event-driven options at the **trade level**,
not the day level, with regime-bucketed expectancy + a separate tail guard.

This module is the measurement half of the CSP executor: it turns the
``csp_trades.jsonl`` ledger (opens + settlements) into per-trade expectancy and a
[0,1] fitness that wires into the ADR-015 ``StrategyTournament`` (in the ``ic`` slot,
0.5 = breakeven, same convention as PSR). The tail (CVaR₅) is carried SEPARATELY as
a degeneracy guard — a premium seller can post a great profit-factor for years then
blow up, so the tail must be able to veto independently rather than be averaged into
one number (mirrors how PSR carries return-vol as its guard).

Money is integer cents.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

OPTION_MULTIPLIER = 100  # shares per US equity option contract

# Outcome labels for a settled short put held to expiry.
EXPIRED_WORTHLESS = "expired_worthless"
ASSIGNED = "assigned"
CLOSED = "closed"  # bought back before expiry (not modelled in v1 settler, but accepted)

MIN_TRADES_FOR_FITNESS = 8  # below this the expectancy estimate is noise → fitness=None


@dataclass(frozen=True)
class CSPTrade:
    """A closed CSP trade: premium collected at open + realized outcome at settle."""

    ticker: str
    festina_run_id: int
    strike_cents: int
    quantity: int
    premium_cents: int  # TOTAL premium collected = per-share bid * 100 * quantity
    outcome: str  # EXPIRED_WORTHLESS | ASSIGNED | CLOSED
    realized_pnl_cents: int  # signed; the options-leg P&L marked at settle
    occ_symbol: str = ""  # the contract, for open↔close pairing
    opened_at: str = ""
    settled_at: str = ""
    iv_rank: float | None = None  # regime tag captured at open
    dte: int | None = None
    # Config identity (forward-only — legacy ledger rows carry ""/1): which
    # CSPParams config produced this trade, so expectancy is scorable per
    # (config_id, params_version) rather than pooled across configs.
    config_id: str = ""
    params_version: int = 1


def realize_csp_outcome(
    *,
    premium_cents: int,
    strike_cents: int,
    quantity: int,
    spot_at_settle_cents: int,
) -> tuple[str, int]:
    """Paper-settle a short put held to expiry. Returns (outcome, realized_pnl_cents).

    - spot ≥ strike → expires worthless, keep the full premium → +premium.
    - spot < strike → assigned: you're put 100×qty shares at ``strike`` while the
      market is at ``spot``, an immediate intrinsic loss of
      ``(strike - spot) × 100 × qty``, net of the premium kept. The options-leg
      realized P&L is therefore ``premium - intrinsic`` (further P&L on the
      acquired stock is a separate equity position, not this trade's outcome).
    """
    if spot_at_settle_cents >= strike_cents:
        return (EXPIRED_WORTHLESS, premium_cents)
    intrinsic_cents = (strike_cents - spot_at_settle_cents) * OPTION_MULTIPLIER * quantity
    return (ASSIGNED, premium_cents - intrinsic_cents)


@dataclass(frozen=True)
class ExpectancyReport:
    n_trades: int
    win_rate: float
    avg_win_cents: float
    avg_loss_cents: float
    profit_factor: float  # gross wins / gross losses (Omega at threshold 0); inf if no losses
    expectancy_cents: float  # mean per-trade P&L
    cvar5_cents: float  # mean of the worst 5% of trades (the tail; ≤ 0 when there are losses)
    total_premium_cents: int
    total_pnl_cents: int
    return_on_premium: float  # total P&L / total premium collected


def expectancy_report(trades: Sequence[CSPTrade]) -> ExpectancyReport:
    """Pure per-trade expectancy stats over a set of closed CSP trades."""
    n = len(trades)
    if n == 0:
        return ExpectancyReport(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0.0)
    pnls = [t.realized_pnl_cents for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)  # positive magnitude
    total_pnl = sum(pnls)
    total_premium = sum(t.premium_cents for t in trades)

    # CVaR₅: mean of the worst 5% of trades (at least the single worst).
    k = max(1, math.ceil(0.05 * n))
    worst = sorted(pnls)[:k]
    cvar5 = sum(worst) / len(worst)

    return ExpectancyReport(
        n_trades=n,
        win_rate=len(wins) / n,
        avg_win_cents=(gross_win / len(wins)) if wins else 0.0,
        avg_loss_cents=(-gross_loss / len(losses)) if losses else 0.0,
        profit_factor=(gross_win / gross_loss) if gross_loss > 0 else math.inf,
        expectancy_cents=total_pnl / n,
        cvar5_cents=cvar5,
        total_premium_cents=total_premium,
        total_pnl_cents=total_pnl,
        return_on_premium=(total_pnl / total_premium) if total_premium > 0 else 0.0,
    )


def group_by_config(
    trades: Sequence[CSPTrade],
) -> dict[tuple[str, int], list[CSPTrade]]:
    """Group closed trades per (config_id, params_version) — the per-config
    measurement key. Legacy (pre-stamping) trades group under ``("", 1)``; the
    caller decides whether to score them (the series writer skips identity-less
    groups, mirroring the scoreboard's skipped_no_identity convention)."""
    groups: dict[tuple[str, int], list[CSPTrade]] = {}
    for t in trades:
        groups.setdefault((t.config_id, t.params_version), []).append(t)
    return groups


def regime_bucketed(
    trades: Sequence[CSPTrade], key: Callable[[CSPTrade], str]
) -> dict[str, ExpectancyReport]:
    """Group trades by a regime key (IV-rank quartile, event-window flag, …) and
    report expectancy per bucket. Pooling across regimes hides conditional edge —
    the panel was emphatic that premium-seller stats must be reported per regime."""
    buckets: dict[str, list[CSPTrade]] = {}
    for t in trades:
        buckets.setdefault(key(t), []).append(t)
    return {k: expectancy_report(v) for k, v in buckets.items()}


def iv_rank_quartile(t: CSPTrade) -> str:
    """Default regime key — IV-rank quartile at open (premium richness regime)."""
    if t.iv_rank is None:
        return "ivr_unknown"
    q = min(3, int(t.iv_rank // 25))  # 0–24,25–49,50–74,75–100
    return f"ivr_q{q}"


def expectancy_fitness(report: ExpectancyReport, *, n_trials: int = 1) -> float | None:
    """Map per-trade expectancy to a [0,1] tournament fitness (0.5 = breakeven).

    Base = ``profit_factor / (1 + profit_factor)`` — Omega at threshold 0, which is
    0.5 at breakeven (PF=1), → 1 as PF→∞, → 0 as PF→0. This is the higher-better
    metric the ``StrategyTournament`` reads in its ``ic`` slot, exactly like PSR.

    Deflated for selection + small samples by a best-of-``n_trials`` haircut
    ``sqrt(ln(max(n_trials,1)+1) / n_trades)`` (a config picked from many variants on
    few trades must clear a higher bar). Returns ``None`` below
    ``MIN_TRADES_FOR_FITNESS`` — the estimate is noise.

    The TAIL is NOT folded in here: ``cvar5_cents`` is the separate degeneracy guard
    (a high-PF book with a catastrophic tail must be vetoed independently, not
    averaged into a single rosy number).
    """
    if report.n_trades < MIN_TRADES_FOR_FITNESS:
        return None
    pf = report.profit_factor
    base = 1.0 if math.isinf(pf) else pf / (1.0 + pf)
    haircut = math.sqrt(math.log(max(n_trials, 1) + 1) / report.n_trades)
    return max(0.0, min(1.0, base - haircut))
