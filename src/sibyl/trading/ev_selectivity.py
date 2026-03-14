"""EV selectivity analysis for optimal betting threshold selection.

Given a set of betting opportunities with known probabilities, odds, and
edges, the selectivity analyzer sweeps across edge thresholds to find the
cutoff that maximises expected profit.  The key insight is that while
higher thresholds eliminate marginal bets, they also reduce volume — the
optimal threshold balances EV per bet against the number of qualifying
opportunities.

Each qualifying bet is sized using a fractional Kelly criterion:

    stake_i = kelly_fraction * bankroll * edge_i / odds_i

and the expected profit for that bet is:

    ev_i = prob_i * (odds_i - 1) * stake_i - (1 - prob_i) * stake_i

The analyzer also models edge decay: as more bets are placed (higher
volume at a lower threshold), market impact erodes the realised edge
of each individual bet.

References
----------
- Kelly, J.L. (1956). "A New Interpretation of Information Rate."
  *Bell System Technical Journal* 35(4):917-926.
- Thorp, E.O. (2006). "The Kelly Criterion in Blackjack, Sports
  Betting, and the Stock Market." *Handbook of Asset and Liability
  Management* 1:385-428.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class EVSelectivityConfig:
    """Configuration for :class:`EVSelectivityAnalyzer`.

    Parameters
    ----------
    min_ev_threshold : float
        Minimum edge (probability * odds - 1) to consider a bet.
    bankroll : float
        Total bankroll available for sizing.
    edge_decay_rate : float
        Per-bet edge decay factor — models market impact at higher volumes.
    kelly_fraction : float
        Fraction of full Kelly to use (quarter Kelly by default).
    n_threshold_steps : int
        Number of steps when sweeping the threshold grid.
    """

    min_ev_threshold: float = 0.02
    bankroll: float = 10000.0
    edge_decay_rate: float = 0.01
    kelly_fraction: float = 0.25
    n_threshold_steps: int = 50


@dataclass(frozen=True)
class BettingOpportunity:
    """A single betting opportunity.

    Parameters
    ----------
    probability : float
        True (model) probability of the outcome, in [0, 1].
    odds : float
        Decimal odds offered by the market (e.g. 2.0 for even money).
    edge : float
        Computed edge: ``probability * odds - 1``.
    stake : float
        Default stake size (overridden by Kelly sizing in the analyzer).
    """

    probability: float
    odds: float
    edge: float
    stake: float = 100.0


@dataclass
class EVSelectivityResult:
    """Output of :meth:`EVSelectivityAnalyzer.analyze`.

    Attributes
    ----------
    optimal_threshold : float
        Edge cutoff that maximises expected profit.
    expected_profit : float
        Total expected profit at the optimal threshold.
    n_qualifying : int
        Number of opportunities with edge >= optimal_threshold.
    n_total : int
        Total number of opportunities evaluated.
    selectivity_score : float
        Fraction qualifying: ``n_qualifying / n_total``.
    ev_curve : list[tuple[float, float]]
        Threshold -> expected profit mapping across the sweep.
    profit_per_bet : float
        Average expected profit per qualifying bet.
    """

    optimal_threshold: float = 0.0
    expected_profit: float = 0.0
    n_qualifying: int = 0
    n_total: int = 0
    selectivity_score: float = 0.0
    ev_curve: list[tuple[float, float]] = field(default_factory=list)
    profit_per_bet: float = 0.0


class EVSelectivityAnalyzer:
    """Sweep edge thresholds to find optimal betting selectivity.

    The analyzer evaluates expected profit at each threshold level by:

    1. Filtering opportunities to those with ``edge >= threshold``.
    2. Sizing each qualifying bet with fractional Kelly.
    3. Computing expected profit per bet, applying edge decay for volume.
    4. Summing across all qualifying bets.

    The threshold that produces the highest expected profit is reported
    as the optimal selectivity level.

    Parameters
    ----------
    config : EVSelectivityConfig | None
        Tunables.  ``None`` uses sensible defaults.
    """

    def __init__(self, config: EVSelectivityConfig | None = None) -> None:
        self._config = config or EVSelectivityConfig()

    # -- Public interface ---------------------------------------------------

    def analyze(
        self,
        opportunities: list[BettingOpportunity],
    ) -> EVSelectivityResult:
        """Find the optimal edge threshold for a set of opportunities.

        Parameters
        ----------
        opportunities : list[BettingOpportunity]
            Available betting opportunities with model probabilities.

        Returns
        -------
        EVSelectivityResult
            Contains the optimal threshold, expected profit, qualifying
            count, selectivity score, and the full EV curve.
        """
        n_total = len(opportunities)

        if n_total == 0:
            logger.info("ev_selectivity.empty_input")
            return EVSelectivityResult(n_total=0)

        ev_curve = self._build_ev_curve(opportunities)
        optimal_threshold = self._find_optimal_threshold(ev_curve)
        qualifying = self.filter_opportunities(opportunities, optimal_threshold)
        expected_profit = self._compute_expected_profit(qualifying)
        n_qualifying = len(qualifying)
        selectivity_score = n_qualifying / n_total if n_total > 0 else 0.0
        profit_per_bet = (
            expected_profit / n_qualifying if n_qualifying > 0 else 0.0
        )

        logger.info(
            "ev_selectivity.result",
            optimal_threshold=round(optimal_threshold, 6),
            expected_profit=round(expected_profit, 2),
            n_qualifying=n_qualifying,
            n_total=n_total,
            selectivity_score=round(selectivity_score, 4),
        )

        return EVSelectivityResult(
            optimal_threshold=optimal_threshold,
            expected_profit=expected_profit,
            n_qualifying=n_qualifying,
            n_total=n_total,
            selectivity_score=selectivity_score,
            ev_curve=ev_curve,
            profit_per_bet=profit_per_bet,
        )

    def compute_ev(self, opportunity: BettingOpportunity) -> float:
        """Expected value of a single bet at its default stake.

        Parameters
        ----------
        opportunity : BettingOpportunity
            The bet to evaluate.

        Returns
        -------
        float
            Expected profit (positive means +EV).
        """
        p = opportunity.probability
        odds = opportunity.odds
        stake = opportunity.stake

        # EV = p * (odds - 1) * stake - (1 - p) * stake
        #    = stake * (p * odds - 1)
        return stake * (p * odds - 1.0)

    def filter_opportunities(
        self,
        opportunities: list[BettingOpportunity],
        threshold: float,
    ) -> list[BettingOpportunity]:
        """Filter opportunities by minimum edge threshold.

        Parameters
        ----------
        opportunities : list[BettingOpportunity]
            All available opportunities.
        threshold : float
            Minimum edge required.

        Returns
        -------
        list[BettingOpportunity]
            Opportunities with ``edge >= threshold``.
        """
        return [opp for opp in opportunities if opp.edge >= threshold]

    # -- Private helpers ----------------------------------------------------

    def _compute_expected_profit(
        self,
        qualifying: list[BettingOpportunity],
    ) -> float:
        """Sum expected profit across qualifying bets with Kelly sizing.

        Each bet is sized as:
            kelly_stake = kelly_fraction * bankroll * edge / odds

        Edge decay is applied: the i-th bet's effective edge is reduced
        by ``edge_decay_rate * i``.

        Parameters
        ----------
        qualifying : list[BettingOpportunity]
            Opportunities that passed the threshold filter.

        Returns
        -------
        float
            Total expected profit across all qualifying bets.
        """
        if not qualifying:
            return 0.0

        cfg = self._config
        total_profit = 0.0

        for i, opp in enumerate(qualifying):
            # Apply edge decay based on volume position
            decay = cfg.edge_decay_rate * i
            effective_edge = max(opp.edge - decay, 0.0)

            if effective_edge <= 0.0:
                continue

            # Kelly-sized stake: f* = edge / (odds - 1) for decimal odds
            if opp.odds <= 1.0:
                continue
            kelly_stake = cfg.kelly_fraction * cfg.bankroll * effective_edge / (opp.odds - 1.0)

            # EV of this bet = stake * (prob * odds - 1)
            # But use the effective (decayed) edge for the profit calc
            ev = kelly_stake * effective_edge
            total_profit += ev

        return total_profit

    def _build_ev_curve(
        self,
        opportunities: list[BettingOpportunity],
    ) -> list[tuple[float, float]]:
        """Build the EV curve across threshold levels.

        Parameters
        ----------
        opportunities : list[BettingOpportunity]
            All available opportunities.

        Returns
        -------
        list[tuple[float, float]]
            Sorted list of (threshold, expected_profit) pairs.
        """
        if not opportunities:
            return []

        edges = np.array([opp.edge for opp in opportunities])
        min_edge = float(np.min(edges))
        max_edge = float(np.max(edges))

        # Ensure we start from 0 if there are negative edges
        sweep_start = max(min_edge, 0.0)
        sweep_end = max(max_edge, sweep_start)

        n_steps = self._config.n_threshold_steps

        if sweep_start >= sweep_end:
            # All edges are the same (or all non-positive)
            qualifying = self.filter_opportunities(opportunities, sweep_start)
            profit = self._compute_expected_profit(qualifying)
            return [(sweep_start, profit)]

        thresholds = np.linspace(sweep_start, sweep_end, n_steps)
        curve: list[tuple[float, float]] = []

        for threshold in thresholds:
            qualifying = self.filter_opportunities(
                opportunities, float(threshold),
            )
            profit = self._compute_expected_profit(qualifying)
            curve.append((float(threshold), profit))

        return curve

    def _find_optimal_threshold(
        self,
        ev_curve: list[tuple[float, float]],
    ) -> float:
        """Find the threshold that maximises expected profit.

        Parameters
        ----------
        ev_curve : list[tuple[float, float]]
            The (threshold, expected_profit) pairs from ``_build_ev_curve``.

        Returns
        -------
        float
            Threshold at the peak of the EV curve.
        """
        if not ev_curve:
            return 0.0

        best_threshold = ev_curve[0][0]
        best_profit = ev_curve[0][1]

        for threshold, profit in ev_curve:
            if profit > best_profit:
                best_profit = profit
                best_threshold = threshold

        return best_threshold
