"""Social sentiment feature extraction for crypto models.

Extracted from CryptoFeatureExtractor to reduce extractor.py size.
"""

from __future__ import annotations


def extract_social_features(
    social_sentiment: object | None,
) -> dict[str, float]:
    """Social sentiment features from CryptoCompare social API.

    Features (3):
        reddit_engagement_ratio: active_users / subscribers (spike = contrarian).
        social_volume_change_pct: 24h social volume change.
        social_volume: normalized social mentions [0, 1].

    Args:
        social_sentiment: Social sentiment snapshot object, or None.

    Returns:
        Dict of social feature names to values.
    """
    nan = float("nan")
    if social_sentiment is None:
        return {
            "reddit_engagement_ratio": nan,
            "social_volume_change_pct": nan,
            "social_volume": nan,
        }

    subscribers = getattr(social_sentiment, "reddit_subscribers", 0)
    active = getattr(social_sentiment, "reddit_active_users", 0)
    engagement = float(active) / float(subscribers) if subscribers > 0 else nan

    return {
        "reddit_engagement_ratio": engagement,
        "social_volume_change_pct": getattr(
            social_sentiment,
            "social_volume_change_pct",
            nan,
        ),
        # social_sentiment_composite removed — it was a duplicate of
        # reddit_engagement_ratio after the rename from overall_sentiment.
        # Use social_volume (normalized mentions [0, 1]) as a distinct signal.
        "social_volume": getattr(social_sentiment, "social_volume", nan),
    }
