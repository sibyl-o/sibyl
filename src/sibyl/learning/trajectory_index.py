"""Trajectory index — semantic search over Sibyl's own past work.

Hermes-style agents "search their own past sessions" (FTS5) before
acting. Sibyl's analog: index the raw *trajectories* it produces — the
artifacts that record what was tried and how it turned out — into a
LanceDB ``trajectories`` table so the playbook synthesizer (and the
``sibyl_trajectory_search`` MCP tool) can retrieve full detail behind a
distilled playbook, and so an agent can check "have we hit this before?"

Three trajectory sources, all best-effort:

* **kill_switch** — KSI artifacts under
  ``data/kill_switch_investigations/<trip>.response.md`` plus the
  ``pr_url`` recorded in the sibling ``<trip>.json`` packet (the
  resolution outcome).
* **routine** — claude-routine ``--output-format json`` envelopes (the
  gmk cron NL tasks), if present under ``data/claude_routine_outputs/``.
* **session** — Claude Code session transcripts
  (``~/.claude/projects/<proj>/*.jsonl``), summarized to their final
  assistant turn.

Structurally a clone of :mod:`sibyl.learning.lessons_vector` (same
``nomic-embed-text`` embeddings). PG is not involved — trajectories are
files on disk; this is purely a search accelerator over them.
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
        "SIBYL_TRAJECTORIES_VECTOR_DIR",
        "/home/sibyl/sibyl/data/trajectories_vector.lance",
    )
)
KSI_ARTIFACT_DIR = Path(os.environ.get("SIBYL_KSI_ARTIFACT_DIR", "data/kill_switch_investigations"))
EMBED_URL = os.environ.get("SIBYL_OLLAMA_EMBED_URL", "http://localhost:11434/api/embeddings")
EMBED_MODEL = os.environ.get("SIBYL_OLLAMA_EMBED_MODEL", "nomic-embed-text")
EMBED_DIMS = int(os.environ.get("SIBYL_OLLAMA_EMBED_DIMS", "768"))
EMBED_TIMEOUT_S = float(os.environ.get("SIBYL_OLLAMA_EMBED_TIMEOUT_S", "5"))

_TABLE = "trajectories"
_lock = threading.Lock()

VALID_TRAJECTORY_KINDS = frozenset({"kill_switch", "routine", "session"})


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
            return None
        return [float(x) for x in vec]
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("trajectory_index: embed failed (%s)", exc)
        return None


def _open_table() -> Any | None:
    try:
        import lancedb
        import pyarrow as pa
    except ImportError:
        logger.warning("trajectory_index: lancedb/pyarrow not installed")
        return None
    DEFAULT_LANCE_DIR.parent.mkdir(parents=True, exist_ok=True)
    db = lancedb.connect(str(DEFAULT_LANCE_DIR))
    raw = db.list_tables()
    table_names = list(getattr(raw, "tables", raw))
    if _TABLE in table_names:
        return db.open_table(_TABLE)
    schema = pa.schema(
        [
            pa.field("traj_id", pa.string()),
            pa.field("created_at", pa.string()),
            pa.field("kind", pa.string()),
            pa.field("signature", pa.string()),
            pa.field("domain", pa.string()),
            pa.field("outcome", pa.string()),
            pa.field("summary", pa.string()),
            pa.field("body", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), EMBED_DIMS)),
        ]
    )
    return db.create_table(_TABLE, schema=schema, mode="create")


def _seen_ids() -> set[str]:
    """traj_ids already indexed (so scan is idempotent)."""
    try:
        with _lock:
            table = _open_table()
            if table is None:
                return set()
            df = table.search().select(["traj_id"]).limit(100000).to_pandas()
            return set(df["traj_id"].astype(str)) if not df.empty else set()
    except Exception:  # noqa: BLE001
        return set()


def index_trajectory(
    *,
    traj_id: str,
    kind: str,
    summary: str,
    body: str,
    signature: str = "",
    domain: str | None = None,
    outcome: str = "",
) -> bool:
    """Index one trajectory document. Returns True on success.

    Best-effort — failures never propagate. ``traj_id`` is the natural
    document key (e.g. ``kill_switch:42``) used for idempotent scans.
    """
    if kind not in VALID_TRAJECTORY_KINDS:
        raise ValueError(f"invalid trajectory kind: {kind!r}")
    text = f"{summary}\n\n{signature}\n\n{body}"[:8192]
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
                        "traj_id": traj_id,
                        "created_at": datetime.now(UTC).isoformat(),
                        "kind": kind,
                        "signature": signature,
                        "domain": domain or "",
                        "outcome": outcome,
                        "summary": summary[:512],
                        "body": body[:8192],
                        "vector": vec,
                    }
                ]
            )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("trajectory_index: insert failed (%s)", exc)
        return False


def _ksi_trajectories() -> list[dict[str, Any]]:
    """Yield KSI artifact trajectories: (response body + resolution outcome)."""
    out: list[dict[str, Any]] = []
    if not KSI_ARTIFACT_DIR.is_dir():
        return out
    for resp_path in sorted(KSI_ARTIFACT_DIR.glob("*.response.md")):
        trip_id = resp_path.name.split(".")[0]
        try:
            body = resp_path.read_text()
        except OSError:
            continue
        # Resolution outcome: pr_url from the sibling packet, if present.
        outcome = ""
        signature = ""
        domain = None
        packet_path = KSI_ARTIFACT_DIR / f"{trip_id}.json"
        if packet_path.is_file():
            try:
                packet = json.loads(packet_path.read_text())
                payload = packet.get("trip_payload") or {}
                signature = str(payload.get("reason") or "")
                domain = packet.get("domain")
                if packet.get("pr_url"):
                    outcome = f"pr_opened:{packet['pr_url']}"
            except (OSError, ValueError):
                pass
        # First non-comment line of the response = summary headline.
        summary = next(
            (ln.strip() for ln in body.splitlines() if ln.strip() and not ln.startswith("<!--")),
            f"kill-switch trip {trip_id}",
        )
        out.append(
            {
                "traj_id": f"kill_switch:{trip_id}",
                "kind": "kill_switch",
                "summary": summary[:512],
                "body": body,
                "signature": signature,
                "domain": domain,
                "outcome": outcome,
            }
        )
    return out


def scan_and_index(*, only_new: bool = True) -> dict[str, int]:
    """Walk the KSI artifact dir and index any new response trajectories.

    Returns ``{"scanned": n, "indexed": m}``. Idempotent when
    ``only_new`` (default): trajectories already present are skipped.
    Routine + session sources are intentionally left to explicit
    ``index_trajectory`` callers — the KSI artifacts are the reliable,
    always-present source.
    """
    seen = _seen_ids() if only_new else set()
    scanned = 0
    indexed = 0
    for traj in _ksi_trajectories():
        scanned += 1
        if traj["traj_id"] in seen:
            continue
        if index_trajectory(**traj):
            indexed += 1
    logger.info("trajectory_index scan: scanned=%d indexed=%d", scanned, indexed)
    return {"scanned": scanned, "indexed": indexed}


def search(
    query: str,
    *,
    kind: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """k-NN search over indexed trajectories. Empty list on any failure."""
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
            search_q = table.search(vec).limit(int(limit))
            if kind:
                search_q = search_q.where(f"kind = '{kind}'")
            rows = search_q.to_list()
    except Exception as exc:  # noqa: BLE001
        logger.warning("trajectory_index: search failed (%s)", exc)
        return []
    return [
        {
            "traj_id": r.get("traj_id"),
            "created_at": r.get("created_at"),
            "kind": r.get("kind"),
            "signature": r.get("signature"),
            "domain": r.get("domain"),
            "outcome": r.get("outcome"),
            "summary": r.get("summary"),
            "distance": float(r.get("_distance", 0.0)),
        }
        for r in rows
    ]
