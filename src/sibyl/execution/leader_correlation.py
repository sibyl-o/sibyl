"""Pairwise leader outcome correlation and diversification discount.

Tracks which leaders win/lose on the same markets and computes an
effective-sample-size-based convergence discount.  When leaders are
highly correlated (herding), the convergence boost from multiple leaders
is discounted; when they are genuinely independent, convergence retains
full value.

Effective sample size formula (Kish 1965):
    N_eff = N / (1 + (N-1) * avg_pairwise_|rho|)

Implements the SettlementSubscriber protocol so it can subscribe to
SettlementBus alongside LeaderSettlementTracker.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)

# Minimum observations needed for a meaningful correlation estimate
_MIN_OVERLAP = 5

# Floor/ceiling for the convergence discount
_DISCOUNT_FLOOR = 0.5
_DISCOUNT_CEIL = 1.0


class LeaderCorrelationTracker:
    """Track pairwise outcome correlation between leaders.

    Records per-leader per-market outcomes (win/loss) and computes
    Pearson correlation on the binary outcome vector for each pair.
    """

    def __init__(self) -> None:
        # wallet -> {token_id: win (bool)}
        self._outcomes: dict[str, dict[str, bool]] = defaultdict(dict)
        # token_id -> outcome (bool) for market-level correlation
        self._market_outcomes: dict[str, bool] = {}

    # ── Recording ──────────────────────────────────────────────────

    def record_outcome(self, wallet: str, token_id: str, win: bool) -> None:
        """Record a settlement outcome for a leader on a given market."""
        self._outcomes[wallet][token_id] = win

    def on_settlement(self, event: SettlementEvent) -> None:
        """SettlementSubscriber protocol — no-op, use record_outcome directly.

        The CopyTradeExecutor calls record_outcome when it knows both the
        leader wallet and the outcome.  This method exists so the class
        satisfies the SettlementSubscriber duck-type for bus registration.
        """

    # ── Correlation ────────────────────────────────────────────────

    def pairwise_correlation(self, wallet_a: str, wallet_b: str) -> float | None:
        """Pearson correlation on binary outcomes between two leaders.

        Returns None if fewer than _MIN_OVERLAP common markets.
        """
        outcomes_a = self._outcomes.get(wallet_a, {})
        outcomes_b = self._outcomes.get(wallet_b, {})
        common = set(outcomes_a.keys()) & set(outcomes_b.keys())
        if len(common) < _MIN_OVERLAP:
            return None

        vals_a = [float(outcomes_a[t]) for t in common]
        vals_b = [float(outcomes_b[t]) for t in common]
        n = len(common)

        mean_a = sum(vals_a) / n
        mean_b = sum(vals_b) / n

        cov = sum((a - mean_a) * (b - mean_b) for a, b in zip(vals_a, vals_b)) / n
        var_a = sum((a - mean_a) ** 2 for a in vals_a) / n
        var_b = sum((b - mean_b) ** 2 for b in vals_b) / n

        denom = math.sqrt(var_a * var_b)
        if denom < 1e-12:
            return 0.0

        return cov / denom

    def convergence_discount(self, signal_wallet: str, active_wallets: list[str]) -> float:
        """Compute convergence discount based on leader correlation.

        Uses effective sample size:
            N_eff = N / (1 + (N-1) * avg_pairwise_|rho|)
            discount = N_eff / N

        Returns a float in [_DISCOUNT_FLOOR, _DISCOUNT_CEIL].
        When leaders are independent (rho~0), discount~1.0.
        When leaders are perfectly correlated, discount->_DISCOUNT_FLOOR.
        """
        others = [w for w in active_wallets if w != signal_wallet]
        if not others:
            return _DISCOUNT_CEIL

        correlations: list[float] = []
        for other in others:
            rho = self.pairwise_correlation(signal_wallet, other)
            if rho is not None:
                correlations.append(abs(rho))

        if not correlations:
            return _DISCOUNT_CEIL

        avg_rho = sum(correlations) / len(correlations)
        n = len(others) + 1  # Include signal_wallet

        # Kish effective sample size
        denom = 1.0 + (n - 1) * avg_rho
        if denom < 1e-12:
            return _DISCOUNT_CEIL

        n_eff = n / denom
        discount = n_eff / n

        return max(_DISCOUNT_FLOOR, min(_DISCOUNT_CEIL, discount))

    # ── Market-level correlation (GAP 4) ──────────────────────────

    def record_market_outcome(self, token_id: str, outcome: bool) -> None:
        """Record a settlement outcome for a market (token_id).

        Used for market-pair correlation tracking, independent of leaders.
        """
        self._market_outcomes[token_id] = outcome

    def market_pair_correlation(self, token_a: str, token_b: str) -> float | None:
        """Correlation between two markets based on historical outcomes.

        Requires both markets to share at least _MIN_OVERLAP leaders who
        traded both, using leader-level outcome data as the common vector.
        """
        # Build per-market outcome vectors indexed by leader wallet
        market_a_leaders: dict[str, bool] = {}
        market_b_leaders: dict[str, bool] = {}
        for wallet, outcomes in self._outcomes.items():
            if token_a in outcomes:
                market_a_leaders[wallet] = outcomes[token_a]
            if token_b in outcomes:
                market_b_leaders[wallet] = outcomes[token_b]

        common = set(market_a_leaders.keys()) & set(market_b_leaders.keys())
        if len(common) < _MIN_OVERLAP:
            return None

        vals_a = [float(market_a_leaders[w]) for w in common]
        vals_b = [float(market_b_leaders[w]) for w in common]
        n = len(common)

        mean_a = sum(vals_a) / n
        mean_b = sum(vals_b) / n

        cov = sum((a - mean_a) * (b - mean_b) for a, b in zip(vals_a, vals_b)) / n
        var_a = sum((a - mean_a) ** 2 for a in vals_a) / n
        var_b = sum((b - mean_b) ** 2 for b in vals_b) / n

        denom = math.sqrt(var_a * var_b)
        if denom < 1e-12:
            return 0.0
        return cov / denom

    def portfolio_correlation_discount(
        self, new_token_id: str, active_token_ids: list[str]
    ) -> float:
        """Compute portfolio-level discount based on market correlation.

        Uses Kish ESS across held markets: discounts when new position
        is correlated with existing portfolio positions.
        Returns float in [_DISCOUNT_FLOOR, _DISCOUNT_CEIL].
        """
        others = [t for t in active_token_ids if t != new_token_id]
        if not others:
            return _DISCOUNT_CEIL

        correlations: list[float] = []
        for other in others:
            rho = self.market_pair_correlation(new_token_id, other)
            if rho is not None:
                correlations.append(abs(rho))

        if not correlations:
            return _DISCOUNT_CEIL

        avg_rho = sum(correlations) / len(correlations)
        n = len(others) + 1

        denom = 1.0 + (n - 1) * avg_rho
        if denom < 1e-12:
            return _DISCOUNT_CEIL

        n_eff = n / denom
        discount = n_eff / n
        return max(_DISCOUNT_FLOOR, min(_DISCOUNT_CEIL, discount))

    @property
    def tracked_leaders(self) -> int:
        return len(self._outcomes)

    @property
    def total_outcomes(self) -> int:
        return sum(len(v) for v in self._outcomes.values())
