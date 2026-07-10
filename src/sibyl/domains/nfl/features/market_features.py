"""Market feature extraction for NFL betting analysis — OPENING LINES ONLY.

NFL v5 leakage fix (2026-07-10, panel-ruled): the previous 12-feature version
of this extractor read the SAME game's CLOSING lines from ``odds_history`` —
``consensus_spread`` (v4's #2 feature by importance) was literally
AVG(closing home_spread) of the game being predicted, and every movement/
sharp/dispersion feature derived from the open→close delta. Two defects:

1. **Target-adjacent leakage**: training saw the game's own closing consensus
   (the market's final pre-kick estimate of the outcome), inflating holdout
   metrics — v4's 0.625 acc / 0.677 AUC are partly the closing line restated.
2. **Train/serve starvation**: live prediction runs BEFORE close, the
   open×close JOIN came back empty, and the extractor defaulted EVERYTHING —
   including ``opening_consensus``, which does exist pre-game. Live
   predictions never received ANY market feature.

This version queries opening lines exclusively. Opening lines are posted
days before kickoff and are available identically at training and serving
time — no as-of reconstruction needed.

Features (5 total):
| Feature | Formula | Purpose |
|---------|---------|---------|
| opening_consensus | AVG(open spread) | Opening consensus (name+semantics unchanged) |
| opening_spread_dispersion | STDDEV(open spread) | Market disagreement at open |
| opening_total_consensus | AVG(open total) | Totals consensus (new — head had no prior) |
| opening_total_dispersion | STDDEV(open total) | Totals disagreement at open |
| opening_books_count | COUNT(DISTINCT bookmaker) | Market depth at open |

Removed (closing-derived — leakage): spread_movement, total_movement,
spread_movement_pct, movement_direction, sharp_indicator, reverse_line_move,
consensus_spread, spread_dispersion, total_dispersion,
closing_vs_opening_consensus, books_count (required matched closing rows).
A v4 model serving with those names pinned in feature_names.json receives
NaN for them — exactly what it already received live (the defaults were NaN),
while ``opening_consensus`` now un-starves with real values.

Temporal safety: the SQL touches ``market_type = 'opening'`` rows only. The
leakage-audit test pins this structurally (no 'closing' token in the query).

Missing data is NaN, never 0.0 — a zero consensus spread asserts "pick'em",
which is a statement, not an absence. XGBoost handles NaN natively.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.domains.nfl.db import NFLDatabase

logger = logging.getLogger(__name__)

#: The exact feature names this extractor emits (import in tests/trainer docs).
OPENING_MARKET_FEATURES = (
    "opening_consensus",
    "opening_spread_dispersion",
    "opening_total_consensus",
    "opening_total_dispersion",
    "opening_books_count",
)

# The SQL is a module-level constant so the leakage-audit test can assert
# structurally that no closing-line token can creep back in.
_OPENING_LINES_QUERY = """
SELECT
    AVG(home_spread)              AS opening_consensus,
    STDDEV(home_spread)           AS opening_spread_dispersion,
    AVG(over_under)               AS opening_total_consensus,
    STDDEV(over_under)            AS opening_total_dispersion,
    COUNT(DISTINCT bookmaker)     AS opening_books_count
FROM odds_history
WHERE game_id = %s
  AND market_type = 'opening'
  AND home_spread IS NOT NULL
"""


class MarketFeatureExtractor:
    """Extract opening-line market features for one game.

    Workflow:
    1. Look up game_id from (home_team, away_team, season, week)
    2. Query odds_history OPENING lines only
    3. Return consensus/dispersion/depth features; NaN when absent
    """

    def __init__(self, db: NFLDatabase) -> None:
        self.db = db

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract opening-line market features for a specific game.

        Args:
            home_team: Home team abbreviation (e.g., 'KC')
            away_team: Away team abbreviation (e.g., 'BUF')
            season: NFL season (e.g., 2025)
            week: Week number (1-18)

        Returns:
            Dict of the 5 OPENING_MARKET_FEATURES; every value NaN when the
            game or its opening lines are absent (never fabricated zeros).
        """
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

        row = self.db.fetch_one(_OPENING_LINES_QUERY, (game_id_row[0],))
        # opening_consensus is NULL when zero opening rows matched.
        if not row or row[0] is None:
            logger.debug(f"No opening lines for {game_id_row[0]}")
            return self._get_default_features()

        (
            opening_consensus,
            opening_spread_dispersion,
            opening_total_consensus,
            opening_total_dispersion,
            opening_books_count,
        ) = row

        nan = float("nan")
        return {
            "opening_consensus": float(opening_consensus),
            # STDDEV is NULL with a single book — honest NaN, not 0 agreement.
            "opening_spread_dispersion": (
                float(opening_spread_dispersion) if opening_spread_dispersion is not None else nan
            ),
            "opening_total_consensus": (
                float(opening_total_consensus) if opening_total_consensus is not None else nan
            ),
            "opening_total_dispersion": (
                float(opening_total_dispersion) if opening_total_dispersion is not None else nan
            ),
            "opening_books_count": float(opening_books_count or 0),
        }

    def _get_default_features(self) -> dict[str, float]:
        """All-NaN feature dict when the game or its opening lines are absent.

        NaN (not 0.0): a zero spread means "pick'em" — a market statement the
        data never made. XGBoost's sparsity-aware splits handle NaN natively.
        """
        nan = float("nan")
        return dict.fromkeys(OPENING_MARKET_FEATURES, nan)
