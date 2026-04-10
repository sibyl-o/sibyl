"""Glicko-2 rating system — sport-agnostic dynamic ratings.

Extends Elo with:
    - Rating deviation (RD): uncertainty in the rating
    - Volatility (sigma): consistency of performance

Teams that haven't played recently have high RD, making their
predictions wider. This naturally handles preseason uncertainty
and injury-driven regime changes.

Algorithm from: Glickman, M.E. (2013) "Example of the Glicko-2 System"
http://www.glicko.net/glicko/glicko2.pdf

No external dependencies — uses only math stdlib.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# Glicko-2 scale factor: converts between Elo scale and Glicko-2 internal scale
# The paper uses: mu = (R - 1500) / 173.7178
_SCALE = 173.7178

# Default Glicko-2 parameters
_DEFAULT_MU = 0.0  # 1500 Elo equivalent
_DEFAULT_PHI = 350 / _SCALE  # ~2.0148 — high initial uncertainty
_DEFAULT_SIGMA = 0.06  # Default volatility
_CONVERGENCE_TOLERANCE = 1e-6


@dataclass
class Glicko2Rating:
    """A team's Glicko-2 state."""

    mu: float = _DEFAULT_MU  # Rating on Glicko-2 internal scale
    phi: float = _DEFAULT_PHI  # Rating deviation (RD / 173.7178)
    sigma: float = _DEFAULT_SIGMA  # Volatility

    @property
    def elo(self) -> float:
        """Convert to Elo scale rating."""
        return self.mu * _SCALE + 1500.0

    @property
    def rd(self) -> float:
        """Rating deviation on Elo scale."""
        return self.phi * _SCALE

    def to_dict(self) -> dict[str, float]:
        """Serialize to a plain dict."""
        return {"mu": self.mu, "phi": self.phi, "sigma": self.sigma}

    @classmethod
    def from_dict(cls, data: dict[str, float]) -> Glicko2Rating:
        """Deserialize from a plain dict."""
        return cls(mu=data["mu"], phi=data["phi"], sigma=data["sigma"])


def _g(phi: float) -> float:
    """Impact function g(phi) — how much opponent's RD affects expected score."""
    return 1.0 / math.sqrt(1.0 + 3.0 * phi * phi / (math.pi * math.pi))


def _E(mu: float, mu_j: float, phi_j: float) -> float:
    """Expected score of player with rating mu against opponent mu_j."""
    return 1.0 / (1.0 + math.exp(-_g(phi_j) * (mu - mu_j)))


