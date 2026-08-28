"""Rebuild the Sibyl RAG index.

Usage::

    uv run python scripts/rag_index_rebuild.py
    uv run python scripts/rag_index_rebuild.py --incremental
    uv run python scripts/rag_index_rebuild.py --output data/rag_index/v1.pkl

The full rebuild embeds every research item, every commit in the last
two years, every audit-trail event, and every LLM report. On the GMK
(nomic-embed-text running locally) this takes 8-16 minutes for ~5-10k
documents. Subsequent runs with ``--incremental`` reuse the existing
embedding matrix and only embed *new* documents (those whose
timestamp is strictly newer than the index's current high-water
mark, plus any documents whose id is missing from the index).

The script is intended to be driven by ``deploy/systemd/sibyl-rag-rebuild``.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import typer

# Repo root added to sys.path so this script can be invoked directly
# (without `python -m`).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from sibyl.research.rag_corpus_builder import build_corpus  # noqa: E402
from sibyl.research.rag_index import RAGIndex  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("rag_index_rebuild")

app = typer.Typer(help="Rebuild the Sibyl cross-domain RAG index.", add_completion=False)

DEFAULT_OUTPUT = _REPO_ROOT / "data" / "rag_index" / "v1.pkl"


@app.command()
def rebuild(
    output: Path = typer.Option(
        DEFAULT_OUTPUT,
        "--output",
        "-o",
        help="Path to write the pickle index to.",
    ),
    incremental: bool = typer.Option(
        False,
        "--incremental",
        help=(
            "Reuse an existing index at --output and only embed documents "
            "with a timestamp newer than the current high-water mark, plus "
            "any new doc ids."
        ),
    ),
    since_commits: str = typer.Option(
        "2 years ago",
        "--since-commits",
        help="Argument passed to `git log --since=` for commit ingestion.",
    ),
    repo_root: Path = typer.Option(
        _REPO_ROOT,
        "--repo-root",
        help="Sibyl repo root. Defaults to the script's parent dir.",
    ),
) -> None:
    """Build (or incrementally update) the RAG index pickle."""

    docs = build_corpus(repo_root=repo_root, since_commits=since_commits)

    if incremental and output.is_file():
        logger.info("Loading existing index for incremental update: %s", output)
        index = RAGIndex.load(output)
        watermark = index.latest_timestamp
        before = len(index)
        if watermark:
            # Keep any doc whose id we haven't seen yet OR whose
            # timestamp is strictly newer than the current high-water
            # mark. Items without a timestamp are kept (we have no
            # safe way to dedup them otherwise; add_documents will
            # skip them anyway via the id check).
            existing_ids = set(index.doc_ids)
            filtered = [
                d for d in docs
                if d.id not in existing_ids
                or (d.timestamp is not None and d.timestamp > watermark)
            ]
            logger.info(
                "Incremental filter: %d -> %d docs (watermark=%s)",
                len(docs),
                len(filtered),
                watermark,
            )
            docs = filtered
        added = index.add_documents(docs)
        logger.info(
            "Incremental add complete: +%d docs (was %d, now %d)",
            added,
            before,
            len(index),
        )
    else:
        if incremental:
            logger.info(
                "No existing index at %s; falling back to a full build.",
                output,
            )
        index = RAGIndex()
        added = index.add_documents(docs)
        logger.info("Full build complete: embedded %d documents", added)

    index.save(output)
    logger.info("Index written to %s (%d docs)", output, len(index))


if __name__ == "__main__":
    app()
