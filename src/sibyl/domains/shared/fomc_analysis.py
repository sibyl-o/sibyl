"""FOMC minutes text analysis for sentiment features.

Scores local FOMC meeting minutes text files using keyword counting to
produce hawkish/dovish sentiment features.  No network fetching — the
analyzer reads pre-downloaded text files from a configurable directory.

Text files are named by meeting date, e.g. ``2026-01-28.txt``.

Usage:
    from sibyl.domains.shared.fomc_analysis import (
        FOMCMinutesAnalyzer,
        FOMCMinutesConfig,
    )

    analyzer = FOMCMinutesAnalyzer(FOMCMinutesConfig())
    result = analyzer.load_latest(as_of=datetime(2026, 2, 15))
    features = analyzer.get_features(as_of=datetime(2026, 2, 15))
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


# --- Default term lists ---

_DEFAULT_HAWKISH_TERMS: list[str] = [
    "inflation",
    "tightening",
    "hawkish",
    "restrictive",
    "overheating",
    "rate hike",
    "rate increase",
    "price pressures",
    "wage pressures",
    "upside risks",
    "above target",
    "strong labor",
    "robust demand",
    "elevated inflation",
    "further tightening",
]

_DEFAULT_DOVISH_TERMS: list[str] = [
    "easing",
    "dovish",
    "accommodative",
    "slowdown",
    "downside risks",
    "rate cut",
    "rate reduction",
    "below target",
    "weak demand",
    "labor softening",
    "disinflation",
    "progress on inflation",
    "cooling",
    "subdued",
    "patient",
]


@dataclass
class FOMCMinutesConfig:
    """Configuration for FOMC minutes analysis."""

    text_dir: str = "data/fomc_minutes"
    hawkish_terms: list[str] = field(default_factory=lambda: list(_DEFAULT_HAWKISH_TERMS))
    dovish_terms: list[str] = field(default_factory=lambda: list(_DEFAULT_DOVISH_TERMS))


@dataclass(frozen=True)
class FOMCAnalysisResult:
    """Result of analyzing a single FOMC meeting's minutes."""

    meeting_date: datetime
    hawkish_count: int
    dovish_count: int
    total_terms: int
    net_sentiment: float  # (hawkish - dovish) / total, in [-1, 1]


