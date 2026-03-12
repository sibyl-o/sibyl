"""
Monte Carlo NFL season simulator.

Simulates an entire NFL season (regular season + playoffs) N times using
Elo power ratings to derive win probabilities. Aggregates results into
futures probabilities: Super Bowl winner, conference champion, division
winner, and season win totals.

Usage:
    from sibyl.domains.nfl.futures.simulator import SeasonSimulator
    from sibyl.domains.nfl.futures.ratings import EloRatings

    elo = EloRatings()
    # ... process historical games ...

    sim = SeasonSimulator(elo, schedule=games_2026)
    results = sim.simulate(n_sims=10000)
    print(results.super_bowl_probs["KC"])      # e.g., 0.142
    print(results.win_total_distribution("KC"))  # {11: 0.05, 12: 0.12, ...}
"""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from sibyl.domains.nfl.futures.ratings import EloRatings

# NFL structure (2024+ format: 32 teams, 8 divisions, 14 playoff teams)
NFL_DIVISIONS: dict[str, list[str]] = {
    "AFC_EAST": ["BUF", "MIA", "NE", "NYJ"],
    "AFC_NORTH": ["BAL", "CIN", "CLE", "PIT"],
    "AFC_SOUTH": ["HOU", "IND", "JAX", "TEN"],
    "AFC_WEST": ["DEN", "KC", "LAC", "LV"],
    "NFC_EAST": ["DAL", "NYG", "PHI", "WAS"],
    "NFC_NORTH": ["CHI", "DET", "GB", "MIN"],
    "NFC_SOUTH": ["ATL", "CAR", "NO", "TB"],
    "NFC_WEST": ["ARI", "LAR", "SEA", "SF"],
}

AFC_DIVISIONS = ["AFC_EAST", "AFC_NORTH", "AFC_SOUTH", "AFC_WEST"]
NFC_DIVISIONS = ["NFC_EAST", "NFC_NORTH", "NFC_SOUTH", "NFC_WEST"]

TEAM_TO_DIVISION: dict[str, str] = {}
for _div, _teams in NFL_DIVISIONS.items():
    for _t in _teams:
        TEAM_TO_DIVISION[_t] = _div

TEAM_TO_CONFERENCE: dict[str, str] = {}
for _t, _d in TEAM_TO_DIVISION.items():
    TEAM_TO_CONFERENCE[_t] = "AFC" if _d.startswith("AFC") else "NFC"


@dataclass
class ScheduleGame:
    """A single game on the NFL schedule."""

    home_team: str
    away_team: str
    week: int
    game_type: str = "REG"  # REG, WC, DIV, CONF, SB
    neutral: bool = False  # Super Bowl is neutral site


@dataclass
class SimulationResults:
    """Aggregated results from N Monte Carlo simulations."""

    n_sims: int
    # Counters: team → count of times achieved outcome
    _sb_wins: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _conf_wins: dict[str, int] = field(
        default_factory=lambda: defaultdict(int),
    )
    _div_wins: dict[str, int] = field(
        default_factory=lambda: defaultdict(int),
    )
    _playoff_apps: dict[str, int] = field(
        default_factory=lambda: defaultdict(int),
    )
    # Win total distribution: team → {wins: count}
    _win_totals: dict[str, Counter[int]] = field(
        default_factory=lambda: defaultdict(Counter),
    )

    @property
    def super_bowl_probs(self) -> dict[str, float]:
        return {t: c / self.n_sims for t, c in self._sb_wins.items()}

    @property
    def conference_probs(self) -> dict[str, float]:
        return {t: c / self.n_sims for t, c in self._conf_wins.items()}

    @property
    def division_probs(self) -> dict[str, float]:
        return {t: c / self.n_sims for t, c in self._div_wins.items()}

    @property
    def playoff_probs(self) -> dict[str, float]:
        return {t: c / self.n_sims for t, c in self._playoff_apps.items()}

    def win_total_distribution(self, team: str) -> dict[int, float]:
        """P(team wins exactly W games) for each W."""
        counter = self._win_totals.get(team, Counter())
        return {w: c / self.n_sims for w, c in sorted(counter.items())}

    def win_total_over_prob(self, team: str, line: float) -> float:
        """P(team wins > line games)."""
        counter = self._win_totals.get(team, Counter())
        over = sum(c for w, c in counter.items() if w > line)
        # Games exactly on the line push (half credit)
        push = sum(c for w, c in counter.items() if w == line)
        return (over + push * 0.5) / self.n_sims

    def win_total_under_prob(self, team: str, line: float) -> float:
        """P(team wins < line games)."""
        return 1.0 - self.win_total_over_prob(team, line)

    def mean_wins(self, team: str) -> float:
        counter = self._win_totals.get(team, Counter())
        total = sum(w * c for w, c in counter.items())
        n = sum(counter.values())
        return total / n if n > 0 else 0.0


