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

Exit status: the index is always saved, then the run exits 1 when more
than ``--max-skip-share`` (default 2%) of the candidate documents (the
ones not already in the index) could not be embedded. Until 2026-10-19
a run that skipped 183 documents still exited 0. The skip count is
logged as ``X of N`` either way.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

import typer

# Repo root added to sys.path so this script can be invoked directly
# (without `python -m`).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from sibyl.research import rag_index  # noqa: E402
from sibyl.research.rag_corpus_builder import build_corpus  # noqa: E402
from sibyl.research.rag_index import AddStats, Document, RAGIndex  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("rag_index_rebuild")

app = typer.Typer(help="Rebuild the Sibyl cross-domain RAG index.", add_completion=False)

DEFAULT_OUTPUT = _REPO_ROOT / "data" / "rag_index" / "v1.pkl"
DEFAULT_MAX_SKIP_SHARE = 0.02


def skip_verdict(stats: AddStats, max_skip_share: float) -> tuple[bool, str]:
    """Return ``(too_many_skips, "X of N" message)`` for one add pass."""
    too_many = stats.skipped > max_skip_share * stats.candidates
    msg = (
        f"Skipped {stats.skipped} of {stats.candidates} candidate documents "
        f"(threshold {max_skip_share:.1%}; embedded {stats.embedded} in "
        f"{stats.chunks} chunks, {stats.resplits} re-splits, "
        f"{stats.already_present} already indexed, "
        f"{stats.truncated} truncated at {rag_index.MAX_DOC_CHARS} chars)"
    )
    if stats.skipped_ids:
        shown = ", ".join(stats.skipped_ids[:10])
        more = len(stats.skipped_ids) - 10
        msg += f"; skipped ids: {shown}" + (f" (+{more} more)" if more > 0 else "")
    return too_many, msg


def run_rebuild(
    docs: list[Document],
    output: Path,
    *,
    incremental: bool,
    max_skip_share: float = DEFAULT_MAX_SKIP_SHARE,
    embed_fn: Any | None = None,
) -> int:
    """Build or update the index from ``docs``, save it, return the exit code."""
    if not 0.0 <= max_skip_share <= 1.0:
        raise ValueError(f"max_skip_share must be in [0, 1], got {max_skip_share}")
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
                d
                for d in docs
                if d.id not in existing_ids or (d.timestamp is not None and d.timestamp > watermark)
            ]
            logger.info(
                "Incremental filter: %d -> %d docs (watermark=%s)",
                len(docs),
                len(filtered),
                watermark,
            )
            docs = filtered
        added = index.add_documents(docs, embed_fn=embed_fn)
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
        added = index.add_documents(docs, embed_fn=embed_fn)
        logger.info("Full build complete: embedded %d documents", added)

    index.save(output)
    logger.info("Index written to %s (%d docs, %d chunks)", output, len(index), index.n_chunks)

    too_many, msg = skip_verdict(index.last_add_stats, max_skip_share)
    if too_many:
        logger.error("RAG rebuild FAILED: %s", msg)
        return 1
    logger.info("RAG rebuild: %s", msg)
    return 0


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
    max_skip_share: float = typer.Option(
        DEFAULT_MAX_SKIP_SHARE,
        "--max-skip-share",
        min=0.0,
        max=1.0,
        help=(
            "Exit 1 (after saving) when more than this share of the candidate "
            "documents could not be embedded."
        ),
    ),
) -> None:
    """Build (or incrementally update) the RAG index pickle."""

    docs = build_corpus(repo_root=repo_root, since_commits=since_commits)
    rc = run_rebuild(docs, output, incremental=incremental, max_skip_share=max_skip_share)
    if rc:
        raise typer.Exit(code=rc)


if __name__ == "__main__":
    app()