class FOMCMinutesAnalyzer:
    """Analyze FOMC meeting minutes text files for hawkish/dovish sentiment.

    Scores text using whole-word keyword matching.  Text files in the
    configured directory must be named ``YYYY-MM-DD.txt`` (meeting date).
    """

    def __init__(self, config: FOMCMinutesConfig | None = None) -> None:
        self._config = config or FOMCMinutesConfig()

        # Pre-compile regex patterns for whole-word matching (case-insensitive)
        self._hawkish_patterns = [
            re.compile(r"\b" + re.escape(term) + r"\b", re.IGNORECASE)
            for term in self._config.hawkish_terms
        ]
        self._dovish_patterns = [
            re.compile(r"\b" + re.escape(term) + r"\b", re.IGNORECASE)
            for term in self._config.dovish_terms
        ]

    def analyze_text(self, text: str, meeting_date: datetime) -> FOMCAnalysisResult:
        """Score a meeting's minutes text for hawkish/dovish sentiment.

        Args:
            text: Raw text of the FOMC minutes.
            meeting_date: Date of the FOMC meeting.

        Returns:
            FOMCAnalysisResult with keyword counts and net sentiment.
        """
        hawkish_count = sum(len(p.findall(text)) for p in self._hawkish_patterns)
        dovish_count = sum(len(p.findall(text)) for p in self._dovish_patterns)
        total = hawkish_count + dovish_count

        if total == 0:
            net_sentiment = 0.0
        else:
            net_sentiment = (hawkish_count - dovish_count) / total

        return FOMCAnalysisResult(
            meeting_date=meeting_date,
            hawkish_count=hawkish_count,
            dovish_count=dovish_count,
            total_terms=total,
            net_sentiment=net_sentiment,
        )

    def _parse_date_from_filename(self, path: Path) -> datetime | None:
        """Extract meeting date from a ``YYYY-MM-DD.txt`` filename."""
        stem = path.stem
        try:
            return datetime.strptime(stem, "%Y-%m-%d")
        except ValueError:
            return None

    def _list_meeting_files(self) -> list[tuple[datetime, Path]]:
        """Return sorted list of (meeting_date, path) for all valid text files."""
        text_dir = Path(self._config.text_dir)
        if not text_dir.is_dir():
            return []

        results: list[tuple[datetime, Path]] = []
        for p in text_dir.glob("*.txt"):
            dt = self._parse_date_from_filename(p)
            if dt is not None:
                results.append((dt, p))

        results.sort(key=lambda x: x[0])
        return results

    def load_latest(self, as_of: datetime) -> FOMCAnalysisResult | None:
        """Load and analyze the most recent FOMC minutes as of a given date.

        Args:
            as_of: Only consider meetings on or before this date.

        Returns:
            FOMCAnalysisResult for the most recent meeting, or None if no
            text files exist before ``as_of``.
        """
        meetings = self._list_meeting_files()

        # Find the most recent meeting on or before as_of
        # Compare date-only (meeting files are date-granularity)
        as_of_date = as_of.replace(hour=23, minute=59, second=59, microsecond=0)
        candidate: tuple[datetime, Path] | None = None
        for dt, path in meetings:
            if dt <= as_of_date:
                candidate = (dt, path)

        if candidate is None:
            return None

        meeting_date, path = candidate
        text = path.read_text(encoding="utf-8")
        return self.analyze_text(text, meeting_date)

    def sentiment_delta(self, as_of: datetime) -> float | None:
        """Change in net sentiment from the prior meeting to the latest.

        Returns:
            Delta (latest - prior), or None if fewer than 2 meetings exist.
        """
        meetings = self._list_meeting_files()

        as_of_date = as_of.replace(hour=23, minute=59, second=59, microsecond=0)
        eligible = [(dt, p) for dt, p in meetings if dt <= as_of_date]

        if len(eligible) < 2:
            return None

        # Analyze the two most recent meetings
        latest_dt, latest_path = eligible[-1]
        prior_dt, prior_path = eligible[-2]

        latest_text = latest_path.read_text(encoding="utf-8")
        prior_text = prior_path.read_text(encoding="utf-8")

        latest_result = self.analyze_text(latest_text, latest_dt)
        prior_result = self.analyze_text(prior_text, prior_dt)

        return latest_result.net_sentiment - prior_result.net_sentiment

    def get_features(self, as_of: datetime) -> dict[str, float]:
        """Return features for integration with CryptoFeatureExtractor.

        Features:
            fomc_hawkish_score: Net sentiment [-1, 1] from latest meeting.
            fomc_surprise_delta: Change in sentiment from prior meeting.

        Both are NaN when no FOMC text files exist.  Single-pass over files
        to avoid redundant directory scans and double file reads.
        """
        features: dict[str, float] = {
            "fomc_hawkish_score": float("nan"),
            "fomc_surprise_delta": float("nan"),
        }

        meetings = self._list_meeting_files()
        if not meetings:
            return features

        as_of_date = as_of.replace(hour=23, minute=59, second=59, microsecond=0)
        candidates = [(dt, p) for dt, p in meetings if dt <= as_of_date]
        if not candidates:
            return features

        # Most recent meeting (list is sorted ascending)
        latest_dt, latest_path = candidates[-1]
        latest_text = latest_path.read_text(encoding="utf-8")
        latest_result = self.analyze_text(latest_text, latest_dt)
        features["fomc_hawkish_score"] = latest_result.net_sentiment

        # Delta from prior meeting
        if len(candidates) >= 2:
            prior_dt, prior_path = candidates[-2]
            prior_text = prior_path.read_text(encoding="utf-8")
            prior_result = self.analyze_text(prior_text, prior_dt)
            features["fomc_surprise_delta"] = (
                latest_result.net_sentiment - prior_result.net_sentiment
            )

        return features
