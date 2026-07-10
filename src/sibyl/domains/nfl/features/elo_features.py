"""Elo rating features for the NFL game model (v5).

The futures MC simulator's :class:`~sibyl.domains.nfl.futures.ratings.EloRatings`
is battle-tested but was never fed to the game model — this extractor closes
that gap (panel-ranked top-2 v5 feature family: proven signal, zero new data).

Point-in-time discipline: ratings for a game at ``(season, week)`` are built
by replaying every COMPLETED game strictly before it — ``season' < season``,
or ``season' == season AND week' < week`` — in (season, week) order, with the
EloRatings season-boundary regression applied between seasons. The game's own
result can never influence its own features (pinned by test). QB-move
offseason adjustments (``apply_offseason_adjustments``) are deliberately NOT
applied: they require external roster data this extractor doesn't read.

The walk-forward replay is cached per ``(season, week)`` snapshot, so a
training sweep over N games costs one ordered scan of the games table per
distinct week, not per game.

Features (5):
| Feature | Definition |
|---|---|
| elo_home | home team pregame rating |
| elo_away | away team pregame rating |
| elo_diff | elo_home − elo_away (no HFA — the model learns venue) |
| elo_win_prob_home | logistic win prob incl. the calibrated +48 HFA |
| elo_expected_spread | (elo_home + HFA − elo_away) / 25 |

A team with no history carries the 1500 default — a real prior, not an
absence, so no NaN is emitted for it. NaN appears only on extraction failure.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sibyl.domains.nfl.futures.ratings import EloRatings, GameResult

if TYPE_CHECKING:
    from sibyl.domains.nfl.db import NFLDatabase

logger = logging.getLogger(__name__)

#: The exact feature names this extractor emits.
ELO_FEATURES = (
    "elo_home",
    "elo_away",
    "elo_diff",
    "elo_win_prob_home",
    "elo_expected_spread",
)

# PIT-safe: completed games STRICTLY before (season, week), replay order.
# Preseason guard is defense-in-depth (the nflverse games ingest carries
# REG/WC/DIV/CON/SB only); kickoff + game_id tiebreakers make the sequential
# Elo replay DETERMINISTIC within a week (panel: PostgreSQL guarantees no
# ordering beyond the explicit ORDER BY columns).
_COMPLETED_GAMES_QUERY = """
SELECT season, week, home_team, away_team, home_score, away_score,
       COALESCE(game_type, 'REG') AS game_type
FROM games
WHERE home_score IS NOT NULL
  AND away_score IS NOT NULL
  AND COALESCE(game_type, 'REG') != 'PRE'
  AND (season < %s OR (season = %s AND week < %s))
ORDER BY season, week, kickoff, game_id
"""


class EloFeatureExtractor:
    """As-of Elo ratings as game features (orchestrator convention)."""

    def __init__(self, db: NFLDatabase) -> None:
        self.db = db
        # (season, week) → ratings snapshot {team: rating}. One snapshot per
        # distinct as-of point; the trainer sweeps weeks in order so this
        # stays small (≤ ~22 entries per season swept).
        self._snapshots: dict[tuple[int, int], dict[str, float]] = {}

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract pregame Elo features for one game; NaN only on failure."""
        try:
            ratings = self._ratings_asof(season, week)
        except Exception:
            logger.debug("elo_features: as-of replay failed for s%d w%d", season, week)
            return dict.fromkeys(ELO_FEATURES, float("nan"))

        elo = EloRatings(ratings=dict(ratings))
        home = elo.get_rating(home_team)
        away = elo.get_rating(away_team)
        return {
            "elo_home": float(home),
            "elo_away": float(away),
            "elo_diff": float(home - away),
            "elo_win_prob_home": float(elo.win_probability(home_team, away_team)),
            "elo_expected_spread": float(elo.expected_spread(home_team, away_team)),
        }

    def _ratings_asof(self, season: int, week: int) -> dict[str, float]:
        """Ratings snapshot from replaying all completed games before (season, week)."""
        key = (season, week)
        cached = self._snapshots.get(key)
        if cached is not None:
            return cached

        rows = self.db.fetch_all(_COMPLETED_GAMES_QUERY, (season, season, week))
        elo = EloRatings()
        by_season: dict[int, list[GameResult]] = {}
        for s, _w, home, away, hs, as_, gtype in rows or []:
            by_season.setdefault(int(s), []).append(
                GameResult(
                    home_team=home,
                    away_team=away,
                    home_score=int(hs),
                    away_score=int(as_),
                    game_type=str(gtype),
                )
            )
        # process_season applies the 1/3-to-mean regression at each boundary.
        for s in sorted(by_season):
            elo.process_season(by_season[s], season=s)

        snapshot = dict(elo.ratings)
        self._snapshots[key] = snapshot
        return snapshot

    def feature_names(self) -> list[str]:
        return list(ELO_FEATURES)
