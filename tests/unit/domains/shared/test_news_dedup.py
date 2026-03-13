"""Tests for Jaccard news deduplication."""

from __future__ import annotations

import time

from sibyl.domains.shared.news_dedup import JaccardDedup


class TestJaccardDedup:
    def test_identical_text_is_duplicate(self):
        dedup = JaccardDedup(threshold=0.65)
        assert dedup.is_duplicate("BTC drops 5% after SEC ruling") is False
        assert dedup.is_duplicate("BTC drops 5% after SEC ruling") is True

    def test_similar_text_is_duplicate(self):
        dedup = JaccardDedup(threshold=0.5)
        assert dedup.is_duplicate("Bitcoin drops 5% following SEC announcement") is False
        assert dedup.is_duplicate("Bitcoin drops 5% following SEC announcement update") is True

    def test_different_text_not_duplicate(self):
        dedup = JaccardDedup(threshold=0.65)
        assert dedup.is_duplicate("BTC drops 5% after SEC ruling") is False
        assert dedup.is_duplicate("Ethereum launches new upgrade for scalability") is False

    def test_empty_text(self):
        dedup = JaccardDedup(threshold=0.65)
        assert dedup.is_duplicate("") is False
        assert dedup.is_duplicate("") is True  # Both empty → Jaccard = 1.0

    def test_window_expiry(self):
        dedup = JaccardDedup(threshold=0.65, window_seconds=0)
        assert dedup.is_duplicate("BTC drops 5%") is False
        time.sleep(0.01)
        assert dedup.is_duplicate("BTC drops 5%") is False  # Expired

    def test_jaccard_static(self):
        a = frozenset({"bitcoin", "drops", "price"})
        b = frozenset({"bitcoin", "drops", "value"})
        sim = JaccardDedup._jaccard(a, b)
        assert abs(sim - 0.5) < 0.01  # 2/4

    def test_tokenize_removes_stopwords(self):
        tokens = JaccardDedup._tokenize("The quick brown fox jumps over the lazy dog")
        assert "the" not in tokens
        assert "over" not in tokens
        assert "quick" in tokens
        assert "brown" in tokens

    def test_on_new_event_callback_fires_for_new(self):
        """Callback fires when text is NOT a duplicate."""
        received: list[tuple[str, frozenset[str]]] = []

        def cb(text: str, tokens: frozenset[str]) -> None:
            received.append((text, tokens))

        dedup = JaccardDedup(threshold=0.65, on_new_event=cb)
        dedup.is_duplicate("BTC drops 5% after SEC ruling")
        assert len(received) == 1
        assert received[0][0] == "BTC drops 5% after SEC ruling"
        assert isinstance(received[0][1], frozenset)

    def test_on_new_event_callback_not_fired_for_duplicate(self):
        """Callback does NOT fire when text IS a duplicate."""
        received: list[tuple[str, frozenset[str]]] = []

        def cb(text: str, tokens: frozenset[str]) -> None:
            received.append((text, tokens))

        dedup = JaccardDedup(threshold=0.65, on_new_event=cb)
        dedup.is_duplicate("BTC drops 5% after SEC ruling")
        dedup.is_duplicate("BTC drops 5% after SEC ruling")
        assert len(received) == 1  # Only first call fires

    def test_on_new_event_none_default(self):
        """No callback by default — no error."""
        dedup = JaccardDedup()
        dedup.is_duplicate("Test headline")  # Should not raise

    def test_callback_receives_correct_tokens(self):
        """Tokens passed to callback match _tokenize output."""
        received_tokens: list[frozenset[str]] = []

        def cb(text: str, tokens: frozenset[str]) -> None:
            received_tokens.append(tokens)

        dedup = JaccardDedup(on_new_event=cb)
        dedup.is_duplicate("Bitcoin crashes dramatically today")
        expected = JaccardDedup._tokenize("Bitcoin crashes dramatically today")
        assert received_tokens[0] == expected
