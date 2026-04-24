"""Tests for CryptoRAGAssistant — FAISS-backed RAG for crypto fundamentals."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from sibyl.domains.crypto.rag_assistant import (
    CryptoRAGAssistant,
    RAGConfig,
    RAGResponse,
)

# =========================================================================
# RAGConfig
# =========================================================================


class TestRAGConfig:
    def test_defaults(self) -> None:
        cfg = RAGConfig()
        assert cfg.embed_model == "all-MiniLM-L6-v2"
        assert cfg.embed_dim == 384
        assert cfg.chunk_size == 512
        assert cfg.chunk_overlap == 64
        assert cfg.top_k == 5
        assert cfg.llm_model == "claude-haiku-4-5-20251001"
        assert cfg.cache_ttl_seconds == 3600.0
        assert cfg.max_context_chars == 4000


# =========================================================================
# RAGResponse
# =========================================================================


class TestRAGResponse:
    def test_defaults(self) -> None:
        resp = RAGResponse()
        assert resp.answer == ""
        assert resp.protocol_risk_score == 0.5
        assert resp.tokenomics_strength == 0.5
        assert resp.technology_score == 0.5
        assert resp.community_score == 0.5
        assert resp.regulatory_risk == 0.5
        assert resp.sources == []
        assert resp.cached is False

    def test_custom_values(self) -> None:
        resp = RAGResponse(
            answer="Solid protocol",
            protocol_risk_score=0.9,
            tokenomics_strength=0.8,
            sources=["whitepaper.md"],
        )
        assert resp.answer == "Solid protocol"
        assert resp.protocol_risk_score == 0.9
        assert resp.sources == ["whitepaper.md"]


# =========================================================================
# CryptoRAGAssistant — chunk_text
# =========================================================================


class TestChunkText:
    def test_chunk_text_splits_correctly(self) -> None:
        assistant = CryptoRAGAssistant(RAGConfig(chunk_size=100, chunk_overlap=20))
        text = "A" * 250
        chunks = assistant._chunk_text(text, source="test.txt")
        # With step=80, positions: 0, 80, 160 → 3 chunks
        assert len(chunks) == 3
        for chunk_text, source in chunks:
            assert source == "test.txt"
            assert len(chunk_text) <= 100

    def test_chunk_text_small(self) -> None:
        """Very short text produces 1 chunk."""
        assistant = CryptoRAGAssistant(RAGConfig(chunk_size=512))
        chunks = assistant._chunk_text("This is a short test document text.", source="s.md")
        assert len(chunks) == 1
        assert chunks[0][1] == "s.md"

    def test_chunk_text_skip_tiny(self) -> None:
        """Fragments <=20 chars are skipped."""
        assistant = CryptoRAGAssistant(RAGConfig(chunk_size=50, chunk_overlap=0))
        # 15-char text — stripped < 20, should be skipped
        chunks = assistant._chunk_text("tiny text here!", source="x.txt")
        assert len(chunks) == 0


# =========================================================================
# CryptoRAGAssistant — caching
# =========================================================================


class TestCache:
    def test_cache_hit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Second identical query returns cached=True."""
        assistant = CryptoRAGAssistant()

        fixed_response = RAGResponse(
            answer="test answer",
            protocol_risk_score=0.8,
        )

        call_count = 0

        def mock_llm_qa(question: str, context: str) -> RAGResponse:
            nonlocal call_count
            call_count += 1
            return fixed_response

        # Seed a non-empty index so _retrieve returns something
        assistant._chunks = ["some chunk"]
        assistant._chunk_sources = ["doc.txt"]

        # Mock _retrieve and _llm_qa
        monkeypatch.setattr(assistant, "_llm_qa", mock_llm_qa)
        monkeypatch.setattr(
            assistant,
            "_retrieve",
            lambda q: [("chunk", "doc.txt", 0.9)],
        )

        # First call
        r1 = assistant.query("What is BTC?", contract_id="BTC")
        assert call_count == 1
        assert r1.answer == "test answer"

        # Second call — should hit cache
        r2 = assistant.query("What is BTC?", contract_id="BTC")
        assert call_count == 1  # LLM not called again
        assert r2.cached is True

    def test_cache_expired(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """After TTL, cache miss triggers new LLM call."""
        config = RAGConfig(cache_ttl_seconds=10.0)
        assistant = CryptoRAGAssistant(config)

        call_count = 0
        t = [100.0]

        def mock_monotonic() -> float:
            return t[0]

        monkeypatch.setattr(time, "monotonic", mock_monotonic)

        def mock_llm_qa(question: str, context: str) -> RAGResponse:
            nonlocal call_count
            call_count += 1
            return RAGResponse(answer="fresh")

        assistant._chunks = ["chunk"]
        assistant._chunk_sources = ["doc.txt"]
        monkeypatch.setattr(assistant, "_llm_qa", mock_llm_qa)
        monkeypatch.setattr(
            assistant,
            "_retrieve",
            lambda q: [("chunk", "doc.txt", 0.9)],
        )

        # First call at t=100
        assistant.query("question", contract_id="x")
        assert call_count == 1

        # Advance past TTL
        t[0] = 200.0
        assistant.query("question", contract_id="x")
        assert call_count == 2  # LLM called again


# =========================================================================
# CryptoRAGAssistant — analyze_protocol
# =========================================================================


class TestAnalyzeProtocol:
    def test_returns_feature_dict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assistant = CryptoRAGAssistant()
        monkeypatch.setattr(
            assistant,
            "query",
            lambda q, contract_id="": RAGResponse(
                protocol_risk_score=0.7,
                tokenomics_strength=0.6,
                technology_score=0.8,
                community_score=0.9,
                regulatory_risk=0.4,
            ),
        )
        features = assistant.analyze_protocol("ETH")
        assert set(features.keys()) == {
            "rag_protocol_risk",
            "rag_tokenomics_strength",
            "rag_technology_score",
            "rag_community_score",
            "rag_regulatory_risk",
        }
        assert features["rag_protocol_risk"] == 0.7
        assert features["rag_technology_score"] == 0.8
        # All should be floats
        for v in features.values():
            assert isinstance(v, float)


# =========================================================================
# CryptoRAGAssistant — query with no index
# =========================================================================


class TestQueryNoIndex:
    def test_query_no_index(self) -> None:
        """Returns 'No relevant documents' when index is empty."""
        assistant = CryptoRAGAssistant()
        resp = assistant.query("What is Solana?")
        assert "No relevant documents" in resp.answer


# =========================================================================
# CryptoRAGAssistant — save/load
# =========================================================================


class TestSaveLoad:
    def test_roundtrip(self, tmp_path: Path) -> None:
        """Save metadata, reload, verify chunks preserved."""
        config = RAGConfig(embed_dim=64, chunk_size=100)
        assistant = CryptoRAGAssistant(config)
        assistant._chunks = ["chunk one", "chunk two"]
        assistant._chunk_sources = ["a.txt", "b.txt"]

        save_dir = str(tmp_path / "rag_index")
        assistant.save_index(save_dir)

        # Verify metadata file written
        meta_path = tmp_path / "rag_index" / "metadata.json"
        assert meta_path.exists()
        meta = json.loads(meta_path.read_text())
        assert meta["chunks"] == ["chunk one", "chunk two"]

        # Load
        loaded = CryptoRAGAssistant.load_index(save_dir)
        assert loaded._chunks == ["chunk one", "chunk two"]
        assert loaded._chunk_sources == ["a.txt", "b.txt"]
        assert loaded.config.embed_dim == 64
        assert loaded.config.chunk_size == 100


# =========================================================================
# CryptoRAGAssistant — index_corpus empty dir
# =========================================================================


class TestIndexCorpus:
    def test_empty_dir_returns_zero(self, tmp_path: Path) -> None:
        """Returns 0 for empty directory."""
        assistant = CryptoRAGAssistant()
        count = assistant.index_corpus(tmp_path)
        assert count == 0


# =========================================================================
# CryptoRAGAssistant — _llm_qa fallback
# =========================================================================


class TestLLMQAFallback:
    def test_no_anthropic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Graceful fallback when Claude backend is unavailable.

        2026-04-23: post-CLI migration, sibyl.claude_cli is always
        importable; the equivalent failure is the factory raising.
        """
        assistant = CryptoRAGAssistant()

        def raising_factory(*_a, **_kw):
            raise ImportError("claude backend unavailable")

        monkeypatch.setattr("sibyl.claude_cli.Anthropic", raising_factory)
        resp = assistant._llm_qa("question", "context")
        # Either message indicates the fallback path fired — "LLM unavailable"
        # was the pre-CLI string; "LLM query failed" is produced by the
        # post-CLI try/except which catches the factory raise further down.
        assert resp.answer in ("LLM unavailable", "LLM query failed")
