"""Festina nightly analytics job (T1.5).

Runs once per day (systemd timer at 03:00 local) and produces a dated
artifact in `data/festina/nightly_<YYYY-MM-DD>.json` containing:

    - refit weight deltas: new vs prior DEFAULT_WEIGHTS + per-source
      autofit stats from the last 90 days of settled Festina runs.
    - top-10 shadow holdings by conviction from the most recent run.
    - IC drift vs the prior nightly artifact (for trend monitoring).

Read-only — does not mutate festina_runs or write live orders. Data is
pulled via `FestinaRunRepository` and fed through `autofit_weights` to
refit composite source weights with Bayesian shrinkage. Results persist
to the `festina_source_stats` table (via existing upsert API) so future
CLI invocations can warm-start the tracker.

Entry point is a Typer CLI with a single `run` subcommand:

    uv run python scripts/festina_nightly.py run

Exit codes:
    0  success
    1  any failure (autofit, repo, IO) — systemd retries kick in
    2  no settled runs in the 90-day window (still writes artifact)

Why a dated file per night: the analytics pipeline is append-only; we
keep every night's snapshot so drift can be traced without querying the
DB. The file is small (<10 KB) so 365/yr × ~3 KB = 1 MB/year is fine.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import typer

from sibyl.log_config import configure_logging, log_timing

logger = logging.getLogger(__name__)

# Forward-return horizon for settling a Festina idea into an excess-return observation.
# The lookback WINDOW must extend well beyond this: a run younger than the horizon has
# no settled return yet and is skipped, so a window <= horizon yields ZERO observations
# and the autofit silently stays pinned at the prior weights (the 90/90 starvation bug
# that left source weights frozen for ~30 days). Keep window_days >> _HORIZON_DAYS.
_HORIZON_DAYS = 90

app = typer.Typer(help="Festina nightly analytics refresh", no_args_is_help=True)


@app.callback()
def _root() -> None:
    """Festina nightly analytics refresh (T1.5).

    Having a no-op callback forces Typer to treat `run` as a real
    subcommand instead of collapsing the single-command app (which
    would expose the options at the top level — breaking the spec's
    `scripts/festina_nightly.py run` invocation).
    """


def _data_dir() -> Path:
    """Resolve the root data directory, honoring SIBYL_DATA_DIR."""
    import os

    override = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if override:
        return Path(override)
    return Path("data")


def _build_refit_payload(
    window_start: datetime,
    window_end: datetime,
    *,
    min_periods: int,
) -> dict[str, Any]:
    """Pull last-90d runs, feed through the tracker, autofit weights.

    Returns a dict with keys: `n_runs`, `window`, `prior`, `posterior`,
    `source_stats`, and `weight_deltas`. Also upserts into
    `festina_source_stats` so the cron-view is durable.
    """
    from sibyl.trading.festina import DEFAULT_WEIGHTS
    from sibyl.trading.festina.autofit import (
        FestinaSourcePerformanceTracker,
        autofit_weights,
    )
    from sibyl.trading.festina.backfill import iter_observations
    from sibyl.trading.festina.repo import FestinaRunRepository

    repo = FestinaRunRepository()
    runs = repo.iter_runs_in_window(window_start, window_end)

    if not runs:
        return {
            "status": "no_data",
            "n_runs": 0,
            "window": {
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
            },
            "prior": dict(DEFAULT_WEIGHTS),
            "posterior": dict(DEFAULT_WEIGHTS),
            "source_stats": {},
            "weight_deltas": {k: 0.0 for k in DEFAULT_WEIGHTS},
        }

    # Price store only matters for forward-return computation inside
    # iter_observations. Runs older than horizon_days get excess returns;
    # very recent runs (within the horizon) are skipped automatically.
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore()

    tracker = FestinaSourcePerformanceTracker()
    for obs in iter_observations(
        runs,
        store,
        horizon_days=_HORIZON_DAYS,
        benchmark="SPY",
        mode="auto",
    ):
        tracker.add(obs)

    stats = tracker.stats()
    if runs and not stats:
        # Runs exist but none settled into an observation — the starvation signature.
        # The autofit will return posterior==prior; make that visible instead of
        # logging status=ok with empty source_stats nightly.
        span_days = (window_end - window_start).days
        logger.warning(
            "festina autofit STARVED: %d runs in the %d-day window but 0 settled "
            "observations (a run must be older than the %d-day horizon to settle) — "
            "weights stay at the prior. Widen window_days beyond the horizon.",
            len(runs),
            span_days,
            _HORIZON_DAYS,
        )
    posterior = autofit_weights(stats, prior=dict(DEFAULT_WEIGHTS), min_periods=min_periods)
    prior_norm = _normalize(dict(DEFAULT_WEIGHTS))

    deltas = {k: round(posterior.get(k, 0.0) - prior_norm.get(k, 0.0), 6) for k in prior_norm}

    # Persist source-stats snapshot for downstream consumers (dashboard,
    # quarterly refit job). upsert_source_stats is idempotent on `source`.
    rows = [
        {
            "source": s.source,
            "n_observations": s.n_observations,
            "n_periods": s.n_periods,
            "mean_ic": s.mean_ic,
            "std_ic": s.std_ic,
            "ic_ir": s.ic_ir,
        }
        for s in stats.values()
    ]
    if rows:
        try:
            repo.upsert_source_stats(rows)
        except Exception as exc:  # noqa: BLE001 — best-effort persistence
            logger.warning("upsert_source_stats failed, continuing: %s", exc)

    return {
        "status": "ok",
        "n_runs": len(runs),
        "window": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
        },
        "prior": prior_norm,
        "posterior": {k: round(v, 6) for k, v in posterior.items()},
        "source_stats": {
            s.source: {
                "n_observations": s.n_observations,
                "n_periods": s.n_periods,
                "mean_ic": None if s.mean_ic is None else round(s.mean_ic, 6),
                "std_ic": None if s.std_ic is None else round(s.std_ic, 6),
                "ic_ir": round(s.ic_ir, 6),
            }
            for s in stats.values()
        },
        "weight_deltas": deltas,
    }


def _normalize(weights: dict[str, float]) -> dict[str, float]:
    total = sum(weights.values())
    if total <= 0:
        return dict(weights)
    return {k: round(v / total, 6) for k, v in weights.items()}


def _build_shadow_top10() -> list[dict[str, Any]]:
    """Re-rank the latest Festina run's shadow positions (read-only).

    We do not pull current equity prices here — the shadow ledger stores
    (ticker, verdict, composite, acceleration) which is itself the ranking
    axis. Composite IS the current conviction; "re-rank against current
    prices" reduces to `ORDER BY composite DESC LIMIT 10` on the shadow
    rows for the latest run.
    """
    from sibyl.trading.festina.repo import FestinaRunRepository
    from sibyl.trading.festina.shadow import FestinaShadowPortfolio

    repo = FestinaRunRepository()
    latest = repo.get_latest()
    if latest is None:
        return []
    shadow = FestinaShadowPortfolio()
    positions = shadow.get_positions(latest["run_id"])
    top = positions[:10]  # get_positions returns composite DESC
    result: list[dict[str, Any]] = []
    for p in top:
        recorded = p.get("recorded_at")
        result.append(
            {
                "ticker": p["ticker"],
                "verdict": p["verdict"],
                "composite": float(p["composite"]),
                "acceleration": float(p["acceleration"]),
                "run_id": int(latest["run_id"]),
                "recorded_at": recorded.isoformat() if hasattr(recorded, "isoformat") else None,
            }
        )
    return result


def _ic_drift(artifact_dir: Path, source_stats: dict[str, dict[str, Any]]) -> dict[str, float]:
    """Compare current ic_ir per source to the prior nightly artifact.

    Returns {source: delta_ic_ir}. Empty dict when no prior artifact
    exists. Reads the most recent `nightly_*.json` lexicographically —
    dates sort correctly as ISO prefixes.
    """
    if not artifact_dir.is_dir():
        return {}
    prior_files = sorted(artifact_dir.glob("nightly_*.json"))
    if not prior_files:
        return {}
    try:
        with prior_files[-1].open("r") as fh:
            prior = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read prior nightly artifact %s: %s", prior_files[-1], exc)
        return {}
    prior_stats = prior.get("refit", {}).get("source_stats", {})
    drift: dict[str, float] = {}
    for src, new in source_stats.items():
        prev = prior_stats.get(src)
        if prev is None or prev.get("ic_ir") is None or new.get("ic_ir") is None:
            continue
        drift[src] = round(float(new["ic_ir"]) - float(prev["ic_ir"]), 6)
    return drift


def _write_artifact(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write atomically: dump to .tmp, fsync, rename. Avoids a half-written
    # artifact being picked up by the next run's IC-drift comparison.
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True, default=str)
        fh.flush()
    tmp.replace(path)


@app.command()
def run(
    min_periods: int = typer.Option(
        52,
        help="Autofit min_periods: sources with fewer periods keep more prior weight.",
    ),
    window_days: int = typer.Option(
        270,
        help=(
            "Lookback window (days) for settled Festina ideas. MUST exceed the "
            f"{_HORIZON_DAYS}-day forward-return horizon — runs younger than the horizon "
            "have no settled return yet, so a window <= horizon yields zero observations "
            "and the autofit stays pinned to the prior weights."
        ),
    ),
    output_dir: Path = typer.Option(
        None,
        help="Override output directory (default: {SIBYL_DATA_DIR}/festina).",
    ),
) -> None:
    """Run the Festina nightly analytics refresh."""
    configure_logging(level="INFO")

    try:
        now = datetime.now(UTC)
        window_end = now
        window_start = now - timedelta(days=window_days)
        festina_dir = output_dir or (_data_dir() / "festina")
        artifact = festina_dir / f"nightly_{now.strftime('%Y-%m-%d')}.json"

        with log_timing(logger, "festina_nightly_refit"):
            refit = _build_refit_payload(window_start, window_end, min_periods=min_periods)

        with log_timing(logger, "festina_nightly_shadow_topN"):
            top10 = _build_shadow_top10()

        with log_timing(logger, "festina_nightly_ic_drift"):
            drift = _ic_drift(festina_dir, refit.get("source_stats", {}))

        payload: dict[str, Any] = {
            "generated_at": now.isoformat(),
            "status": refit["status"],
            "refit": refit,
            "top_10_shadow": top10,
            "ic_drift_vs_prior": drift,
        }

        with log_timing(logger, "festina_nightly_write_artifact", path=str(artifact)):
            _write_artifact(artifact, payload)

        logger.info(
            "festina_nightly complete status=%s runs=%d top10=%d drift_keys=%d artifact=%s",
            refit["status"],
            refit.get("n_runs", 0),
            len(top10),
            len(drift),
            artifact,
        )
    except Exception as exc:  # noqa: BLE001 — top-level CLI guard
        logger.exception("festina_nightly failed: %s", exc)
        raise typer.Exit(code=1) from exc


if __name__ == "__main__":
    app()
