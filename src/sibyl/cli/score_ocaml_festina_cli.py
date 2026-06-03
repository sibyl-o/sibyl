"""Scoring CLIs that produce OCaml-engine-sourced FileBackedSource artifacts.

Three commands, one pattern each:

    sibyl score-ocaml-vol-term         → vol term-structure artifact
    sibyl score-ocaml-vrp              → variance risk premium artifact
    sibyl score-ocaml-stress-headroom  → tail-risk headroom artifact

Each writes a JSON file matching the Festina FileBackedSource contract:

    {
      "as_of": "2026-04-18T12:00:00+00:00",
      "source": "vol_term" | "vrp" | "stress_headroom",
      "scores": {"AAPL": 0.42, "MSFT": -0.13, ...}
    }

--stub (default) writes synthetic scores for offline development so the
downstream `sibyl festina run` pipeline can be exercised without a
running OCaml engine. --live reads the OCaml-side IPC artifact at
``${IPC_BASE_DIR:-/tmp/sibyl-dx}/{vol_term,vrp,stress_headroom}.json``.

Status (2026-06): the OCaml-side writers SHIP and run on gmk as a timer
(``sibyl-dx festina-write`` via ``sibyl-dx-festina-writer.timer``); the
realized-variance / realized-tail feeders and the Bates stress path are live
too. So ``--live`` reads real OCaml math, not a placeholder. What is NOT yet
flipped is routing that output into the *live* conviction composite: gmk runs
``FESTINA_OCAML_MODE=--shadow`` (output archived to ``data/festina_shadow/``)
pending the 2-week soak sign-off (TODO O1-OP-1) — flipping it to ``--live`` is
an operator change to ``/etc/sibyl/env`` on gmk, not a code change here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console

logger = logging.getLogger(__name__)
console = Console()


# ── Primary-signal picks per source ─────────────────────────────────────────
# Each returns a single scalar from the OCaml-side IPC payload's
# per-ticker dict. Positive = bullish for the ticker, negative = bearish,
# zero = neutral. FileBackedSource min-max normalizes across the
# universe afterward.


def _vol_term_primary(ipc_entry: dict) -> float:
    """Vol term-structure primary signal.

    OCaml emits ``front_iv - back_iv`` (front-month implied vol minus
    back-month) for each ticker. Negative = contango (front < back,
    bullish for short-vol carry). Positive = backwardation (front > back,
    typically stress).

    We negate so the conventional sign maps positive = bullish for the
    ticker (matching insider/dark_pool/options_flow conventions).
    """
    val = ipc_entry.get("front_minus_back_iv")
    if val is None or val != val or val == float("inf") or val == float("-inf"):
        return 0.0
    return -float(val)


def _vrp_primary(ipc_entry: dict) -> float:
    """Variance risk premium primary signal.

    OCaml emits ``realized_vol - implied_vol`` over a rolling window.
    Positive = realized exceeds implied (vol-sellers paying premium,
    bearish for short-vol carry). Negative = implied exceeds realized
    (premium being earned, bullish for short-vol carry).

    We negate so positive output = bullish for the ticker (short-vol
    carry available).
    """
    val = ipc_entry.get("realized_minus_implied_vol")
    if val is None or val != val or val == float("inf") or val == float("-inf"):
        return 0.0
    return -float(val)


def _stress_headroom_primary(ipc_entry: dict) -> float:
    """Tail-risk headroom primary signal.

    OCaml emits ``baseline_tail_loss - current_tail_loss`` from a Bates
    jump-diffusion Monte-Carlo tail estimate (with an SVI left-wing-slope
    proxy when the Bates path is unavailable). Positive = surface implies
    less tail risk than baseline (headroom available, bullish). Negative =
    surface implies more tail risk than baseline (no headroom, bearish).
    """
    val = ipc_entry.get("tail_headroom")
    if val is None or val != val or val == float("inf") or val == float("-inf"):
        return 0.0
    return float(val)


# ── Shared impl ─────────────────────────────────────────────────────────────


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


# Per-source scale for the stub triangular distribution. Picked to match
# the rough magnitudes the OCaml-side calculator emits so downstream
# normalization behaves the same way in stub vs live mode.
_STUB_SCALE = {
    "vol_term": 0.05,  # IV term-structure differential, typically ±5 vol points
    "vrp": 0.03,  # realized minus implied, typically ±3 vol points
    "stress_headroom": 0.5,  # normalized headroom in tail-loss budget, ±50%
}


def _stub_scores(source: str, tickers: list[str]) -> dict[str, float]:
    """Deterministic synthetic scores seeded by ticker so runs are stable.

    Uses a hash-derived value scaled to a source-specific range, which
    matches the rough magnitudes the live OCaml engine would emit.
    Mirrors the pattern in score_uw_cli.py:_stub_scores so both stub
    paths feel symmetric to operators.
    """
    if source not in _STUB_SCALE:
        raise ValueError(f"unknown OCaml source {source!r}")
    scale = _STUB_SCALE[source]
    scores: dict[str, float] = {}
    for ticker in tickers:
        seed = int(hashlib.sha256(f"{source}:{ticker}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        scores[ticker] = round(rng.triangular(-scale, scale, 0.1 * scale), 6)
    return scores


def _ipc_path(source: str) -> Path:
    """Resolve the OCaml-side IPC artifact path for a source.

    Honors the IPC_BASE_DIR env var (default /tmp/sibyl-dx), matching the
    convention used elsewhere in the codebase (see
    src/sibyl/constants.py:IPC_BASE_DIR).
    """
    base = os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx")
    return Path(base) / f"{source}.json"


def _live_scores(source: str, tickers: list[str]) -> tuple[dict[str, float], list[str]]:
    """Read scores from the OCaml-side IPC artifact.

    Expected shape (when OCaml writers ship):
        {
          "as_of": "...",
          "scores": {"AAPL": {"front_minus_back_iv": 0.012, ...}, ...}
        }

    Returns (scores, missing_tickers). Tickers absent from the IPC
    payload are reported (not raised) — the Festina min_sources guard
    handles thin coverage downstream.
    """
    primary_fn = _PRIMARY_FNS[source]
    ipc_path = _ipc_path(source)
    if not ipc_path.exists():
        # LOUD: in --live the OCaml writer/timer is expected to be running, so a
        # missing artifact is an ops problem (dead timer, wiped tmpfs after a
        # reboot, IPC_BASE_DIR mismatch), not a benign "not shipped yet". Warn
        # structurally; _score_ocaml_impl then exits non-zero so the systemd
        # unit fails visibly instead of overwriting yesterday's good scores.
        logger.warning(
            "festina_ocaml_artifact_missing source=%s path=%s "
            "(is sibyl-dx-festina-writer.timer running? tmpfs wiped on reboot?)",
            source,
            ipc_path,
        )
        console.print(
            f"[red]OCaml IPC artifact MISSING at {ipc_path} in --live mode — "
            f"check the sibyl-dx-festina-writer timer / IPC_BASE_DIR.[/]"
        )
        return {}, list(tickers)

    try:
        payload = json.loads(ipc_path.read_text())
        per_ticker: dict[str, dict] = payload.get("scores", {})
    except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
        console.print(f"[red]Malformed OCaml IPC artifact at {ipc_path}: {exc}[/]")
        raise typer.Exit(code=1) from exc

    # Staleness: a present-but-stale pipe (writer died, clock skew) would
    # otherwise be read as fresh. Downstream FileBackedSource decays aged
    # readings by half-life, but a silently-stale source still warrants a loud
    # warning. Threshold = 26h (the dashboard's STALE_GRACE_FACTOR=1.5 × the
    # ~daily writer cadence). Warn-only — we still return the (decaying) scores.
    as_of_raw = payload.get("as_of")
    if isinstance(as_of_raw, str):
        try:
            as_of = datetime.fromisoformat(as_of_raw)
            if as_of.tzinfo is None:
                as_of = as_of.replace(tzinfo=UTC)
            age_h = (datetime.now(UTC) - as_of).total_seconds() / 3600.0
            if age_h > 26.0:
                logger.warning(
                    "festina_ocaml_artifact_stale source=%s age_h=%.1f as_of=%s",
                    source,
                    age_h,
                    as_of_raw,
                )
                console.print(
                    f"[yellow]OCaml {source} artifact is STALE "
                    f"({age_h:.1f}h old) — writer may have stopped.[/]"
                )
        except ValueError:
            logger.warning("festina_ocaml_artifact_bad_as_of source=%s as_of=%r", source, as_of_raw)

    scores: dict[str, float] = {}
    missing: list[str] = []
    for ticker in tickers:
        entry = per_ticker.get(ticker)
        if not isinstance(entry, dict):
            missing.append(ticker)
            continue
        try:
            primary = primary_fn(entry)
        except (KeyError, ValueError, TypeError) as exc:
            logger.debug("OCaml %s compute failed for %s: %s", source, ticker, exc)
            missing.append(ticker)
            continue
        scores[ticker] = primary
    return scores, missing


_PRIMARY_FNS = {
    "vol_term": _vol_term_primary,
    "vrp": _vrp_primary,
    "stress_headroom": _stress_headroom_primary,
}


def _score_ocaml_impl(
    source: str,
    universe_file: str,
    out: str,
    stub: bool,
) -> None:
    tickers = _load_universe(Path(universe_file))
    console.print(
        f"[bold green]sibyl score-ocaml-{source.replace('_', '-')}[/] — "
        f"scoring {len(tickers)} tickers "
        f"({'stub' if stub else 'live OCaml IPC'})"
    )

    if stub:
        scores = _stub_scores(source, tickers)
        missing: list[str] = []
    else:
        scores, missing = _live_scores(source, tickers)

    if not scores:
        console.print(
            "[red]No tickers scored successfully.[/] "
            "(--live mode requires the OCaml IPC writer to be active; until then, use --stub.)"
        )
        raise typer.Exit(code=1)

    out_path = Path(out)
    _write_artifact(out_path, source, scores)
    console.print(f"[green]Wrote {len(scores)} scores to {out_path}[/]  (missing={len(missing)})")


# ── Typer-visible entry points (imported + registered by sibyl.cli.__init__)


def score_ocaml_vol_term_impl(
    universe_file: str,
    out: str,
    stub: bool,
) -> None:
    """Compute OCaml vol-term-structure artifact."""
    _score_ocaml_impl("vol_term", universe_file, out, stub)


def score_ocaml_vrp_impl(
    universe_file: str,
    out: str,
    stub: bool,
) -> None:
    """Compute OCaml variance-risk-premium artifact."""
    _score_ocaml_impl("vrp", universe_file, out, stub)


def score_ocaml_stress_headroom_impl(
    universe_file: str,
    out: str,
    stub: bool,
) -> None:
    """Compute OCaml stress-headroom artifact."""
    _score_ocaml_impl("stress_headroom", universe_file, out, stub)
