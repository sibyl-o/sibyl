"""NHL playoff Monte Carlo simulator.

Takes Elo ratings + a 16-team playoff bracket (Eastern + Western, four
divisional rounds + conference final + Stanley Cup Final) and runs N
simulations to derive futures probabilities for:

- Stanley Cup champion (16 teams)
- Conference winners (8 East + 8 West)
- Division winners (4 teams per division)

Uses the standard NHL playoff format: 16 teams, four 7-game series rounds.
Series win probability is derived from per-game Elo win probability via the
binomial of best-of-seven (no HFA in series, just a small per-game bias).
"""

from __future__ import annotations

import logging
import random
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import cast

from ..ratings import NHLEloRatings

logger = logging.getLogger(__name__)

DEFAULT_N_SIMS = 10_000
DEFAULT_SEED = 42
# Per-game home advantage in series simulation (smaller than regular-season
# HFA since playoff homes are split 2-2-1-1-1 alternating).
SERIES_HFA = 15.0


@dataclass(frozen=True)
class PlayoffBracket:
    """A 16-team NHL playoff bracket organized by conference + division.

    Each division has 4 seeds (1-4 by regular-season points). Round 1 plays
    1v4 + 2v3 within each division; winners advance to Round 2 (division
    final); R2 winners are the conference finalists; conference finalists
    play for the conference crown; conference champs play for the Cup.

    The order in `divisions[<div_name>]` is the seed order: index 0 is the
    1-seed, index 3 is the 4-seed.
    """

    east_atlantic: tuple[str, str, str, str]
    east_metropolitan: tuple[str, str, str, str]
    west_central: tuple[str, str, str, str]
    west_pacific: tuple[str, str, str, str]

    def all_teams(self) -> list[str]:
        return [
            *self.east_atlantic,
            *self.east_metropolitan,
            *self.west_central,
            *self.west_pacific,
        ]

    def conference(self, team: str) -> str:
        if team in self.east_atlantic or team in self.east_metropolitan:
            return "E"
        if team in self.west_central or team in self.west_pacific:
            return "W"
        raise ValueError(f"Team {team!r} not in bracket")

    def division(self, team: str) -> str:
        if team in self.east_atlantic:
            return "ATL"
        if team in self.east_metropolitan:
            return "MET"
        if team in self.west_central:
            return "CEN"
        if team in self.west_pacific:
            return "PAC"
        raise ValueError(f"Team {team!r} not in bracket")


@dataclass
class BracketSimulationResults:
    """Aggregated probabilities from N bracket simulations."""

    n_sims: int
    cup_champion: dict[str, float]  # team -> P(wins Cup)
    conference_winner: dict[str, float]  # team -> P(wins conference)
    division_winner: dict[str, float]  # team -> P(wins division)
    finals_appearance: dict[str, float] = field(default_factory=dict)
    seed: int = DEFAULT_SEED


def _series_win_probability(
    ratings: NHLEloRatings,
    higher_seed: str,
    lower_seed: str,
) -> float:
    """Probability that higher_seed wins a best-of-seven series.

    Uses per-game Elo win probability with mild HFA shift (higher seed
    gets games 1, 2, 5, 7 at home — net 1 extra home game in 7).
    Closed-form binomial sum.
    """
    # Compute per-game P(higher_seed wins). Average per-game HFA: (4-3)/7 = 1/7
    # of full HFA goes to the higher seed.
    p_neutral = ratings.win_probability(higher_seed, lower_seed, home=True, neutral=True)
    # Add small structural bias to neutral probability for "extra home game"
    diff_with_bias = (
        ratings.get_rating(higher_seed) + SERIES_HFA / 7 - ratings.get_rating(lower_seed)
    )
    p_game = 1.0 / (1.0 + 10.0 ** (-diff_with_bias / 400.0))
    # Best-of-seven: P(>=4 wins in 7 games) = sum_{k=4..7} C(k-1,3) p^4 (1-p)^(k-4) for the
    # win-on-game-k approach. Closed form:
    return _bo7_win_prob(p_game) if p_neutral > 0 else 0.5


def _bo7_win_prob(p: float) -> float:
    """P(team wins best-of-7 | per-game win prob = p)."""
    # Sum over k=4..7 of C(k-1, 3) * p^4 * (1-p)^(k-4)
    # k=4: C(3,3)=1, p^4
    # k=5: C(4,3)=4, p^4 (1-p)
    # k=6: C(5,3)=10, p^4 (1-p)^2
    # k=7: C(6,3)=20, p^4 (1-p)^3
    q = 1 - p
    return p**4 * (1 + 4 * q + 10 * q * q + 20 * q * q * q)


