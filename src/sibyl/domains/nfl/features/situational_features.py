"""Situational Feature Extractor for NFL games.

Extracts ~27 features covering:
- Primetime game slots (TNF, SNF, MNF)
- Coaching continuity (OC, DC, HC)
- Rest and bye weeks
- Injury severity and key position impacts

Based on nfl-analytics reference:
- py/features/primetime_features.py
- py/features/oc_features.py
- py/features/dc_features.py
"""

from __future__ import annotations

import logging

from sibyl.domains.nfl.db import NFLDatabase

logger = logging.getLogger(__name__)

# Slot encoding: TNF=1, SNF=2, MNF=3, LATE_AFTERNOON=4, EARLY_SUNDAY=5, OTHER=0
SLOT_MAP = {"TNF": 1, "SNF": 2, "MNF": 3, "LATE_AFTERNOON": 4, "EARLY_SUNDAY": 5, "OTHER": 0}

# Injury severity weights by status
INJURY_STATUS_WEIGHTS = {
    "out": 1.0,
    "doubtful": 0.7,
    "questionable": 0.4,
    "probable": 0.2,
}

# Key position weights for injury impact
POSITION_WEIGHTS = {
    "QB": 3.0,
    "WR": 1.5,
    "RB": 1.2,
    "TE": 1.2,
    "OL": 1.3,
    "DL": 1.3,
    "LB": 1.2,
    "CB": 1.4,
    "S": 1.1,
}