class Glicko2System:
    """Sport-agnostic Glicko-2 rating system.

    Tracks teams with (rating, rating_deviation, volatility) triples.
    Unlike basic Elo, Glicko-2 explicitly models uncertainty — a team
    that hasn't played recently has high RD, widening prediction intervals.

    Usage:
        glicko = Glicko2System(tau=0.5, home_advantage=48)
        glicko.update("KC", "BUF", 1.0, 0.0, home="KC")  # KC beat BUF at home
        print(glicko.win_probability("KC", "BUF", home=True))
    """

    def __init__(
        self,
        tau: float = 0.5,
        default_rating: float = 1500.0,
        home_advantage: float = 0.0,
        rd_increase_per_period: float = 0.0,
    ) -> None:
        self._tau = tau
        self._default_rating = default_rating
        self._home_advantage = home_advantage  # Elo-scale points
        self._rd_increase_per_period = rd_increase_per_period
        self._ratings: dict[str, Glicko2Rating] = {}

    def get_rating(self, team: str) -> Glicko2Rating:
        """Get a team's current rating (creates default if not seen)."""
        if team not in self._ratings:
            mu = (self._default_rating - 1500.0) / _SCALE
            self._ratings[team] = Glicko2Rating(mu=mu)
        return self._ratings[team]

    def win_probability(
        self,
        team_a: str,
        team_b: str,
        *,
        home: bool = False,
    ) -> float:
        """Probability that team_a beats team_b.

        Args:
            team_a: First team.
            team_b: Second team.
            home: If True, team_a has home advantage.

        Returns:
            Win probability for team_a (0.0-1.0).
        """
        r_a = self.get_rating(team_a)
        r_b = self.get_rating(team_b)

        hfa = (self._home_advantage / _SCALE) if home else 0.0
        mu_a_adj = r_a.mu + hfa

        # Combined uncertainty
        combined_phi = math.sqrt(r_a.phi**2 + r_b.phi**2)
        return _E(mu_a_adj, r_b.mu, combined_phi)

    def update(
        self,
        team_a: str,
        team_b: str,
        score_a: float,
        score_b: float,
        *,
        home: str = "",
    ) -> None:
        """Update ratings after a single game.

        Args:
            team_a: First team.
            team_b: Second team.
            score_a: Outcome for team_a (1.0=win, 0.5=draw, 0.0=loss).
            score_b: Outcome for team_b (1.0=win, 0.5=draw, 0.0=loss).
            home: Team name that has home advantage (empty=neutral).
        """
        r_a = self.get_rating(team_a)
        r_b = self.get_rating(team_b)

        # Home advantage adjustment
        hfa = self._home_advantage / _SCALE
        mu_a = r_a.mu + (hfa if home == team_a else 0.0)
        mu_b = r_b.mu + (hfa if home == team_b else 0.0)

        # Update team_a using team_b as opponent
        new_a = self._update_single(r_a, mu_a, [(mu_b, r_b.phi, score_a)])
        # Update team_b using team_a as opponent
        new_b = self._update_single(r_b, mu_b, [(mu_a, r_a.phi, score_b)])

        self._ratings[team_a] = new_a
        self._ratings[team_b] = new_b

    def update_batch(
        self,
        team: str,
        opponents: list[tuple[str, float, str]],
    ) -> None:
        """Update a team's rating from multiple games in a rating period.

        Args:
            team: The team to update.
            opponents: List of (opponent_name, score, home_team) tuples.
                score is from team's perspective (1.0=win, 0.0=loss).
        """
        r = self.get_rating(team)
        hfa = self._home_advantage / _SCALE

        game_data = []
        for opp_name, score, home_team in opponents:
            r_opp = self.get_rating(opp_name)
            # Apply HFA symmetrically: if opponent is home, their effective
            # mu is boosted.  If the team being updated is home, the
            # opponent's effective mu is reduced (equivalent to boosting
            # the team's own mu without modifying the Glicko-2 internals).
            if home_team == opp_name:
                mu_opp = r_opp.mu + hfa
            elif home_team == team:
                mu_opp = r_opp.mu - hfa
            else:
                mu_opp = r_opp.mu  # Neutral venue
            game_data.append((mu_opp, r_opp.phi, score))

        mu_adj = r.mu
        new_r = self._update_single(r, mu_adj, game_data)
        self._ratings[team] = new_r

    def increase_rd_for_inactivity(self, periods: int = 1) -> None:
        """Increase rating deviation for all teams (between rating periods).

        Call this between seasons or during bye weeks to model
        increased uncertainty from inactivity.
        """
        for team in self._ratings:
            r = self._ratings[team]
            for _ in range(periods):
                new_phi = math.sqrt(r.phi**2 + r.sigma**2)
                r = Glicko2Rating(mu=r.mu, phi=new_phi, sigma=r.sigma)
            self._ratings[team] = r

    def snapshot(self) -> dict[str, dict]:
        """Return a serializable snapshot of all ratings."""
        return {team: r.to_dict() for team, r in self._ratings.items()}

    def save(self, path: Path) -> None:
        """Save ratings to a JSON file."""
        data = {
            "tau": self._tau,
            "default_rating": self._default_rating,
            "home_advantage": self._home_advantage,
            "rd_increase_per_period": self._rd_increase_per_period,
            "ratings": self.snapshot(),
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> Glicko2System:
        """Load ratings from a JSON file."""
        data = json.loads(path.read_text())
        system = cls(
            tau=data["tau"],
            default_rating=data["default_rating"],
            home_advantage=data["home_advantage"],
            rd_increase_per_period=data.get("rd_increase_per_period", 0.0),
        )
        for team, rdata in data["ratings"].items():
            system._ratings[team] = Glicko2Rating.from_dict(rdata)
        return system

    # -- Internal: Glicko-2 Algorithm (Glickman paper Steps 1-8) -----------

    def _update_single(
        self,
        rating: Glicko2Rating,
        mu_effective: float,
        games: list[tuple[float, float, float]],
    ) -> Glicko2Rating:
        """Update a single player's rating from one or more game results.

        Args:
            rating: Current rating.
            mu_effective: Effective mu (may include HFA).
            games: List of (opponent_mu, opponent_phi, score) tuples.

        Returns:
            Updated Glicko2Rating.
        """
        mu = rating.mu
        phi = rating.phi
        sigma = rating.sigma

        if not games:
            # No games: just increase RD
            phi_star = math.sqrt(phi**2 + sigma**2)
            return Glicko2Rating(mu=mu, phi=phi_star, sigma=sigma)

        # Step 3: Compute v (estimated variance of rating based on game outcomes)
        v_inv = 0.0
        delta_sum = 0.0
        for mu_j, phi_j, s_j in games:
            g_j = _g(phi_j)
            e_j = _E(mu_effective, mu_j, phi_j)
            v_inv += g_j * g_j * e_j * (1.0 - e_j)
            delta_sum += g_j * (s_j - e_j)

        if v_inv == 0:
            phi_star = math.sqrt(phi**2 + sigma**2)
            return Glicko2Rating(mu=mu, phi=phi_star, sigma=sigma)

        v = 1.0 / v_inv

        # Step 4: Compute delta (estimated improvement)
        delta = v * delta_sum

        # Step 5: Determine new volatility sigma'
        new_sigma = self._compute_new_sigma(sigma, phi, v, delta)

        # Step 6: Update phi to phi* (pre-rating period)
        phi_star = math.sqrt(phi**2 + new_sigma**2)

        # Step 7: Update phi and mu
        phi_new = 1.0 / math.sqrt(1.0 / (phi_star**2) + 1.0 / v)
        mu_new = mu + phi_new**2 * delta_sum

        return Glicko2Rating(mu=mu_new, phi=phi_new, sigma=new_sigma)

    def _compute_new_sigma(
        self,
        sigma: float,
        phi: float,
        v: float,
        delta: float,
    ) -> float:
        """Algorithm 5.1 from Glickman paper — Illinois method for volatility.

        Iteratively solves for the new volatility sigma' using a
        bracketed root-finding approach.
        """
        tau = self._tau
        a = math.log(sigma**2)
        phi_sq = phi**2
        delta_sq = delta**2

        def f(x: float) -> float:
            ex = math.exp(x)
            denom = 2.0 * (phi_sq + v + ex) ** 2
            term1 = ex * (delta_sq - phi_sq - v - ex) / denom
            term2 = (x - a) / (tau**2)
            return term1 - term2

        # Initial bounds
        A = a
        if delta_sq > phi_sq + v:
            B = math.log(delta_sq - phi_sq - v)
        else:
            k = 1
            while f(a - k * tau) < 0:
                k += 1
            B = a - k * tau

        # Iterative refinement (Illinois algorithm)
        f_A = f(A)
        f_B = f(B)

        for _ in range(100):  # max iterations
            if abs(B - A) < _CONVERGENCE_TOLERANCE:
                break
            C = A + (A - B) * f_A / (f_B - f_A)
            f_C = f(C)

            if f_C * f_B <= 0:
                A = B
                f_A = f_B
            else:
                f_A /= 2.0

            B = C
            f_B = f_C

        return math.exp(A / 2.0)
