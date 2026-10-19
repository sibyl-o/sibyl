"""Chunked embedding for the RAG index (nomic-embed-text has a 2048-token window).

Before this change ``_embed_one`` sent ``text[:32000]`` to Ollama, so every
document longer than the model's context window came back as HTTP 500 "the
input length exceeds the context length" and was skipped -- 183 docs on
2026-10-19, the longest ones (weekly letters, big commits) -- while the
rebuild still exited 0.

The fake embedders here model the SERVER's behaviour: they refuse any input
longer than a fixed limit, the way Ollama refuses an over-window prompt.
Names are reached through the module (``ri.<name>``) so that, on the parent
commit, each test fails on its own instead of the whole file failing to import.
"""

from __future__ import annotations

import pickle
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

import sibyl.research.rag_index as ri
from sibyl.research.rag_index import Document, RAGIndex

DIM = 32


def _bag_embed(text: str) -> np.ndarray:
    vec = np.zeros(DIM, dtype=np.float32)
    for ch in text.lower():
        vec[ord(ch) % DIM] += 1.0
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


def _word_embed(text: str) -> np.ndarray:
    """Hash words into buckets: a rare word in a chunk dominates that chunk."""
    vec = np.zeros(256, dtype=np.float32)
    for w in text.lower().split():
        vec[sum(map(ord, w)) % 256] += 1.0
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


def _server_limited(limit: int, inner: Any = _bag_embed) -> Any:
    """An embedder that refuses inputs longer than ``limit`` chars, like Ollama does."""
    seen: list[int] = []

    def embed(text: str) -> np.ndarray:
        seen.append(len(text))
        if len(text) > limit:
            raise ri.ContextLengthExceeded(
                f"the input length exceeds the context length ({len(text)})"
            )
        return inner(text)

    embed.seen = seen  # type: ignore[attr-defined]
    return embed


# ---------------------------------------------------------------------------
# chunk_text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("max_chars", [7, 50, 333, 4000])
def test_chunk_text_partitions_the_text_within_budget(max_chars: int) -> None:
    text = ("alpha beta\ngamma delta epsilon\n\n" * 200) + "x" * 900 + " tail words here"
    chunks = ri.chunk_text(text, max_chars)
    assert "".join(chunks) == text  # nothing lost, nothing duplicated
    assert all(0 < len(c) <= max_chars for c in chunks)


def test_chunk_text_short_text_is_one_chunk() -> None:
    assert ri.chunk_text("hello", 5) == ["hello"]
    assert ri.chunk_text("hello", 6) == ["hello"]
    assert ri.chunk_text("hello!", 5) != ["hello!"]


def test_chunk_text_prefers_paragraph_then_line_then_word_breaks() -> None:
    para = "a" * 60 + "\n\n" + "b" * 30
    assert ri.chunk_text(para, 80) == ["a" * 60 + "\n\n", "b" * 30]
    line = "a" * 60 + "\n" + "b" * 30
    assert ri.chunk_text(line, 80) == ["a" * 60 + "\n", "b" * 30]
    word = "a" * 60 + " " + "b" * 30
    assert ri.chunk_text(word, 80) == ["a" * 60 + " ", "b" * 30]
    # No separator in the back half of the window: a hard cut at the budget.
    hard = "a" * 30 + " " + "b" * 100
    assert ri.chunk_text(hard, 80)[0] == hard[:80]


def test_chunk_text_separator_window_starts_exactly_at_half_the_budget() -> None:
    """Budget 80 -> a separator at index 40 is used; one at index 39 is not."""
    at_floor = "a" * 40 + " " + "b" * 100
    assert ri.chunk_text(at_floor, 80)[0] == "a" * 40 + " "
    below_floor = "a" * 39 + " " + "b" * 100
    assert ri.chunk_text(below_floor, 80)[0] == below_floor[:80]


def test_chunk_text_rejects_nonpositive_budget() -> None:
    with pytest.raises(ValueError):
        ri.chunk_text("abc", 0)


def test_default_chunk_budget_is_inside_the_measured_window() -> None:
    """The char budget times the worst MEASURED tokens/char stays under the window.

    The calibration constants live in rag_index.py with the measurement they
    came from; this pins that the arithmetic still leaves the stated margin.
    """
    worst_tokens = ri.DEFAULT_CHUNK_CHARS * ri.MEASURED_MAX_TOKENS_PER_CHAR + 2
    assert worst_tokens <= ri.EMBED_CONTEXT_TOKENS * ri.CONTEXT_SAFETY_FRACTION
    assert ri.EMBED_CONTEXT_TOKENS == 2048


