"""Cross-domain semantic search index over Sibyl decision history.

A small, file-backed RAG index purpose-built for Sibyl's operator
workflow:

* Documents are arbitrary text snippets (research items, git commit
  messages, audit-trail events, weekly LLM letters) tagged with a
  ``source_type`` and free-form metadata.
* Embeddings come from an Ollama-served `nomic-embed-text` model.
  The endpoint is read from ``OLLAMA_URL`` (default
  ``http://localhost:11434``) so the same code runs on the GMK
  production box and on a developer Mac.
* Storage is a single pickle: a ``numpy`` (M, D) chunk-embedding
  matrix, the chunk -> document map, a one-row-per-document matrix
  kept for pre-chunking readers, and the list of ``Document`` records
  with metadata. Cosine
  similarity is computed in-process via a single matmul. At
  Sibyl's scale (target ``< 100k`` docs) this comfortably fits in
  memory and serves a query in well under 100 ms.

Public API
----------

>>> idx = RAGIndex()
>>> idx.add_documents([Document(id="x", source_type="commit", text="hello")])
>>> idx.save(Path("data/rag_index/v1.pkl"))
>>> idx2 = RAGIndex.load(Path("data/rag_index/v1.pkl"))
>>> hits = idx2.search("hello", k=5)

Design notes
------------

* ``add_documents`` is incremental and de-duplicates by ``Document.id``;
  re-adding the same id is a no-op (we keep the previously embedded
  vector). This makes ``--incremental`` rebuilds cheap.
* Embeddings are L2-normalized at insertion time so ``search`` is a
  single ``embedding_matrix @ query_vec`` dot product.
* The Ollama HTTP call is small enough that retry logic lives inline
  (3 attempts with exponential backoff). On persistent failure we
  raise ``RuntimeError`` -- callers can decide to skip a doc, log,
  and continue. An over-window input is NOT transient: Ollama answers
  HTTP 500 "the input length exceeds the context length" every time,
  so that case raises :class:`ContextLengthExceeded` after one call.
* Documents are embedded in CHUNKS that fit nomic-embed-text's
  2048-token window (see ``DEFAULT_CHUNK_CHARS`` for the measurement).
  The embedding matrix has one row per chunk and ``_chunk_doc`` maps
  each row back to its document; ``search`` scores a document by its
  best chunk and returns each document at most once, with its full
  text. Until 2026-10-19 the whole ``text[:32000]`` was sent, and every
  document over the window (188 of 6,058 in the measured corpus) was
  skipped on every daily rebuild.
"""

from __future__ import annotations

import logging
import os
import pickle
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
import numpy as np

logger = logging.getLogger(__name__)

# nomic-embed-text returns 768-dim vectors. We don't hard-code the
# dimension -- we infer it from the first embedding -- but this is
# the expected value, useful for sanity checks.
NOMIC_EMBED_DIM = 768

DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_EMBED_MODEL = "nomic-embed-text"
DEFAULT_TIMEOUT_S = 30.0

# --- Chunk budget -----------------------------------------------------------
# nomic-embed-text's training context (Ollama logs n_ctx_train=2048 and loads
# it with KvSize 2048 on gmk). Inputs longer than this are refused with HTTP 500.
EMBED_CONTEXT_TOKENS = 2048
# Use at most this share of the window, so text denser than anything measured
# still fits before the re-split fallback has to fire.
CONTEXT_SAFETY_FRACTION = 0.75
# Worst tokens-per-char MEASURED on 2026-10-19 with the real nomic-embed-text
# tokenizer (Ollama 0.40.4 /api/embed prompt_eval_count, minus its 2 special
# tokens) over the live corpus: research + audit + reports copied from gmk and
# 2 years of commits, 6,058 docs cut into 10,555 pieces of <=1,200 chars.
# Densest piece >=200 chars: 0.5024 (an audit line, 107 tokens / 209 chars);
# densest 1,200-char piece: 0.5017 (commit 0bf229a8e, 604 tokens). Median of
# full 1,200-char pieces: 0.272. The repo ships no WordPiece tokenizer
# (``tokenizers``/``transformers`` are not installed), hence a char budget.
MEASURED_MAX_TOKENS_PER_CHAR = 0.503
# 3,000 * 0.503 + 2 = 1,511 tokens <= 0.75 * 2048 = 1,536. At the median
# density a chunk is ~815 tokens.
DEFAULT_CHUNK_CHARS = 3000
# A chunk the server still refuses is split in half and retried; below this
# size we stop splitting and the document is skipped.
MIN_RESPLIT_CHARS = 64
# Bound the cost of one pathological document (the longest commit message in
# the measured corpus is 114,238 chars, i.e. ~39 chunks).
MAX_DOC_CHARS = 200_000


