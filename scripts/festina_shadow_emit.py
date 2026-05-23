"""Festina OCaml shadow-soak delta emitter.

Run after ``sibyl-festina-ocaml-scoring.service`` writes the daily
``data/festina_shadow/{vol_term,vrp,stress_headroom}.json`` artifacts in
``--shadow`` mode. Reads every available Festina source (production
sources from ``data/festina/`` + OCaml sources from ``data/festina_shadow/``),
computes per-ticker verdict deltas between production weights and the
proposed shadow weights, and appends one jsonl row per ticker to
``data/festina_shadow/conviction_deltas.jsonl``.

After ~2 weeks of cycles, an operator inspects the ledger to decide
whether to bump ``DEFAULT_WEIGHTS`` to the shadow values (real signal)
or end the soak (noise). See ``docs/runbooks/festina_ocaml_shadow_soak.md``.

Usage (from the systemd service, with the default paths):

    uv run python scripts/festina_shadow_emit.py \\
        --universe configs/festina_universe.txt

Smoke-test in a dev environment with explicit paths:

    uv run python scripts/festina_shadow_emit.py \\
        --universe configs/festina_universe.txt \\
        --production-dir data/festina \\
        --shadow-dir data/festina_shadow \\
        --deltas-out data/festina_shadow/conviction_deltas.jsonl

The script is fail-soft on source availability — if every OCaml shadow
source is missing, it logs a warning and exits 0 (the systemd service
should not flap when the upstream OCaml writer hasn't shipped yet).
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

import typer

from sibyl.domains.equities.festina import (
    AccumulationSource,
    AnalystSource,
    EquitiesV7Source,
    FundamentalsSource,
    OcamlStressHeadroomSource,
    OcamlVolTermSource,
    OcamlVrpSource,
    UWDarkPoolSource,
    UWInsiderSource,
    UWOptionsFlowSource,
)
from sibyl.trading.festina import SignalValue
from sibyl.trading.festina.ocaml_shadow import (
    DEFAULT_DELTAS_PATH,
    DEFAULT_SHADOW_OVERRIDES,
    append_deltas_jsonl,
    compute_verdict_deltas,
)
from sibyl.trading.festina.sources import SignalSource

logger = logging.getLogger("festina_shadow_emit")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PRODUCTION_DIR = REPO_ROOT / "data" / "festina"
DEFAULT_SHADOW_DIR = REPO_ROOT / "data" / "festina_shadow"
DEFAULT_UNIVERSE_FILE = REPO_ROOT / "configs" / "festina_universe.txt"


app = typer.Typer(help="Emit Festina OCaml shadow-soak verdict deltas.")


def _load_universe(path: Path) -> list[str]:
    if not path.exists():
        raise typer.Exit(code=2)
    return [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _build_sources(
    *, production_dir: Path, shadow_dir: Path
) -> tuple[list[SignalSource], list[str], list[str]]:
    """Wire every production source from ``production_dir`` and every
    OCaml source from ``shadow_dir``. Returns (sources, found, missing).

    Sources whose artifact is missing are silently dropped — the
    composite's ``min_sources`` policy handles thin coverage. The
    ``missing`` list is logged for operator visibility.
    """
    artifact_map: dict[str, tuple[Path, type[SignalSource]]] = {
        "equities_v7": (production_dir / "equities_v7.json", EquitiesV7Source),
        "accumulation": (production_dir / "accumulation.json", AccumulationSource),
        "analyst": (production_dir / "analyst.json", AnalystSource),
        "fundamentals": (production_dir / "fundamentals.json", FundamentalsSource),
        "insider": (production_dir / "insider.json", UWInsiderSource),
        "dark_pool": (production_dir / "dark_pool.json", UWDarkPoolSource),
        "options_flow": (production_dir / "options_flow.json", UWOptionsFlowSource),
        "vol_term": (shadow_dir / "vol_term.json", OcamlVolTermSource),
        "vrp": (shadow_dir / "vrp.json", OcamlVrpSource),
        "stress_headroom": (shadow_dir / "stress_headroom.json", OcamlStressHeadroomSource),
    }
    sources: list[SignalSource] = []
    found: list[str] = []
    missing: list[str] = []
    for name, (path, cls) in artifact_map.items():
        if path.exists():
            sources.append(cls(path))  # type: ignore[call-arg]
            found.append(name)
        else:
            missing.append(name)
    return sources, found, missing


def _collect_signals(
    sources: list[SignalSource], tickers: list[str], as_of: datetime
) -> dict[str, dict[str, SignalValue]]:
    signals_by_source: dict[str, dict[str, SignalValue]] = {}
    for source in sources:
        readings = source.fetch(tickers, as_of)
        if readings:
            signals_by_source[source.name] = readings
            logger.info("source=%s produced %d readings", source.name, len(readings))
        else:
            logger.info("source=%s produced no readings", source.name)
    return signals_by_source


@app.command()
def emit(
    universe: Path = typer.Option(DEFAULT_UNIVERSE_FILE, "--universe"),
    production_dir: Path = typer.Option(DEFAULT_PRODUCTION_DIR, "--production-dir"),
    shadow_dir: Path = typer.Option(DEFAULT_SHADOW_DIR, "--shadow-dir"),
    deltas_out: Path = typer.Option(DEFAULT_DELTAS_PATH, "--deltas-out"),
) -> None:
    """Emit one cycle of OCaml weight-soak deltas."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    tickers = _load_universe(universe)
    if not tickers:
        logger.error("Empty universe in %s — refusing to emit", universe)
        sys.exit(2)

    sources, found, missing = _build_sources(production_dir=production_dir, shadow_dir=shadow_dir)
    logger.info(
        "festina-shadow-emit: %d sources wired (%s); %d missing (%s)",
        len(found),
        ",".join(found),
        len(missing),
        ",".join(missing),
    )

    ocaml_sources = {"vol_term", "vrp", "stress_headroom"}
    ocaml_found = [s for s in found if s in ocaml_sources]
    if not ocaml_found:
        logger.warning(
            "No OCaml shadow sources present under %s — nothing to soak. "
            "Confirm sibyl-festina-ocaml-scoring.service is running in "
            "--shadow mode and writing to that directory.",
            shadow_dir,
        )
        sys.exit(0)

    as_of = datetime.now(UTC)
    signals = _collect_signals(sources, tickers, as_of)
    if not signals:
        logger.warning("No source produced readings; skipping delta emit")
        sys.exit(0)

    deltas = compute_verdict_deltas(signals, now=as_of, overrides=DEFAULT_SHADOW_OVERRIDES)
    written = append_deltas_jsonl(deltas_out, deltas)
    n_changed = sum(1 for d in deltas if d.verdict_changed)
    logger.info(
        "festina-shadow-emit: wrote %d rows to %s (verdict_changed=%d/%d)",
        written,
        deltas_out,
        n_changed,
        len(deltas),
    )


if __name__ == "__main__":  # pragma: no cover
    app()
