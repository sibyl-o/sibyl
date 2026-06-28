"""FOMC RoBERTa Sentiment — transformer-based hawkish/dovish classification.

Uses gtfintechlab/FOMC-RoBERTa for sentence-level classification when
``transformers`` is available.  Falls back to keyword-based
FOMCMinutesAnalyzer otherwise.

Usage:
    analyzer = FOMCRoBERTaAnalyzer()          # auto-detect transformers
    analyzer = FOMCRoBERTaAnalyzer(force_keyword=True)  # keyword only
    result = analyzer.analyze("The Committee decided to raise rates...")
    features = analyzer.get_features(text)    # 3 numeric features
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from sibyl.domains.shared.fomc_analysis import FOMCMinutesAnalyzer

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RoBERTaSentiment:
    """Sentence-level aggregated FOMC sentiment."""

    hawkish_score: float  # fraction of sentences classified hawkish
    dovish_score: float  # fraction classified dovish
    net_sentiment: float  # hawkish - dovish, [-1, 1]
    n_sentences: int
    model_used: str  # "roberta" or "keyword"


class FOMCRoBERTaAnalyzer:
    """FOMC sentiment via RoBERTa transformer with keyword fallback.

    Uses gtfintechlab/FOMC-RoBERTa for sentence-level classification
    when ``transformers`` is installed. Falls back to keyword-based
    ``FOMCMinutesAnalyzer`` otherwise.
    """

    MODEL_NAME = "gtfintechlab/FOMC-RoBERTa"

    def __init__(self, *, force_keyword: bool = False) -> None:
        self._force_keyword = force_keyword
        self._pipeline = None
        self._keyword_analyzer = FOMCMinutesAnalyzer()

        if not force_keyword:
            try:
                from transformers import pipeline as hf_pipeline

                self._pipeline = hf_pipeline(
                    "text-classification",
                    model=self.MODEL_NAME,
                    top_k=None,
                    truncation=True,
                    max_length=512,
                )
            except Exception:
                logger.warning(
                    "Failed to load FOMC-RoBERTa pipeline (%s); falling back to keyword scoring",
                    self.MODEL_NAME,
                    exc_info=True,
                )
                self._pipeline = None

    def analyze(self, text: str) -> RoBERTaSentiment:
        """Analyze FOMC text for hawkish/dovish sentiment."""
        if not text or not text.strip():
            return RoBERTaSentiment(
                hawkish_score=0.0,
                dovish_score=0.0,
                net_sentiment=0.0,
                n_sentences=0,
                model_used="keyword" if self._pipeline is None else "roberta",
            )

        if self._pipeline is None or self._force_keyword:
            return self._keyword_fallback(text)

        return self._roberta_analyze(text)

    def _roberta_analyze(self, text: str) -> RoBERTaSentiment:
        """Classify each sentence with RoBERTa."""
        sentences = self._split_sentences(text)
        if not sentences:
            return RoBERTaSentiment(
                hawkish_score=0.0,
                dovish_score=0.0,
                net_sentiment=0.0,
                n_sentences=0,
                model_used="roberta",
            )

        hawkish_count = 0
        dovish_count = 0

        for sent in sentences:
            try:
                results = self._pipeline(sent[:512])  # type: ignore[misc]
                if isinstance(results, list) and results:
                    labels = results[0] if isinstance(results[0], list) else results
                    top_label = max(labels, key=lambda x: x["score"])
                    label = top_label["label"].upper()
                    if "HAWKISH" in label:
                        hawkish_count += 1
                    elif "DOVISH" in label:
                        dovish_count += 1
            except Exception:
                continue

        n = len(sentences)
        hawk = hawkish_count / n if n else 0.0
        dove = dovish_count / n if n else 0.0
        return RoBERTaSentiment(
            hawkish_score=hawk,
            dovish_score=dove,
            net_sentiment=hawk - dove,
            n_sentences=n,
            model_used="roberta",
        )

    def _keyword_fallback(self, text: str) -> RoBERTaSentiment:
        """Use existing FOMCMinutesAnalyzer as fallback."""
        from datetime import datetime

        result = self._keyword_analyzer.analyze_text(text, datetime(2000, 1, 1))
        total = result.total_terms
        hawk = result.hawkish_count / total if total > 0 else 0.0
        dove = result.dovish_count / total if total > 0 else 0.0
        n_sentences = len(self._split_sentences(text))
        return RoBERTaSentiment(
            hawkish_score=hawk,
            dovish_score=dove,
            net_sentiment=hawk - dove,
            n_sentences=n_sentences,
            model_used="keyword",
        )

    def get_features(self, text: str) -> dict[str, float]:
        """Extract numeric features for model consumption."""
        sentiment = self.analyze(text)
        return {
            "fomc_roberta_hawkish": sentiment.hawkish_score,
            "fomc_roberta_dovish": sentiment.dovish_score,
            "fomc_roberta_net": sentiment.net_sentiment,
        }

    @staticmethod
    def _split_sentences(text: str) -> list[str]:
        """Simple sentence splitter."""
        raw = re.split(r"(?<=[.!?])\s+", text.strip())
        return [s.strip() for s in raw if len(s.strip()) > 10]