class SeasonSimulator:
    """Monte Carlo NFL season simulator.

    Uses Elo ratings to derive game-level win probabilities, then
    simulates the full regular season + playoffs N times.
    """

    def __init__(
        self,
        ratings: EloRatings,
        schedule: list[ScheduleGame],
    ) -> None:
        self._ratings = ratings
        self._schedule = schedule
        self._reg_season = [g for g in schedule if g.game_type == "REG"]

    def simulate(
        self,
        n_sims: int = 10_000,
        seed: int | None = None,
    ) -> SimulationResults:
        """Run N season simulations and aggregate results.

        Args:
            n_sims: Number of Monte Carlo iterations.
            seed: Random seed for reproducibility.

        Returns:
            SimulationResults with probabilities for all futures markets.
        """
        rng = random.Random(seed)
        results = SimulationResults(n_sims=n_sims)

        for _ in range(n_sims):
            # 1. Simulate regular season
            standings = self._simulate_regular_season(rng)

            # 2. Record win totals
            for team, record in standings.items():
                results._win_totals[team][record.wins] += 1

            # 3. Seed playoffs
            afc_seeds = self._seed_conference(standings, AFC_DIVISIONS, rng)
            nfc_seeds = self._seed_conference(standings, NFC_DIVISIONS, rng)

            # Record playoff appearances
            for team in afc_seeds + nfc_seeds:
                results._playoff_apps[team] += 1

            # 4. Simulate playoffs
            afc_champ = self._simulate_bracket(afc_seeds, rng)
            nfc_champ = self._simulate_bracket(nfc_seeds, rng)

            results._conf_wins[afc_champ] += 1
            results._conf_wins[nfc_champ] += 1

            # Record division winners (seeds 1-4)
            for team in afc_seeds[:4] + nfc_seeds[:4]:
                results._div_wins[team] += 1

            # 5. Super Bowl (neutral site)
            sb_prob = self._ratings.win_probability(
                afc_champ,
                nfc_champ,
                neutral=True,
            )
            sb_winner = afc_champ if rng.random() < sb_prob else nfc_champ
            results._sb_wins[sb_winner] += 1

        return results

    def _simulate_regular_season(
        self,
        rng: random.Random,
    ) -> dict[str, _TeamRecord]:
        """Simulate all regular season games, return standings."""
        standings: dict[str, _TeamRecord] = {}
        for div_teams in NFL_DIVISIONS.values():
            for team in div_teams:
                standings[team] = _TeamRecord(team=team)

        for game in self._reg_season:
            home = game.home_team
            away = game.away_team
            if home not in standings or away not in standings:
                continue

            prob = self._ratings.win_probability(home, away)
            if rng.random() < prob:
                standings[home].wins += 1
                standings[away].losses += 1
            else:
                standings[away].wins += 1
                standings[home].losses += 1

        return standings

    def _seed_conference(
        self,
        standings: dict[str, _TeamRecord],
        divisions: list[str],
        rng: random.Random,
    ) -> list[str]:
        """Determine 7 playoff seeds for a conference.

        Seeds 1-4: Division winners (sorted by record, tiebreak random).
        Seeds 5-7: Best remaining teams (wild cards).
        """
        div_winners: list[_TeamRecord] = []
        wild_card_pool: list[_TeamRecord] = []

        for div_name in divisions:
            div_teams = NFL_DIVISIONS[div_name]
            div_records = [standings[t] for t in div_teams if t in standings]
            div_records.sort(
                key=lambda r: (r.wins, rng.random()),
                reverse=True,
            )

            if div_records:
                div_winners.append(div_records[0])
                wild_card_pool.extend(div_records[1:])

        # Sort division winners by record (best gets seed 1)
        div_winners.sort(
            key=lambda r: (r.wins, rng.random()),
            reverse=True,
        )

        # Sort wild card pool by record
        wild_card_pool.sort(
            key=lambda r: (r.wins, rng.random()),
            reverse=True,
        )

        # Take top 3 wild cards
        seeds = [r.team for r in div_winners[:4]]
        seeds.extend(r.team for r in wild_card_pool[:3])
        return seeds

    def _simulate_bracket(
        self,
        seeds: list[str],
        rng: random.Random,
    ) -> str:
        """Simulate a conference playoff bracket.

        Wild Card Round (seed 1 has bye):
            2 vs 7, 3 vs 6, 4 vs 5
        Divisional Round:
            1 vs lowest remaining seed, 2nd highest vs other
        Conference Championship:
            Winners play.
        """
        if len(seeds) < 7:
            # Shouldn't happen, but handle gracefully
            return seeds[0] if seeds else ""

        # Wild Card Round (higher seed is home)
        wc_winners = []
        for matchup in [(1, 6), (2, 5), (3, 4)]:
            home_idx, away_idx = matchup
            home = seeds[home_idx]
            away = seeds[away_idx]
            prob = self._ratings.win_probability(home, away)
            winner = home if rng.random() < prob else away
            wc_winners.append((winner, _seed_rank(winner, seeds)))

        # Sort WC winners by original seed (lowest seed number first)
        wc_winners.sort(key=lambda x: x[1])

        # Divisional Round: seed 1 hosts lowest remaining seed
        div_matchups = [
            (seeds[0], wc_winners[2][0]),  # 1 vs highest seed (worst)
            (wc_winners[0][0], wc_winners[1][0]),
        ]

        div_winners = []
        for home, away in div_matchups:
            prob = self._ratings.win_probability(home, away)
            winner = home if rng.random() < prob else away
            div_winners.append(winner)

        # Conference Championship
        home = div_winners[0]
        away = div_winners[1]
        # Better seed hosts
        if _seed_rank(away, seeds) < _seed_rank(home, seeds):
            home, away = away, home
        prob = self._ratings.win_probability(home, away)
        return home if rng.random() < prob else away


@dataclass
class _TeamRecord:
    """Win-loss record for a single team in a simulated season."""

    team: str
    wins: int = 0
    losses: int = 0


def _seed_rank(team: str, seeds: list[str]) -> int:
    """Get a team's seed number (0-indexed position in seeds list)."""
    try:
        return seeds.index(team)
    except ValueError:
        return 99
