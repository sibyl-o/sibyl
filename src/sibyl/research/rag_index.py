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
* Storage is a single pickle: a ``numpy`` (N, D) embedding matrix
  plus the list of ``Document`` records with metadata. Cosine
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
  and continue.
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
    ``RuntimeError`` after exhausting retries. The text is truncated
    to a generous 32 KB before being sent -- nomic-embed-text caps
    at ~8K tokens but we let the server handle truncation.
    """
    base = url or _ollama_url()
    endpoint = f"{base}/api/embeddings"
    # Trim absurd inputs to keep payloads sane. Server-side truncation
    # happens at the model context window (~8k tokens).
    payload_text = text[:32000] if text else ""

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

    raise RuntimeError(
        f"Failed to embed text via Ollama after {max_retries} attempts: {last_err}"
    )


class RAGIndex:
    """In-memory cosine-similarity index over Ollama embeddings.

    Stores an (N, D) ``float32`` numpy matrix of L2-normalised
    embeddings alongside the parallel list of ``Document`` records.
    Search is a single matmul; save/load is a single pickle file.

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
        # Parallel arrays / lists keyed by insertion order.
        self._embeddings: np.ndarray | None = None  # (N, D) float32, L2-normalised
        self._docs: list[Document] = []
        # Maps doc.id -> row index for O(1) dedup checks.
        self._id_index: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._docs)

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

    def add_documents(
        self,
        docs: list[Document],
        *,
        embed_fn: Any | None = None,
        progress_every: int = 100,
    ) -> int:
        """Embed and append new documents.

        Parameters
        ----------
        docs:
            Documents to add. Items whose ``id`` is already present
            are silently skipped (no re-embed).
        embed_fn:
            Optional callable ``(text: str) -> np.ndarray``. If
            provided, used in place of the live Ollama call. Tests
            inject a mock embedder here.
        progress_every:
            Log a progress line every N successful embeddings. Set
            to ``0`` to disable.

        Returns
        -------
        Number of documents actually embedded (post-dedup).
        """
        embedder = embed_fn or (
            lambda text: _embed_one(text, model=self._model, url=self._ollama_url)
        )

        new_vectors: list[np.ndarray] = []
        new_docs: list[Document] = []

        for i, doc in enumerate(docs):
            if doc.id in self._id_index:
                continue
            try:
                vec = embedder(doc.text)
            except Exception:
                logger.exception("Failed to embed doc id=%s -- skipping", doc.id)
                continue
            new_vectors.append(np.asarray(vec, dtype=np.float32))
            new_docs.append(doc)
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

        start = len(self._docs)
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
        scores = self._embeddings @ q  # (N,)
        # Argsort descending; argpartition would be faster but the
        # constant-factor difference at N<100k is negligible and full
        # sort is needed when callers post-filter by source_type.
        order = np.argsort(-scores)
        results: list[tuple[float, Document]] = []
        for idx in order:
            doc = self._docs[int(idx)]
            if source_types and doc.source_type not in source_types:
                continue
            results.append((float(scores[int(idx)]), doc))
            if len(results) >= k:
                break
        return results

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: Path | str) -> None:
        """Atomically pickle the (matrix, docs) pair to ``path``.

        Writes to ``<path>.tmp`` first then renames so a partially
        written index never replaces a working one.
        """
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "model": self._model,
            "embeddings": self._embeddings,
            "docs": [d.to_dict() for d in self._docs],
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("wb") as fh:
            pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(path)
        logger.info(
            "Saved RAG index: %d docs, dim=%s, path=%s",
            len(self._docs),
            None if self._embeddings is None else self._embeddings.shape[1],
            path,
        )

    @classmethod
    def load(cls, path: Path | str) -> RAGIndex:
        """Load a previously-saved index.

        Restores embeddings and documents but **not** the Ollama
        URL/model -- those default to environment-driven values, so
        a single index file works across machines.
        """
        path = Path(path)
        with path.open("rb") as fh:
            payload = pickle.load(fh)
        idx = cls(model=payload.get("model", DEFAULT_EMBED_MODEL))
        embeddings = payload.get("embeddings")
        idx._embeddings = (
            None if embeddings is None else np.asarray(embeddings, dtype=np.float32)
        )
        for d in payload.get("docs", []):
            doc = Document(**d)
            idx._id_index[doc.id] = len(idx._docs)
            idx._docs.append(doc)
        logger.info("Loaded RAG index: %d docs from %s", len(idx._docs), path)
        return idx
