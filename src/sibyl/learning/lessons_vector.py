"""Vector index sidecar for the LessonsStore.

Mirrors every PG ``lessons`` insert into a LanceDB table at
``data/lessons_vector.lance`` so agents can semantic-search prior
lessons before producing new ones (the weekly synthesizer was
rediscovering the same patterns each week — this stops that).

Embedding model: ``nomic-embed-text`` via local Ollama. Matches the
OpenClaw memory-lancedb plugin so embeddings are interchangeable if
we ever want to merge stores.

Best-effort: if the embedding endpoint is down or LanceDB is locked,
the PG write still succeeds and we log a warning. Lessons are ground
truth in PG — the vector index is just an accelerator.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_LANCE_DIR = Path(
    os.environ.get(
        "SIBYL_LESSONS_VECTOR_DIR",
        "/home/sibyl/sibyl/data/lessons_vector.lance",
    )
)
EMBED_URL = os.environ.get(
    "SIBYL_OLLAMA_EMBED_URL",
    "http://localhost:11434/api/embeddings",
)
EMBED_MODEL = os.environ.get("SIBYL_OLLAMA_EMBED_MODEL", "nomic-embed-text")
EMBED_DIMS = int(os.environ.get("SIBYL_OLLAMA_EMBED_DIMS", "768"))
EMBED_TIMEOUT_S = float(os.environ.get("SIBYL_OLLAMA_EMBED_TIMEOUT_S", "5"))

_TABLE = "lessons"
_lock = threading.Lock()


def _embed(text: str) -> list[float] | None:
    try:
        resp = httpx.post(
            EMBED_URL,
            json={"model": EMBED_MODEL, "prompt": text},
            timeout=EMBED_TIMEOUT_S,
        )
        resp.raise_for_status()
        vec = resp.json().get("embedding")
        if not isinstance(vec, list) or len(vec) != EMBED_DIMS:
            logger.warning(
                "lessons_vector: embedding shape mismatch (got len=%s expected=%d)",
                len(vec) if isinstance(vec, list) else type(vec).__name__,
                EMBED_DIMS,
            )
            return None
        return [float(x) for x in vec]
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("lessons_vector: embed failed (%s)", exc)
        return None


def _open_table() -> Any | None:
    """Open or create the lessons table. Returns None if lancedb unavailable."""
    try:
        import lancedb
        import pyarrow as pa
    except ImportError:
        logger.warning("lessons_vector: lancedb/pyarrow not installed")
        return None
    DEFAULT_LANCE_DIR.parent.mkdir(parents=True, exist_ok=True)
    db = lancedb.connect(str(DEFAULT_LANCE_DIR))
    # lancedb 0.30+ returns a ListTablesResponse with .tables attr;
    # earlier versions returned a plain list. Handle both.
    raw = db.list_tables()
    table_names = list(getattr(raw, "tables", raw))
    if _TABLE in table_names:
        return db.open_table(_TABLE)
    schema = pa.schema(
        [
            pa.field("id", pa.int64()),
            pa.field("created_at", pa.string()),
            pa.field("source", pa.string()),
            pa.field("kind", pa.string()),
            pa.field("domain", pa.string()),
            pa.field("summary", pa.string()),
            pa.field("detail_json", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), EMBED_DIMS)),
        ]
    )
    return db.create_table(_TABLE, schema=schema, mode="create")


def index_lesson(
    *,
    lesson_id: int,
    source: str,
    kind: str,
    domain: str | None,
    summary: str,
    detail: dict[str, Any],
) -> bool:
    """Index a single lesson into LanceDB. Returns True on success.

    Called from ``LessonsStore.write`` after the PG insert succeeds.
    Best-effort — failures here must not affect the caller.
    """
    text = summary
    if detail:
        text = f"{summary}\n\n{json.dumps(detail, default=str)[:4096]}"
    vec = _embed(text)
    if vec is None:
        return False
    try:
        with _lock:
            table = _open_table()
            if table is None:
                return False
            table.add(
                [
                    {
                        "id": int(lesson_id),
                        "created_at": datetime.now(UTC).isoformat(),
                        "source": source,
                        "kind": kind,
                        "domain": domain or "",
                        "summary": summary,
                        "detail_json": json.dumps(detail, default=str)[:8192],
                        "vector": vec,
                    }
                ]
            )
        return True
    except Exception as exc:  # noqa: BLE001 — must never propagate
        logger.warning("lessons_vector: insert failed (%s)", exc)
        return False


def search(
    query: str,
    *,
    k: int = 10,
    kind: str | None = None,
    domain: str | None = None,
) -> list[dict[str, Any]]:
    """k-NN search over indexed lessons. Returns metadata + distance per hit.

    Empty list on any failure (lancedb unavailable, embed down, no rows).
    """
    if not query.strip():
        return []
    vec = _embed(query)
    if vec is None:
        return []
    try:
        with _lock:
            table = _open_table()
            if table is None:
                return []
            search_q = table.search(vec).limit(int(k))
            filters: list[str] = []
            if kind:
                filters.append(f"kind = '{kind}'")
            if domain:
                filters.append(f"domain = '{domain}'")
            if filters:
                search_q = search_q.where(" AND ".join(filters))
            rows = search_q.to_list()
    except Exception as exc:  # noqa: BLE001
        logger.warning("lessons_vector: search failed (%s)", exc)
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "id": int(r.get("id", 0)),
                "created_at": r.get("created_at"),
                "source": r.get("source"),
                "kind": r.get("kind"),
                "domain": r.get("domain"),
                "summary": r.get("summary"),
                "distance": float(r.get("_distance", 0.0)),
            }
        )
    return out
