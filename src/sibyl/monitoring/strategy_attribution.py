"""Per-strategy realized-P&L attribution from the rec queue.

Powers:
  - the dashboard ``/api/strategies`` endpoint (item #5),
  - the weekly attribution block in the supervisor digest (item #4),
  - the kill-switch DD computation (shared data source).

Central pure function: ``compute_attribution(queue, *, bankrolls) ->
dict[strategy, StrategyPnL]``. No I/O beyond the queue read.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Iterable

from sibyl.monitoring.recommendations import RecommendationQueue, TradeRecommendation


@dataclass
class StrategyPnL:
    """Per-strategy rollup. Cents for PnL, decimal for Sharpe."""

    strategy: str
    n_filled: int = 0
    n_pending: int = 0
    n_rejected: int = 0
    total_realized_cents: int = 0
    realized_7d_cents: int = 0
    realized_30d_cents: int = 0
    realized_90d_cents: int = 0
    sharpe_7d: float = 0.0
    sharpe_30d: float = 0.0
    sharpe_90d: float = 0.0
    last_fill_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _ts(s: str) -> datetime | None:
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None


def _sharpe(pnls: list[int], bankroll_usd: float, periods_per_year: float) -> float:
    if len(pnls) < 2:
        return 0.0
    returns = [p / 100.0 / bankroll_usd for p in pnls]
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    if var <= 0:
        return 0.0
    return mean / math.sqrt(var) * math.sqrt(periods_per_year)


def compute_attribution(
    queue: RecommendationQueue | None = None,
    *,
    bankrolls: dict[str, float] | None = None,
    default_bankroll_usd: float = 100_000.0,
    now: datetime | None = None,
) -> dict[str, StrategyPnL]:
    """Build per-strategy rollups from the rec queue state.

    Args:
        queue: rec queue; defaults to the global queue.
        bankrolls: override per-strategy bankroll (denominator for Sharpe).
        default_bankroll_usd: fallback for strategies not in ``bankrolls``.
        now: clock override for deterministic tests.
    """
    q = queue or RecommendationQueue()
    now = now or datetime.now(UTC)
    bankrolls = bankrolls or {}

    # Cutoffs.
    c7 = now - timedelta(days=7)
    c30 = now - timedelta(days=30)
    c90 = now - timedelta(days=90)

    by_strategy: dict[str, dict] = {}
    for rec in q.current_state().values():
        s = rec.strategy
        if s not in by_strategy:
            by_strategy[s] = {
                "n_filled": 0, "n_pending": 0, "n_rejected": 0,
                "last_fill_at": "",
                "fills_7d": [], "fills_30d": [], "fills_90d": [],
                "total_realized_cents": 0,
            }
        bucket = by_strategy[s]
        if rec.status == "pending":
            bucket["n_pending"] += 1
        elif rec.status == "rejected":
            bucket["n_rejected"] += 1
        elif rec.status == "filled":
            bucket["n_filled"] += 1
            bucket["total_realized_cents"] += rec.realized_pnl_cents
            ts = _ts(rec.updated_at)
            if ts:
                bucket["last_fill_at"] = max(
                    bucket["last_fill_at"], rec.updated_at
                )
                if ts >= c7:
                    bucket["fills_7d"].append(rec.realized_pnl_cents)
                if ts >= c30:
                    bucket["fills_30d"].append(rec.realized_pnl_cents)
                if ts >= c90:
                    bucket["fills_90d"].append(rec.realized_pnl_cents)

    out: dict[str, StrategyPnL] = {}
    for s, b in by_strategy.items():
        bank = bankrolls.get(s, default_bankroll_usd)
        out[s] = StrategyPnL(
            strategy=s,
            n_filled=b["n_filled"],
            n_pending=b["n_pending"],
            n_rejected=b["n_rejected"],
            total_realized_cents=b["total_realized_cents"],
            realized_7d_cents=sum(b["fills_7d"]),
            realized_30d_cents=sum(b["fills_30d"]),
            realized_90d_cents=sum(b["fills_90d"]),
            # Sharpe annualized by event-per-year (7d → 52/yr approximate;
            # weekly cadence for put_write; 8h cadence for funding_harvest).
            sharpe_7d=_sharpe(b["fills_7d"], bank, 52 * 7),
            sharpe_30d=_sharpe(b["fills_30d"], bank, 52 * 30 / 7),
            sharpe_90d=_sharpe(b["fills_90d"], bank, 52),
            last_fill_at=b["last_fill_at"],
        )
    return out