class ContextLengthExceeded(RuntimeError):
    """Ollama refused the input because it is longer than the model's window."""


def _is_context_overflow(exc: httpx.HTTPStatusError) -> bool:
    try:
        body = exc.response.text
    except Exception:  # noqa: BLE001 -- an unreadable body is not an overflow
        return False
    return "exceeds the context length" in body


def chunk_text(text: str, max_chars: int) -> list[str]:
    """Split ``text`` into pieces of at most ``max_chars`` characters.

    The pieces partition the text exactly (``"".join(chunks) == text``).
    Each cut prefers, within the back half of the window, a paragraph
    break, then a line break, then a space; with none of those it cuts
    hard at ``max_chars``.
    """
    if max_chars < 1:
        raise ValueError(f"max_chars must be >= 1, got {max_chars}")
    chunks: list[str] = []
    pos = 0
    floor = max_chars // 2
    while len(text) - pos > max_chars:
        window = text[pos : pos + max_chars]
        cut = max_chars
        for sep in ("\n\n", "\n", " "):
            at = window.rfind(sep)
            if at >= floor:
                cut = at + len(sep)
                break
        chunks.append(text[pos : pos + cut])
        pos += cut
    chunks.append(text[pos:])
    return chunks


@dataclass
class AddStats:
    """What one :meth:`RAGIndex.add_documents` call did.

    ``candidates`` are the documents that were not already in the index
    (the ones it tried to embed); ``embedded + skipped == candidates``.
    """

    candidates: int = 0
    embedded: int = 0
    skipped: int = 0
    already_present: int = 0
    chunks: int = 0
    resplits: int = 0
    truncated: int = 0
    skipped_ids: list[str] = field(default_factory=list)


@dataclass
class Document:
    """A single text snippet to embed and search.

    Attributes
    ----------
    id:
        Stable identifier. For commits this is the SHA; for research
        items the registry ``item_id``; for audit events a generated
        UUID-like string. Used to de-duplicate on re-ingest.
    source_type:
        One of ``"commit"``, ``"research"``, ``"audit"``, ``"report"``.
        Free-form -- callers add new source types as needed.
    text:
        The raw text body to embed. The corpus builder is responsible
        for choosing what goes in (subject + body, title + notes,
        etc.).
    metadata:
        Arbitrary JSON-serializable dict: ``{"author": ..., "date": ...,
        "category": ..., "status": ..., ...}``. Surfaced verbatim in
        search hits.
    timestamp:
        ISO-8601 string. Used by ``--incremental`` rebuilds to skip
        documents whose timestamp is older than the previous build's
        watermark.
    """

    id: str
    source_type: str
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _ollama_url() -> str:
    return os.environ.get("OLLAMA_URL", DEFAULT_OLLAMA_URL).rstrip("/")


def _embed_one(
    text: str,
    *,
    model: str = DEFAULT_EMBED_MODEL,
    url: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_retries: int = 3,
) -> np.ndarray:
    """Embed a single text via Ollama. Returns an L2-normalized 1-D array.

    Retries with exponential backoff on transient HTTP errors. Raises
    ``RuntimeError`` after exhausting retries, or
    :class:`ContextLengthExceeded` at once when the input is longer than
    the model's window (deterministic, so retrying cannot help). The text
    is sent as given: callers chunk it first (see :func:`chunk_text`).
    """
    base = url or _ollama_url()
    endpoint = f"{base}/api/embeddings"
    payload_text = text or ""

    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            response = httpx.post(
                endpoint,
                json={"model": model, "prompt": payload_text},
                timeout=timeout,
            )
            response.raise_for_status()
            data = response.json()
            vec = np.asarray(data["embedding"], dtype=np.float32)
            # L2 normalise so cosine similarity is just a dot product.
            norm = float(np.linalg.norm(vec))
            if norm == 0.0:
                # Degenerate embedding -- return as-is (will rank low).
                return vec
            return vec / norm
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and _is_context_overflow(exc):
                raise ContextLengthExceeded(
                    f"input of {len(payload_text)} chars exceeds the {model} context length"
                ) from exc
            last_err = exc
            if attempt < max_retries - 1:
                sleep_s = 0.5 * (2**attempt)
                logger.warning(
                    "Embedding request failed (attempt %d/%d): %s -- retrying in %.1fs",
                    attempt + 1,
                    max_retries,
                    exc,
                    sleep_s,
                )
                time.sleep(sleep_s)

    raise RuntimeError(f"Failed to embed text via Ollama after {max_retries} attempts: {last_err}")


