"""CLI entry points for the cross-domain RAG index.

This module exposes a Typer sub-app, ``rag_app``, with two commands:

* ``rag-search "query"`` -- semantic search over the persisted index.
* ``rag-rebuild`` -- delegate to ``scripts/rag_index_rebuild.py``.

The operator wires this into ``src/sibyl/cli/__init__.py`` separately
(per the worktree contract for this task -- we do not edit the
coordinator). A typical wiring is::

    from sibyl.cli.rag_cli import rag_app
    app.add_typer(rag_app, name="rag")

which yields ``sibyl rag search "..."`` and ``sibyl rag rebuild``.

If a flat ``sibyl rag-search`` command is preferred, expose
``rag_search`` and ``rag_rebuild`` directly via ``app.command()`` in
``__init__.py`` -- both are importable from this module.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from sibyl.research.rag_index import RAGIndex

console = Console()

DEFAULT_INDEX_PATH = (
    Path(__file__).resolve().parents[3] / "data" / "rag_index" / "v1.pkl"
)
REBUILD_SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "rag_index_rebuild.py"
)

rag_app = typer.Typer(
    help="Semantic search across research, commits, and audit history.",
    add_completion=False,
)


def _format_snippet(text: str, max_chars: int = 240) -> str:
    """Trim a doc body to a single-line preview for table display."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "..."


@rag_app.command("search")
def rag_search(
    query: str = typer.Argument(..., help="Free-form search query."),
    k: int = typer.Option(10, "--k", "-k", help="Top-K results to display."),
    index_path: Path = typer.Option(
        DEFAULT_INDEX_PATH,
        "--index",
        "-i",
        help="Path to the pickle index produced by rag_index_rebuild.py.",
    ),
    source_type: list[str] = typer.Option(
        None,
        "--source",
        "-s",
        help=(
            "Restrict to one or more source types: research, commit, audit, "
            "report. May be repeated."
        ),
    ),
    full_text: bool = typer.Option(
        False,
        "--full-text",
        help="Print the full document body instead of a single-line preview.",
    ),
) -> None:
    """Top-K cosine search over the RAG index."""
    if not index_path.is_file():
        console.print(
            f"[red]No RAG index at {index_path}.[/] Run "
            "`uv run python scripts/rag_index_rebuild.py` first."
        )
        raise typer.Exit(1)

    index = RAGIndex.load(index_path)
    if len(index) == 0:
        console.print("[yellow]Index is empty.[/]")
        raise typer.Exit(0)

    hits = index.search(query, k=k, source_types=source_type or None)
    if not hits:
        console.print("[yellow]No matches.[/]")
        return

    if full_text:
        for score, doc in hits:
            console.rule(f"[bold]{doc.id}[/] -- score={score:.3f}")
            console.print(f"[dim]source={doc.source_type} timestamp={doc.timestamp}[/]")
            if doc.metadata:
                console.print(f"[dim]metadata={doc.metadata}[/]")
            console.print(doc.text)
        return

    table = Table(title=f'RAG: "{query}"  (top {len(hits)})')
    table.add_column("Score", justify="right", style="cyan")
    table.add_column("Source", style="magenta")
    table.add_column("ID", style="green")
    table.add_column("When")
    table.add_column("Snippet")
    for score, doc in hits:
        table.add_row(
            f"{score:.3f}",
            doc.source_type,
            doc.id,
            (doc.timestamp or "")[:19],
            _format_snippet(doc.text),
        )
    console.print(table)


@rag_app.command("rebuild")
def rag_rebuild(
    output: Path = typer.Option(
        DEFAULT_INDEX_PATH,
        "--output",
        "-o",
        help="Path to write the pickle index to.",
    ),
    incremental: bool = typer.Option(
        False,
        "--incremental",
        help="Skip docs already present at the existing index's high-water mark.",
    ),
    since_commits: str = typer.Option(
        "2 years ago",
        "--since-commits",
        help="Argument passed to `git log --since=` for commit ingestion.",
    ),
) -> None:
    """Rebuild the RAG index by shelling out to the maintenance script.

    This is a thin wrapper -- the heavy lifting lives in
    ``scripts/rag_index_rebuild.py``. We invoke it as a subprocess
    so logging/exit-code semantics match the systemd timer.
    """
    if not REBUILD_SCRIPT.is_file():
        console.print(f"[red]Rebuild script missing: {REBUILD_SCRIPT}[/]")
        raise typer.Exit(1)

    cmd = [sys.executable, str(REBUILD_SCRIPT), "--output", str(output)]
    if incremental:
        cmd.append("--incremental")
    cmd.extend(["--since-commits", since_commits])

    console.print(f"[dim]$ {' '.join(cmd)}[/]")
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        raise typer.Exit(result.returncode)
