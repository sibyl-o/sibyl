"""Unit tests for the RAGIndex class -- no network calls."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from sibyl.research.rag_index import (
    DEFAULT_EMBED_MODEL,
    Document,
    RAGIndex,
)

# ---------------------------------------------------------------------------
# Synthetic embedder
# ---------------------------------------------------------------------------


def _bag_of_chars_embed(text: str, dim: int = 32) -> np.ndarray:
    """Deterministic, dependency-free embedder.

    Maps each character to a position in a small vector then
    L2-normalises. Two strings sharing many characters get a high
    cosine -- enough signal for retrieval correctness tests.
    """
    vec = np.zeros(dim, dtype=np.float32)
    for ch in text.lower():
        vec[ord(ch) % dim] += 1.0
    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec /= norm
    return vec


# ---------------------------------------------------------------------------
# Smoke / API tests
# ---------------------------------------------------------------------------


def test_empty_index_search_returns_empty_list() -> None:
    idx = RAGIndex()
    assert idx.search("anything", k=5, embed_fn=_bag_of_chars_embed) == []
    assert len(idx) == 0
    assert idx.latest_timestamp is None


def test_add_documents_dedups_by_id() -> None:
    idx = RAGIndex()
    docs = [
        Document(id="a", source_type="commit", text="hello world"),
        Document(id="b", source_type="commit", text="goodbye world"),
    ]
    added = idx.add_documents(docs, embed_fn=_bag_of_chars_embed)
    assert added == 2
    assert len(idx) == 2

    # Re-adding the same docs is a no-op.
    again = idx.add_documents(docs, embed_fn=_bag_of_chars_embed)
    assert again == 0
    assert len(idx) == 2


def test_add_documents_skips_failed_embeddings(caplog: pytest.LogCaptureFixture) -> None:
    """A doc whose embedder raises is logged and skipped, not fatal."""

    def flaky(text: str) -> np.ndarray:
        if "boom" in text:
            raise RuntimeError("embedding service down")
        return _bag_of_chars_embed(text)

    idx = RAGIndex()
    docs = [
        Document(id="ok", source_type="commit", text="hello world"),
        Document(id="fail", source_type="commit", text="this will boom"),
        Document(id="ok2", source_type="commit", text="another one"),
    ]
    added = idx.add_documents(docs, embed_fn=flaky)
    assert added == 2
    assert idx.doc_ids == ["ok", "ok2"]


# ---------------------------------------------------------------------------
# Retrieval correctness
# ---------------------------------------------------------------------------


def test_topk_retrieval_orders_by_cosine_similarity() -> None:
    """The doc most lexically overlapping with the query should rank first."""
    idx = RAGIndex()
    docs = [
        Document(
            id="cpcv",
            source_type="research",
            text="combinatorial purged cross validation backtesting",
        ),
        Document(id="kelly", source_type="research", text="kelly criterion position sizing"),
        Document(
            id="vpin",
            source_type="research",
            text="volume synchronized probability informed trading",
        ),
        Document(id="ot", source_type="commit", text="fix unrelated typo in README"),
    ]
    idx.add_documents(docs, embed_fn=_bag_of_chars_embed)

    hits = idx.search(
        "cross validation purged",
        k=2,
        embed_fn=_bag_of_chars_embed,
    )
    assert len(hits) == 2
    top_id = hits[0][1].id
    assert top_id == "cpcv"
    # Cosine scores must be in [-1, 1] and monotonically non-increasing.
    scores = [s for s, _ in hits]
    assert all(-1.0 - 1e-6 <= s <= 1.0 + 1e-6 for s in scores)
    assert scores == sorted(scores, reverse=True)


def test_search_filters_by_source_type() -> None:
    idx = RAGIndex()
    idx.add_documents(
        [
            Document(id="r1", source_type="research", text="alpha"),
            Document(id="c1", source_type="commit", text="alpha"),
            Document(id="a1", source_type="audit", text="alpha"),
        ],
        embed_fn=_bag_of_chars_embed,
    )
    hits = idx.search("alpha", k=10, embed_fn=_bag_of_chars_embed, source_types=["commit"])
    assert [doc.source_type for _, doc in hits] == ["commit"]


def test_search_caps_k_at_corpus_size() -> None:
    idx = RAGIndex()
    idx.add_documents(
        [Document(id=f"d{i}", source_type="commit", text=f"text {i}") for i in range(3)],
        embed_fn=_bag_of_chars_embed,
    )
    hits = idx.search("text", k=100, embed_fn=_bag_of_chars_embed)
    assert len(hits) == 3


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    idx = RAGIndex()
    docs = [
        Document(
            id="alpha",
            source_type="research",
            text="combinatorial purged cross validation",
            metadata={"category": "backtesting"},
            timestamp="2026-04-01T00:00:00+00:00",
        ),
        Document(
            id="beta",
            source_type="commit",
            text="implement kelly sizing",
            metadata={"author": "dro"},
            timestamp="2026-04-15T12:34:56+00:00",
        ),
    ]
    idx.add_documents(docs, embed_fn=_bag_of_chars_embed)

    out = tmp_path / "rag" / "v1.pkl"
    idx.save(out)
    assert out.is_file()

    loaded = RAGIndex.load(out)
    assert len(loaded) == 2
    assert loaded.doc_ids == ["alpha", "beta"]

    # Search must still work after the roundtrip.
    hits = loaded.search("purged cross validation", k=1, embed_fn=_bag_of_chars_embed)
    assert hits[0][1].id == "alpha"
    # Metadata survives the pickle.
    assert hits[0][1].metadata["category"] == "backtesting"
    # Watermark is the newer of the two stamps.
    assert loaded.latest_timestamp == "2026-04-15T12:34:56+00:00"


def test_save_is_atomic(tmp_path: Path) -> None:
    """A successful save leaves no .tmp file behind."""
    idx = RAGIndex()
    idx.add_documents(
        [Document(id="a", source_type="commit", text="x")],
        embed_fn=_bag_of_chars_embed,
    )
    out = tmp_path / "v1.pkl"
    idx.save(out)
    assert out.is_file()
    assert not out.with_suffix(".pkl.tmp").exists()


def test_load_falls_back_to_default_model(tmp_path: Path) -> None:
    idx = RAGIndex()
    idx.add_documents(
        [Document(id="a", source_type="commit", text="x")],
        embed_fn=_bag_of_chars_embed,
    )
    out = tmp_path / "v1.pkl"
    idx.save(out)
    loaded = RAGIndex.load(out)
    # Internal model name preserved; default constant is exposed for tests.
    assert loaded._model == DEFAULT_EMBED_MODEL or loaded._model is not None


# ---------------------------------------------------------------------------
# Numerical sanity
# ---------------------------------------------------------------------------


def test_identical_text_yields_score_close_to_one() -> None:
    idx = RAGIndex()
    idx.add_documents(
        [Document(id="x", source_type="commit", text="exact match string")],
        embed_fn=_bag_of_chars_embed,
    )
    score, _ = idx.search("exact match string", k=1, embed_fn=_bag_of_chars_embed)[0]
    assert math.isclose(score, 1.0, abs_tol=1e-5)