class RAGIndex:
    """In-memory cosine-similarity index over Ollama embeddings.

    Stores an (M, D) ``float32`` numpy matrix of L2-normalised CHUNK
    embeddings, the parallel ``_chunk_doc`` array (M,) mapping each
    chunk row to its document's position, and the list of ``Document``
    records. Search is a single matmul; save/load is a single pickle file.

    The index does **not** auto-flush: callers must invoke
    :meth:`save` to persist. This keeps test code obvious and makes
    rebuilds atomic (write to a temp path, ``rename``).
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_EMBED_MODEL,
        ollama_url: str | None = None,
    ) -> None:
        self._model = model
        self._ollama_url = ollama_url
        self._embeddings: np.ndarray | None = None  # (M, D) float32 chunk rows, L2-normalised
        self._chunk_doc: np.ndarray = np.zeros(0, dtype=np.int64)  # (M,) chunk row -> doc row
        self._docs: list[Document] = []
        # Maps doc.id -> doc row for O(1) dedup checks.
        self._id_index: dict[str, int] = {}
        self.last_add_stats = AddStats()

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._docs)

    @property
    def n_chunks(self) -> int:
        return 0 if self._embeddings is None else int(self._embeddings.shape[0])

    @property
    def doc_ids(self) -> list[str]:
        return [d.id for d in self._docs]

    @property
    def latest_timestamp(self) -> str | None:
        """Newest ISO-8601 timestamp across all docs (or None if empty).

        Used by ``--incremental`` to decide which new docs to embed.
        """
        stamps = [d.timestamp for d in self._docs if d.timestamp]
        return max(stamps) if stamps else None

    # ------------------------------------------------------------------
    # Mutation
    # ------------------------------------------------------------------

    def _embed_piece(self, piece: str, embedder: Any, stats: AddStats) -> list[np.ndarray]:
        """Embed one chunk; if the server says it is over the window, halve it.

        A vector that cannot be searched (not 1-D, non-finite, or zero-norm,
        which covers an empty one; ``{"embedding": null}`` arrives as a 0-dim
        nan) raises ``ValueError``, so the caller counts the document as
        skipped instead of storing it.
        """
        try:
            vec = np.asarray(embedder(piece), dtype=np.float32)
        except ContextLengthExceeded:
            if len(piece) <= MIN_RESPLIT_CHARS:
                raise
        else:
            if vec.ndim != 1 or not np.isfinite(vec).all():
                raise ValueError(f"degenerate embedding: shape={vec.shape}")
            if not float(np.linalg.norm(vec)) > 0.0:
                raise ValueError("degenerate embedding: zero norm")
            return [vec]
        stats.resplits += 1
        out: list[np.ndarray] = []
        for half in chunk_text(piece, (len(piece) + 1) // 2):
            if half.strip():
                out.extend(self._embed_piece(half, embedder, stats))
        return out

    def add_documents(
        self,
        docs: list[Document],
        *,
        embed_fn: Any | None = None,
        progress_every: int = 100,
        chunk_chars: int = DEFAULT_CHUNK_CHARS,
    ) -> int:
        """Embed and append new documents, one embedding per chunk.

        Parameters
        ----------
        docs:
            Documents to add. Items whose ``id`` is already present
            are silently skipped (no re-embed).
        embed_fn:
            Optional callable ``(text: str) -> np.ndarray``. If
            provided, used in place of the live Ollama call. Tests
            inject a mock embedder here. Raising
            :class:`ContextLengthExceeded` makes the chunk split again.
        progress_every:
            Log a progress line every N documents. Set to ``0`` to disable.
        chunk_chars:
            Character budget per chunk (see ``DEFAULT_CHUNK_CHARS``).

        A document is all-or-nothing: if any of its chunks cannot be
        embedded it is skipped whole and counted in
        ``self.last_add_stats``.

        Returns
        -------
        Number of documents actually embedded (post-dedup).
        """
        embedder = embed_fn or (
            lambda text: _embed_one(text, model=self._model, url=self._ollama_url)
        )
        stats = AddStats()
        self.last_add_stats = stats

        new_vectors: list[np.ndarray] = []
        new_owner: list[int] = []
        new_docs: list[Document] = []
        new_ids: set[str] = set()
        start = len(self._docs)

        for i, doc in enumerate(docs):
            if doc.id in self._id_index or doc.id in new_ids:
                stats.already_present += 1
                continue
            stats.candidates += 1
            text = doc.text or ""
            if len(text) > MAX_DOC_CHARS:
                stats.truncated += 1
                logger.warning(
                    "Doc id=%s is %d chars; embedding its first %d",
                    doc.id,
                    len(text),
                    MAX_DOC_CHARS,
                )
                text = text[:MAX_DOC_CHARS]
            # A blank doc has nothing to embed. It is a counted skip, so the
            # rebuild's skip gate sees it; it is never a 0-chunk "embedded" doc
            # (unsearchable, and dropped uncounted when alone in a batch).
            pieces = [c for c in chunk_text(text, chunk_chars) if c.strip()]
            try:
                vecs: list[np.ndarray] = []
                for piece in pieces:
                    vecs.extend(self._embed_piece(piece, embedder, stats))
            except Exception:
                logger.exception("Failed to embed doc id=%s -- skipping", doc.id)
                stats.skipped += 1
                stats.skipped_ids.append(doc.id)
                continue
            if not vecs:
                logger.warning("Doc id=%s has no embeddable text -- skipping", doc.id)
                stats.skipped += 1
                stats.skipped_ids.append(doc.id)
                continue
            row = start + len(new_docs)
            new_vectors.extend(vecs)
            new_owner.extend([row] * len(vecs))
            new_docs.append(doc)
            new_ids.add(doc.id)
            stats.embedded += 1
            stats.chunks += len(vecs)
            if progress_every and (i + 1) % progress_every == 0:
                logger.info("Embedded %d / %d documents", i + 1, len(docs))

        if not new_vectors:
            return 0

        new_matrix = np.vstack(new_vectors).astype(np.float32, copy=False)
        if self._embeddings is None:
            self._embeddings = new_matrix
        else:
            if new_matrix.shape[1] != self._embeddings.shape[1]:
                raise ValueError(
                    "Embedding dimension mismatch: existing="
                    f"{self._embeddings.shape[1]} new={new_matrix.shape[1]}"
                )
            self._embeddings = np.vstack([self._embeddings, new_matrix])
        self._chunk_doc = np.concatenate([self._chunk_doc, np.asarray(new_owner, dtype=np.int64)])

        for offset, doc in enumerate(new_docs):
            self._id_index[doc.id] = start + offset
            self._docs.append(doc)

        return len(new_docs)

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        k: int = 10,
        *,
        embed_fn: Any | None = None,
        source_types: list[str] | None = None,
    ) -> list[tuple[float, Document]]:
        """Return the top-k documents by cosine similarity.

        A document's score is its best chunk's score; each document is
        returned at most once, with its full text, and ``k`` counts
        documents (not chunks).

        Parameters
        ----------
        query:
            Free-form text query; embedded the same way as documents.
        k:
            Maximum results to return. Capped at the corpus size.
        embed_fn:
            Optional callable for tests; same contract as
            :meth:`add_documents`.
        source_types:
            Optional filter -- if given, only documents whose
            ``source_type`` is in this list are returned. Filtering
            happens *after* ranking, so ``k`` is a hard cap on the
            number of returned items but the underlying matmul still
            scans the whole index (cheap).
        """
        if self._embeddings is None or len(self._docs) == 0:
            return []

        embedder = embed_fn or (
            lambda text: _embed_one(text, model=self._model, url=self._ollama_url)
        )
        q = np.asarray(embedder(query), dtype=np.float32)
        # Defensive re-norm in case a custom embed_fn returned a raw vec.
        norm = float(np.linalg.norm(q))
        if norm > 0.0:
            q = q / norm

        # Both sides L2-normalised, so dot == cosine similarity.
        scores = self._embeddings @ q  # (M,)
        order = np.argsort(-scores, kind="stable")
        results: list[tuple[float, Document]] = []
        # Keyed by id, not row: a lower-scoring chunk of a doc already ranked,
        # and a second stored copy of the same id (the gmk index holds 3), are
        # both dropped.
        seen: set[str] = set()
        for row in order:
            doc = self._docs[int(self._chunk_doc[int(row)])]
            if doc.id in seen:
                continue
            seen.add(doc.id)
            if source_types and doc.source_type not in source_types:
                continue
            results.append((float(scores[int(row)]), doc))
            if len(results) >= k:
                break
        return results

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _doc_level_embeddings(self) -> np.ndarray | None:
        """One row per document: the re-normalised mean of its chunk vectors.

        Written as the payload's ``embeddings`` key so code that predates
        chunking (one row per doc, ``docs[row]``) still reads a v2 file
        correctly after a rollback.
        """
        if self._embeddings is None:
            return None
        out = np.zeros((len(self._docs), self._embeddings.shape[1]), dtype=np.float32)
        np.add.at(out, self._chunk_doc, self._embeddings)
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        np.divide(out, norms, out=out, where=norms > 0)
        return out

    def save(self, path: Path | str) -> None:
        """Atomically pickle the index to ``path``.

        Payload version 2: ``chunk_embeddings`` (M, D) + ``chunk_doc_rows``
        (M,) are the searchable rows; ``embeddings`` keeps the version-1
        meaning (one row per doc) for readers that predate chunking.

        Writes to ``<path>.tmp`` first then renames so a partially
        written index never replaces a working one.
        """
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "model": self._model,
            "embeddings": self._doc_level_embeddings(),
            "chunk_embeddings": self._embeddings,
            "chunk_doc_rows": self._chunk_doc.copy(),
            "docs": [d.to_dict() for d in self._docs],
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("wb") as fh:
            pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(path)
        logger.info(
            "Saved RAG index: %d docs, %d chunks, dim=%s, path=%s",
            len(self._docs),
            self.n_chunks,
            None if self._embeddings is None else self._embeddings.shape[1],
            path,
        )

    @classmethod
    def load(cls, path: Path | str) -> RAGIndex:
        """Load a previously-saved index (payload version 1 or 2).

        A version-1 file has one embedding row per document; it loads as
        one chunk per document. Restores embeddings and documents but
        **not** the Ollama URL -- that defaults to environment-driven
        values, so a single index file works across machines.
        """
        path = Path(path)
        with path.open("rb") as fh:
            payload = pickle.load(fh)
        idx = cls(model=payload.get("model", DEFAULT_EMBED_MODEL))
        for d in payload.get("docs", []):
            doc = Document(**d)
            idx._id_index[doc.id] = len(idx._docs)
            idx._docs.append(doc)
        n_docs = len(idx._docs)

        if payload.get("chunk_embeddings") is not None:
            emb = np.asarray(payload["chunk_embeddings"], dtype=np.float32)
            owner = np.asarray(payload.get("chunk_doc_rows"), dtype=np.int64).reshape(-1)
            if owner.shape[0] != emb.shape[0]:
                raise ValueError(
                    f"{path}: {emb.shape[0]} chunk rows but {owner.shape[0]} chunk_doc_rows"
                )
            if owner.size and (owner.min() < 0 or owner.max() >= n_docs):
                raise ValueError(f"{path}: chunk_doc_rows point outside the {n_docs} docs")
            idx._embeddings, idx._chunk_doc = emb, owner
        elif payload.get("embeddings") is not None:
            emb = np.asarray(payload["embeddings"], dtype=np.float32)
            if emb.shape[0] != n_docs:
                raise ValueError(f"{path}: {emb.shape[0]} embedding rows but {n_docs} docs")
            idx._embeddings, idx._chunk_doc = emb, np.arange(n_docs, dtype=np.int64)
        logger.info("Loaded RAG index: %d docs, %d chunks from %s", n_docs, idx.n_chunks, path)
        return idx