class SituationalFeatureExtractor:
    """Extract situational features for NFL game prediction.

    Provides ~27 features covering primetime, coaching, rest, and injuries.
    """

    def __init__(self, db: NFLDatabase) -> None:
        """Initialize extractor with database connection.

        Args:
            db: NFLDatabase instance for querying game data.
        """
        self.db = db

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract all 27 situational features for a game.

        Args:
            home_team: Home team abbreviation (e.g., 'KC')
            away_team: Away team abbreviation (e.g., 'BUF')
            season: Season year (e.g., 2024)
            week: Week number (1-18)

        Returns:
            Dictionary with 27 features:
            - 9 primetime features
            - 9 coaching features (3 home + 3 away + 3 differential)
            - 6 rest features (3 home + 3 away)
            - 3 injury features
        """
        # Build game_id for primetime lookup
        game_id = f"{season}_{week:02d}_{away_team}_{home_team}"

        # Extract feature groups
        primetime = self._primetime_features(game_id)
        home_coaching = self._coaching_features(home_team, season)
        away_coaching = self._coaching_features(away_team, season)
        home_rest = self._rest_features(home_team, season, week)
        away_rest = self._rest_features(away_team, season, week)
        home_injury = self._injury_features(home_team, season, week)
        away_injury = self._injury_features(away_team, season, week)

        # Combine all features
        features = {
            # Primetime (9 features)
            **primetime,
            # Coaching (9 features: 3 home + 3 away + 3 differential)
            "home_oc_continuity": home_coaching["oc_continuity"],
            "home_dc_continuity": home_coaching["dc_continuity"],
            "home_hc_new": home_coaching["hc_new"],
            "away_oc_continuity": away_coaching["oc_continuity"],
            "away_dc_continuity": away_coaching["dc_continuity"],
            "away_hc_new": away_coaching["hc_new"],
            "coaching_stability_diff": (
                home_coaching["oc_continuity"]
                + home_coaching["dc_continuity"]
                - away_coaching["oc_continuity"]
                - away_coaching["dc_continuity"]
            ),
            "oc_continuity_diff": home_coaching["oc_continuity"] - away_coaching["oc_continuity"],
            "dc_continuity_diff": home_coaching["dc_continuity"] - away_coaching["dc_continuity"],
            # Rest (6 features: 3 home + 3 away)
            "home_days_since_last_game": home_rest["days_since_last_game"],
            "home_is_short_week": home_rest["is_short_week"],
            "home_is_post_bye": home_rest["is_post_bye"],
            "away_days_since_last_game": away_rest["days_since_last_game"],
            "away_is_short_week": away_rest["is_short_week"],
            "away_is_post_bye": away_rest["is_post_bye"],
            # Injury (3 features)
            "home_injury_severity": home_injury["injury_severity"],
            "away_injury_severity": away_injury["injury_severity"],
            "injury_advantage": home_injury["injury_severity"]
            - away_injury["injury_severity"],  # Negative = home advantage
        }

        return features

    def _primetime_features(self, game_id: str) -> dict[str, float]:
        """Extract 9 primetime game features.

        Features:
        - is_thursday_night: TNF flag
        - is_sunday_night: SNF flag
        - is_monday_night: MNF flag
        - is_primetime: Any primetime game
        - game_slot: Encoded slot (TNF=1, SNF=2, MNF=3, LATE_AFTERNOON=4, EARLY_SUNDAY=5, OTHER=0)
        - is_early_sunday: Early window flag
        - is_late_afternoon: Late afternoon flag
        - is_national_broadcast: National broadcast flag
        - is_tnf_home_disadvantage: TNF home disadvantage flag

        Args:
            game_id: NFL game identifier (e.g., '2024_01_KC_BUF')

        Returns:
            Dictionary of 9 primetime features.
        """
        query = """
        SELECT
            game_id,
            kickoff,
            EXTRACT(DOW FROM kickoff AT TIME ZONE 'US/Eastern') as day_of_week,
            EXTRACT(HOUR FROM kickoff AT TIME ZONE 'US/Eastern') as kickoff_hour
        FROM games
        WHERE game_id = %s;
        """

        row = self.db.fetch_one(query, (game_id,))

        if not row:
            logger.warning(f"Game {game_id} not found, returning neutral primetime features")
            return self._neutral_primetime_features()

        game_id_val, kickoff, day_of_week, kickoff_hour = row

        # Cast to int (may be Decimal from psycopg2)
        day_of_week = int(day_of_week) if day_of_week is not None else -1
        kickoff_hour = int(kickoff_hour) if kickoff_hour is not None else -1

        # Detect primetime slots
        # TNF: Thursday evening (DOW=4, hour >= 19)
        is_thursday_night = day_of_week == 4 and kickoff_hour >= 19

        # MNF: Monday evening (DOW=1, hour >= 19)
        is_monday_night = day_of_week == 1 and kickoff_hour >= 19

        # SNF: Sunday evening (DOW=0, hour >= 19)
        is_sunday_night = day_of_week == 0 and kickoff_hour >= 19

        # Any primetime
        is_primetime = is_thursday_night or is_monday_night or is_sunday_night

        # Early Sunday (1pm ET window): Sunday, hour 12-15 (12pm-3pm)
        is_early_sunday = day_of_week == 0 and 12 <= kickoff_hour <= 15

        # Late afternoon (4pm ET window): Sunday, hour 16-18
        is_late_afternoon = day_of_week == 0 and 16 <= kickoff_hour <= 18

        # Determine game slot
        if is_thursday_night:
            game_slot = "TNF"
        elif is_sunday_night:
            game_slot = "SNF"
        elif is_monday_night:
            game_slot = "MNF"
        elif is_late_afternoon:
            game_slot = "LATE_AFTERNOON"
        elif is_early_sunday:
            game_slot = "EARLY_SUNDAY"
        else:
            game_slot = "OTHER"

        # National broadcast (primetime games are nationally broadcast)
        is_national_broadcast = is_primetime

        # TNF home disadvantage (short rest)
        is_tnf_home_disadvantage = is_thursday_night

        return {
            "is_thursday_night": float(is_thursday_night),
            "is_sunday_night": float(is_sunday_night),
            "is_monday_night": float(is_monday_night),
            "is_primetime": float(is_primetime),
            "game_slot": float(SLOT_MAP[game_slot]),
            "is_early_sunday": float(is_early_sunday),
            "is_late_afternoon": float(is_late_afternoon),
            "is_national_broadcast": float(is_national_broadcast),
            "is_tnf_home_disadvantage": float(is_tnf_home_disadvantage),
        }

    def _coaching_features(self, team: str, season: int) -> dict[str, float]:
        """Extract 3 coaching features for a team.

        Features:
        - oc_continuity: 1 if same OC as last season
        - oc_new: 1 if new OC (inverse of continuity)
        - dc_continuity: 1 if same DC as last season
        - dc_new: 1 if new DC
        - hc_new: 1 if new head coach

        Args:
            team: Team abbreviation
            season: Season year

        Returns:
            Dictionary with 3 coaching features.
        """
        # Query OC continuity
        oc_query = """
        SELECT
            current.offensive_coordinator as current_oc,
            prior.offensive_coordinator as prior_oc,
            CASE
                WHEN current.offensive_coordinator IS NOT NULL
                     AND prior.offensive_coordinator IS NOT NULL
                     AND current.offensive_coordinator = prior.offensive_coordinator
                THEN 1
                ELSE 0
            END as oc_continuity
        FROM coaching_staff current
        LEFT JOIN coaching_staff prior ON
            current.team = prior.team
            AND prior.season = current.season - 1
        WHERE current.team = %s
          AND current.season = %s
        LIMIT 1;
        """

        oc_row = self.db.fetch_one(oc_query, (team, season))
        oc_continuity = float(oc_row[2]) if oc_row else 0.0

        # Query DC continuity
        dc_query = """
        SELECT
            current.defensive_coordinator as current_dc,
            prior.defensive_coordinator as prior_dc,
            CASE
                WHEN current.defensive_coordinator IS NOT NULL
                     AND prior.defensive_coordinator IS NOT NULL
                     AND current.defensive_coordinator = prior.defensive_coordinator
                THEN 1
                ELSE 0
            END as dc_continuity
        FROM coaching_staff current
        LEFT JOIN coaching_staff prior ON
            current.team = prior.team
            AND prior.season = current.season - 1
        WHERE current.team = %s
          AND current.season = %s
        LIMIT 1;
        """

        dc_row = self.db.fetch_one(dc_query, (team, season))
        dc_continuity = float(dc_row[2]) if dc_row else 0.0

        # Query HC continuity
        hc_query = """
        SELECT
            current.head_coach as current_hc,
            prior.head_coach as prior_hc,
            CASE
                WHEN current.head_coach IS NOT NULL
                     AND prior.head_coach IS NOT NULL
                     AND current.head_coach = prior.head_coach
                THEN 1
                ELSE 0
            END as hc_continuity
        FROM coaching_staff current
        LEFT JOIN coaching_staff prior ON
            current.team = prior.team
            AND prior.season = current.season - 1
        WHERE current.team = %s
          AND current.season = %s
        LIMIT 1;
        """

        hc_row = self.db.fetch_one(hc_query, (team, season))
        hc_continuity = float(hc_row[2]) if hc_row else 1.0  # Default to continuity

        return {
            "oc_continuity": oc_continuity,
            "oc_new": 1.0 - oc_continuity,
            "dc_continuity": dc_continuity,
            "dc_new": 1.0 - dc_continuity,
            "hc_new": 1.0 - hc_continuity,
        }

    def _rest_features(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract 3 rest features for a team.

        Features:
        - days_since_last_game: Days since last game (7=normal, 14=bye, 4=short week)
        - is_short_week: 1 if <6 days rest (TNF)
        - is_long_week: 1 if >9 days rest (bye or mini-bye)
        - is_post_bye: 1 if coming off bye week

        Args:
            team: Team abbreviation
            season: Season year
            week: Current week number

        Returns:
            Dictionary with 3 rest features.
        """
        # Find last week this team played
        last_game_query = """
        SELECT MAX(week) as last_week
        FROM games
        WHERE season = %s
          AND week < %s
          AND (home_team = %s OR away_team = %s);
        """

        row = self.db.fetch_one(last_game_query, (season, week, team, team))
        last_week = row[0] if row and row[0] is not None else None

        if last_week is None:
            # Season opener (week 1) or no previous game found.
            # For week 1, teams typically have ~200 days rest since the
            # previous season.  Using 10.0 as a "normal long rest" proxy
            # avoids the misleading 0.0 (which looks like a back-to-back).
            default_rest = 10.0 if week == 1 else 0.0
            return {
                "days_since_last_game": default_rest,
                "is_short_week": 0.0,
                "is_long_week": 1.0 if week == 1 else 0.0,
                "is_post_bye": 0.0,
            }

        # Calculate days since last game
        # Normal week: 7 days, bye week: 14 days, short week (TNF): 4 days
        week_diff = week - last_week
        days_since_last_game = week_diff * 7.0

        # Check if current game is on a short week (TNF)
        # If current game is Thursday, subtract 3 days
        current_game_query = """
        SELECT EXTRACT(DOW FROM kickoff AT TIME ZONE 'US/Eastern') as day_of_week
        FROM games
        WHERE season = %s
          AND week = %s
          AND (home_team = %s OR away_team = %s)
        LIMIT 1;
        """

        current_row = self.db.fetch_one(current_game_query, (season, week, team, team))
        if current_row and current_row[0] is not None:
            current_dow = int(current_row[0])
            if current_dow == 4:  # Thursday
                days_since_last_game -= 3  # Thursday vs Sunday = 4 days not 7
            elif current_dow == 1:  # Monday
                days_since_last_game += 1  # Monday vs Sunday = 8 days not 7

        # Check if previous game was on a long week (Monday)
        prev_game_dow_query = """
        SELECT EXTRACT(DOW FROM kickoff AT TIME ZONE 'US/Eastern') as day_of_week
        FROM games
        WHERE season = %s
          AND week = %s
          AND (home_team = %s OR away_team = %s)
        LIMIT 1;
        """

        prev_row = self.db.fetch_one(prev_game_dow_query, (season, last_week, team, team))
        if prev_row and prev_row[0] is not None:
            prev_dow = int(prev_row[0])
            if prev_dow == 1:  # Previous game was Monday
                days_since_last_game -= 1  # Monday to Sunday = 6 days not 7

        is_short_week = days_since_last_game < 6
        is_long_week = days_since_last_game > 9
        is_post_bye = week_diff >= 2  # Bye week means 2+ weeks between games

        return {
            "days_since_last_game": float(days_since_last_game),
            "is_short_week": float(is_short_week),
            "is_long_week": float(is_long_week),
            "is_post_bye": float(is_post_bye),
        }

    def _injury_features(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract 3 injury features for a team.

        Features:
        - injury_severity: Weighted sum of injury severity (0-10 scale)
        - qb_out: 1 if QB is out/injured
        - key_position_injuries: Count of key position injuries weighted by importance

        Args:
            team: Team abbreviation
            season: Season year
            week: Current week number

        Returns:
            Dictionary with 3 injury features.
        """
        # Query injuries for this team-week
        injury_query = """
        SELECT
            full_name,
            position,
            report_status,
            report_primary_injury
        FROM injuries
        WHERE team = %s
          AND season = %s
          AND week = %s;
        """

        rows = self.db.fetch_all(injury_query, (team, season, week))

        if not rows:
            return {
                "injury_severity": 0.0,
                "qb_out": 0.0,
                "key_position_injuries": 0.0,
            }

        injury_severity = 0.0
        qb_out = 0.0
        key_position_injuries = 0.0

        for player_name, position, status, injury_type in rows:
            # Get severity weight for this status
            status_lower = status.lower() if status else "unknown"
            severity_weight = INJURY_STATUS_WEIGHTS.get(status_lower, 0.0)

            # Get position weight
            position_weight = POSITION_WEIGHTS.get(position, 1.0)

            # Add to injury severity (weighted by position and status)
            injury_severity += severity_weight * position_weight

            # Check for QB injury — only flag as "out" for out (1.0) or
            # doubtful (0.7) statuses; questionable/probable QBs usually play.
            if position == "QB" and severity_weight >= 0.7:
                qb_out = 1.0

            # Count key position injuries (weighted)
            if position_weight > 1.0:
                key_position_injuries += severity_weight

        return {
            "injury_severity": injury_severity,
            "qb_out": qb_out,
            "key_position_injuries": key_position_injuries,
        }

    def _neutral_primetime_features(self) -> dict[str, float]:
        """Return neutral primetime features when game not found."""
        return {
            "is_thursday_night": 0.0,
            "is_sunday_night": 0.0,
            "is_monday_night": 0.0,
            "is_primetime": 0.0,
            "game_slot": 0.0,  # OTHER
            "is_early_sunday": 0.0,
            "is_late_afternoon": 0.0,
            "is_national_broadcast": 0.0,
            "is_tnf_home_disadvantage": 0.0,
        }