# ---------------------------------------------------------------------------
# add_documents: long documents are chunked, not skipped
# ---------------------------------------------------------------------------


def test_long_document_is_indexed_not_skipped() -> None:
    embed = _server_limited(500)
    idx = RAGIndex()
    long_text = "weekly letter paragraph about sizing and drift.\n" * 400  # ~19k chars
    added = idx.add_documents(
        [
            Document(id="report:big.md", source_type="report", text=long_text),
            Document(id="commit:small", source_type="commit", text="fix typo"),
        ],
        embed_fn=embed,
        chunk_chars=500,
    )
    assert added == 2
    assert idx.doc_ids == ["report:big.md", "commit:small"]
    assert len(idx) == 2
    assert idx.n_chunks > 2
    assert max(embed.seen) <= 500
    stats = idx.last_add_stats
    assert (stats.candidates, stats.embedded, stats.skipped) == (2, 2, 0)


def test_default_path_never_posts_more_than_the_chunk_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drive the real Ollama call path: every posted prompt fits the budget."""
    posted: list[int] = []

    def fake_post(url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        posted.append(len(json["prompt"]))
        req = httpx.Request("POST", url)
        return httpx.Response(200, json={"embedding": [1.0] + [0.0] * 7}, request=req)

    monkeypatch.setattr(ri.httpx, "post", fake_post)
    idx = RAGIndex()
    added = idx.add_documents([Document(id="big", source_type="report", text="word " * 6000)])
    assert added == 1
    assert len(posted) > 1
    assert max(posted) <= ri.DEFAULT_CHUNK_CHARS


def test_context_overflow_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deterministic over-window 500 raises ContextLengthExceeded after ONE call."""
    calls: list[int] = []

    def fake_post(url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        calls.append(1)
        req = httpx.Request("POST", url)
        return httpx.Response(
            500, json={"error": "the input length exceeds the context length"}, request=req
        )

    monkeypatch.setattr(ri.httpx, "post", fake_post)
    monkeypatch.setattr(ri.time, "sleep", lambda s: None)
    with pytest.raises(ri.ContextLengthExceeded):
        ri._embed_one("x" * 10, url="http://fake")
    assert calls == [1]


def test_other_500s_are_still_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: a transient 500 keeps the 3-attempt retry and is not a context overflow."""
    calls: list[int] = []

    def fake_post(url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        calls.append(1)
        req = httpx.Request("POST", url)
        return httpx.Response(500, json={"error": "model runner crashed"}, request=req)

    monkeypatch.setattr(ri.httpx, "post", fake_post)
    monkeypatch.setattr(ri.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError) as exc:
        ri._embed_one("x", url="http://fake")
    assert not isinstance(exc.value, ri.ContextLengthExceeded)
    assert len(calls) == 3


def test_a_chunk_the_server_still_refuses_is_split_again() -> None:
    """If the char budget under-estimates a dense chunk, halve it instead of skipping."""
    embed = _server_limited(120)
    idx = RAGIndex()
    added = idx.add_documents(
        [Document(id="dense", source_type="commit", text="0123456789abcdef " * 60)],
        embed_fn=embed,
        chunk_chars=1000,
    )
    assert added == 1
    assert idx.last_add_stats.resplits >= 1
    assert idx.last_add_stats.skipped == 0


def test_a_document_with_an_unembeddable_chunk_is_skipped_whole() -> None:
    """All-or-nothing per document: no partially indexed docs."""

    def embed(text: str) -> np.ndarray:
        if "POISON" in text:
            raise RuntimeError("embedding service down")
        return _bag_embed(text)

    idx = RAGIndex()
    text = ("clean words " * 50) + "POISON" + (" clean words" * 50)
    added = idx.add_documents(
        [
            Document(id="bad", source_type="report", text=text),
            Document(id="ok", source_type="commit", text="clean"),
        ],
        embed_fn=embed,
        chunk_chars=100,
    )
    assert added == 1
    assert idx.doc_ids == ["ok"]
    assert idx.n_chunks == 1
    stats = idx.last_add_stats
    assert (stats.candidates, stats.embedded, stats.skipped) == (2, 1, 1)
    assert stats.skipped_ids == ["bad"]


def test_already_present_docs_are_not_candidates() -> None:
    idx = RAGIndex()
    docs = [Document(id="a", source_type="commit", text="one")]
    idx.add_documents(docs, embed_fn=_bag_embed)
    idx.add_documents(
        docs + [Document(id="b", source_type="commit", text="two")], embed_fn=_bag_embed
    )
    stats = idx.last_add_stats
    assert (stats.candidates, stats.embedded, stats.skipped, stats.already_present) == (1, 1, 0, 1)


# ---------------------------------------------------------------------------
# search maps chunks back to documents
# ---------------------------------------------------------------------------


def _long_doc_with_tail(tail: str) -> str:
    return ("ordinary filler sentence number words " * 300) + "\n\n" + tail


def test_search_finds_a_long_doc_by_its_tail_and_returns_the_whole_doc() -> None:
    idx = RAGIndex()
    text = _long_doc_with_tail("zanzibar quokka xylophone")
    idx.add_documents(
        [
            Document(id="long", source_type="report", text=text, metadata={"m": 1}),
            Document(id="other", source_type="commit", text="unrelated commit message words"),
        ],
        embed_fn=_word_embed,
        chunk_chars=400,
    )
    hits = idx.search("zanzibar quokka xylophone", k=1, embed_fn=_word_embed)
    assert hits[0][1].id == "long"
    assert hits[0][1].text == text  # the document, not a chunk
    assert hits[0][1].metadata == {"m": 1}


def test_search_returns_each_document_once_and_k_counts_documents() -> None:
    idx = RAGIndex()
    idx.add_documents(
        [
            Document(id="long", source_type="report", text="alpha beta gamma " * 300),
            Document(id="b", source_type="commit", text="alpha beta"),
            Document(id="c", source_type="commit", text="gamma alpha"),
        ],
        embed_fn=_word_embed,
        chunk_chars=200,
    )
    assert idx.n_chunks > 3
    hits = idx.search("alpha beta gamma", k=3, embed_fn=_word_embed)
    ids = [d.id for _, d in hits]
    assert sorted(ids) == ["b", "c", "long"]
    scores = [s for s, _ in hits]
    assert scores == sorted(scores, reverse=True)


def test_search_source_filter_still_returns_k_docs_after_chunk_dedup() -> None:
    idx = RAGIndex()
    idx.add_documents(
        [
            Document(id="r_long", source_type="report", text="alpha " * 400),
            Document(id="c1", source_type="commit", text="alpha one"),
            Document(id="c2", source_type="commit", text="alpha two"),
        ],
        embed_fn=_word_embed,
        chunk_chars=100,
    )
    hits = idx.search("alpha", k=2, embed_fn=_word_embed, source_types=["commit"])
    assert sorted(d.id for _, d in hits) == ["c1", "c2"]


# ---------------------------------------------------------------------------
# Persistence: v1 files still load; v2 files stay readable by v1 code
# ---------------------------------------------------------------------------


def _write_v1(path: Path, texts: dict[str, str]) -> None:
    docs = [Document(id=i, source_type="commit", text=t).to_dict() for i, t in texts.items()]
    emb = np.vstack([_bag_embed(t) for t in texts.values()]).astype(np.float32)
    with path.open("wb") as fh:
        pickle.dump(
            {"version": 1, "model": "nomic-embed-text", "embeddings": emb, "docs": docs}, fh
        )


def test_v1_pickle_loads_as_one_chunk_per_doc_and_accepts_long_docs(tmp_path: Path) -> None:
    p = tmp_path / "v1.pkl"
    _write_v1(p, {"a": "kelly sizing", "b": "purged cross validation"})
    idx = RAGIndex.load(p)
    assert len(idx) == 2
    assert idx.n_chunks == 2
    assert idx.search("purged cross validation", k=1, embed_fn=_bag_embed)[0][1].id == "b"
    # The daily --incremental run loads a v1 file and adds the previously-skipped long docs.
    idx.add_documents(
        [Document(id="big", source_type="report", text="zanzibar " * 2000)],
        embed_fn=_server_limited(300),
        chunk_chars=300,
    )
    assert idx.doc_ids == ["a", "b", "big"]
    assert idx.search("zanzibar", k=1, embed_fn=_bag_embed)[0][1].id == "big"


def test_v2_roundtrip_preserves_chunks(tmp_path: Path) -> None:
    idx = RAGIndex()
    idx.add_documents(
        [
            Document(id="long", source_type="report", text=_long_doc_with_tail("zanzibar quokka")),
            Document(id="s", source_type="commit", text="short words"),
        ],
        embed_fn=_word_embed,
        chunk_chars=400,
    )
    p = tmp_path / "v2.pkl"
    idx.save(p)
    loaded = RAGIndex.load(p)
    assert loaded.doc_ids == ["long", "s"]
    assert loaded.n_chunks == idx.n_chunks
    assert loaded.search("zanzibar quokka", k=1, embed_fn=_word_embed)[0][1].id == "long"


def test_v2_payload_keeps_a_doc_level_embeddings_matrix(tmp_path: Path) -> None:
    """Rollback safety: v1 code reads payload['embeddings'] as one row per doc.

    The doc-level row is the re-normalised mean of the doc's chunk vectors, so
    a reader that indexes ``docs[row]`` gets the right document.
    """
    idx = RAGIndex()
    idx.add_documents(
        [
            Document(id="long", source_type="report", text="alpha beta gamma " * 300),
            Document(id="s", source_type="commit", text="delta"),
        ],
        embed_fn=_word_embed,
        chunk_chars=200,
    )
    p = tmp_path / "v2.pkl"
    idx.save(p)
    with p.open("rb") as fh:
        payload = pickle.load(fh)
    assert payload["version"] == 2
    assert payload["embeddings"].shape[0] == len(payload["docs"]) == 2
    assert payload["chunk_embeddings"].shape[0] == idx.n_chunks
    assert list(payload["chunk_doc_rows"]) == sorted(payload["chunk_doc_rows"])
    norms = np.linalg.norm(payload["embeddings"], axis=1)
    assert np.allclose(norms, 1.0, atol=1e-5)
    # Row 1 (a single-chunk doc) is exactly its one chunk vector.
    assert np.allclose(payload["embeddings"][1], _word_embed("delta"), atol=1e-6)


def test_load_rejects_a_chunk_map_that_points_past_the_docs(tmp_path: Path) -> None:
    p = tmp_path / "bad.pkl"
    emb = np.vstack([_bag_embed("a"), _bag_embed("b")])
    with p.open("wb") as fh:
        pickle.dump(
            {
                "version": 2,
                "model": "nomic-embed-text",
                "embeddings": emb[:1],
                "chunk_embeddings": emb,
                "chunk_doc_rows": np.array([0, 1]),
                "docs": [Document(id="a", source_type="commit", text="a").to_dict()],
            },
            fh,
        )
    with pytest.raises(ValueError):
        RAGIndex.load(p)


def test_load_rejects_a_v1_matrix_whose_rows_do_not_match_docs(tmp_path: Path) -> None:
    p = tmp_path / "bad1.pkl"
    with p.open("wb") as fh:
        pickle.dump(
            {
                "version": 1,
                "embeddings": np.vstack([_bag_embed("a"), _bag_embed("b")]),
                "docs": [Document(id="a", source_type="commit", text="a").to_dict()],
            },
            fh,
        )
    with pytest.raises(ValueError):
        RAGIndex.load(p)


# ---------------------------------------------------------------------------
# Guard boundaries
# ---------------------------------------------------------------------------


def test_resplit_stops_at_min_resplit_chars() -> None:
    """A refused piece of exactly MIN_RESPLIT_CHARS is not split again; one char more is."""
    n = ri.MIN_RESPLIT_CHARS
    idx = RAGIndex()
    idx.add_documents(
        [Document(id="at_floor", source_type="commit", text="a" * n)],
        embed_fn=_server_limited(n - 1),
        chunk_chars=10_000,
    )
    assert idx.last_add_stats.skipped == 1
    assert idx.last_add_stats.resplits == 0

    idx2 = RAGIndex()
    idx2.add_documents(
        [Document(id="above", source_type="commit", text="a" * (n + 1))],
        embed_fn=_server_limited(n),
        chunk_chars=10_000,
    )
    assert idx2.last_add_stats.skipped == 0
    assert idx2.last_add_stats.resplits == 1


def test_duplicate_ids_within_one_batch_are_embedded_once() -> None:
    idx = RAGIndex()
    added = idx.add_documents(
        [
            Document(id="a", source_type="commit", text="first"),
            Document(id="a", source_type="commit", text="second"),
        ],
        embed_fn=_bag_embed,
    )
    assert added == 1
    assert idx.doc_ids == ["a"]
    assert idx.n_chunks == 1
    assert idx.last_add_stats.already_present == 1


def test_max_doc_chars_bounds_one_document(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ri, "MAX_DOC_CHARS", 100)
    seen: list[str] = []

    def embed(text: str) -> np.ndarray:
        seen.append(text)
        return _bag_embed(text)

    idx = RAGIndex()
    idx.add_documents([Document(id="at", source_type="commit", text="x" * 100)], embed_fn=embed)
    assert idx.last_add_stats.truncated == 0
    idx.add_documents(
        [Document(id="over", source_type="commit", text="y" * 100 + "TAIL")], embed_fn=embed
    )
    assert idx.last_add_stats.truncated == 1
    assert "TAIL" not in "".join(seen)
    # The stored document keeps its full text; only the embedding input is bounded.
    assert idx.search("yyyy", k=1, embed_fn=_bag_embed)[0][1].text.endswith("TAIL")


@pytest.mark.parametrize(
    "blank",
    ["", " " * 5000, "\n" * 50, " \t\n" * 2000],
    ids=["empty", "spaces-5000", "newlines-50", "mixed-6000"],
)
def test_a_blank_document_is_skipped_not_counted_embedded(blank: str) -> None:
    """A doc with no non-whitespace text has nothing to embed: it is a SKIP the gate sees.

    Before the fold a 5,000-char whitespace doc under a server that refuses
    > 3,000 chars came back ``embedded=1, skipped=0, chunks=0``: alone it
    vanished from the index uncounted; beside a real doc it was appended with
    no chunk rows, so search could never return it.
    """
    embed = _server_limited(3000)
    idx = RAGIndex()
    added = idx.add_documents(
        [
            Document(id="ok", source_type="commit", text="hello world"),
            Document(id="blank", source_type="report", text=blank),
        ],
        embed_fn=embed,
    )
    stats = idx.last_add_stats
    assert added == 1
    assert idx.doc_ids == ["ok"]
    assert (stats.candidates, stats.embedded, stats.skipped) == (2, 1, 1)
    assert stats.skipped_ids == ["blank"]
    assert stats.chunks == 1
    assert idx._chunk_doc.tolist() == [0]
    assert embed.seen == [len("hello world")]  # type: ignore[attr-defined]


def test_a_blank_document_alone_is_a_counted_skip() -> None:
    idx = RAGIndex()
    added = idx.add_documents(
        [Document(id="blank", source_type="report", text=" " * 5000)],
        embed_fn=_server_limited(3000),
    )
    assert added == 0
    assert len(idx) == 0
    stats = idx.last_add_stats
    assert (stats.candidates, stats.embedded, stats.skipped) == (1, 0, 1)


def test_a_huge_blank_document_never_reaches_the_embedder() -> None:
    """``or [text]`` used to post a 200,000-char whitespace doc in ONE call."""
    seen: list[int] = []

    def embed(text: str) -> np.ndarray:
        seen.append(len(text))
        return _bag_embed(text)

    idx = RAGIndex()
    idx.add_documents(
        [Document(id="big", source_type="report", text=" " * 200_000)], embed_fn=embed
    )
    assert seen == []
    assert idx.last_add_stats.skipped == 1


def test_a_document_that_yields_no_vectors_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever path yields zero vectors, the doc is a skip, never a 0-chunk embed."""
    monkeypatch.setattr(RAGIndex, "_embed_piece", lambda self, piece, embedder, stats: [])
    idx = RAGIndex()
    added = idx.add_documents(
        [Document(id="novec", source_type="report", text="real words")], embed_fn=_bag_embed
    )
    assert added == 0
    stats = idx.last_add_stats
    assert (stats.candidates, stats.embedded, stats.skipped, stats.chunks) == (1, 0, 1, 0)
    assert stats.skipped_ids == ["novec"]


def _write_v2(path: Path, chunk_rows: list[int], n_chunk_vecs: int) -> None:
    emb = np.vstack([_bag_embed(str(i)) for i in range(n_chunk_vecs)])
    with path.open("wb") as fh:
        pickle.dump(
            {
                "version": 2,
                "model": "nomic-embed-text",
                "embeddings": emb[:2],
                "chunk_embeddings": emb,
                "chunk_doc_rows": np.array(chunk_rows),
                "docs": [
                    Document(id="a", source_type="commit", text="a").to_dict(),
                    Document(id="b", source_type="commit", text="b").to_dict(),
                ],
            },
            fh,
        )


def test_load_rejects_a_negative_chunk_row(tmp_path: Path) -> None:
    p = tmp_path / "neg.pkl"
    _write_v2(p, [0, -1], 2)
    with pytest.raises(ValueError):
        RAGIndex.load(p)


def test_load_rejects_a_chunk_map_of_the_wrong_length(tmp_path: Path) -> None:
    p = tmp_path / "len.pkl"
    _write_v2(p, [0, 1], 3)
    with pytest.raises(ValueError):
        RAGIndex.load(p)


def test_load_accepts_a_valid_v2_map(tmp_path: Path) -> None:
    """Control for the two rejections above: in-range rows of the right length load."""
    p = tmp_path / "ok.pkl"
    _write_v2(p, [0, 1, 1], 3)
    idx = RAGIndex.load(p)
    assert (len(idx), idx.n_chunks) == (2, 3)


# ---------------------------------------------------------------------------
# Panel r1 fold: degenerate embeddings and duplicate ids
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        np.full(DIM, np.nan, dtype=np.float32),
        np.zeros(DIM, dtype=np.float32),
        np.asarray(np.nan, dtype=np.float32),  # 0-dim: what {"embedding": null} becomes
        np.zeros(0, dtype=np.float32),
        np.ones((2, DIM), dtype=np.float32),
        np.array([1.0, np.inf] + [0.0] * (DIM - 2), dtype=np.float32),
    ],
    ids=["nan", "zero", "scalar-nan", "empty", "2d", "inf"],
)
def test_a_degenerate_embedding_is_a_counted_skip(bad: np.ndarray) -> None:
    """A vector that cannot be searched is a skip the gate sees, never an embed."""

    def embed(text: str) -> np.ndarray:
        return bad if "BAD" in text else _bag_embed(text)

    idx = RAGIndex()
    added = idx.add_documents(
        [
            Document(id="ok", source_type="commit", text="fine words"),
            Document(id="bad", source_type="report", text="BAD words"),
        ],
        embed_fn=embed,
    )
    stats = idx.last_add_stats
    assert added == 1
    assert idx.doc_ids == ["ok"]
    assert (stats.candidates, stats.embedded, stats.skipped) == (2, 1, 1)
    assert stats.skipped_ids == ["bad"]
    assert idx.n_chunks == 1


