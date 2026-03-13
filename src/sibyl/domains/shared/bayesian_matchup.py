"""Bayesian matchup model using Glicko-2 posteriors.

Integrates rating uncertainty into win probability via Monte Carlo
sampling from each team's rating posterior N(mu, phi^2). This gives
calibrated predictions that naturally widen when teams have high
rating deviation (e.g., early season, after roster changes).

Reference: Glickman (2013) "Example of the Glicko-2 System"
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import numpy as np

from sibyl.domains.shared.glicko2 import _SCALE, Glicko2Rating

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MatchupConfig:
    """Configuration for Bayesian matchup predictions."""

    n_samples: int = 10_000
    home_advantage_elo: float = 48.0  # ~3% boost
    upset_bonus: float = 0.05  # adjustment for high-volatility matchups


@dataclass
class MatchupResult:
    """Result of a Bayesian matchup prediction."""

    home_win_prob: float
    away_win_prob: float
    home_rating: Glicko2Rating
    away_rating: Glicko2Rating
    confidence_interval: tuple[float, float]  # 90% CI on home_win_prob
    effective_sample_size: int
    upset_probability: float  # P(underdog wins)


class BayesianMatchupModel:
    """MC-sampling matchup model using Glicko-2 rating posteriors.

    For each prediction, draws N samples from each team's rating
    posterior N(mu, phi^2) and computes logistic win probability per
    sample pair. The mean gives the point estimate; percentiles give
    the confidence interval.
    """

    def __init__(self, config: MatchupConfig | None = None) -> None:
        self._config = config or MatchupConfig()

    def predict(
        self, home: Glicko2Rating, away: Glicko2Rating
    ) -> MatchupResult:
        """Predict win probability for home vs away via MC sampling.

        Draws N samples from each team's rating posterior, computes
        logistic win prob for each pair, and averages.

        Args:
            home: Home team's Glicko-2 rating.
            away: Away team's Glicko-2 rating.

        Returns:
            MatchupResult with point estimate, CI, and diagnostics.
        """
        samples = self._sample_win_prob(home, away, self._config.n_samples)

        home_win_prob = float(np.mean(samples))
        away_win_prob = 1.0 - home_win_prob

        ci_low = float(np.percentile(samples, 5))
        ci_high = float(np.percentile(samples, 95))

        # Upset probability: P(underdog wins) = min(home_prob, away_prob)
        upset_prob = min(home_win_prob, away_win_prob)

        return MatchupResult(
            home_win_prob=home_win_prob,
            away_win_prob=away_win_prob,
            home_rating=home,
            away_rating=away,
            confidence_interval=(ci_low, ci_high),
            effective_sample_size=self._config.n_samples,
            upset_probability=upset_prob,
        )

    def _sample_win_prob(
        self, home: Glicko2Rating, away: Glicko2Rating, n: int
    ) -> np.ndarray:
        """Draw n rating samples for each team, compute win prob per sample.

        home_sample ~ N(home.mu + hfa, home.phi^2)
        away_sample ~ N(away.mu, away.phi^2)
        win_prob_i = 1 / (1 + exp(-g(residual_phi) * (home_i - away_i)))

        where g(phi) = 1/sqrt(1 + 3*phi^2/pi^2) and residual_phi
        captures remaining uncertainty beyond what sampling resolved.

        Args:
            home: Home team rating.
            away: Away team rating.
            n: Number of MC samples.

        Returns:
            Array of n win probabilities in [0, 1].
        """
        rng = np.random.RandomState(42)

        hfa = self._config.home_advantage_elo / _SCALE
        home_samples = rng.normal(home.mu + hfa, max(home.phi, 1e-9), size=n)
        away_samples = rng.normal(away.mu, max(away.phi, 1e-9), size=n)

        diff = home_samples - away_samples

        # Residual phi is small since we already sampled the uncertainty;
        # use sigma (volatility) as residual uncertainty proxy
        residual_phi = math.sqrt(home.sigma**2 + away.sigma**2)
        g_val = 1.0 / math.sqrt(
            1.0 + 3.0 * residual_phi**2 / (math.pi**2)
        )

        probs = 1.0 / (1.0 + np.exp(-g_val * diff))
        return probs

    def _logistic_win_prob(self, rating_diff: float) -> float:
        """Standard logistic win probability from rating difference.

        On Glicko-2 internal scale: 1 / (1 + exp(-diff)).
        Equivalent to Elo formula 1 / (1 + 10^(-diff_elo/400)).

        Args:
            rating_diff: Difference in Glicko-2 mu values.

        Returns:
            Win probability in [0, 1].
        """
        return 1.0 / (1.0 + math.exp(-rating_diff))

    def batch_predict(
        self, matchups: list[tuple[Glicko2Rating, Glicko2Rating]]
    ) -> list[MatchupResult]:
        """Predict multiple matchups.

        Args:
            matchups: List of (home_rating, away_rating) tuples.

        Returns:
            List of MatchupResult, one per matchup.
        """
        return [self.predict(home, away) for home, away in matchups]

    def calibration_check(
        self, results: list[MatchupResult], outcomes: list[int]
    ) -> dict[str, float]:
        """Check calibration of predictions vs actual outcomes.

        Args:
            results: List of MatchupResult from predictions.
            outcomes: List of outcomes (1 = home win, 0 = away win).

        Returns:
            Dict with brier_score, mean_predicted, mean_actual, n_games.
        """
        if len(results) != len(outcomes):
            msg = (
                f"Length mismatch: {len(results)} results "
                f"vs {len(outcomes)} outcomes"
            )
            raise ValueError(msg)

        if not results:
            return {
                "brier_score": 0.0,
                "mean_predicted": 0.0,
                "mean_actual": 0.0,
                "n_games": 0.0,
            }

        preds = np.array([r.home_win_prob for r in results])
        actuals = np.array(outcomes, dtype=float)

        brier = float(np.mean((preds - actuals) ** 2))
        mean_pred = float(np.mean(preds))
        mean_actual = float(np.mean(actuals))

        return {
            "brier_score": brier,
            "mean_predicted": mean_pred,
            "mean_actual": mean_actual,
            "n_games": float(len(results)),
        }
