"""Leader quality scoring for copy trading.

Tracks leader trade records, computes rolling performance metrics,
domain affinity scores, and a composite quality score used to scale
Kelly fractions in the copy trade executor.

Persistence: Parquet file at data/leader_trades.parquet.
Loaded on startup, appended incrementally.

Composite scoring formula:
    composite = 0.35 * win_rate_30d
              + 0.25 * norm_sharpe_30d
              + 0.20 * (1 - max_drawdown_30d_pct)
              + 0.20 * domain_affinity
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class LeaderTradeRecord:
    """A single tracked leader trade."""

    wallet: str
    trade_id: str
    token_id: str
    domain: str
    side: str
    entry_price_cents: int
    entry_time: datetime
    outcome: bool | None = None
    pnl_cents: int | None = None


@dataclass
class LeaderQualityScore:
    """Computed quality metrics for a leader wallet."""

    wallet: str
    composite_score: float  # 0-1, used for Kelly multiplier
    win_rate_30d: float
    win_rate_90d: float
    sharpe_30d: float
    max_drawdown_30d_pct: float
    domain_scores: dict[str, float] = field(default_factory=dict)
    alpha_decay_slope: float = 0.0  # negative = eroding
    n_trades_30d: int = 0
    last_updated: datetime = field(default_factory=lambda: datetime.now(UTC))


class LeaderScorer:
    """Score leader wallets based on rolling trade performance.

    Maintains a list of LeaderTradeRecords and computes quality
    scores on demand. Persists to parquet for cross-session continuity.
    """

    def __init__(
        self,
        data_path: Path | None = None,
        decay_halflife_days: float = 14.0,
        decay_penalty: float = 0.2,
        short_term_window: int = 5,
        short_term_penalty: float = 0.5,
    ) -> None:
        self._data_path = data_path or Path("data/leader_trades.parquet")
        self._records: list[LeaderTradeRecord] = []
        self._scores: dict[str, LeaderQualityScore] = {}
        self._decay_halflife_days = decay_halflife_days
        self._decay_penalty = decay_penalty
        self._short_term_window = short_term_window
        self._short_term_penalty = short_term_penalty
        # Recent settlement outcomes for real-time decay tracking
        self._recent_outcomes: dict[str, list[tuple[datetime, bool]]] = {}
        self._load()

    def _load(self) -> None:
        """Load trade records from parquet if it exists."""
        if not self._data_path.exists():
            return
        try:
            import pyarrow.parquet as pq

            table = pq.read_table(self._data_path)
            df = table.to_pandas()
            for _, row in df.iterrows():
                entry_time = row["entry_time"]
                if hasattr(entry_time, "to_pydatetime"):
                    entry_time = entry_time.to_pydatetime()
                if entry_time.tzinfo is None:
                    entry_time = entry_time.replace(tzinfo=UTC)
                outcome = row.get("outcome")
                if isinstance(outcome, float) and math.isnan(outcome):
                    outcome = None
                pnl = row.get("pnl_cents")
                if isinstance(pnl, float) and math.isnan(pnl):
                    pnl = None
                else:
                    pnl = int(pnl) if pnl is not None else None
                self._records.append(
                    LeaderTradeRecord(
                        wallet=str(row["wallet"]),
                        trade_id=str(row["trade_id"]),
                        token_id=str(row["token_id"]),
                        domain=str(row.get("domain", "general")),
                        side=str(row["side"]),
                        entry_price_cents=int(row["entry_price_cents"]),
                        entry_time=entry_time,
                        outcome=bool(outcome) if outcome is not None else None,
                        pnl_cents=pnl,
                    )
                )
            logger.info(
                "Loaded %d leader trade records from %s",
                len(self._records),
                self._data_path,
            )
        except Exception as e:
            logger.warning("Failed to load leader trades: %s", e)

    def save(self) -> None:
        """Persist trade records to parquet."""
        if not self._records:
            return
        try:
            import pandas as pd
            import pyarrow as pa
            import pyarrow.parquet as pq

            rows: list[dict[str, Any]] = []
            for r in self._records:
                rows.append(
                    {
                        "wallet": r.wallet,
                        "trade_id": r.trade_id,
                        "token_id": r.token_id,
                        "domain": r.domain,
                        "side": r.side,
                        "entry_price_cents": r.entry_price_cents,
                        "entry_time": r.entry_time,
                        "outcome": r.outcome,
                        "pnl_cents": r.pnl_cents,
                    }
                )
            df = pd.DataFrame(rows)
            self._data_path.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.Table.from_pandas(df), self._data_path)
            logger.debug("Saved %d leader trade records", len(self._records))
        except Exception as e:
            logger.warning("Failed to save leader trades: %s", e)

    def record_trade(self, record: LeaderTradeRecord) -> None:
        """Record a new leader trade. Invalidates cached score."""
        self._records.append(record)
        self._scores.pop(record.wallet, None)

    def update_from_settlement(self, token_id: str, outcome: bool) -> int:
        """Update all trades matching token_id with settlement outcome.

        Computes realized PnL for each matching trade.
        Returns number of records updated.
        """
        updated = 0
        for record in self._records:
            if record.token_id == token_id and record.outcome is None:
                record.outcome = outcome
                # PnL: if outcome matches side, profit = 100 - entry_price
                # else loss = -entry_price
                if record.side == "BUY":
                    record.pnl_cents = (
                        (100 - record.entry_price_cents) if outcome else -record.entry_price_cents
                    )
                else:
                    record.pnl_cents = (
                        record.entry_price_cents
                        if not outcome
                        else -(100 - record.entry_price_cents)
                    )
                updated += 1
                self._scores.pop(record.wallet, None)
                # Track outcome for real-time decay analysis
                win = (record.pnl_cents or 0) > 0
                self._recent_outcomes.setdefault(record.wallet, []).append((record.entry_time, win))
        return updated

    def _wallet_records(self, wallet: str, days: int | None = None) -> list[LeaderTradeRecord]:
        """Get records for a wallet, optionally filtered to last N days."""
        cutoff = datetime.now(UTC) - timedelta(days=days) if days else None
        return [
            r
            for r in self._records
            if r.wallet == wallet and (cutoff is None or r.entry_time >= cutoff)
        ]

    def _compute_win_rate(self, records: list[LeaderTradeRecord]) -> float:
        """Win rate among settled trades.

        Returns 0.5 (uninformative prior) when no trades have settled.
        This avoids penalizing new leaders with zero history while also
        not inflating their score.  The prior is quickly dominated once
        even a few settlements arrive.
        """
        settled = [r for r in records if r.outcome is not None]
        if not settled:
            return 0.5  # Uninformative prior for unsettled leaders
        wins = sum(1 for r in settled if (r.pnl_cents or 0) > 0)
        return wins / len(settled)

    def _compute_sharpe(self, records: list[LeaderTradeRecord]) -> float:
        """Sharpe ratio from settled PnL. Returns 0 if insufficient data."""
        pnls = [float(r.pnl_cents) for r in records if r.pnl_cents is not None]
        if len(pnls) < 3:
            return 0.0
        import numpy as np

        arr = np.array(pnls, dtype=np.float64)
        mean = float(np.mean(arr))
        std = float(np.std(arr, ddof=1))
        if std < 1e-9:
            return 0.0
        return mean / std

    def _compute_max_drawdown(self, records: list[LeaderTradeRecord]) -> float:
        """Max drawdown as fraction of peak equity from settled PnL."""
        pnls = [float(r.pnl_cents) for r in records if r.pnl_cents is not None]
        if not pnls:
            return 0.0
        equity = 0.0
        peak = 0.0
        max_dd = 0.0
        for pnl in pnls:
            equity += pnl
            if equity > peak:
                peak = equity
            if peak > 0:
                dd = (peak - equity) / peak
                if dd > max_dd:
                    max_dd = dd
        return max_dd

    def _compute_alpha_decay(self, records: list[LeaderTradeRecord]) -> float:
        """Linear regression slope of win rate over time. Negative = decaying."""
        settled = [r for r in records if r.outcome is not None]
        if len(settled) < 5:
            return 0.0

        # Split into 3 equal time buckets, compute win rate in each
        sorted_records = sorted(settled, key=lambda r: r.entry_time)
        n = len(sorted_records)
        third = n // 3
        if third < 1:
            return 0.0

        buckets = [
            sorted_records[:third],
            sorted_records[third : 2 * third],
            sorted_records[2 * third :],
        ]
        rates = [self._compute_win_rate(b) for b in buckets]

        # Simple slope: (last - first) / 2
        return (rates[-1] - rates[0]) / 2.0

    def _recency_weighted_win_rate(self, wallet: str) -> float | None:
        """Exponentially-weighted win rate using recent settlement outcomes.

        Returns None if insufficient data (<5 outcomes).
        Halflife is decay_halflife_days (default 14d).
        """
        outcomes = self._recent_outcomes.get(wallet, [])
        if len(outcomes) < 5:
            return None

        now = datetime.now(UTC)
        halflife_s = self._decay_halflife_days * 86400.0
        ln2 = 0.6931471805599453

        weighted_wins = 0.0
        total_weight = 0.0
        for entry_time, win in outcomes:
            age_s = (now - entry_time).total_seconds()
            weight = math.exp(-ln2 * age_s / halflife_s) if halflife_s > 0 else 1.0
            total_weight += weight
            if win:
                weighted_wins += weight

        if total_weight < 1e-9:
            return None
        return weighted_wins / total_weight

    def _short_term_win_rate(self, wallet: str) -> float | None:
        """Win rate over the last N settlements for a wallet.

        Returns None if fewer than short_term_window outcomes recorded.
        Uses _recent_outcomes (populated by update_from_settlement).
        """
        outcomes = self._recent_outcomes.get(wallet, [])
        if len(outcomes) < self._short_term_window:
            return None
        recent = outcomes[-self._short_term_window :]
        wins = sum(1 for _, win in recent if win)
        return wins / len(recent)

    def score(self, wallet: str) -> LeaderQualityScore:
        """Compute or return cached quality score for a wallet."""
        if wallet in self._scores:
            return self._scores[wallet]

        records_30d = self._wallet_records(wallet, days=30)
        records_90d = self._wallet_records(wallet, days=90)
        all_records = self._wallet_records(wallet)

        win_rate_30d = self._compute_win_rate(records_30d)
        win_rate_90d = self._compute_win_rate(records_90d)
        sharpe_30d = self._compute_sharpe(records_30d)
        max_dd_30d = self._compute_max_drawdown(records_30d)
        alpha_decay = self._compute_alpha_decay(all_records)

        # Domain scores: win rate per domain
        domain_groups: dict[str, list[LeaderTradeRecord]] = {}
        for r in records_90d:
            domain_groups.setdefault(r.domain, []).append(r)
        domain_scores = {d: self._compute_win_rate(recs) for d, recs in domain_groups.items()}

        # Normalize Sharpe to 0-1 range (clip at [-2, 2] then scale)
        norm_sharpe = max(0.0, min(1.0, (sharpe_30d + 2.0) / 4.0))

        # Composite score
        composite = (
            0.35 * win_rate_30d
            + 0.25 * norm_sharpe
            + 0.20 * (1.0 - max_dd_30d)
            + 0.20 * max(domain_scores.values(), default=0.5)
        )
        composite = max(0.0, min(1.0, composite))

        # Recency-weighted decay penalty: if recent performance is
        # significantly worse than flat 30d, reduce composite score
        recency_wr = self._recency_weighted_win_rate(wallet)
        if recency_wr is not None and win_rate_30d > 0:
            decay_gap = win_rate_30d - recency_wr
            if decay_gap > 0.10:  # >10pp drop
                composite *= 1.0 - self._decay_penalty
                logger.debug(
                    "Decay penalty for %s: flat=%.2f, recency=%.2f, gap=%.2f",
                    wallet[:10],
                    win_rate_30d,
                    recency_wr,
                    decay_gap,
                )

        # [Phase 3 GAP 5] Short-term drift penalty: if last N trades have
        # very low win rate, apply immediate penalty regardless of 30d stats
        short_wr = self._short_term_win_rate(wallet)
        if short_wr is not None and short_wr < 0.3:
            composite *= self._short_term_penalty
            logger.debug(
                "Short-term drift penalty for %s: last %d WR=%.2f",
                wallet[:10],
                self._short_term_window,
                short_wr,
            )

        quality = LeaderQualityScore(
            wallet=wallet,
            composite_score=composite,
            win_rate_30d=win_rate_30d,
            win_rate_90d=win_rate_90d,
            sharpe_30d=sharpe_30d,
            max_drawdown_30d_pct=max_dd_30d,
            domain_scores=domain_scores,
            alpha_decay_slope=alpha_decay,
            n_trades_30d=len(records_30d),
            last_updated=datetime.now(UTC),
        )
        self._scores[wallet] = quality
        return quality

    def domain_affinity(self, wallet: str, domain: str) -> float:
        """Get win rate for a specific domain. Returns 0.5 if no data."""
        quality = self.score(wallet)
        return quality.domain_scores.get(domain, 0.5)

    @property
    def total_records(self) -> int:
        return len(self._records)

    @property
    def wallets_tracked(self) -> int:
        return len({r.wallet for r in self._records})
