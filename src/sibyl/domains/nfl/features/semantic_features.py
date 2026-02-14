"""Semantic feature extraction for NFL betting models.

Extracts ~38 LLM-derived features from news articles stored in the semantic_news table.

Features per team (17 each = 34 total):
- sentiment_24h: Sentiment from last 24h
- sentiment_7d: 7-day rolling sentiment
- sentiment_trend: Direction of sentiment change
- sentiment_confidence: LLM confidence in sentiment
- injury_mentions: Count of injury-related mentions
- injury_severity: Estimated injury severity from NER
- key_player_risk: Probability a key player is out
- media_buzz_volume: Number of articles
- media_buzz_trend: Change in article volume
- coaching_mentions: Coaching change/strategy mentions
- overreaction_indicator: Public sentiment vs expected
- sentiment_velocity: Rate of sentiment change
- sentiment_acceleration: Acceleration of change
- sentiment_halflife: Half-life decay of sentiment
- injury_ner_count: NER-extracted injury count
- injury_ner_severity: NER severity score
- narrative_momentum: Narrative strength indicator

Matchup features (4):
- sentiment_differential: home - away sentiment
- injury_advantage: relative injury health
- media_ratio: home vs away coverage
- narrative_momentum_diff: narrative advantage
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)


class SemanticFeatureExtractor:
    """Extract semantic features from news and LLM analysis.

    Gracefully degrades when:
    - LLM backend unavailable (llm_backend="none")
    - semantic_news table empty
    - Database connection fails

    Returns NaN for all features in degraded mode (XGBoost handles NaN natively).
    """

    FEATURE_COUNT = 38  # 17 per team × 2 + 4 matchup

    # Temporal decay parameters
    HALF_LIFE_DAYS = 3.0  # Sentiment half-life (3 days)
    DECAY_LAMBDA = math.log(2) / HALF_LIFE_DAYS  # λ = 0.231 per day

    def __init__(self, db: Any, llm_backend: str = "ollama") -> None:
        """Initialize semantic feature extractor.

        Args:
            db: NFLDatabase instance
            llm_backend: "ollama", "mlx", or "none" (none disables LLM inference)
        """
        self.db = db
        self.llm_backend = llm_backend
        self._llm_available = llm_backend != "none"

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract ~38 semantic features for a matchup.

        Args:
            home_team: Home team abbreviation (e.g., "KC")
            away_team: Away team abbreviation (e.g., "BUF")
            season: Season year
            week: Week number

        Returns:
            Dictionary with 38 semantic features (all NaN if unavailable)
        """
        # Default to all NaN (graceful degradation)
        features = self._get_default_features()

        if not self._llm_available:
            logger.debug("LLM backend disabled, returning NaN for all semantic features")
            return features

        try:
            # Extract per-team features
            home_features = self._extract_team_features(home_team, season, week)
            away_features = self._extract_team_features(away_team, season, week)

            # Populate home team features (sem_home_*)
            for key, value in home_features.items():
                features[f"sem_home_{key}"] = value

            # Populate away team features (sem_away_*)
            for key, value in away_features.items():
                features[f"sem_away_{key}"] = value

            # Compute matchup differentials
            features["sem_sentiment_differential"] = (
                home_features["sentiment_24h"] - away_features["sentiment_24h"]
            )
            features["sem_injury_advantage"] = (
                away_features["injury_severity"] - home_features["injury_severity"]
            )  # Positive = home advantage

            # Media ratio (avoid division by zero)
            home_buzz = home_features["media_buzz_volume"]
            away_buzz = away_features["media_buzz_volume"]
            if not math.isnan(away_buzz) and away_buzz > 0:
                features["sem_media_ratio"] = home_buzz / away_buzz
            else:
                features["sem_media_ratio"] = float("nan")

            # Narrative momentum differential
            features["sem_narrative_momentum_diff"] = (
                home_features["narrative_momentum"] - away_features["narrative_momentum"]
            )

        except Exception as e:
            logger.warning(f"Semantic feature extraction failed: {e}", exc_info=True)
            # Return all NaN on error
            return self._get_default_features()

        return features

    def _extract_team_features(self, team: str, season: int, week: int) -> dict[str, float]:
        """Extract 17 features for a single team.

        Args:
            team: Team abbreviation
            season: Season year
            week: Week number

        Returns:
            Dictionary with 17 team features (NaN if unavailable)
        """
        # Default to NaN
        features = {
            "sentiment_24h": float("nan"),
            "sentiment_7d": float("nan"),
            "sentiment_trend": float("nan"),
            "sentiment_confidence": float("nan"),
            "injury_mentions": float("nan"),
            "injury_severity": float("nan"),
            "key_player_risk": float("nan"),
            "media_buzz_volume": float("nan"),
            "media_buzz_trend": float("nan"),
            "coaching_mentions": float("nan"),
            "overreaction_indicator": float("nan"),
            "sentiment_velocity": float("nan"),
            "sentiment_acceleration": float("nan"),
            "sentiment_halflife": float("nan"),
            "injury_ner_count": float("nan"),
            "injury_ner_severity": float("nan"),
            "narrative_momentum": float("nan"),
        }

        try:
            # Query semantic_news table
            query = """
                SELECT headline, body, sentiment_score, injury_mentions, published_at
                FROM semantic_news
                WHERE team = %s AND season = %s AND week = %s
                  AND published_at < NOW()  -- Temporal safety
                ORDER BY published_at DESC
                LIMIT 50;
            """
            rows = self.db.fetch_all(query, (team, season, week))

            if not rows:
                logger.debug(f"No semantic news data for {team} S{season}W{week}")
                return features

            # Process news articles
            now = datetime.now(timezone.utc)
            sentiments: list[tuple[datetime, float]] = []
            injury_count = 0
            coaching_count = 0

            for headline, body, sentiment_score, injury_mentions_col, published_at in rows:
                # Extract sentiment (with temporal decay)
                if sentiment_score is not None:
                    sentiments.append((published_at, sentiment_score))

                # Count injury mentions
                if injury_mentions_col and injury_mentions_col > 0:
                    injury_count += injury_mentions_col

                # Count coaching mentions (heuristic)
                text = (headline or "") + " " + (body or "")
                if any(
                    keyword in text.lower()
                    for keyword in ["coach", "coordinator", "fired", "hired", "scheme"]
                ):
                    coaching_count += 1

            # Compute features
            if sentiments:
                features.update(self._compute_sentiment_features(sentiments, now))

            features["injury_mentions"] = float(injury_count)
            features["coaching_mentions"] = float(coaching_count)
            features["media_buzz_volume"] = min(1.0, len(rows) / 20.0)  # Normalize to 0-1

            # --- Heuristic fallbacks (non-LLM) ---
            # Group articles by time window
            count_24h = 0
            count_7d = 0
            for _, _, _, _, published_at in rows:
                if published_at is not None:
                    age = (now - published_at).total_seconds()
                    if age < 24 * 3600:
                        count_24h += 1
                    if age < 7 * 86400:
                        count_7d += 1

            # media_buzz_trend: rate of coverage relative to average
            daily_avg = max(1, count_7d) / 7.0
            features["media_buzz_trend"] = (count_24h / max(1.0, daily_avg)) - 1.0

            # injury_severity: keyword-weighted severity from article text
            total_severity = 0.0
            injury_articles = 0
            injury_ner_count = 0
            injury_ner_severity = 0.0
            qb_injury_articles = 0

            status_weights = {"out": 3.0, "doubtful": 2.0, "questionable": 1.0, "probable": 0.5}
            # Pattern for player names near injury keywords
            injury_pattern = re.compile(
                r"(injur|hurt|sideline|hamstring|ankle|knee|concuss|ACL|MCL|shoulder|fracture)",
                re.IGNORECASE,
            )
            qb_pattern = re.compile(
                r"\b(quarterback|QB|qb)\b", re.IGNORECASE
            )

            for headline, body, _, inj_mentions, _ in rows:
                text = ((headline or "") + " " + (body or "")).lower()

                # Keyword-weighted injury severity
                for status, weight in status_weights.items():
                    if status in text:
                        total_severity += weight
                        injury_articles += 1

                # NER heuristic: count injury-keyword matches
                matches = injury_pattern.findall(text)
                if matches:
                    injury_ner_count += len(matches)
                    # Severity ~ number of injury keywords per article
                    injury_ner_severity += min(3.0, len(matches))

                # QB risk heuristic
                if qb_pattern.search(text) and injury_pattern.search(text):
                    qb_injury_articles += 1

            # Normalize injury_severity to 0-1 (cap at 10 max articles)
            features["injury_severity"] = min(
                1.0, total_severity / max(1.0, min(len(rows), 10) * 3.0)
            )

            # NER heuristic features
            features["injury_ner_count"] = float(injury_ner_count)
            features["injury_ner_severity"] = min(
                1.0, injury_ner_severity / max(1.0, len(rows))
            )

            # key_player_risk: QB injury mentions / total articles
            features["key_player_risk"] = min(
                1.0, qb_injury_articles / max(1.0, len(rows))
            )

            # overreaction_indicator: |sentiment_24h - sentiment_7d| / max(0.01, |sentiment_7d|)
            s24 = features.get("sentiment_24h", float("nan"))
            s7d = features.get("sentiment_7d", float("nan"))
            if not math.isnan(s24) and not math.isnan(s7d):
                features["overreaction_indicator"] = abs(s24 - s7d) / max(0.01, abs(s7d))
            else:
                features["overreaction_indicator"] = 0.0

            # narrative_momentum: sentiment_trend × media_buzz_volume
            trend = features.get("sentiment_trend", float("nan"))
            buzz = features.get("media_buzz_volume", 0.0)
            if not math.isnan(trend):
                features["narrative_momentum"] = trend * buzz
            else:
                features["narrative_momentum"] = 0.0

        except Exception as e:
            logger.warning(f"Failed to extract features for {team}: {e}")

        return features

    def _compute_sentiment_features(
        self, sentiments: list[tuple[datetime, float]], as_of: datetime
    ) -> dict[str, float]:
        """Compute sentiment features with temporal decay.

        Uses exponential decay: weight(t) = e^(-λ × days_old)
        where λ = ln(2) / half_life (half_life = 3 days)

        Args:
            sentiments: List of (published_at, sentiment_score) tuples
            as_of: Reference time for decay calculation

        Returns:
            Dictionary with sentiment_24h, sentiment_7d, sentiment_trend, etc.
        """
        features = {
            "sentiment_24h": float("nan"),
            "sentiment_7d": float("nan"),
            "sentiment_trend": float("nan"),
            "sentiment_confidence": float("nan"),
            "sentiment_velocity": float("nan"),
            "sentiment_acceleration": float("nan"),
            "sentiment_halflife": float("nan"),
        }

        if not sentiments:
            return features

        # Sort by time (oldest first for velocity calculation)
        sentiments_sorted = sorted(sentiments, key=lambda x: x[0])

        # 24-hour weighted average (with decay)
        recent_24h = [
            (pub_time, score)
            for pub_time, score in sentiments_sorted
            if (as_of - pub_time).total_seconds() < 24 * 3600
        ]

        if recent_24h:
            weighted_sum = 0.0
            weight_sum = 0.0
            for pub_time, score in recent_24h:
                days_old = (as_of - pub_time).total_seconds() / 86400
                weight = math.exp(-self.DECAY_LAMBDA * days_old)
                weighted_sum += score * weight
                weight_sum += weight

            features["sentiment_24h"] = weighted_sum / weight_sum if weight_sum > 0 else 0.0
            features["sentiment_confidence"] = min(1.0, weight_sum / 5.0)  # Normalize

        # 7-day average (for trend calculation)
        recent_7d = [
            (pub_time, score)
            for pub_time, score in sentiments_sorted
            if (as_of - pub_time).total_seconds() < 7 * 86400
        ]

        if recent_7d:
            avg_7d = sum(score for _, score in recent_7d) / len(recent_7d)
            features["sentiment_7d"] = avg_7d

            # Trend: difference between 24h and 7d
            if not math.isnan(features["sentiment_24h"]):
                features["sentiment_trend"] = features["sentiment_24h"] - avg_7d

        # Velocity and acceleration (finite differences)
        if len(sentiments_sorted) >= 3:
            # Use most recent 3 points for derivatives
            scores = [score for _, score in sentiments_sorted[-3:]]
            # Velocity: (s[n] - s[n-2]) / 2h (central difference)
            features["sentiment_velocity"] = (scores[-1] - scores[-3]) / 2.0
            # Acceleration: s[n] - 2*s[n-1] + s[n-2]
            features["sentiment_acceleration"] = scores[-1] - 2 * scores[-2] + scores[-3]

        # Half-life: days since peak absolute sentiment
        max_idx = max(
            range(len(sentiments_sorted)), key=lambda i: abs(sentiments_sorted[i][1])
        )
        days_since_peak = (as_of - sentiments_sorted[max_idx][0]).total_seconds() / 86400
        features["sentiment_halflife"] = min(1.0, days_since_peak / 7.0)  # Normalize

        return features

    def _get_default_features(self) -> dict[str, float]:
        """Get default feature dictionary (all NaN).

        Returns:
            Dictionary with 38 features, all set to float('nan')
        """
        features = {}

        # Per-team features (17 each)
        team_features = [
            "sentiment_24h",
            "sentiment_7d",
            "sentiment_trend",
            "sentiment_confidence",
            "injury_mentions",
            "injury_severity",
            "key_player_risk",
            "media_buzz_volume",
            "media_buzz_trend",
            "coaching_mentions",
            "overreaction_indicator",
            "sentiment_velocity",
            "sentiment_acceleration",
            "sentiment_halflife",
            "injury_ner_count",
            "injury_ner_severity",
            "narrative_momentum",
        ]

        for prefix in ["sem_home_", "sem_away_"]:
            for feat in team_features:
                features[f"{prefix}{feat}"] = float("nan")

        # Matchup features (4)
        features["sem_sentiment_differential"] = float("nan")
        features["sem_injury_advantage"] = float("nan")
        features["sem_media_ratio"] = float("nan")
        features["sem_narrative_momentum_diff"] = float("nan")

        return features
