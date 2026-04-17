"""RAG assistant for crypto fundamental analysis.

FAISS-indexed retrieval of crypto whitepapers, audit reports, and
protocol documentation + Claude QA for structured fundamental analysis.

Uses sentence-transformer embeddings for retrieval and Claude Haiku
for question-answering with retrieved context.

Budget: ~$0.01/query x 50 contracts/day = $15/month.

Requires: ``faiss-cpu>=1.7``, ``sentence-transformers>=2.2`` (optional).
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# Optional deps — lazy-loaded
try:
    import faiss  # type: ignore[import-untyped]
except ImportError:
    faiss = None  # type: ignore[assignment]

_SENTENCE_TRANSFORMER = None  # Lazy-loaded


@dataclass
class RAGConfig:
    """Configuration for :class:`CryptoRAGAssistant`."""

    embed_model: str = "all-MiniLM-L6-v2"  # ~80MB sentence-transformer
    embed_dim: int = 384  # Dimension for MiniLM
    chunk_size: int = 512  # Characters per chunk
    chunk_overlap: int = 64
    top_k: int = 5  # Retrieve top-K chunks
    llm_model: str = "claude-haiku-4-5-20251001"
    cache_ttl_seconds: float = 3600.0  # 1 hour
    max_context_chars: int = 4000


@dataclass
class RAGResponse:
    """Structured output from RAG fundamental analysis."""

    answer: str = ""
    protocol_risk_score: float = 0.5  # 0-1, lower = riskier
    tokenomics_strength: float = 0.5  # 0-1
    technology_score: float = 0.5  # 0-1
    community_score: float = 0.5  # 0-1
    regulatory_risk: float = 0.5  # 0-1
    sources: list[str] = field(default_factory=list)
    cached: bool = False


class CryptoRAGAssistant:
    """RAG pipeline for crypto fundamental analysis.

    Indexes a corpus of .txt/.md documents using sentence-transformer
    embeddings stored in a FAISS inner-product index.  Queries retrieve
    the top-K relevant chunks and pass them to Claude Haiku for
    structured fundamental analysis.

    Parameters
    ----------
    config : RAGConfig | None
        Embedding model, chunk size, LLM model, cache TTL.
    """

    def __init__(self, config: RAGConfig | None = None) -> None:
        self._config = config or RAGConfig()
        self._index: Any = None  # FAISS index
        self._chunks: list[str] = []
        self._chunk_sources: list[str] = []
        self._cache: dict[str, tuple[float, RAGResponse]] = {}  # key -> (ts, response)
        self._embedder: Any = None  # Lazy-loaded sentence-transformer
        # Anthropic client — created lazily, reused. Previously created a new
        # client on every _llm_qa call, wasting resources on a 24/7 service.
        self._anthropic_client: Any = None

    @property
    def config(self) -> RAGConfig:
        return self._config

    # -- Embedding -----------------------------------------------------------

    def _get_embedder(self) -> Any:
        """Lazy-load sentence transformer."""
        if self._embedder is None:
            try:
                from sentence_transformers import (
                    SentenceTransformer,  # type: ignore[import-untyped]
                )

                self._embedder = SentenceTransformer(self._config.embed_model)
            except ImportError:
                raise ImportError(
                    "RAG requires sentence-transformers. Install: pip install sentence-transformers"
                )
        return self._embedder

    # -- Chunking ------------------------------------------------------------

    def _chunk_text(
        self,
        text: str,
        source: str = "",
    ) -> list[tuple[str, str]]:
        """Split text into overlapping chunks.

        Returns
        -------
        list[tuple[str, str]]
            ``(chunk_text, source_name)`` pairs.
        """
        chunks: list[tuple[str, str]] = []
        size = self._config.chunk_size
        overlap = self._config.chunk_overlap
        step = max(1, size - overlap)
        for i in range(0, len(text), step):
            chunk = text[i : i + size]
            if len(chunk.strip()) > 20:  # Skip tiny fragments
                chunks.append((chunk, source))
        return chunks

    # -- Indexing ------------------------------------------------------------

    def index_corpus(self, docs_dir: str | Path) -> int:
        """Build FAISS index from documents in a directory.

        Supports ``.txt`` and ``.md`` files.

        Returns
        -------
        int
            Number of chunks indexed.
        """
        docs_path = Path(docs_dir)
        all_chunks: list[tuple[str, str]] = []

        for ext in ["*.txt", "*.md"]:
            for fpath in sorted(docs_path.glob(ext)):
                text = fpath.read_text(errors="replace")
                chunks = self._chunk_text(text, source=fpath.name)
                all_chunks.extend(chunks)

        if not all_chunks:
            logger.warning("No documents found in %s", docs_dir)
            return 0

        self._chunks = [c[0] for c in all_chunks]
        self._chunk_sources = [c[1] for c in all_chunks]

        # Embed and build FAISS index
        embedder = self._get_embedder()
        embeddings = embedder.encode(self._chunks, show_progress_bar=False)
        embeddings = np.array(embeddings, dtype=np.float32)

        if faiss is None:
            raise ImportError("RAG requires faiss-cpu. Install: pip install faiss-cpu")

        self._index = faiss.IndexFlatIP(self._config.embed_dim)
        faiss.normalize_L2(embeddings)
        self._index.add(embeddings)

        logger.info("Indexed %d chunks from %s", len(self._chunks), docs_dir)
        return len(self._chunks)

    # -- Retrieval -----------------------------------------------------------

    def _retrieve(self, query: str) -> list[tuple[str, str, float]]:
        """Retrieve top-K relevant chunks.

        Returns
        -------
        list[tuple[str, str, float]]
            ``(chunk_text, source_name, similarity_score)`` triples.
        """
        if self._index is None or not self._chunks:
            return []

        embedder = self._get_embedder()
        q_embed = embedder.encode([query], show_progress_bar=False)
        q_embed = np.array(q_embed, dtype=np.float32)
        faiss.normalize_L2(q_embed)

        scores, indices = self._index.search(q_embed, self._config.top_k)

        results: list[tuple[str, str, float]] = []
        for score, idx in zip(scores[0], indices[0]):
            if idx >= 0:
                results.append((self._chunks[idx], self._chunk_sources[idx], float(score)))
        return results

    # -- Query (public) ------------------------------------------------------

    def query(self, question: str, contract_id: str = "") -> RAGResponse:
        """Query the RAG pipeline with caching.

        Parameters
        ----------
        question : str
            Natural language question about a crypto protocol.
        contract_id : str
            Optional contract or asset identifier for cache keying.

        Returns
        -------
        RAGResponse
            Structured fundamental analysis.
        """
        cache_key = hashlib.md5(f"{question}:{contract_id}".encode()).hexdigest()

        # Check cache
        if cache_key in self._cache:
            ts, resp = self._cache[cache_key]
            if time.monotonic() - ts < self._config.cache_ttl_seconds:
                resp.cached = True
                return resp

        # Retrieve context
        retrieved = self._retrieve(question)
        context = "\n---\n".join(f"[{src}] {chunk}" for chunk, src, _ in retrieved)
        sources = list({src for _, src, _ in retrieved})

        if not context:
            return RAGResponse(answer="No relevant documents indexed.")

        # LLM QA
        response = self._llm_qa(question, context)
        response.sources = sources
        self._cache[cache_key] = (time.monotonic(), response)
        # Bounded cache — evict TTL-expired entries when > 500 keys.
        if len(self._cache) > 500:
            now = time.monotonic()
            ttl = self._config.cache_ttl_seconds
            self._cache = {
                k: v for k, v in self._cache.items()
                if now - v[0] < ttl
            }
        return response

    def _llm_qa(self, question: str, context: str) -> RAGResponse:
        """Claude QA with retrieved context."""
        try:
            import anthropic
        except ImportError:
            logger.debug("anthropic not installed, returning default RAGResponse")
            return RAGResponse(answer="LLM unavailable")

        try:
            if self._anthropic_client is None:
                self._anthropic_client = anthropic.Anthropic()
            client = self._anthropic_client
            prompt = (
                "Analyze the following crypto protocol documentation to "
                "answer the question.\n"
                "Return a JSON object with these fields:\n"
                "- answer: str (concise answer)\n"
                "- protocol_risk_score: float 0-1 (1=low risk)\n"
                "- tokenomics_strength: float 0-1\n"
                "- technology_score: float 0-1\n"
                "- community_score: float 0-1\n"
                "- regulatory_risk: float 0-1 (1=low regulatory risk)\n\n"
                f"Context:\n{context[: self._config.max_context_chars]}\n\n"
                f"Question: {question}\n\n"
                "Return ONLY valid JSON."
            )

            msg = client.messages.create(
                model=self._config.llm_model,
                max_tokens=500,
                messages=[{"role": "user", "content": prompt}],
            )

            text_block = next((b for b in msg.content if hasattr(b, "text")), None)
            text = text_block.text.strip() if text_block else ""
            # Handle potential markdown code fences
            if text.startswith("```"):
                text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

            data = json.loads(text)
            return RAGResponse(
                answer=data.get("answer", ""),
                protocol_risk_score=float(data.get("protocol_risk_score", 0.5)),
                tokenomics_strength=float(data.get("tokenomics_strength", 0.5)),
                technology_score=float(data.get("technology_score", 0.5)),
                community_score=float(data.get("community_score", 0.5)),
                regulatory_risk=float(data.get("regulatory_risk", 0.5)),
            )
        except Exception:
            logger.debug("RAG LLM query failed", exc_info=True)
            return RAGResponse(answer="LLM query failed")

    # -- Protocol analysis ---------------------------------------------------

    def analyze_protocol(self, asset: str) -> dict[str, float]:
        """Fundamental analysis for an asset.

        Queries the RAG pipeline for key risk, tokenomics, technology,
        and regulatory information about the given asset.

        Returns
        -------
        dict[str, float]
            Feature dict with 5 float-valued keys prefixed ``rag_``.
        """
        response = self.query(
            f"What are the key risks, tokenomics strength, technology "
            f"quality, and regulatory status of {asset}?",
            contract_id=asset,
        )
        return {
            "rag_protocol_risk": response.protocol_risk_score,
            "rag_tokenomics_strength": response.tokenomics_strength,
            "rag_technology_score": response.technology_score,
            "rag_community_score": response.community_score,
            "rag_regulatory_risk": response.regulatory_risk,
        }

    # -- Persistence ---------------------------------------------------------

    def save_index(self, path: str) -> None:
        """Save FAISS index and chunk metadata to disk.

        Parameters
        ----------
        path : str
            Directory path to save the index and metadata.
        """
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        if self._index is not None and faiss is not None:
            faiss.write_index(self._index, str(save_dir / "index.faiss"))

        meta = {
            "chunks": self._chunks,
            "sources": self._chunk_sources,
            "config": asdict(self._config),
        }
        (save_dir / "metadata.json").write_text(json.dumps(meta))

    @classmethod
    def load_index(cls, path: str) -> CryptoRAGAssistant:
        """Load a saved index from disk.

        Parameters
        ----------
        path : str
            Directory containing ``index.faiss`` and ``metadata.json``.

        Returns
        -------
        CryptoRAGAssistant
            Restored assistant with loaded index.
        """
        load_dir = Path(path)
        meta = json.loads((load_dir / "metadata.json").read_text())

        config = RAGConfig(**meta.get("config", {}))
        assistant = cls(config)
        assistant._chunks = meta.get("chunks", [])
        assistant._chunk_sources = meta.get("sources", [])

        if faiss is not None and (load_dir / "index.faiss").exists():
            assistant._index = faiss.read_index(str(load_dir / "index.faiss"))

        return assistant