def _simulate_series(
    ratings: NHLEloRatings,
    higher_seed: str,
    lower_seed: str,
    rng: random.Random,
) -> str:
    """Roll one Bernoulli on the series outcome. Returns winning team."""
    p_higher_wins = _series_win_probability(ratings, higher_seed, lower_seed)
    return higher_seed if rng.random() < p_higher_wins else lower_seed


class PlayoffSimulator:
    """Runs N MC simulations of an NHL playoff bracket."""

    def __init__(
        self,
        ratings: NHLEloRatings,
        bracket: PlayoffBracket,
        *,
        n_sims: int = DEFAULT_N_SIMS,
        seed: int = DEFAULT_SEED,
    ) -> None:
        self._ratings = ratings
        self._bracket = bracket
        self._n_sims = n_sims
        self._seed = seed

    def simulate(self) -> BracketSimulationResults:
        """Run n_sims bracket simulations, return aggregated probabilities."""
        rng = random.Random(self._seed)
        cup_champ_counts: Counter[str] = Counter()
        conf_winner_counts: Counter[str] = Counter()
        div_winner_counts: Counter[str] = Counter()
        finals_appearance_counts: Counter[str] = Counter()

        for _ in range(self._n_sims):
            self._simulate_one(
                rng,
                cup_champ_counts,
                conf_winner_counts,
                div_winner_counts,
                finals_appearance_counts,
            )

        n = float(self._n_sims)
        return BracketSimulationResults(
            n_sims=self._n_sims,
            cup_champion={t: c / n for t, c in cup_champ_counts.items()},
            conference_winner={t: c / n for t, c in conf_winner_counts.items()},
            division_winner={t: c / n for t, c in div_winner_counts.items()},
            finals_appearance={t: c / n for t, c in finals_appearance_counts.items()},
            seed=self._seed,
        )

    def _simulate_one(
        self,
        rng: random.Random,
        cup_counts: Counter[str],
        conf_counts: Counter[str],
        div_counts: Counter[str],
        finals_counts: Counter[str],
    ) -> None:
        """Simulate one full playoff. Mutates the passed Counters."""
        # Round 1: 1v4 + 2v3 in each division
        div_winners: dict[str, list[str]] = {}
        for div_name, teams in (
            ("ATL", self._bracket.east_atlantic),
            ("MET", self._bracket.east_metropolitan),
            ("CEN", self._bracket.west_central),
            ("PAC", self._bracket.west_pacific),
        ):
            r1_top = _simulate_series(self._ratings, teams[0], teams[3], rng)
            r1_bot = _simulate_series(self._ratings, teams[1], teams[2], rng)
            # Round 2: division final between the two R1 winners
            div_champ = _simulate_series(self._ratings, r1_top, r1_bot, rng)
            div_winners[div_name] = [div_champ]
            div_counts[div_champ] += 1

        # Conference finals: ATL champ vs MET champ; CEN champ vs PAC champ
        east_champ = _simulate_series(
            self._ratings, div_winners["ATL"][0], div_winners["MET"][0], rng
        )
        west_champ = _simulate_series(
            self._ratings, div_winners["CEN"][0], div_winners["PAC"][0], rng
        )
        conf_counts[east_champ] += 1
        conf_counts[west_champ] += 1
        finals_counts[east_champ] += 1
        finals_counts[west_champ] += 1

        # Stanley Cup Final
        cup_champ = _simulate_series(self._ratings, east_champ, west_champ, rng)
        cup_counts[cup_champ] += 1

    @staticmethod
    def from_team_seeds(
        ratings: NHLEloRatings,
        atlantic: Iterable[str],
        metropolitan: Iterable[str],
        central: Iterable[str],
        pacific: Iterable[str],
        **kwargs,
    ) -> PlayoffSimulator:
        """Convenience constructor from four 4-tuples in seed order."""
        atl_t = tuple(atlantic)
        met_t = tuple(metropolitan)
        cen_t = tuple(central)
        pac_t = tuple(pacific)
        for label, seeds in (("ATL", atl_t), ("MET", met_t), ("CEN", cen_t), ("PAC", pac_t)):
            if len(seeds) != 4:
                raise ValueError(f"Division {label} needs exactly 4 seeds, got {len(seeds)}")
        # Cast to the fixed-arity tuple shape PlayoffBracket requires; the
        # length check above guarantees this is sound at runtime.
        atl = cast("tuple[str, str, str, str]", atl_t)
        met = cast("tuple[str, str, str, str]", met_t)
        cen = cast("tuple[str, str, str, str]", cen_t)
        pac = cast("tuple[str, str, str, str]", pac_t)
        bracket = PlayoffBracket(
            east_atlantic=atl,
            east_metropolitan=met,
            west_central=cen,
            west_pacific=pac,
        )
        return PlayoffSimulator(ratings, bracket, **kwargs)
