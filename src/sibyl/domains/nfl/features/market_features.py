"""Market feature extraction for NFL betting analysis.

Extract betting line movement metrics between opening and closing lines
to detect sharp money, market consensus, and line value opportunities.

Features (12 total):
| Feature | Formula | Purpose |
|---------|---------|---------|
| spread_movement | close - open | Raw line change in points |
| total_movement | close_total - open_total | Total line change in points |
| spread_movement_pct | movement / abs(open) | Normalized change relative to open |
| movement_direction | sign(movement) | -1=toward favorite, 0=none, +1=toward dog |
| sharp_indicator | abs(movement) > 1.5 pts | Professional betting action flag |
| reverse_line_move | movement vs public | Indicates sharp counter-public action |
| consensus_spread | AVG across books | Market agreement (consensus price) |
| spread_dispersion | STDDEV across books | Market uncertainty/disagreement |
| total_dispersion | STDDEV(total) across books | Total market uncertainty |
| books_count | COUNT DISTINCT books | Market depth indicator |
| opening_consensus | AVG(open) across books | Opening market consensus |
| closing_vs_opening_consensus | closing - opening_consensus | Movement from opening consensus |

Temporal Safety:
All features use ONLY lines available BEFORE the game starts.
Opening lines represent early-week consensus; closing lines represent final market.

Sharp Money Indicators:
- Large movements (>1.5 pts) typically indicate sharp/professional action
- Movement AGAINST public betting patterns = sharps fading public
- Low dispersion + large movement = strong sharp consensus

Reference: /home/dro/rice/nfl-analytics/py/features/line_movement_features.py
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.domains.nfl.db import NFLDatabase

logger = logging.getLogger(__name__)


class MarketFeatureExtractor:
    """Extract line movement features comparing opening to closing lines.

    Workflow:
    1. Look up game_id from (home_team, away_team, season, week)
    2. Query odds_history for opening lines (market_type='opening')
    3. Query odds_history for closing lines (market_type='closing')
    4. Calculate movement, consensus, and dispersion metrics
    5. Return feature dictionary for game-level prediction

    Note: This module requires odds_history to have opening/closing data.
    Without opening/closing data, returns default neutral values.
    """

    SHARP_MOVEMENT_THRESHOLD = 1.5  # Points movement indicating sharp action
    MIN_BOOKS_FOR_CONSENSUS = 3  # Minimum books needed for reliable consensus

    def __init__(self, db: NFLDatabase) -> None:
        """Initialize market feature extractor.

        Args:
            db: NFLDatabase connection pool
        """
        self.db = db

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract market/betting features for a specific game.

        Args:
            home_team: Home team abbreviation (e.g., 'KC')
            away_team: Away team abbreviation (e.g., 'BUF')
            season: NFL season (e.g., 2024)
            week: Week number (1-18)

        Returns:
            Dictionary with 12 market movement features:
            - spread_movement (continuous): Change from open to close
            - total_movement (continuous): Total line change
            - spread_movement_pct (continuous): Percentage movement
            - movement_direction (categorical): -1/0/+1
            - sharp_indicator (binary): 1 if sharp movement detected
            - reverse_line_move (binary): 1 if movement against public
            - consensus_spread (continuous): Average closing spread
            - spread_dispersion (continuous): Closing spread std dev
            - total_dispersion (continuous): Closing total std dev
            - books_count (discrete): Number of bookmakers
            - opening_consensus (continuous): Average opening spread
            - closing_vs_opening_consensus (continuous): Movement from open consensus
        """
        # Step 1: Look up game_id
        game_id_row = self.db.fetch_one(
            """
            SELECT game_id FROM games
            WHERE home_team = %s
              AND away_team = %s
              AND season = %s
              AND week = %s
            LIMIT 1
            """,
            (home_team, away_team, season, week),
        )

        if not game_id_row:
            logger.debug(f"No game found for {away_team} @ {home_team} ({season} Week {week})")
            return self._get_default_features()

        game_id = game_id_row[0]

        # Step 2-4: Query opening and closing lines
        query = """
        WITH opening_lines AS (
            SELECT
                bookmaker,
                home_spread as open_spread,
                over_under as open_total
            FROM odds_history
            WHERE game_id = %s
              AND market_type = 'opening'
              AND home_spread IS NOT NULL
        ),
        closing_lines AS (
            SELECT
                bookmaker,
                home_spread as close_spread,
                over_under as close_total
            FROM odds_history
            WHERE game_id = %s
              AND market_type = 'closing'
              AND home_spread IS NOT NULL
        ),
        matched_lines AS (
            SELECT
                o.bookmaker,
                o.open_spread,
                c.close_spread,
                o.open_total,
                c.close_total,
                c.close_spread - o.open_spread as spread_movement,
                c.close_total - o.open_total as total_movement
            FROM opening_lines o
            JOIN closing_lines c ON o.bookmaker = c.bookmaker
        )
        SELECT
            -- Opening consensus
            AVG(open_spread) as opening_consensus,
            STDDEV(open_spread) as opening_dispersion,
            -- Closing consensus
            AVG(close_spread) as closing_consensus,
            STDDEV(close_spread) as closing_dispersion,
            -- Total consensus
            AVG(close_total) as closing_total_consensus,
            STDDEV(close_total) as total_dispersion,
            -- Movement
            AVG(spread_movement) as avg_spread_movement,
            AVG(total_movement) as avg_total_movement,
            -- Market depth
            COUNT(DISTINCT bookmaker) as books_count
        FROM matched_lines
        """

        row = self.db.fetch_one(query, (game_id, game_id))

        if not row or row[2] is None:  # closing_consensus is None
            logger.debug(f"No line movement data for {game_id}")
            return self._get_default_features()

        # Extract raw values
        (
            opening_consensus,
            opening_dispersion,
            closing_consensus,
            closing_dispersion,
            closing_total_consensus,
            total_dispersion,
            avg_spread_movement,
            avg_total_movement,
            books_count,
        ) = row

        # Convert to float, handle NULL
        opening_consensus = float(opening_consensus or 0)
        closing_consensus = float(closing_consensus or 0)
        spread_dispersion = float(closing_dispersion or 0)
        total_dispersion = float(total_dispersion or 0)
        spread_movement = float(avg_spread_movement or 0)
        total_movement = float(avg_total_movement or 0)
        books_count_int = int(books_count or 0)

        # Calculate derived features
        # Movement percentage (relative to opening line magnitude)
        if abs(opening_consensus) > 0.5:
            spread_movement_pct = spread_movement / abs(opening_consensus)
        else:
            spread_movement_pct = 0.0

        # Movement direction: +1 = moved toward underdog, -1 = toward favorite, 0 = no move
        if abs(spread_movement) < 0.25:
            movement_direction = 0
        elif spread_movement > 0:
            movement_direction = 1  # Moved toward underdog (line got bigger)
        else:
            movement_direction = -1  # Moved toward favorite (line got smaller)

        # Sharp indicator: significant movement suggests professional action
        sharp_indicator = 1.0 if abs(spread_movement) > self.SHARP_MOVEMENT_THRESHOLD else 0.0

        # Reverse line move: movement + low dispersion = strong signal
        # High confidence when books agree and move together
        reverse_line_move = (
            1.0
            if (
                abs(spread_movement) >= 1.0
                and spread_dispersion < 0.5
                and books_count_int >= self.MIN_BOOKS_FOR_CONSENSUS
            )
            else 0.0
        )

        # Consensus movement from opening
        closing_vs_opening = closing_consensus - opening_consensus

        features = {
            "spread_movement": spread_movement,
            "total_movement": total_movement,
            "spread_movement_pct": spread_movement_pct,
            "movement_direction": float(movement_direction),
            "sharp_indicator": sharp_indicator,
            "reverse_line_move": reverse_line_move,
            "consensus_spread": closing_consensus,
            "spread_dispersion": spread_dispersion,
            "total_dispersion": total_dispersion,
            "books_count": float(books_count_int),
            "opening_consensus": opening_consensus,
            "closing_vs_opening_consensus": closing_vs_opening,
        }

        logger.debug(
            f"Line movement for {game_id}: "
            f"movement={spread_movement:+.1f}, "
            f"sharp={sharp_indicator}, "
            f"books={books_count_int}"
        )

        return features

    def _get_default_features(self) -> dict[str, float]:
        """Return default features when extraction fails.

        Assumes neutral/zero line movement (no sharp action detected).
        """
        # Return NaN for missing market data so the model can distinguish
        # "no line movement" (0.0) from "no data available" (NaN).
        # XGBoost handles NaN natively via its sparsity-aware split algo.
        nan = float("nan")
        return {
            "spread_movement": nan,
            "total_movement": nan,
            "spread_movement_pct": nan,
            "movement_direction": nan,
            "sharp_indicator": nan,
            "reverse_line_move": nan,
            "consensus_spread": nan,
            "spread_dispersion": nan,
            "total_dispersion": nan,
            "books_count": nan,
            "opening_consensus": nan,
            "closing_vs_opening_consensus": nan,
        }
