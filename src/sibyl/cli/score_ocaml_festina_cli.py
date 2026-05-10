"""Scoring CLIs that produce OCaml-DX-derived FileBackedSource artifacts.

Three commands, one pattern each:

    sibyl score-ocaml-vol-term         → vol_term.json artifact
    sibyl score-ocaml-vrp              → vrp.json artifact
    sibyl score-ocaml-stress-headroom  → stress_headroom.json artifact

Each writes a JSON file matching the Festina FileBackedSource contract:

    {
      "as_of": "2026-05-10T22:00:00+00:00",
      "source": "vol_term" | "vrp" | "stress_headroom",
      "scores": {"AAPL": 0.42, "MSFT": -0.13, ...}
    }

The OCaml side is supposed to write per-ticker derivatives to /tmp/sibyl-dx/
(``live_surface.json`` for SVI fits, etc.) — but as of 2026-05-10 the
OCaml emitter doesn't exist yet. This module's `--stub` mode produces
deterministic per-ticker scores so the downstream `sibyl festina run`
pipeline can be exercised without OCaml IPC. `--live` mode reads
whatever IPC files exist and falls back to empty artifacts (the
FileBackedSource consumer handles missing-file gracefully via the
composite's `min_sources` guard).

OCaml MUST pre-flip raw scores so positive = bullish for the ticker
under Festina convention — both modes here respect that by emitting the
already-flipped value.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console

from sibyl.constants import IPC_BASE_DIR

logger = logging.getLogger(__name__)
console = Console()


# Artifact source-name keys. Match the FileBackedSource subclasses' `name`
# class attribute — not user-facing strings.
_SOURCES = ("vol_term", "vrp", "stress_headroom")

# Scale ranges for stub triangular distributions, picked to roughly match
# what live OCaml output would look like in absolute terms:
#   vol_term: signed slope of vol term-structure, typically [-1, +1]
#   vrp: IV - RV in vol points, typically ±5 vol points → ±0.05 in fractional
#   stress_headroom: 1 - tail CVaR_95, positive in [0, 1]
_STUB_SCALES: dict[str, float] = {
    "vol_term": 1.0,
    "vrp": 0.05,
    "stress_headroom": 1.0,
}


def _load_universe(universe_file: Path) -> list[str]:
    if not universe_file.exists():
        console.print(f"[red]Universe file not found:[/] {universe_file}")
        raise typer.Exit(code=2)
    tickers = [
        line.strip()
        for line in universe_file.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    if not tickers:
        console.print(f"[red]Empty universe in {universe_file}[/]")
        raise typer.Exit(code=2)
    return tickers


def _write_artifact(out_path: Path, source: str, scores: dict[str, float]) -> None:
    as_of = datetime.now(UTC)
    payload = {
        "as_of": as_of.isoformat(),
        "source": source,
        "scores": scores,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2))


def _stub_scores(source: str, tickers: list[str]) -> dict[str, float]:
    """Deterministic synthetic scores seeded by ticker so runs are stable.

    Triangular distribution slightly skewed positive (peak at 0.1 * scale)
    to match the rough output shape of live OCaml signals — most tickers
    near neutral, a few at the tails.
    """
    scale = _STUB_SCALES[source]
    scores: dict[str, float] = {}
    for ticker in tickers:
        seed = int(hashlib.sha256(f"{source}:{ticker}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        if source == "stress_headroom":
            # Bounded [0, 1], peak around 0.6 (most tickers can absorb stress).
            scores[ticker] = round(rng.triangular(0.0, 1.0, 0.6), 4)
        else:
            scores[ticker] = round(rng.triangular(-scale, scale, 0.1 * scale), 4)
    return scores


def _live_scores(source: str, tickers: list[str]) -> dict[str, float]:
    """Read OCaml IPC outputs and derive per-ticker scores.

    Returns ``{}`` when the upstream OCaml file isn't present — the
    FileBackedSource consumer logs a warning and the ConvictionComposite's
    `min_sources` guard handles the gap. This is the fail-closed default;
    we'd rather emit no signal than fabricate one.

    Until OCaml ships ``Live_surface.write_to_ipc`` + ``heston_tail.json``,
    `--live` mode will return ``{}`` for every source. The operator can
    confirm by reading the warning lines printed below.
    """
    ipc_dir = Path(IPC_BASE_DIR)
    expected_paths = {
        "vol_term": ipc_dir / "live_surface.json",
        "vrp": ipc_dir / "live_surface.json",
        "stress_headroom": ipc_dir / "heston_tail.json",
    }
    src_path = expected_paths[source]
    if not src_path.exists():
        console.print(
            f"[yellow]OCaml IPC source for {source!r} not found at {src_path}.[/]"
            f" Returning empty scores. Use --stub for offline development."
        )
        return {}

    # Placeholder for future OCaml-IPC parsing. For now, emit empty even
    # when the file exists so we don't ship a derivation that disagrees
    # with whatever OCaml ends up writing.
    console.print(
        f"[yellow]Found {src_path} but live derivation for {source!r} is not "
        f"implemented yet. Returning empty scores.[/]"
    )
    return {}


def _score_ocaml_impl(source: str, universe_file: str, out: str, stub: bool) -> None:
    if source not in _SOURCES:
        raise ValueError(f"unknown source {source!r}")
    tickers = _load_universe(Path(universe_file))
    console.print(
        f"[bold green]sibyl score-ocaml-{source.replace('_', '-')}[/] — "
        f"scoring {len(tickers)} tickers ({'stub' if stub else 'live OCaml IPC'})"
    )

    scores = _stub_scores(source, tickers) if stub else _live_scores(source, tickers)

    if not scores:
        console.print("[yellow]No tickers scored — writing empty artifact.[/]")

    out_path = Path(out)
    _write_artifact(out_path, source, scores)
    console.print(
        f"[green]Wrote {len(scores)} scores to {out_path}[/] (mode={'stub' if stub else 'live'})"
    )


def score_ocaml_vol_term_impl(universe_file: str, out: str, stub: bool) -> None:
    """Compute vol-term-structure-slope artifact from OCaml SVI fits."""
    _score_ocaml_impl("vol_term", universe_file, out, stub)


def score_ocaml_vrp_impl(universe_file: str, out: str, stub: bool) -> None:
    """Compute IV-vs-RV vol-risk-premium artifact from OCaml outputs."""
    _score_ocaml_impl("vrp", universe_file, out, stub)


def score_ocaml_stress_headroom_impl(universe_file: str, out: str, stub: bool) -> None:
    """Compute Heston-tail-CVaR headroom artifact from OCaml stress sims."""
    _score_ocaml_impl("stress_headroom", universe_file, out, stub)