def test_a_null_embedding_from_ollama_is_a_counted_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive the real call path: {"embedding": null} used to be stored as a nan vector."""

    def fake_post(url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        req = httpx.Request("POST", url)
        if "BAD" in json["prompt"]:
            return httpx.Response(200, json={"embedding": None}, request=req)
        return httpx.Response(200, json={"embedding": [1.0] + [0.0] * 7}, request=req)

    monkeypatch.setattr(ri.httpx, "post", fake_post)
    monkeypatch.setattr(ri.time, "sleep", lambda s: None)
    idx = RAGIndex()
    idx.add_documents(
        [
            Document(id="ok", source_type="commit", text="fine"),
            Document(id="bad", source_type="commit", text="BAD"),
        ]
    )
    assert idx.doc_ids == ["ok"]
    assert idx.last_add_stats.skipped_ids == ["bad"]
    assert np.isfinite(idx._embeddings).all()  # type: ignore[arg-type]


def test_search_returns_a_duplicated_id_once(tmp_path: Path) -> None:
    """The gmk index stores 3 ids twice; a query must not spend two of its k slots on one id."""
    docs = [
        Document(id="research:dup", source_type="research", text="rough volatility").to_dict(),
        Document(id="research:dup", source_type="research", text="rough volatility").to_dict(),
        Document(id="other", source_type="commit", text="kelly sizing").to_dict(),
    ]
    emb = np.vstack(
        [_bag_embed("rough volatility"), _bag_embed("rough volatility"), _bag_embed("kelly")]
    ).astype(np.float32)
    p = tmp_path / "dup.pkl"
    with p.open("wb") as fh:
        pickle.dump(
            {"version": 1, "model": "nomic-embed-text", "embeddings": emb, "docs": docs}, fh
        )
    hits = RAGIndex.load(p).search("rough volatility", k=2, embed_fn=_bag_embed)
    assert [d.id for _, d in hits] == ["research:dup", "other"]
