"""Vector index sidecar for the PlaybookStore.

Mirrors every PG ``playbooks`` insert into a LanceDB table at
``data/playbooks_vector.lance`` so the synthesizer (and agents) can
semantic-search prior playbooks before distilling a new one, and so
domain/regime-fuzzy retrieval works where an exact ``signature`` match
doesn't exist.

Structurally identical to :mod:`sibyl.learning.lessons_vector` (same
``nomic-embed-text`` via local Ollama, so the embeddings are
interchangeable with the OpenClaw memory-lancedb plugin). The one
addition is a blended retrieval rank: a playbook that both *matches* the
query and has *worked* should outrank a closer-but-unproven one, so

    rank = 0.7 * similarity + 0.3 * success_score

Best-effort throughout: PG is ground truth, this is an accelerator.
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
        "SIBYL_PLAYBOOKS_VECTOR_DIR",
        "/home/sibyl/sibyl/data/playbooks_vector.lance",
    )
)
EMBED_URL = os.environ.get(
    "SIBYL_OLLAMA_EMBED_URL",
    "http://localhost:11434/api/embeddings",
)
EMBED_MODEL = os.environ.get("SIBYL_OLLAMA_EMBED_MODEL", "nomic-embed-text")
EMBED_DIMS = int(os.environ.get("SIBYL_OLLAMA_EMBED_DIMS", "768"))
EMBED_TIMEOUT_S = float(os.environ.get("SIBYL_OLLAMA_EMBED_TIMEOUT_S", "5"))

_TABLE = "playbooks"
_lock = threading.Lock()

#: Retrieval-rank blend weights (similarity vs proven success).
SIM_WEIGHT = 0.7
SCORE_WEIGHT = 0.3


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
                "playbook_vector: embedding shape mismatch (got len=%s expected=%d)",
                len(vec) if isinstance(vec, list) else type(vec).__name__,
                EMBED_DIMS,
            )
            return None
        return [float(x) for x in vec]
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("playbook_vector: embed failed (%s)", exc)
        return None


def _open_table() -> Any | None:
    """Open or create the playbooks table. Returns None if lancedb unavailable."""
    try:
        import lancedb
        import pyarrow as pa
    except ImportError:
        logger.warning("playbook_vector: lancedb/pyarrow not installed")
        return None
    DEFAULT_LANCE_DIR.parent.mkdir(parents=True, exist_ok=True)
    db = lancedb.connect(str(DEFAULT_LANCE_DIR))
    raw = db.list_tables()
    table_names = list(getattr(raw, "tables", raw))
    if _TABLE in table_names:
        return db.open_table(_TABLE)
    schema = pa.schema(
        [
            pa.field("id", pa.int64()),
            pa.field("created_at", pa.string()),
            pa.field("trigger_kind", pa.string()),
            pa.field("signature", pa.string()),
            pa.field("domain", pa.string()),
            pa.field("title", pa.string()),
            pa.field("steps_json", pa.string()),
            pa.field("success_score", pa.float32()),
            pa.field("vector", pa.list_(pa.float32(), EMBED_DIMS)),
        ]
    )
    return db.create_table(_TABLE, schema=schema, mode="create")


def _steps_text(steps: list[dict[str, Any]]) -> str:
    """Flatten steps into embeddable text (phase: text per line)."""
    lines: list[str] = []
    for step in steps or []:
        if isinstance(step, dict):
            lines.append(f"{step.get('phase', '')}: {step.get('text', '')}")
    return "\n".join(lines)


def index_playbook(
    *,
    playbook_id: int,
    trigger_kind: str,
    signature: str,
    domain: str | None,
    title: str,
    steps: list[dict[str, Any]],
    success_score: float = 0.0,
) -> bool:
    """Index a single playbook into LanceDB. Returns True on success.

    Called from ``PlaybookStore.write`` after the PG insert succeeds.
    Best-effort — failures here must not affect the caller.
    """
    text = f"{title}\n\n{signature}\n\n{_steps_text(steps)}"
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
                        "id": int(playbook_id),
                        "created_at": datetime.now(UTC).isoformat(),
                        "trigger_kind": trigger_kind,
                        "signature": signature,
                        "domain": domain or "",
                        "title": title,
                        "steps_json": json.dumps(steps, default=str)[:8192],
                        "success_score": float(success_score),
                        "vector": vec,
                    }
                ]
            )
        return True
    except Exception as exc:  # noqa: BLE001 — must never propagate
        logger.warning("playbook_vector: insert failed (%s)", exc)
        return False


def search(
    query: str,
    *,
    k: int = 10,
    trigger_kind: str | None = None,
    domain: str | None = None,
) -> list[dict[str, Any]]:
    """k-NN search over indexed playbooks, re-ranked by the success blend.

    Returns metadata + ``rank`` (the blended score) per hit, sorted
    rank-descending. Empty list on any failure (lancedb unavailable,
    embed down, no rows).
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
            # Pull a few extra candidates so the success-score re-rank has
            # room to reorder the top-k.
            search_q = table.search(vec).limit(int(k) * 3)
            filters: list[str] = []
            if trigger_kind:
                filters.append(f"trigger_kind = '{trigger_kind}'")
            if domain:
                filters.append(f"domain = '{domain}'")
            if filters:
                search_q = search_q.where(" AND ".join(filters))
            rows = search_q.to_list()
    except Exception as exc:  # noqa: BLE001
        logger.warning("playbook_vector: search failed (%s)", exc)
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        distance = float(r.get("_distance", 0.0))
        similarity = 1.0 / (1.0 + distance)
        score = float(r.get("success_score", 0.0))
        out.append(
            {
                "id": int(r.get("id", 0)),
                "created_at": r.get("created_at"),
                "trigger_kind": r.get("trigger_kind"),
                "signature": r.get("signature"),
                "domain": r.get("domain"),
                "title": r.get("title"),
                "distance": distance,
                "success_score": score,
                "rank": SIM_WEIGHT * similarity + SCORE_WEIGHT * score,
            }
        )
    out.sort(key=lambda h: h["rank"], reverse=True)
    return out[: int(k)]
