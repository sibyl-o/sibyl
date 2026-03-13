"""Jaccard similarity news deduplication.

Rolling cache with 10-min window. Single event triggers 8+ reports
in 2 minutes — Jaccard on core nouns (>0.65 threshold) eliminates
duplicates in ~40ms. GPT-4 added 4s latency and hallucinated.

Reference: r/algotrading #13 — Jaccard >0.65, 10-min cache.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable

_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "shall",
        "can",
        "to",
        "of",
        "in",
        "for",
        "on",
        "with",
        "at",
        "by",
        "from",
        "as",
        "into",
        "through",
        "during",
        "over",
        "under",
        "before",
        "after",
        "above",
        "below",
        "between",
        "and",
        "but",
        "or",
        "nor",
        "not",
        "so",
        "yet",
        "both",
        "each",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "no",
        "only",
        "own",
        "same",
        "than",
        "too",
        "very",
        "just",
        "that",
        "this",
        "these",
        "those",
        "it",
        "its",
    }
)


class JaccardDedup:
    """Rolling-window Jaccard similarity deduplicator.

    Maintains a time-windowed cache of recent text fingerprints.
    New text is compared against all cached entries — if Jaccard
    similarity exceeds the threshold, it's flagged as duplicate.

    Thread-safe via internal lock.

    Usage::

        dedup = JaccardDedup(threshold=0.65, window_seconds=600)
        if dedup.is_duplicate("BTC drops 5% after SEC ruling"):
            print("Already seen similar text")
    """

    def __init__(
        self,
        threshold: float = 0.65,
        window_seconds: int = 600,
        on_new_event: Callable[[str, frozenset[str]], None] | None = None,
    ) -> None:
        self._threshold = threshold
        self._window = window_seconds
        self._cache: deque[tuple[float, frozenset[str]]] = deque()
        self._lock = threading.Lock()
        self._on_new_event = on_new_event

    def is_duplicate(self, text: str) -> bool:
        """Check if text is similar to a recent entry.

        If not duplicate, the text is added to the cache and the
        ``on_new_event`` callback (if set) is fired **outside** the lock.
        Returns True if Jaccard similarity with any cached entry
        exceeds the threshold.
        """
        tokens = self._tokenize(text)
        now = time.monotonic()
        is_new = False

        with self._lock:
            # Expire old entries
            while self._cache and (now - self._cache[0][0]) > self._window:
                self._cache.popleft()

            # Check against cache
            for _, cached_tokens in self._cache:
                if self._jaccard(tokens, cached_tokens) >= self._threshold:
                    return True

            # Add to cache
            self._cache.append((now, tokens))
            is_new = True

        # Fire callback outside lock to avoid deadlocks
        if is_new and self._on_new_event is not None:
            self._on_new_event(text, tokens)

        return False

    @staticmethod
    def _tokenize(text: str) -> frozenset[str]:
        """Extract content words (>3 chars, no stopwords)."""
        words = text.lower().split()
        return frozenset(
            w.strip(".,;:!?\"'()-")
            for w in words
            if len(w) > 3 and w.lower().strip(".,;:!?\"'()-") not in _STOPWORDS
        )

    @staticmethod
    def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
        """Jaccard similarity: |A∩B| / |A∪B|."""
        if not a and not b:
            return 1.0
        union = len(a | b)
        if union == 0:
            return 0.0
        return len(a & b) / union
