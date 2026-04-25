"""Build the cross-domain document corpus for the Sibyl RAG index.

Pulls from four sources:

* ``research/categories/*.json`` -- the research registry (~408
  items across 22 categories). Each item becomes one ``Document``.
* ``git log --pretty=...`` over the last two years. Each commit
  becomes one ``Document`` keyed by SHA.
* ``data/audit_trail.jsonl`` (if present) -- one ``Document`` per
  audit event.
* ``data/llm_reports/*.md`` -- weekly letters / retrospectives.
  Each markdown file becomes one ``Document``.

The builder is intentionally tolerant of missing sources: if the
research dir is absent, or there is no audit trail yet, those
contributions are simply skipped with a warning. This keeps the
corpus build idempotent on a freshly-cloned dev environment.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from sibyl.research.rag_index import Document

logger = logging.getLogger(__name__)


# Resolve the repo root from this file's location: src/sibyl/research/X.py
# parents[3] -> repo root.
def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Research registry ingestion
# ---------------------------------------------------------------------------


def _research_doc_text(item_id: str, item: dict) -> str:
    """Flatten a research-registry entry into a single embedding-ready string.

    Concatenates the fields that carry semantic content (title,
    notes, paper titles, code-target notes). Skips administrative
    fields like ``status`` -- those live in metadata for filtering.
    """
    parts: list[str] = [str(item.get("title", item_id))]
    if item.get("notes"):
        parts.append(str(item["notes"]))
    # Some research-registry entries store papers/code_targets as bare
    # strings (paper title or file path) instead of {title, authors} /
    # {notes, file} dicts. Tolerate both shapes.
    for paper in item.get("papers", []) or []:
        if isinstance(paper, str):
            parts.append(f"Paper: {paper}")
            continue
        title = paper.get("title")
        if title:
            parts.append(f"Paper: {title}")
        if paper.get("authors"):
            parts.append(f"Authors: {paper['authors']}")
    for tgt in item.get("code_targets", []) or []:
        if isinstance(tgt, str):
            parts.append(tgt)
            continue
        if tgt.get("notes"):
            parts.append(str(tgt["notes"]))
        if tgt.get("file"):
            parts.append(str(tgt["file"]))
    return "\n".join(p for p in parts if p)


def load_research_documents(research_dir: Path) -> list[Document]:
    """Load every research-registry entry as a Document.

    Parameters
    ----------
    research_dir:
        Path to ``research/categories``. If it doesn't exist returns
        an empty list and logs a warning.
    """
    if not research_dir.is_dir():
        logger.warning("Research categories dir not found: %s", research_dir)
        return []

    docs: list[Document] = []
    for json_path in sorted(research_dir.glob("*.json")):
        try:
            data = json.loads(json_path.read_text())
        except (OSError, json.JSONDecodeError):
            logger.exception("Failed to parse %s -- skipping", json_path)
            continue
        if not isinstance(data, dict):
            logger.warning("Unexpected research file shape: %s", json_path)
            continue
        for item_id, item in data.items():
            if not isinstance(item, dict):
                continue
            text = _research_doc_text(item_id, item)
            if not text:
                continue
            metadata = {
                "category": item.get("category", json_path.stem),
                "status": item.get("status", "unknown"),
                "priority": item.get("priority"),
                "domains": item.get("domains", []) or [],
                "ev_impact": item.get("ev_impact"),
                "effort": item.get("effort"),
            }
            docs.append(
                Document(
                    id=f"research:{item_id}",
                    source_type="research",
                    text=text,
                    metadata=metadata,
                    timestamp=item.get("updated_at") or item.get("proposed_at"),
                )
            )
    logger.info("Loaded %d research-registry documents", len(docs))
    return docs


# ---------------------------------------------------------------------------
# Git commit ingestion
# ---------------------------------------------------------------------------


# Use a delimiter unlikely to appear in commit messages so we can
# round-trip multi-line commit bodies safely.
_GIT_DELIM = "<<<RAG-FIELD>>>"
_GIT_RECORD = "<<<RAG-COMMIT>>>"


def load_commit_documents(
    repo_root: Path,
    *,
    since: str = "2 years ago",
    runner=subprocess.run,  # injectable for tests
) -> list[Document]:
    """Load commits from ``git log`` as Documents.

    Tolerates the case where ``repo_root`` is not a git repository
    (returns an empty list with a warning) so the corpus builder
    keeps working in unusual contexts (e.g. CI checkouts without
    history).
    """
    fmt = (
        f"%H{_GIT_DELIM}%ai{_GIT_DELIM}%an{_GIT_DELIM}%s{_GIT_DELIM}%b{_GIT_RECORD}"
    )
    try:
        completed = runner(
            ["git", "log", f"--since={since}", f"--pretty=format:{fmt}"],
            cwd=str(repo_root),
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        logger.warning("git executable not found -- skipping commit ingestion")
        return []

    if completed.returncode != 0:
        logger.warning(
            "git log failed (rc=%s) in %s: %s",
            completed.returncode,
            repo_root,
            completed.stderr.strip(),
        )
        return []

    raw = completed.stdout
    if not raw.strip():
        return []

    docs: list[Document] = []
    for record in raw.split(_GIT_RECORD):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split(_GIT_DELIM)
        if len(parts) < 5:
            continue
        sha, iso_date, author, subject, body = parts[0], parts[1], parts[2], parts[3], parts[4]
        text = subject if not body.strip() else f"{subject}\n\n{body}"
        docs.append(
            Document(
                id=f"commit:{sha}",
                source_type="commit",
                text=text,
                metadata={
                    "sha": sha,
                    "author": author,
                    "date": iso_date,
                    "subject": subject,
                },
                timestamp=iso_date,
            )
        )
    logger.info("Loaded %d commit documents (since=%s)", len(docs), since)
    return docs


# ---------------------------------------------------------------------------
# Audit trail ingestion
# ---------------------------------------------------------------------------


def load_audit_documents(audit_path: Path) -> list[Document]:
    """Load each line of ``data/audit_trail.jsonl`` as a Document.

    Robust to malformed lines: bad JSON is logged and skipped.
    """
    if not audit_path.is_file():
        logger.info("No audit trail at %s (yet) -- skipping", audit_path)
        return []

    docs: list[Document] = []
    with audit_path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("Bad JSON on %s:%d", audit_path, lineno)
                continue
            event_id = (
                event.get("event_id")
                or event.get("id")
                or f"{audit_path.name}:{lineno}"
            )
            event_type = event.get("event_type") or event.get("type") or "audit"
            text_parts = [event_type]
            for key in ("description", "message", "summary", "details", "reason"):
                if event.get(key):
                    text_parts.append(str(event[key]))
            # Fall back to a json blob so even sparsely-keyed events
            # still get embedded with *some* signal.
            if len(text_parts) == 1:
                text_parts.append(json.dumps(event, sort_keys=True))
            text = "\n".join(text_parts)
            timestamp = event.get("timestamp") or event.get("ts")
            docs.append(
                Document(
                    id=f"audit:{event_id}",
                    source_type="audit",
                    text=text,
                    metadata={
                        "event_type": event_type,
                        "actor": event.get("actor"),
                        "lineno": lineno,
                    },
                    timestamp=timestamp,
                )
            )
    logger.info("Loaded %d audit-trail documents", len(docs))
    return docs


# ---------------------------------------------------------------------------
# LLM report ingestion
# ---------------------------------------------------------------------------


def load_report_documents(reports_dir: Path) -> list[Document]:
    """Load each ``.md`` file under ``data/llm_reports`` as a Document.

    The whole file body is embedded -- callers should keep these
    reports under ~32 KB to fit comfortably in nomic's context.
    """
    if not reports_dir.is_dir():
        logger.info("No LLM reports dir at %s -- skipping", reports_dir)
        return []
    docs: list[Document] = []
    for md_path in sorted(reports_dir.glob("*.md")):
        try:
            text = md_path.read_text(encoding="utf-8")
        except OSError:
            logger.exception("Failed to read %s", md_path)
            continue
        if not text.strip():
            continue
        stat = md_path.stat()
        timestamp = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
        docs.append(
            Document(
                id=f"report:{md_path.name}",
                source_type="report",
                text=text,
                metadata={"path": str(md_path), "size_bytes": stat.st_size},
                timestamp=timestamp,
            )
        )
    logger.info("Loaded %d LLM-report documents", len(docs))
    return docs


# ---------------------------------------------------------------------------
# Top-level entry point
# ---------------------------------------------------------------------------


def build_corpus(
    repo_root: Path | str | None = None,
    *,
    since_commits: str = "2 years ago",
) -> list[Document]:
    """Build the full RAG corpus.

    Parameters
    ----------
    repo_root:
        Sibyl repo root. Defaults to the path inferred from this
        file's location.
    since_commits:
        Anything ``git log --since`` accepts. Defaults to ``"2 years
        ago"``.
    """
    root = Path(repo_root) if repo_root else _default_repo_root()
    docs: list[Document] = []
    docs.extend(load_research_documents(root / "research" / "categories"))
    docs.extend(load_commit_documents(root, since=since_commits))
    docs.extend(load_audit_documents(root / "data" / "audit_trail.jsonl"))
    docs.extend(load_report_documents(root / "data" / "llm_reports"))
    logger.info("Built corpus: %d documents total", len(docs))
    return docs
