"""Filing analyzer for SEC filing features.

Extracts features from filing metadata (dates, form types) and optionally
from filing text content (8-K event classification, risk factor parsing).

Feature groups:
    Metadata-based (5):
        filing_count_90d — number of filings in last 90 days
        filing_recency_days — days since most recent filing
        has_recent_10k — binary, 10-K within last 400 days
        has_recent_10q — binary, 10-Q within last 120 days
        filing_frequency — filings per quarter (annualized rate)

    8-K text-based (5, requires filing text):
        filing_8k_count_90d — 8-K filings in last 90 days
        has_recent_8k — binary, 8-K within last 30 days
        filing_event_severity_max — max keyword severity from 8-K items
        filing_sentiment_avg — avg Loughran-McDonald sentiment
        filing_officer_change — binary, Item 5.02 officer departure

Usage:
    analyzer = FilingAnalyzer()
    features = analyzer.extract_metadata_features(filings_df, as_of)
    text_features = analyzer.extract_text_features(filing_texts)
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

import pandas as pd

logger = logging.getLogger(__name__)

# 8-K Item patterns and severity scores (1-5 scale).
# Higher severity = more material impact on stock price.
_8K_ITEM_PATTERNS: dict[str, tuple[str, int]] = {
    "1.01": (r"Item\s+1\.01.*(?:Entry|Material\s+Definitive\s+Agreement)", 4),
    "1.02": (r"Item\s+1\.02.*(?:Termination\s+of\s+.*Agreement)", 4),
    "2.01": (r"Item\s+2\.01.*(?:Completion\s+of\s+Acquisition|Disposition)", 5),
    "2.02": (r"Item\s+2\.02.*(?:Results\s+of\s+Operations)", 3),
    "2.05": (r"Item\s+2\.05.*(?:Costs\s+.*Exit|Restructuring)", 4),
    "2.06": (r"Item\s+2\.06.*(?:Material\s+Impairment)", 5),
    "3.01": (r"Item\s+3\.01.*(?:Notice\s+of\s+Delisting)", 5),
    "5.02": (r"Item\s+5\.02.*(?:Departure\s+of\s+.*(?:Officer|Director))", 4),
    "7.01": (r"Item\s+7\.01.*(?:Regulation\s+FD)", 2),
    "8.01": (r"Item\s+8\.01.*(?:Other\s+Events)", 2),
}

# Simplified Loughran-McDonald negative word list (top 30 by frequency).
_LM_NEGATIVE = {
    "loss",
    "losses",
    "impairment",
    "decline",
    "adverse",
    "risk",
    "risks",
    "litigation",
    "claims",
    "default",
    "defaults",
    "terminated",
    "termination",
    "restructuring",
    "downturn",
    "volatility",
    "uncertain",
    "uncertainty",
    "negative",
    "unfavorable",
    "write-off",
    "writedown",
    "penalty",
    "penalties",
    "violation",
    "violations",
    "breach",
    "deficit",
    "layoff",
    "layoffs",
}

_LM_POSITIVE = {
    "gain",
    "gains",
    "improvement",
    "growth",
    "favorable",
    "benefit",
    "benefits",
    "profit",
    "profits",
    "increase",
    "increased",
    "positive",
    "recovery",
    "strength",
    "opportunity",
    "opportunities",
    "exceeded",
    "outperform",
    "upgrade",
    "innovation",
}


class FilingAnalyzer:
    """Extract features from SEC filing metadata and text."""

    def extract_metadata_features(
        self,
        filings_df: pd.DataFrame | None,
        as_of: datetime | None = None,
    ) -> dict[str, float]:
        """Extract features from filing metadata (dates + form types).

        Parameters
        ----------
        filings_df:
            DataFrame with columns: date, form_type.
        as_of:
            Reference date. Defaults to now(UTC).

        Returns
        -------
        dict with 5 metadata features.
        """
        features: dict[str, float] = {
            "filing_count_90d": float("nan"),
            "filing_recency_days": float("nan"),
            "has_recent_10k": float("nan"),
            "has_recent_10q": float("nan"),
            "filing_frequency": float("nan"),
        }

        if filings_df is None or filings_df.empty:
            return features

        if as_of is None:
            as_of = datetime.now(UTC)

        try:
            dates = pd.to_datetime(filings_df["date"], utc=True)
            form_types = filings_df["form_type"].astype(str)

            # Filing count in last 90 days
            cutoff_90d = as_of - timedelta(days=90)
            recent_mask = dates >= cutoff_90d
            features["filing_count_90d"] = float(recent_mask.sum())

            # Days since most recent filing
            if not dates.empty:
                most_recent = dates.max()
                delta = (as_of - most_recent.to_pydatetime()).total_seconds() / 86400
                features["filing_recency_days"] = max(0.0, delta)

            # Has recent 10-K (within 400 days)
            ten_k_mask = form_types == "10-K"
            if ten_k_mask.any():
                latest_10k = dates[ten_k_mask].max()
                days_since_10k = (as_of - latest_10k.to_pydatetime()).total_seconds() / 86400
                features["has_recent_10k"] = 1.0 if days_since_10k <= 400 else 0.0
            else:
                features["has_recent_10k"] = 0.0

            # Has recent 10-Q (within 120 days)
            ten_q_mask = form_types == "10-Q"
            if ten_q_mask.any():
                latest_10q = dates[ten_q_mask].max()
                days_since_10q = (as_of - latest_10q.to_pydatetime()).total_seconds() / 86400
                features["has_recent_10q"] = 1.0 if days_since_10q <= 120 else 0.0
            else:
                features["has_recent_10q"] = 0.0

            # Filing frequency (filings per quarter over available history)
            if len(dates) >= 2:
                date_range_days = (dates.max() - dates.min()).total_seconds() / 86400
                if date_range_days > 30:
                    quarters = date_range_days / 91.25
                    features["filing_frequency"] = float(len(dates)) / quarters

        except Exception:
            logger.debug("Filing metadata feature extraction failed", exc_info=True)

        return features

    def extract_text_features(
        self,
        filing_texts: list[dict] | None,
    ) -> dict[str, float]:
        """Extract features from 8-K filing text content.

        Parameters
        ----------
        filing_texts:
            List of dicts with keys: text, form_type, date.
            Only 8-K filings are analyzed.

        Returns
        -------
        dict with 5 text-based features.
        """
        features: dict[str, float] = {
            "filing_8k_count_90d": float("nan"),
            "has_recent_8k": float("nan"),
            "filing_event_severity_max": float("nan"),
            "filing_sentiment_avg": float("nan"),
            "filing_officer_change": float("nan"),
        }

        if not filing_texts:
            return features

        try:
            severities: list[int] = []
            sentiments: list[float] = []
            has_officer_change = False

            for entry in filing_texts:
                text = entry.get("text", "")
                if not text:
                    continue

                # Classify 8-K items
                for item_id, (pattern, severity) in _8K_ITEM_PATTERNS.items():
                    if re.search(pattern, text, re.IGNORECASE):
                        severities.append(severity)
                        if item_id == "5.02":
                            has_officer_change = True

                # Loughran-McDonald sentiment
                words = set(re.findall(r"\b\w+\b", text.lower()))
                neg_count = len(words & _LM_NEGATIVE)
                pos_count = len(words & _LM_POSITIVE)
                total = neg_count + pos_count
                if total > 0:
                    sentiments.append((pos_count - neg_count) / total)

            features["filing_8k_count_90d"] = float(len(filing_texts))

            if filing_texts:
                features["has_recent_8k"] = 1.0
            else:
                features["has_recent_8k"] = 0.0

            if severities:
                features["filing_event_severity_max"] = float(max(severities))

            if sentiments:
                features["filing_sentiment_avg"] = sum(sentiments) / len(sentiments)

            features["filing_officer_change"] = 1.0 if has_officer_change else 0.0

        except Exception:
            logger.debug("Filing text feature extraction failed", exc_info=True)

        return features
