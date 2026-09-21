"""Festina operating mode CLI (ADR-002).

Weekly cadence commands for the conviction-composite-driven equity workflow.
Current scaffold covers:

    sibyl festina weights              # Show the configured signal weights
    sibyl festina demo                 # Run the composite on synthetic data
    sibyl festina briefing             # Print last run's briefing (placeholder)

The full weekly pipeline (source fetchers -> composite -> shadow portfolio ->
HOLD/WATCH/TRIM/EXIT gate) is being built out over multiple sessions; the
source-plumbing is not here yet. This module satisfies ADR-002's verification
check that `sibyl festina --help` resolves and the module is reachable.
"""

from __future__ import annotations

import logging
import math
import os
from datetime import UTC, date, datetime, timedelta
from datetime import time as _dt_time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import typer
from rich.console import Console
from rich.table import Table

if TYPE_CHECKING:
    from sibyl.backtesting.festina_gamma_backtest import GammaBacktestSummary

from sibyl.civil import Basis, civil_day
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
from sibyl.trading.festina import (
    ConvictionComposite,
    FestinaConfig,
    SignalValue,
    verdict_from_score,
)
from sibyl.trading.festina.plan_freshness import (
    DEFAULT_MAX_RUN_AGE_HOURS,
    stale_run_reason,
)
from sibyl.trading.festina.runner import FestinaRunResult, run_pipeline
from sibyl.trading.festina.sources import SignalSource

logger = logging.getLogger(__name__)

# The equity price store stamps a daily bar at ET midnight of its session, so a
# naive stamp is read as Eastern rather than UTC. Measured across 60 tickers and
# 83,384 bars, 2019-2026: every stamp is 04:00 or 05:00 UTC, never 00:00.
_ET_ZONE = ZoneInfo("America/New_York")
console = Console()

festina_app = typer.Typer(
    help=(
        "Festina operating mode (ADR-002): weekly disciplined equity workflow. "
        "Conviction composite + HOLD/WATCH/TRIM/EXIT gate + shadow portfolio."
    ),
    no_args_is_help=True,
)


def _signed_position_map(positions: list) -> dict[str, int]:
    """Positions -> {ticker: SIGNED quantity}. A short must stay negative.

    Audit finding R1 (2026-08-17). The real clients return a short as MAGNITUDE
    plus ``Side.SELL`` and say so explicitly — ``public/schemas.py``: *"Whole-
    share short positions (negative quantities) are returned with Side.SELL"*;
    ``alpaca/client.py`` does the same with ``abs(float(ap.qty))``. This call
    site previously built ``{p.contract_id: p.quantity}`` and DISCARDED
    ``p.side``, so a -50 short became +50 — a long of the same size.

    ``plan_orders`` then treated it as a long count, and the reduce-only guard
    (``sell_qty = min(-diff, current_q)``, commented "never sell more than
    held") INVERTED: it sold to "reduce" a position that was already short,
    doubling the exposure it exists to limit.

    With the sign restored the arithmetic is simply right: target 0 on -50
    gives ``diff = +50`` and BUYS to close, and a deepening trade yields a
    non-positive ``sell_qty`` that reduce-only already skips — so the guard
    keeps its meaning instead of reversing it.
    """
    from sibyl.markets.base import Side

    return {p.contract_id: (-p.quantity if p.side is Side.SELL else p.quantity) for p in positions}


@festina_app.command()
def weights(
    autofit_observations: Path | None = typer.Option(
        None,
        "--autofit",
        help=(
            "JSONL file of historical observations (source, ticker, observed_at, "
            "magnitude, realized_target). Computes empirical-IC-weighted refit "
            "alongside the configured priors for side-by-side comparison."
        ),
    ),
    min_periods: int = typer.Option(
        52,
        "--min-periods",
        help="Observation-period count at which measured IR fully replaces prior.",
    ),
    persist_stats: bool = typer.Option(
        False,
        "--persist-stats",
        help=(
            "Snapshot per-source tracker stats into festina_source_stats. "
            "Used by the quarterly refit cron. No-op without --autofit."
        ),
    ),
    horizon: int = typer.Option(
        90,
        "--horizon",
        help=(
            "Forward-return horizon (days) tagged on persisted rows. "
            "90 = methodology canon. 30 = partial-IC cold-start snapshot "
            "(coexists with the 90d row via the (source, horizon_days) PK)."
        ),
    ),
) -> None:
    """Show the configured Festina signal weights (post-normalization).

    With --autofit, also prints the empirical-IC-weighted refit so you can
    compare priors vs what the data supports. See
    docs/festina/weight-tuning-methodology.md for the methodology.

    With --persist-stats (requires --autofit), snapshots the
    FestinaSourcePerformanceTracker output into the
    `festina_source_stats` table so a future refit can read accumulated
    history without re-walking every prior festina_runs row.
    """
    composite = ConvictionComposite()
    table = Table(title="Festina signal weights")
    table.add_column("source", style="cyan")
    table.add_column("prior", justify="right")
    if autofit_observations:
        table.add_column("autofit", justify="right")
        table.add_column("n_periods", justify="right")

    autofit: dict[str, float] = {}
    stats_by_source: dict = {}
    if autofit_observations:
        import json

        from sibyl.trading.festina import DEFAULT_WEIGHTS
        from sibyl.trading.festina.autofit import (
            FestinaSourcePerformanceTracker,
            SourceObservation,
        )
        from sibyl.trading.festina.autofit import (
            autofit_weights as _autofit_weights,
        )

        tracker = FestinaSourcePerformanceTracker()
        n_loaded = 0
        for line in autofit_observations.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            row = json.loads(line)
            tracker.add(
                SourceObservation(
                    source=row["source"],
                    ticker=row["ticker"],
                    observed_at=datetime.fromisoformat(row["observed_at"]),
                    magnitude=float(row["magnitude"]),
                    realized_target=float(row["realized_target"]),
                )
            )
            n_loaded += 1
        stats_by_source = tracker.stats()
        autofit = _autofit_weights(stats_by_source, prior=DEFAULT_WEIGHTS, min_periods=min_periods)
        console.print(
            f"[dim]Loaded {n_loaded} observations across {len(stats_by_source)} sources[/]"
        )

    for source, weight in sorted(composite.weights.items(), key=lambda kv: -kv[1]):
        if autofit_observations:
            s = stats_by_source.get(source)
            n_periods = str(s.n_periods) if s else "0"
            refit = f"{autofit.get(source, 0.0):.4f}" if autofit else "-"
            table.add_row(source, f"{weight:.4f}", refit, n_periods)
        else:
            table.add_row(source, f"{weight:.4f}")
    console.print(table)
    from sibyl.trading.festina.allocator import AllocatorConfig as _AllocCfg

    _alloc_cfg = _AllocCfg()
    console.print(
        f"[dim]min_sources={composite.config.min_sources}  "
        f"policy={composite.config.missing_source_policy}  "
        f"halflife_days={composite.config.decay_halflife_days}  "
        f"min_conviction={_alloc_cfg.min_conviction}[/]"
    )

    if persist_stats:
        if not autofit_observations:
            console.print(
                "[yellow]--persist-stats requires --autofit to load observations first.[/]"
            )
            raise typer.Exit(code=2)
        from sibyl.trading.festina.repo import FestinaRunRepository

        rows = [
            {
                "source": s.source,
                "n_observations": s.n_observations,
                "n_periods": s.n_periods,
                # SourceStats stores 0.0 for std when n_periods<2 — preserve
                # that as NULL in the snapshot since "no measurement"
                # differs from "measured at zero variance".
                "mean_ic": s.mean_ic if s.n_periods >= 2 else None,
                "std_ic": s.std_ic if s.n_periods >= 2 else None,
                "ic_ir": s.ic_ir,
            }
            for s in stats_by_source.values()
        ]
        try:
            n = FestinaRunRepository().upsert_source_stats(rows, horizon_days=horizon)
        except Exception as exc:  # noqa: BLE001 — CLI boundary
            console.print(f"[red]festina_source_stats upsert failed:[/] {exc}")
            raise typer.Exit(code=1) from exc
        console.print(f"[green]Persisted {n} source-stat rows (horizon={horizon}d).[/]")


@festina_app.command("backfill-autofit")
def backfill_autofit(
    start: str = typer.Option(..., "--start", help="Window start (ISO date or datetime)."),
    end: str = typer.Option(..., "--end", help="Window end (ISO date or datetime)."),
    output: Path = typer.Option(
        ..., "--output", "-o", help="Output JSONL path (SourceObservation records)."
    ),
    horizon_days: int = typer.Option(
        90,
        "--horizon-days",
        help="Forward-return horizon. 90d matches the methodology doc.",
    ),
    benchmark: str = typer.Option("SPY", "--benchmark", help="Excess-return reference ticker."),
    mode: str = typer.Option(
        "auto",
        "--mode",
        help="auto (raw if present, else proxy), raw (strict), proxy (always).",
    ),
    max_slippage_days: int = typer.Option(
        5,
        "--max-slippage-days",
        help="Max trading-day snap-forward for forward-return price lookup.",
    ),
    data_dir: str = typer.Option(
        "data/equities",
        "--data",
        help="EquityDataStore base directory.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print stats summary; do not write the output file.",
    ),
) -> None:
    """Join historical festina_runs to forward returns, emit JSONL for autofit.

    Produces the exact JSONL format `sibyl festina weights --autofit` expects:
    one SourceObservation record per line (source, ticker, observed_at,
    magnitude, realized_target). Each record contributes to the
    cross-sectional IC estimate per (source, observed_at) cohort.
    """
    start_dt = _parse_iso(start, "start")
    end_dt = _parse_iso(end, "end")
    if end_dt <= start_dt:
        console.print(f"[red]end must be > start, got {start_dt} .. {end_dt}[/]")
        raise typer.Exit(code=2)
    if mode not in ("auto", "raw", "proxy"):
        console.print(f"[red]--mode must be auto|raw|proxy, got {mode!r}[/]")
        raise typer.Exit(code=2)

    import json

    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.trading.festina.backfill import BackfillStats, iter_observations
    from sibyl.trading.festina.repo import FestinaRunRepository

    console.print(
        f"[bold]Festina autofit backfill[/] — {start_dt.date()} .. {end_dt.date()}  "
        f"(mode={mode}, horizon={horizon_days}d, benchmark={benchmark})"
    )

    repo = FestinaRunRepository()
    try:
        runs = repo.iter_runs_in_window(start_dt, end_dt)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]festina_runs query failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if not runs:
        console.print(f"[yellow]No festina_runs rows in window[/]  ({len(runs)} rows)")
        raise typer.Exit(code=1)

    store = EquityDataStore(data_dir=data_dir)
    stats = BackfillStats()
    observations = iter_observations(
        runs,
        store,
        horizon_days=horizon_days,
        benchmark=benchmark,
        mode=mode,  # type: ignore[arg-type]
        max_slippage_days=max_slippage_days,
        stats=stats,
    )

    if dry_run:
        # Force evaluation to populate stats; discard the data.
        for _ in observations:
            pass
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w") as f:
            for obs in observations:
                f.write(
                    json.dumps(
                        {
                            "source": obs.source,
                            "ticker": obs.ticker,
                            "observed_at": obs.observed_at.isoformat(),
                            "magnitude": obs.magnitude,
                            "realized_target": obs.realized_target,
                        }
                    )
                    + "\n"
                )

    console.print(
        f"[green]runs_read={stats.runs_read}  "
        f"observations_emitted={stats.observations_emitted}  "
        f"skipped_no_forward_return={stats.skipped_no_forward_return}  "
        f"skipped_no_raw_magnitudes={stats.skipped_no_raw_magnitudes}  "
        f"skipped_wrong_mode={stats.skipped_wrong_mode}[/]"
    )
    if not dry_run:
        console.print(f"[green]Wrote {stats.observations_emitted} observations to {output}[/]")


def _parse_iso(value: str, flag: str) -> datetime:
    """Accept ISO date (YYYY-MM-DD) or full ISO datetime. Returns tz-aware UTC."""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        console.print(f"[red]--{flag} not a valid ISO date/datetime: {value!r}[/]")
        raise typer.Exit(code=2) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


@festina_app.command("backtest-composite")
def backtest_composite(
    start: str = typer.Option(..., "--start", help="Window start (ISO date or datetime)."),
    end: str = typer.Option(..., "--end", help="Window end (ISO date or datetime)."),
    horizon_days: int = typer.Option(90, "--horizon-days", help="Forward-return horizon in days."),
    benchmark: str = typer.Option("SPY", "--benchmark", help="Excess-return reference ticker."),
    max_slippage_days: int = typer.Option(
        5, "--max-slippage-days", help="Trading-day snap tolerance for forward-return lookup."
    ),
    data_dir: str = typer.Option("data/equities", "--data", help="EquityDataStore base directory."),
    persist: bool = typer.Option(
        False, "--persist", help="Upsert per-run rows into festina_composite_stats."
    ),
    challenger_name: str = typer.Option(
        "",
        "--challenger-name",
        help=(
            "Score these festina_runs as a tournament CHALLENGER (lazily registered "
            "in model_registry) instead of the production equities model. Empty = "
            "production (resolved via the registry)."
        ),
    ),
    challenger_model_dir: str = typer.Option(
        "",
        "--challenger-model-dir",
        help="Challenger model directory (defaults to models/<slug>). Used with --challenger-name.",
    ),
    config_hash: str = typer.Option(
        "",
        "--config-hash",
        help=(
            "Challenger config hash for the version-bump policy. Empty = derived "
            "from the challenger's feature_allowlist.txt / feature_names.json."
        ),
    ),
    model_id: str = typer.Option(
        "",
        "--model-id",
        help="Explicit production model_id override (else get_production('equities')).",
    ),
    model_version: int = typer.Option(
        0, "--model-version", help="Explicit production model_version override (with --model-id)."
    ),
) -> None:
    """Composite-level Rank IC backtest over historical festina_runs.

    For each run in the window, joins composite scores to T+horizon
    excess returns vs the benchmark and reports per-run cohort metrics
    plus an aggregate summary (mean IC, IC IR, hit rate). With
    --persist, upserts per-run rows into festina_composite_stats AND
    DUAL-WRITES one ADR-021 ``model_performance_series`` rank-IC point per
    rebalance (the unified quality series the Phase-2 promotion gate reads).
    Pass --challenger-name to score+register a challenger instead of production.
    """
    start_dt = _parse_iso(start, "start")
    end_dt = _parse_iso(end, "end")
    if end_dt <= start_dt:
        console.print(f"[red]end must be > start, got {start_dt} .. {end_dt}[/]")
        raise typer.Exit(code=2)

    from sibyl.backtesting.festina_ic_backtest import aggregate, composite_rank_ic
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.trading.festina.repo import FestinaRunRepository

    console.print(
        f"[bold]Festina composite IC backtest[/] — {start_dt.date()} .. {end_dt.date()}  "
        f"(horizon={horizon_days}d, benchmark={benchmark})"
    )

    repo = FestinaRunRepository()
    try:
        runs = repo.iter_runs_in_window(start_dt, end_dt)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]festina_runs query failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if not runs:
        console.print("[yellow]No festina_runs rows in window[/]")
        raise typer.Exit(code=1)

    # Materialize so the short-horizon PROXY re-evaluation below can re-iterate the same
    # rebalances (composite_rank_ic consumes its `runs` argument).
    runs = list(runs)
    store = EquityDataStore(data_dir=data_dir)
    rows = list(
        composite_rank_ic(
            runs,
            store,
            horizon_days=horizon_days,
            benchmark=benchmark,
            max_slippage_days=max_slippage_days,
        )
    )

    table = Table(title="Per-run composite Rank IC")
    table.add_column("run_id", justify="right")
    table.add_column("run_at")
    table.add_column("n", justify="right")
    table.add_column("rank_ic", justify="right")
    table.add_column("hit_rate", justify="right")
    for row in rows:
        ic = "—" if row.rank_ic is None else f"{row.rank_ic:+.3f}"
        hit = "—" if row.hit_rate is None else f"{row.hit_rate:.2f}"
        table.add_row(
            str(row.run_id),
            row.run_at.date().isoformat(),
            str(row.n_tickers),
            ic,
            hit,
        )
    console.print(table)

    summary = aggregate(rows)
    mean_ic = "—" if summary.mean_ic is None else f"{summary.mean_ic:+.4f}"
    ic_ir = "—" if summary.ic_ir is None else f"{summary.ic_ir:+.3f}"
    hit = "—" if summary.mean_hit_rate is None else f"{summary.mean_hit_rate:.2f}"
    console.print(
        f"[bold green]Summary[/]  n_runs={summary.n_runs}  "
        f"mean_ic={mean_ic}  ic_ir={ic_ir}  mean_hit={hit}  "
        f"total_obs={summary.total_observations}"
    )

    if persist:
        payload = [
            {
                "run_id": r.run_id,
                "run_at": r.run_at,
                "horizon_days": r.horizon_days,
                "benchmark": r.benchmark,
                "n_tickers": r.n_tickers,
                "rank_ic": r.rank_ic,
                "mean_composite": r.mean_composite,
                "mean_excess": r.mean_excess,
                "hit_rate": r.hit_rate,
            }
            for r in rows
        ]
        try:
            n = repo.upsert_composite_stats(payload)
        except Exception as exc:  # noqa: BLE001 — CLI boundary
            console.print(f"[red]festina_composite_stats upsert failed:[/] {exc}")
            raise typer.Exit(code=1) from exc
        console.print(f"[green]Persisted {n} rows into festina_composite_stats[/]")

        # DUAL-WRITE: fold the equities strategy into the unified ADR-021
        # model_performance_series (the Phase-2 promotion gate reads this; the
        # festina dashboard keeps reading festina_composite_stats above).
        #
        # FAIL-SOFT: the festina_composite_stats write above is the PRIMARY result —
        # the dashboard depends on it. The unified-series dual-write is best-effort
        # (mirrors the scoreboard's "fail-soft by construction"): a missing
        # production registry row or a transient series-write error warns LOUDLY but
        # must NOT abort the backtest command (it already persisted the primary
        # table). Pass --model-id / --challenger-name to make the series resolvable.
        try:
            resolved_id, resolved_version = _resolve_equities_model(
                challenger_name=challenger_name,
                challenger_model_dir=challenger_model_dir,
                config_hash=config_hash,
                model_id=model_id,
                model_version=model_version,
                rows=rows,
                horizon_days=horizon_days,
                benchmark=benchmark,
                db=repo.db,
            )
            n_series = _persist_equities_series(
                rows,
                model_id=resolved_id,
                model_version=resolved_version,
                horizon_days=horizon_days,
                db=repo.db,
            )
            console.print(
                f"[green]Folded {n_series} rebalance(s) into model_performance_series "
                f"as {resolved_id} v{resolved_version} (metric_kind=composite_rank_ic — "
                f"the 7-source COMPOSITE IC, not {resolved_id}'s standalone IC)[/]"
            )
            # ADR-021 short-horizon PROXY: also persist 21d/63d IC series so v7 is
            # measurable in weeks (the 90d production horizon needs ~a quarter to mature).
            proxy_written = _persist_equities_proxy_series(
                runs,
                store,
                model_id=resolved_id,
                model_version=resolved_version,
                production_horizon_days=horizon_days,
                benchmark=benchmark,
                max_slippage_days=max_slippage_days,
                db=repo.db,
            )
            for proxy_h, n_proxy in sorted(proxy_written.items()):
                console.print(
                    f"[green]Folded {n_proxy} rebalance(s) at the {proxy_h}d PROXY horizon "
                    f"into model_performance_series[/]"
                )
            # ADR-027: backfill the per-name slate underneath the aggregate IC,
            # so a historical rebalance can be decomposed and re-scored instead
            # of only existing as one already-aggregated number. Tagged
            # is_backtest=True — this is a reconstruction, not a live decision.
            n_slates = _record_equities_slate_backfill(
                runs,
                model_id=resolved_id,
                model_version=resolved_version,
                model_dir=challenger_model_dir or None,
                data_dir=data_dir,
            )
            if n_slates:
                console.print(
                    f"[green]Backfilled {n_slates} historical slate(s) into "
                    f"alpha_event_ledger (is_backtest=True)[/]"
                )
        except Exception as exc:  # noqa: BLE001 — CLI boundary, fail-soft (see above)
            console.print(
                f"[yellow]model_performance_series dual-write skipped (festina_composite_stats "
                f"already persisted):[/] {exc}"
            )


def _resolve_equities_model(
    *,
    challenger_name: str,
    challenger_model_dir: str,
    config_hash: str,
    model_id: str,
    model_version: int,
    rows: list,
    horizon_days: int,
    benchmark: str,
    db,
) -> tuple[str, int]:
    """Resolve the (model_id, version) the model_performance_series rows key on.

    Two paths:

    * **Challenger** (``--challenger-name`` set) — LAZILY register the challenger in
      ``model_registry`` (P0.5: a series row's model_id must exist as a registry row
      first) and use the returned identity. Idempotent on (challenger_name,
      config_hash). The model_dir defaults to ``models/<slug>``; the config_hash is
      derived from the challenger's feature artifacts when not given.
    * **Production** (default) — ``--model-id`` override if given, else
      ``get_production('equities')`` (the v7 row keys naturally; it is already
      registered). Raises a clear error if neither resolves so we never silently
      mint a non-comparable series under the wrong identity.
    """
    if challenger_name:
        from sibyl.domains.equities.challenger_trainer import (
            challenger_config_hash,
            challenger_model_id,
            register_challenger,
        )

        slug_id = challenger_model_id(challenger_name)
        mdir = challenger_model_dir or f"models/{slug_id}"
        chash = config_hash or challenger_config_hash(mdir)
        # Best-effort aggregate IC for the registry metrics (descriptive only).
        from sibyl.backtesting.festina_ic_backtest import aggregate

        summary = aggregate(rows)
        metrics = {
            "mean_rank_ic": summary.mean_ic,
            "ic_ir": summary.ic_ir,
            "n_rebalances": summary.n_runs,
            "horizon_days": horizon_days,
            "benchmark": benchmark,
        }
        return register_challenger(
            challenger_name=challenger_name,
            config_hash=chash,
            model_dir=mdir,
            metrics=metrics,
        )

    # Production path.
    if model_id:
        return model_id, int(model_version)

    from sibyl.models.registry import ModelRegistry

    prod = ModelRegistry(db=db).get_production("equities")
    if prod is None:
        raise RuntimeError(
            "no production equities model in the registry — pass --model-id/--model-version "
            "or --challenger-name. Refusing to write a series under an unknown identity."
        )
    return prod.model_id, int(prod.version)


def _persist_equities_series(
    rows: list,
    *,
    model_id: str,
    model_version: int,
    horizon_days: int,
    db,
) -> int:
    """Write one model_performance_series rank-IC point per rebalance (dual-write).

    Only rebalances with a computable cross-sectional IC (``rank_ic is not None``,
    i.e. cohort >= 2 names) are written — a row with no IC has nothing for the gate
    to compare. ``window_anchor`` = the REBALANCE DATE (``run_at``), so a challenger
    and the incumbent scored at the same rebalance share the anchor (the Phase-2
    paired join). Idempotent: re-persisting the same window upserts in place.
    """
    from sibyl.monitoring.scoreboard import persist_equities_rank_ic_point

    horizon_bucket = f"{horizon_days}d"
    written = 0
    for r in rows:
        if r.rank_ic is None:
            continue  # no comparable IC for this rebalance (cohort < 2)
        persist_equities_rank_ic_point(
            db,
            model_id=model_id,
            model_version=model_version,
            rank_ic=r.rank_ic,
            n_observations=r.n_tickers,  # names in the scored universe (Option A)
            window_anchor=r.run_at,  # the rebalance date — NOT the compute time
            horizon_bucket=horizon_bucket,
            window_days=horizon_days,  # equities: the metric window IS the fwd horizon
            universe_hash=r.universe_hash,
            hit_rate=r.hit_rate,
        )
        written += 1
    return written


# ADR-021 equities short-horizon PROXY (2026-06-30): the production forward horizon (90d
# default) needs ~a quarter of forward returns before a rebalance scores, so the canonical
# equities model (v7, the most important production model) is INVISIBLE to the scoreboard
# for ~a quarter ("measuring everything except your best model"). Persist these shorter
# horizons ALONGSIDE production so v7 is measurable in WEEKS. Interim visibility ONLY — the
# production horizon stays the arbiter, and the natural key (incl. horizon_bucket) keeps
# each a distinct series. Only horizons strictly SHORTER than production add early
# visibility (a proxy that matures no sooner than production is pointless).
_EQUITIES_PROXY_HORIZONS: tuple[int, ...] = (21, 63)


def _persist_equities_proxy_series(
    runs: list,
    store: Any,
    *,
    model_id: str,
    model_version: int,
    production_horizon_days: int,
    benchmark: str,
    max_slippage_days: int,
    db: Any,
) -> dict[int, int]:
    """Compute + persist the short-horizon PROXY rank-IC series for the same rebalances.

    Re-evaluates the SAME stored composite scores at a shorter forward-return horizon
    (cheap — a price lookup, no re-scoring); each proxy is a distinct
    ``model_performance_series`` row (the natural key includes ``horizon_bucket`` /
    ``window_days``) so it never overwrites the production point. A proxy matures sooner
    than production, so v7 gets a longitudinal series in weeks instead of a quarter.
    Returns ``{horizon_days: n_rebalances_written}``. Fail-soft per horizon.
    """
    from sibyl.backtesting.festina_ic_backtest import composite_rank_ic

    written: dict[int, int] = {}
    for proxy_h in _EQUITIES_PROXY_HORIZONS:
        if proxy_h >= production_horizon_days:
            continue  # a proxy only helps if it matures SOONER than production
        try:
            proxy_rows = list(
                composite_rank_ic(
                    runs,
                    store,
                    horizon_days=proxy_h,
                    benchmark=benchmark,
                    max_slippage_days=max_slippage_days,
                )
            )
            written[proxy_h] = _persist_equities_series(
                proxy_rows,
                model_id=model_id,
                model_version=model_version,
                horizon_days=proxy_h,
                db=db,
            )
        except Exception:
            logger.warning("equities proxy series (%dd) failed", proxy_h, exc_info=True)
    return written


# `backfill-shadow-pnl` subcommand removed by PR #351 consolidation
# fallout: it imported `compute_shadow_pnl` / `write_shadow_pnl` from
# `sibyl.trading.festina.shadow_pnl`, but the consolidation chose
# #334's class-based shadow_pnl module (FestinaShadowPnL.seed_run +
# .mature) over #316's function-based one. Reconstructing the
# top-half-by-composite + SPY-hedge NAV computation belongs in a
# follow-up PR; the maturity-based realized-P&L flow lives in
# `sibyl festina mature` (sibyl-festina-mature.timer, daily) and
# the `/api/portal/festina/shadow-pnl` endpoint already reads
# `festina_shadow_equity` once that flow populates it.


def _parse_gammas(raw: str) -> list[float]:
    """Parse a comma-separated γ list to floats. Exits 2 on a bad token."""
    out: list[float] = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            g = float(tok)
        except ValueError as exc:
            console.print(f"[red]--gammas has a non-numeric token: {tok!r}[/]")
            raise typer.Exit(code=2) from exc
        if g < 0:
            console.print(f"[red]--gammas must be >= 0, got {g}[/]")
            raise typer.Exit(code=2)
        out.append(g)
    if not out:
        console.print("[red]--gammas parsed to an empty list[/]")
        raise typer.Exit(code=2)
    return out


@festina_app.command("backtest-gamma")
def backtest_gamma(
    days: int = typer.Option(180, "--days", help="Window: how far back to read festina_runs."),
    gammas: str = typer.Option(
        "0,10,50,100",
        "--gammas",
        help="Comma-separated proportional_sizing_gamma grid to sweep (must include 0).",
    ),
    horizon_days: int = typer.Option(90, "--horizon-days", help="Forward-return horizon in days."),
    data_dir: str = typer.Option("data/equities", "--data", help="EquityDataStore base directory."),
    benchmark: str = typer.Option("SPY", "--benchmark", help="Excess-return reference ticker."),
    max_slippage_days: int = typer.Option(
        5, "--max-slippage-days", help="Trading-day snap tolerance for forward-return lookup."
    ),
    max_position: float = typer.Option(
        0.15, "--max-position", help="Per-name cap (production value)."
    ),
    max_positions: int = typer.Option(
        10, "--max-positions", help="Cardinality cap (production value)."
    ),
    min_conviction: float = typer.Option(
        0.3, "--min-conviction", help="Conviction gate (production value)."
    ),
    gross_exposure: float = typer.Option(
        1.0, "--gross-exposure", help="Sum of target weights (production value)."
    ),
) -> None:
    """γ-comparison backtest for the conviction allocator (Lever 3).

    Replays historical festina_runs through ConvictionAllocator at γ=0
    (today's equal-weight-at-cap) vs γ>0 (conviction-proportional sizing) and
    compares the realized forward portfolio excess return. Produces the evidence
    to decide a production γ flip without a calendar-time soak — the allocator
    knobs default to PRODUCTION values so the comparison is realistic.
    """
    from datetime import timedelta

    from sibyl.backtesting.festina_gamma_backtest import gamma_backtest
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.trading.festina.allocator import AllocatorConfig
    from sibyl.trading.festina.repo import FestinaRunRepository

    gamma_grid = _parse_gammas(gammas)
    end_dt = datetime.now(UTC)
    start_dt = end_dt - timedelta(days=days)

    console.print(
        f"[bold]Festina γ-comparison backtest[/] — {start_dt.date()} .. {end_dt.date()}  "
        f"(horizon={horizon_days}d, benchmark={benchmark}, γ={gamma_grid})"
    )

    try:
        runs = FestinaRunRepository().iter_runs_in_window(start_dt, end_dt)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]festina_runs query failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if not runs:
        console.print("[yellow]No festina_runs rows in window — nothing to replay[/]")
        return

    base_config = AllocatorConfig(
        max_position=max_position,
        max_positions=max_positions if max_positions > 0 else None,
        min_conviction=min_conviction,
        gross_exposure=gross_exposure,
    )
    store = EquityDataStore(data_dir=data_dir)

    summary = gamma_backtest(
        runs,
        store,
        gammas=gamma_grid,
        base_config=base_config,
        benchmark=benchmark,
        horizon_days=horizon_days,
        max_slippage_days=max_slippage_days,
    )

    table = Table(title="γ sweep — realized forward portfolio excess return")
    table.add_column("γ", justify="right")
    table.add_column("runs", justify="right")
    table.add_column("mean excess ret", justify="right")
    table.add_column("lift vs γ0", justify="right")
    table.add_column("weight-std", justify="right")
    table.add_column("HHI", justify="right")
    table.add_column("n_held", justify="right")
    table.add_column("hit-rate", justify="right")
    for r in summary.results:
        mean = "—" if r.mean_excess_return is None else f"{r.mean_excess_return:+.4f}"
        lift = "—" if r.lift_vs_zero is None else f"{r.lift_vs_zero:+.4f}"
        wstd = "—" if r.mean_weight_std is None else f"{r.mean_weight_std:.4f}"
        hhi = "—" if r.mean_hhi is None else f"{r.mean_hhi:.3f}"
        nheld = "—" if r.mean_n_held is None else f"{r.mean_n_held:.1f}"
        hit = "—" if r.hit_rate_vs_zero is None else f"{r.hit_rate_vs_zero:.2f}"
        table.add_row(f"{r.gamma:g}", str(r.n_runs), mean, lift, wstd, hhi, nheld, hit)
    console.print(table)

    _print_gamma_verdict(summary)


def _print_gamma_verdict(summary: GammaBacktestSummary) -> None:
    """Print the FLIP/keep verdict for a γ sweep.

    A γ is a FLIP candidate when it has the highest mean excess return AND beats
    γ=0 on BOTH the realized mean (lift>0) and the paired per-run hit-rate (>0.5).
    """
    scored = [r for r in summary.results if r.mean_excess_return is not None]
    if not scored:
        console.print("[yellow]No γ produced a scored run — no verdict (insufficient data)[/]")
        return
    best = max(scored, key=lambda r: r.mean_excess_return)  # type: ignore[arg-type, return-value]
    if best.gamma == 0.0:
        console.print(
            "[bold]Verdict[/] no γ beats equal-weight — keep γ=0 "
            f"(best mean excess {best.mean_excess_return:+.4f} at γ=0)"
        )
        return
    beats = (
        best.lift_vs_zero is not None
        and best.lift_vs_zero > 0
        and best.hit_rate_vs_zero is not None
        and best.hit_rate_vs_zero > 0.5
    )
    if beats:
        console.print(
            f"[bold green]Verdict[/] FLIP candidate: γ={best.gamma:g} "
            f"(mean excess {best.mean_excess_return:+.4f}, "
            f"lift {best.lift_vs_zero:+.4f}, hit-rate {best.hit_rate_vs_zero:.2f})"
        )
    else:
        console.print(
            f"[bold]Verdict[/] no γ beats equal-weight — keep γ=0 "
            f"(best γ={best.gamma:g} mean excess {best.mean_excess_return:+.4f} "
            "but lift≤0 or hit-rate≤0.5)"
        )


def _warn_cov_unavailable() -> None:
    """Single source for the 'Σ requested but unavailable' notice (both commands)."""
    console.print("[yellow]--covariance-lambda>0 but Σ unavailable — sizing correlation-blind[/]")


def _tail_inflation_kappa() -> float:
    """Tail-inflation κ from ``SIBYL_FESTINA_TAIL_KAPPA`` (default 0.0 = off).

    Dark by default (the established Festina dark-lever pattern, cf.
    ``SIBYL_FESTINA_ES_BATES_ENABLED``): with κ>0 the covariance off-diagonals
    are pulled toward co-movement by each pair's upper-tail dependence, so the
    operator can A/B it through the festina-backtest harness without a config or
    CLI-signature change. A malformed/negative value fails safe to 0.0.
    """
    import os

    try:
        kappa = float(os.environ.get("SIBYL_FESTINA_TAIL_KAPPA", "0"))
    except ValueError:
        return 0.0
    return kappa if kappa > 0.0 else 0.0


def _build_cov_from_store(tickers: list[str]) -> dict[str, dict[str, float]] | None:
    """Build a Ledoit-Wolf Σ for ``tickers`` from the CACHED price store.

    Reads `EquityDataStore` parquet (no live API), so it never rate-limits the shared
    brokerage account — the reason a per-name live fetch was abandoned (Alpaca 429 made
    the penalty silently inert). Fail-safe ``None`` on any cache gap.

    With ``SIBYL_FESTINA_TAIL_KAPPA``>0 the matrix is tail-inflated (dark by
    default; the inflation itself stays PSD and the allocator re-validates).
    """
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.trading.festina.covariance import build_covariance_from_store

    return build_covariance_from_store(
        tickers, store=EquityDataStore(), tail_inflation_kappa=_tail_inflation_kappa()
    )


def _maybe_build_covariance(
    covariance_lambda: float, tickers: list[str]
) -> dict[str, dict[str, float]] | None:
    """Build Σ only when λ>0; ``None`` (correlation-blind) when off or on any failure —
    covariance is a sizing refinement, never a hard dependency."""
    if covariance_lambda <= 0:
        return None
    cov = _build_cov_from_store(tickers)
    if cov is None:
        _warn_cov_unavailable()
    return cov


def _regime_gross_factor(data_dir: str = "data/equities/prices") -> float:
    """Dark-by-default regime gross multiplier (``SIBYL_FESTINA_REGIME_SENSITIVITY``).

    Returns 1.0 — no change, no computation — when the lever is off (the default).
    When on, classifies the current market regime from the cached price panel and
    scales the book's gross exposure down in the ``stress`` regime. Fail-safe to
    1.0 on any error (gross-scaling is a refinement, never a hard dependency).

    Backtest-validated (``scripts/backtest_regime_gross.py``: de-risking in stress
    raised the proxy book's Sharpe and cut max drawdown), but it ships dark pending
    a gmk Festina-book confirmation on realized run history.
    """
    from sibyl.trading.festina.regime_gross import (
        compute_regime_probs,
        market_return_panel_from_dir,
        regime_gross_multiplier,
        sensitivity_from_env,
    )

    sensitivity = sensitivity_from_env()
    if sensitivity <= 0.0:
        return 1.0
    panel = market_return_panel_from_dir(data_dir)
    if panel is None:
        return 1.0
    return regime_gross_multiplier(compute_regime_probs(panel), sensitivity=sensitivity)


@festina_app.command("dormancy-check")
def dormancy_check(
    window: int = typer.Option(
        2, "--window", min=1, help="Alarm if this many consecutive recent runs are empty."
    ),
    min_conviction: float = typer.Option(
        0.3,
        "--min-conviction",
        min=0.0,
        help="Conviction gate — matches the executor default (AllocatorConfig.min_conviction).",
    ),
    lookback_days: int = typer.Option(
        120, "--lookback-days", help="How far back to look for recent runs (weekly cadence)."
    ),
    alert: bool = typer.Option(
        True, "--alert/--no-alert", help="Fire a webhook when dormant (off for dry inspection)."
    ),
    order_ledger: str = typer.Option(
        "data/festina_order_ledger.jsonl",
        "--order-ledger",
        help="Order-ledger JSONL — also flags a non-empty target that placed NO orders "
        "(emptied downstream by rounding/min-trade). Advisory.",
    ),
) -> None:
    """Detect a DORMANT Festina book — the silent '0 orders' failure class.

    Dormant = zero names clear the conviction gate for `--window` consecutive runs,
    so the executor places nothing. The execute service exits 0 either way, so this
    is the only thing that surfaces a structurally-empty book (it hid the 2026-06-09
    dormancy for 3 weeks). Prints a parseable summary and, when dormant, fires a
    webhook. Always exits 0 (fail-open — a monitor must not wedge its own timer).
    """
    from datetime import UTC, datetime, timedelta

    from sibyl.trading.festina.dormancy import assess_dormancy
    from sibyl.trading.festina.repo import FestinaRunRepository

    end_dt = datetime.now(UTC)
    start_dt = end_dt - timedelta(days=lookback_days)
    # Fetch AND assess inside one fail-open guard: a monitor must never crash its own
    # timer, and a malformed festina_runs payload must not escape as a non-zero exit.
    try:
        runs = FestinaRunRepository().iter_runs_in_window(start_dt, end_dt)
        verdict = assess_dormancy(runs, min_conviction=min_conviction, window=window)
    except Exception as exc:  # noqa: BLE001 — fail-open on any DB/parse hiccup
        console.print(f"[yellow]dormancy-check: skipped ({exc})[/]")
        return

    # markup=False: the summary's "runs=[r87:…]" contains square brackets that rich
    # would otherwise parse as style markup and silently strip (mangling the one line
    # an operator reads from the journal to see why it did/didn't alarm).
    console.print(verdict.summary_line(), markup=False)

    # Execution-gap check (advisory; complements the gate check): a NON-empty target
    # that placed ZERO orders across the window — a book emptied DOWNSTREAM of the gate
    # (share-rounding / min-trade) that assess_dormancy can't see. Mutually exclusive
    # with target-dormancy (which has no target at all). Fail-soft on any ledger issue.
    gap = False
    try:
        from pathlib import Path

        from sibyl.trading.festina.dormancy import execution_gap, run_ids_with_orders

        led = Path(order_ledger)
        if led.exists():
            gap = execution_gap(verdict.runs, run_ids_with_orders(led.read_text().splitlines()))
    except Exception:  # noqa: BLE001 — advisory; never wedge the monitor
        gap = False

    if not verdict.is_dormant and not gap:
        return

    run_list = ", ".join(f"run {r.run_id}" for r in verdict.runs)
    if verdict.is_dormant:
        # Newest-run age disambiguates "low-conviction dormancy" from "the run pipeline
        # stopped emitting rows entirely" (a different failure that also looks empty).
        age_note = ""
        try:
            run_ats: list[datetime] = []
            for r in runs:
                ra = r.get("run_at")
                if isinstance(ra, datetime):
                    run_ats.append(ra)
            if run_ats:
                age_note = f" Newest run is {(end_dt - max(run_ats)).days}d old."
        except Exception:  # noqa: BLE001 — cosmetic only; never block the alert
            age_note = ""
        msg = (
            f"Festina paper book is DORMANT — 0 names cleared the conviction gate "
            f"(>= {min_conviction:g}) for the last {window} runs ({run_list}).{age_note} The "
            f"executor is placing nothing. Check whether the composite/sources are healthy "
            f"(a normalization/source regression) or the market is genuinely low-conviction."
        )
        event, color = "festina_dormant", "red"
    else:
        msg = (
            f"Festina EXECUTION GAP — names cleared the conviction gate but the last "
            f"{window} runs ({run_list}) placed ZERO orders. Likely a book emptied "
            f"downstream of the gate (share-rounding / min_trade_dollars) — or, benignly, "
            f"an --additive no-op with the targets already fully held. Verify the executor."
        )
        event, color = "festina_execution_gap", "yellow"

    console.print(f"[{color}]{msg}[/]")
    if not alert:
        return
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        WebhookNotifier.from_env().notify_sync(
            event,
            msg,
            details={
                "window": window,
                "min_conviction": min_conviction,
                "runs": [
                    {"run_id": r.run_id, "n_candidates": r.n_candidates} for r in verdict.runs
                ],
            },
            # No severity= override: the registry's DEFAULT_SEVERITY decides
            # (dormant=critical, execution_gap=warning). Hardcoding warning
            # here would page-suppress a fully dormant production book.
        )
    except Exception as exc:  # noqa: BLE001 — never let the alert path wedge the monitor
        console.print(f"[yellow]dormancy-check: webhook notify failed ({exc})[/]")


@festina_app.command("tca")
def tca(
    limit: int = typer.Option(
        10, "--limit", min=1, help="How many recent runs to roll up in the fill-cost table."
    ),
) -> None:
    """Net-of-cost TCA readout (Lever 1) — realized fill costs + gross→net attribution.

    Prints two tables: (A) realized fill costs from ``festina_fill_costs`` (one
    rollup row per recent run — turnover, modeled cost, realized slippage) and
    (B) the gross→net shadow attribution from ``festina_shadow_pnl`` (how much
    the modeled round-trip cost drags the hypothetical P&L). Money rendered in
    dollars. Fully fail-open — both reads return benign empties on any error so
    a missing/empty table just prints the friendly "no data yet" note rather
    than crashing the readout.
    """
    from sibyl.trading.festina.fill_costs import FestinaFillCostRepository
    from sibyl.trading.festina.shadow_pnl import net_summary

    try:
        fill_rows = FestinaFillCostRepository().recent_summary(limit=limit)
    except Exception as exc:  # noqa: BLE001 — fail-open; never wedge the readout
        console.print(f"[yellow]tca: fill-cost read skipped ({exc})[/]")
        fill_rows = []

    try:
        net = net_summary()
    except Exception as exc:  # noqa: BLE001 — fail-open; never wedge the readout
        console.print(f"[yellow]tca: shadow-pnl read skipped ({exc})[/]")
        net = {
            "n_net": 0,
            "gross_cents": 0,
            "net_cents": 0,
            "cost_cents": 0,
            "cost_drag_pct": 0.0,
        }

    if not fill_rows and not net.get("n_net"):
        console.print(
            "[yellow]No TCA data yet — festina_fill_costs is first written by the next "
            "`festina execute` run; shadow net fills in as cohorts mature.[/]"
        )
        return

    # (A) Realized fill costs, one rollup row per recent run.
    cost_table = Table(title="Realized fill costs (recent runs)")
    cost_table.add_column("run_id", justify="right")
    cost_table.add_column("placed_at")
    cost_table.add_column("fills", justify="right")
    cost_table.add_column("unfilled", justify="right")
    cost_table.add_column("turnover $", justify="right")
    cost_table.add_column("est cost $", justify="right")
    cost_table.add_column("avg slippage ¢", justify="right")
    for row in fill_rows:
        placed = row.get("placed_at")
        placed_str = (
            placed.date().isoformat() if isinstance(placed, datetime) else str(placed or "—")
        )
        avg_slip = row.get("avg_slippage_cents")
        avg_slip_str = "—" if avg_slip is None else f"{avg_slip:+.1f}"
        cost_table.add_row(
            str(row.get("run_id")),
            placed_str,
            str(row.get("n_fills", 0)),
            str(row.get("n_unfilled", 0)),
            f"{row.get('turnover_cents', 0) / 100:+,.2f}",
            f"{row.get('total_est_cost_cents', 0) / 100:+,.2f}",
            avg_slip_str,
        )
    console.print(cost_table)

    # (B) Shadow gross→net attribution.
    net_table = Table(title="Shadow attribution gross→net")
    net_table.add_column("matured-net rows", justify="right")
    net_table.add_column("gross $", justify="right")
    net_table.add_column("− turnover cost $", justify="right")
    net_table.add_column("= net $", justify="right")
    net_table.add_column("cost drag %", justify="right")
    net_table.add_row(
        str(net.get("n_net", 0)),
        f"{net.get('gross_cents', 0) / 100:+,.2f}",
        f"{net.get('cost_cents', 0) / 100:+,.2f}",
        f"{net.get('net_cents', 0) / 100:+,.2f}",
        f"{net.get('cost_drag_pct', 0.0):.2f}",
    )
    console.print(net_table)


@festina_app.command("allocate")
def allocate(
    run_id: str = typer.Option(
        "LATEST",
        "--run-id",
        help="festina_runs row id, or 'LATEST' for the most recent run.",
    ),
    capital: float = typer.Option(
        100_000.0, "--capital", help="Total capital to allocate (dollars)."
    ),
    max_position: float = typer.Option(
        0.05, "--max-position", help="Per-name weight cap (fraction)."
    ),
    max_positions: int = typer.Option(20, "--max-positions", help="Cardinality cap. 0 = no cap."),
    min_conviction: float = typer.Option(
        0.3,
        "--min-conviction",
        help="Drop tickers with composite below this (default 0.3 — "
        "matches the 'meaningful conviction' floor; use 0 to disable).",
    ),
    gross_exposure: float = typer.Option(
        1.0, "--gross", help="Sum of weights (1.0 = fully invested)."
    ),
    turnover_penalty: float = typer.Option(
        0.0, "--turnover-penalty", help="L1 penalty on rebalancing churn."
    ),
    sector_cap: float = typer.Option(
        0.0,
        "--sector-cap",
        help="Per-sector max fraction (applied uniformly). 0 = no caps.",
    ),
    covariance_lambda: float = typer.Option(
        0.0,
        "--covariance-lambda",
        min=0.0,
        help="λ≥0 on the wᵀΣw name-correlation penalty. 0 = off (default, "
        "correlation-blind). When >0, a Ledoit-Wolf Σ over the held candidates' "
        "returns (from the cached price store) is applied; any data gap falls back "
        "to blind sizing.",
    ),
    mu_shrinkage: float = typer.Option(
        0.0,
        "--mu-shrinkage",
        min=0.0,
        max=1.0,
        help="k∈[0,1] shrinks conviction composites toward their mean before sizing. "
        "0 = off (default); 1 = flat. Only takes effect alongside --covariance-lambda "
        "or a turnover penalty (a pure-linear objective is unchanged for k<1).",
    ),
    proportional_gamma: float = typer.Option(
        0.0,
        "--proportional-gamma",
        min=0.0,
        help="γ≥0 anchors weights toward a conviction-proportional target "
        "(∝composite, cap-clipped), breaking the equal-weight-at-cap bang-bang. "
        "0=off (default). Soak on the paper book first.",
    ),
) -> None:
    """Optimize target weights from a Festina run's conviction scores.

    Reads the run's `scores` JSONB, runs the long-only convex QP
    allocator with the operator-chosen constraints, and prints target
    weights + sector exposures. Does not place orders — that's the
    executor's job (next commit). Use this to see "what the run says
    we should hold" before committing capital.
    """
    from datetime import UTC, datetime

    from sibyl.domains.equities.data.universe import _SECTOR_MAP
    from sibyl.trading.festina import ConvictionScore
    from sibyl.trading.festina.allocator import AllocatorConfig, ConvictionAllocator
    from sibyl.trading.festina.repo import FestinaRunRepository

    # Parse run_id outside the DB try so a bad CLI argument exits 2,
    # not 1 — typer.Exit inherits from RuntimeError and would be
    # swallowed by the broad `except Exception` below.
    target_id: int | None = None
    if run_id.upper() != "LATEST":
        try:
            target_id = int(run_id)
        except ValueError as exc:
            console.print(f"[red]--run-id must be an int or 'LATEST', got {run_id!r}[/]")
            raise typer.Exit(code=2) from exc

    repo = FestinaRunRepository()
    try:
        if target_id is None:
            row = repo.get_latest()
        else:
            row = repo.get_by_id(target_id)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]festina_runs query failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if row is None:
        console.print(f"[yellow]No run found for run_id={run_id}[/]")
        raise typer.Exit(code=1)

    scores_payload = row.get("scores") or {}
    if not scores_payload:
        console.print(f"[yellow]Run {row['run_id']} has empty scores[/]")
        raise typer.Exit(code=1)

    # Reconstruct ConvictionScore objects from the JSONB payload. Only
    # composite is needed by the allocator; defaults fill the rest.
    scores: dict[str, ConvictionScore] = {}
    run_at = row.get("run_at")
    timestamp = run_at if isinstance(run_at, datetime) else datetime.now(UTC)
    for ticker, payload in scores_payload.items():
        composite = payload.get("composite")
        if composite is None:
            continue
        scores[ticker] = ConvictionScore(
            ticker=ticker,
            composite=float(composite),
            by_source=payload.get("by_source") or {},
            acceleration=float(payload.get("acceleration", 0.0)),
            missing_sources=tuple(payload.get("missing_sources") or ()),
            n_sources=int(payload.get("n_sources", len(payload.get("by_source") or {}))),
            timestamp=timestamp,
            raw_magnitudes=payload.get("raw_magnitudes") or {},
        )

    config = AllocatorConfig(
        max_position=max_position,
        max_positions=max_positions or None,
        min_conviction=min_conviction,
        # Dark-by-default regime gross-scaling (×1.0 unless
        # SIBYL_FESTINA_REGIME_SENSITIVITY>0): de-risk the book in a stress regime.
        gross_exposure=gross_exposure * _regime_gross_factor(),
        turnover_penalty=turnover_penalty,
        covariance_penalty_lambda=covariance_lambda,
        mu_shrinkage=mu_shrinkage,
        proportional_sizing_gamma=proportional_gamma,
        sector_caps=(
            {sector: sector_cap for sector in set(_SECTOR_MAP.values())} if sector_cap > 0 else {}
        ),
    )
    allocator = ConvictionAllocator(config)
    # Correlation-aware sizing: build a shrunk Σ (from the cached price store) only when
    # λ>0, and ONLY over the names the allocator will actually weight (the held set,
    # ≤ max_positions when a cardinality cap is set). Any data gap → None →
    # correlation-blind sizing.
    cov_tickers = allocator.candidate_tickers(scores) if covariance_lambda > 0 else []
    covariance = _maybe_build_covariance(covariance_lambda, cov_tickers)
    result = allocator.allocate(scores, sector_map=_SECTOR_MAP, covariance=covariance)

    console.print(
        f"[bold]Festina allocation[/] — run_id={row['run_id']}  "
        f"as_of={timestamp.date() if isinstance(timestamp, datetime) else '—'}  "
        f"capital=${capital:,.0f}  status={result.solver_status}"
    )

    table = Table(title="Target weights")
    table.add_column("ticker", style="cyan")
    table.add_column("composite", justify="right")
    table.add_column("weight", justify="right")
    table.add_column("dollars", justify="right")
    table.add_column("sector")
    for ticker, weight in sorted(result.weights.items(), key=lambda kv: -kv[1]):
        composite = scores[ticker].composite
        sector = _SECTOR_MAP.get(ticker, "_unmapped")
        table.add_row(
            ticker,
            f"{composite:+.3f}",
            f"{weight:.4f}",
            f"${weight * capital:,.0f}",
            sector,
        )
    console.print(table)

    if result.sector_exposures:
        sec_table = Table(title="Sector exposure")
        sec_table.add_column("sector")
        sec_table.add_column("exposure", justify="right")
        for sector, exposure in sorted(result.sector_exposures.items(), key=lambda kv: -kv[1]):
            sec_table.add_row(sector, f"{exposure:.2%}")
        console.print(sec_table)

    invested = sum(result.weights.values())
    console.print(
        f"[green]Total invested: {invested:.2%} (${invested * capital:,.0f})  "
        f"cash: ${(1 - invested) * capital:,.0f}  "
        f"positions: {len(result.weights)}  "
        f"excluded: {len(result.excluded)}[/]"
    )


# ADR-020 Phase-1 D: hard ceiling on live capital. Phase-0/1 live is deliberately
# sub-$1k (ADR-020 "What stays out of scope"); this rejects the $100k --capital
# default and any large value under --live. Raising it is a deliberate code change
# after a live soak, NOT an operator flag.
# NOTE: this bounds BUY notional only — closeout SELLs are sized from held shares,
# not --capital, so the account-liquidation blast radius is bounded instead by the
# explicit --allow-live-closeout flag (refused by default under --live), not by this.
LIVE_CAPITAL_CEILING = 1000.0


def _equities_soak_verdict() -> str:
    """ADR-004 §7 gate verdict for equities — the live-routing interlock signal.

    Returns the ``gate_verdict`` ('LIVE'/'READY'/'READY_FOR_APPROVAL'/'WAITING'/
    'NOT_IN_SOAK'). **Fail-closed**: any error returns a non-LIVE sentinel so a
    monitoring/DB hiccup can never be read as "gate passed" and admit a live order.
    """
    try:
        from sibyl.monitoring.paper_soak import PaperSoakProgress

        return PaperSoakProgress().report_one("equities").gate_verdict
    except Exception as exc:  # noqa: BLE001 — fail-closed: never admit live on an error
        logger.warning("equities §7 verdict unavailable (%s); treating as not-LIVE", exc)
        return "UNKNOWN"


@festina_app.command("execute")
def execute(
    run_id: str = typer.Option(
        "LATEST",
        "--run-id",
        help="festina_runs row id, or 'LATEST'.",
    ),
    capital: float = typer.Option(
        100_000.0, "--capital", help="Total capital to allocate (dollars)."
    ),
    max_position: float = typer.Option(
        0.05, "--max-position", help="Per-name weight cap (fraction)."
    ),
    max_positions: int = typer.Option(20, "--max-positions"),
    max_run_age_hours: int = typer.Option(
        DEFAULT_MAX_RUN_AGE_HOURS,
        "--max-run-age-hours",
        min=1,
        help=(
            "Refuse to execute a plan older than this many hours. Festina's "
            "cadence is weekly, so a plan older than a few days is from a "
            "previous cycle."
        ),
    ),
    allow_stale_run_id: int = typer.Option(
        0,
        "--allow-stale-run-id",
        help=(
            "Break-glass: execute THIS run id even if it is stale. Deliberately "
            "scoped to one run rather than a blanket disable — a blanket flag "
            "pasted into the systemd unit would silently disable the guard "
            "forever, while a run id is superseded next cycle."
        ),
    ),
    min_conviction: float = typer.Option(
        0.3,
        "--min-conviction",
        help="Drop tickers with composite below this (default 0.3; use 0 to disable).",
    ),
    min_trade_dollars: float = typer.Option(
        50.0, "--min-trade", help="Skip orders smaller than this notional."
    ),
    paper: bool = typer.Option(
        True,
        "--paper/--live",
        help=(
            "Paper mode routes to Alpaca's paper-api.alpaca.markets "
            "endpoint (truly isolated from any live account). "
            "--live routes to Public.com — your real brokerage account "
            "per ADR-002. --live requires explicit reconfirmation."
        ),
    ),
    confirm_live: bool = typer.Option(
        False,
        "--i-mean-it",
        help=(
            "Required second flag for --live. Prevents accidental real-money "
            "execution from a typo or forgotten --paper. Has no effect in "
            "paper mode."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print plan; do not preflight or place any orders.",
    ),
    ledger_path: str = typer.Option(
        "data/festina_order_ledger.jsonl",
        "--ledger",
        help="Path to the idempotent order ledger.",
    ),
    max_orders: int = typer.Option(
        50,
        "--max-orders",
        help="Risk gate: max orders per run. Block if plan exceeds this.",
    ),
    halt_drawdown: float = typer.Option(
        0.15,
        "--halt-drawdown",
        help="Risk gate: portfolio drawdown threshold to halt at (fraction).",
    ),
    slippage_buffer: float = typer.Option(
        0.02,
        "--slippage-buffer",
        help="Risk gate: required cash headroom over total buys (fraction).",
    ),
    skip_gate: bool = typer.Option(
        False,
        "--skip-gate",
        help="Bypass the FestinaRiskGate. Use only with explicit operator override.",
    ),
    read_allocation_from: str = typer.Option(
        "",
        "--read-allocation-from",
        help=(
            "Path to book_allocation.json (PR-6a / FU2). When set, "
            "overrides --capital with the equities entry's bankroll. "
            "Requires SIBYL_BOOK_BUDGET_ENABLED=1 in the env. Default "
            "empty = honor --capital as today."
        ),
    ),
    skip_gate_reason: str = typer.Option(
        "",
        "--skip-gate-reason",
        help=(
            "Required justification when --skip-gate is set. Written to the "
            "immutable audit trail as an OPERATOR_OVERRIDE entry so the "
            "decision is reconstructable after an incident. The gate cannot "
            "be skipped without a non-empty reason."
        ),
    ),
    closeout_outside: bool = typer.Option(
        True,
        "--closeout-outside/--additive",
        help=(
            "--closeout-outside (default): positions outside the Festina universe "
            "are EXITed — Festina owns the whole portfolio. --additive: leaves "
            "non-Festina positions untouched. Use --additive when sharing the "
            "broker account with other strategies or for a first paper run."
        ),
    ),
    turnover_penalty: float = typer.Option(
        0.0, "--turnover-penalty", help="L1 penalty on rebalancing churn."
    ),
    covariance_lambda: float = typer.Option(
        0.0,
        "--covariance-lambda",
        min=0.0,
        help="λ≥0 on the wᵀΣw name-correlation penalty. 0 = off (default, "
        "correlation-blind). When >0, a Ledoit-Wolf Σ over the held candidates' "
        "returns (from the cached price store) is applied; any data gap falls back "
        "to blind sizing. Enable on the PAPER book first and tune up gradually.",
    ),
    mu_shrinkage: float = typer.Option(
        0.0,
        "--mu-shrinkage",
        min=0.0,
        max=1.0,
        help="k∈[0,1] shrinks conviction composites toward their mean before sizing. "
        "0 = off (default); 1 = flat. Only takes effect alongside --covariance-lambda "
        "or a turnover penalty (a pure-linear objective is unchanged for k<1).",
    ),
    proportional_gamma: float = typer.Option(
        0.0,
        "--proportional-gamma",
        min=0.0,
        help="γ≥0 anchors weights toward a conviction-proportional target "
        "(∝composite, cap-clipped), breaking the equal-weight-at-cap bang-bang. "
        "0=off (default). Soak on the paper book first.",
    ),
    allow_live_closeout: bool = typer.Option(
        False,
        "--allow-live-closeout",
        help=(
            "ADR-020 Phase-1 D: required to use --closeout-outside under --live. "
            "Without it, live mode refuses to liquidate non-Festina positions "
            "(pass --additive). No effect in paper mode."
        ),
    ),
    override_soak_gate: bool = typer.Option(
        False,
        "--override-soak-gate",
        help=(
            "ADR-020 Phase-1 A: take operator responsibility for a live order "
            "before equities passes the ADR-004 §7 gate (a manual Phase-0 order). "
            "Without it, --live is refused unless the §7 verdict is LIVE."
        ),
    ),
    override_drawdown_halt: bool = typer.Option(
        False,
        "--override-drawdown-halt",
        help=(
            "ADR-020 Item ②: consciously place a live order while the sleeve is "
            "at/above the --halt-drawdown threshold below its high-water-mark "
            "(e.g. a de-risking order). The live drawdown halt is HARD — it is "
            "NOT waived by --skip-gate; only this flag overrides it."
        ),
    ),
) -> None:
    """Execute orders for a Festina run.

    Broker routing is governed by the --paper / --live flag:

      * --paper (default) → Alpaca paper-api.alpaca.markets. Truly
        isolated from any live account; uses ALPACA_API_KEY +
        ALPACA_API_SECRET + ALPACA_PAPER=true env vars.
      * --live → Public.com. Real orders, real money. Requires
        --i-mean-it as a second confirmation flag plus an interactive
        y/N prompt. Uses PUBLIC_API_SECRET + PUBLIC_ACCOUNT_ID.

    Pipeline: read run + operator overrides → run allocator → fetch
    current positions + quotes → diff → risk gate → place. Idempotent
    on (run_id, ticker, side, override_hash): re-running after a partial
    failure resumes safely.
    """
    import asyncio

    # PR-6a / FU2: optionally override --capital from the book-split
    # allocation file. Gated by SIBYL_BOOK_BUDGET_ENABLED so the wire
    # is off-by-default; operator opts in via the env var + the flag.
    if read_allocation_from and os.environ.get("SIBYL_BOOK_BUDGET_ENABLED") == "1":
        from sibyl.trading.portfolio_orchestrator import PortfolioOrchestrator

        book = PortfolioOrchestrator.load(read_allocation_from)
        if book is not None and "equities" in book:
            equities_cents = int(book["equities"].get("bankroll_cents", 0))
            if equities_cents > 0:
                override = equities_cents / 100.0
                console.print(
                    f"[cyan]book allocation override:[/] --capital "
                    f"${capital:,.0f} -> ${override:,.0f} "
                    f"(from {read_allocation_from})"
                )
                capital = override

    if not paper:
        # Hard gate on live execution. Two-flag + prompt pattern:
        # --i-mean-it has to be set BEFORE the prompt fires, so a forgotten
        # --paper flag plus a habituated 'y' to the prompt isn't enough.
        if not confirm_live and not dry_run:
            console.print(
                "[bold red]REFUSING LIVE EXECUTION[/] — --live requires --i-mean-it "
                "as a second flag. This prevents accidental real-money execution "
                "from a typo or forgotten --paper."
            )
            raise typer.Exit(code=2)
        # ADR-020 Phase-1 D + A: bound the blast radius and enforce the §7 gate
        # BEFORE the confirmation prompt, so a live invocation can never reach the
        # broker with the $100k default, an account-liquidating closeout, or an
        # un-gated domain.
        if not dry_run:
            # ADR-020 Item ③ — hard kill-switch. The file-backed `festina` halt
            # (sibyl.monitoring.strategy_kill_switch) is the cross-process "stop
            # trading festina" signal — set by the operator (`sibyl kill-switches`),
            # the durable manual halt the ops dashboard already surfaces. (The
            # strategy_kill_switch auto-trip path is not yet wired for festina —
            # nothing writes festina realized-PnL recs it can score — so today
            # this is an OPERATOR halt, not an automated drawdown backstop; the
            # automated live-drawdown stop is Item ②'s hard gate in _execute_async.)
            # A one-shot CLI can't carry the in-memory RiskManager.KillSwitch (it
            # would start un-tripped every run), so we consult the durable file
            # halt here, BEFORE the broker is reached. Checked FIRST and OUTSIDE
            # the --skip-gate path on purpose: a hard operator halt must not be
            # bypassable by --skip-gate (which only waives the per-run risk gate).
            # Refuse on ANY active halt — the file model is binary (exists ==
            # halted, manual-clear only).
            from sibyl.monitoring.strategy_kill_switch import is_halted

            if is_halted("festina"):
                console.print(
                    "[bold red]REFUSING LIVE EXECUTION[/] — the 'festina' kill switch is "
                    "ACTIVE (operator halt). Review the trip, then clear it "
                    "with `sibyl kill-switches clear festina` before live routing resumes."
                )
                raise typer.Exit(code=2)
            # D — capital ceiling: reject the $100k default (and any large value).
            if capital > LIVE_CAPITAL_CEILING:
                console.print(
                    f"[bold red]REFUSING LIVE EXECUTION[/] — --capital ${capital:,.0f} exceeds "
                    f"the ${LIVE_CAPITAL_CEILING:,.0f} live ceiling. Phase-0/1 live is bounded "
                    f"sub-$1k; pass a smaller --capital (e.g. --capital 500). Raising the ceiling "
                    f"is a deliberate code change after a live soak."
                )
                raise typer.Exit(code=2)
            # D — closeout safety: never liquidate non-Festina positions under
            # --live by default.
            if closeout_outside and not allow_live_closeout:
                console.print(
                    "[bold red]REFUSING LIVE EXECUTION[/] — --closeout-outside would EXIT every "
                    "non-Festina position in your real account. Pass --additive (recommended) or "
                    "--allow-live-closeout to confirm the liquidation is intended."
                )
                raise typer.Exit(code=2)
            # A — §7 interlock: refuse live routing unless equities passed the
            # ADR-004 §7 gate, unless the operator consciously overrides for a
            # manual Phase-0 order.
            verdict = _equities_soak_verdict()
            if verdict != "LIVE" and not override_soak_gate:
                console.print(
                    f"[bold red]REFUSING LIVE EXECUTION[/] — equities ADR-004 §7 gate verdict is "
                    f"'{verdict}', not LIVE. Live routing is gated until the soak passes. Pass "
                    f"--override-soak-gate to take operator responsibility for a manual order."
                )
                raise typer.Exit(code=2)
            if verdict != "LIVE":
                console.print(
                    f"[bold yellow]⚠ §7 OVERRIDE[/] — equities gate verdict is '{verdict}', not "
                    f"LIVE; proceeding on operator judgment (--override-soak-gate). This is a "
                    f"manual Phase-0 order, not automation."
                )
        if not dry_run:
            console.print(
                "[bold red]LIVE EXECUTION REQUESTED[/]  "
                "This will place real orders against your Public.com account."
            )
            if not typer.confirm("Continue?", default=False):
                console.print("[yellow]Aborted.[/]")
                raise typer.Exit(code=1)

    asyncio.run(
        _execute_async(
            run_id=run_id,
            capital=capital,
            max_position=max_position,
            max_positions=max_positions,
            min_conviction=min_conviction,
            min_trade_dollars=min_trade_dollars,
            paper=paper,
            dry_run=dry_run,
            ledger_path=ledger_path,
            max_orders=max_orders,
            halt_drawdown=halt_drawdown,
            slippage_buffer=slippage_buffer,
            skip_gate=skip_gate,
            skip_gate_reason=skip_gate_reason,
            closeout_outside=closeout_outside,
            override_drawdown_halt=override_drawdown_halt,
            turnover_penalty=turnover_penalty,
            covariance_lambda=covariance_lambda,
            mu_shrinkage=mu_shrinkage,
            proportional_gamma=proportional_gamma,
            max_run_age_hours=max_run_age_hours,
            allow_stale_run_id=allow_stale_run_id,
        )
    )


def _publish_festina_conviction_ipc(
    *,
    run_id: int,
    scores: dict,
    engine_verdicts: dict[str, str],
    operator_override: dict,
    target_weights: dict[str, float],
    run_at: datetime | None,
) -> None:
    """Write festina_conviction.json for OCaml DX strategies.

    Verdict precedence (highest → lowest): operator_override > engine verdict
    (from festina_shadow_positions) > default "HOLD". This matches the
    execution path: `plan_orders` takes operator_override directly, so the
    IPC must reflect the same precedence.

    Only HOLD/WATCH names with non-zero target weight are written. TRIM/EXIT
    names are deliberately absent — OCaml's CSP strategy uses *presence in
    this IPC* as the gate, so omitting TRIM/EXIT is how we prevent new puts
    on names Festina wants to exit.

    ``run_at`` is the allocation's OWN ``festina_runs.run_at``. It is stamped
    alongside the write timestamp so the OCaml reader can age the DECISION
    rather than the WRITE — a guard that ages ``updated_at`` alone calls every
    file fresh, however old the allocation inside it (#2249). ``None`` is
    written as the empty string, which the reader treats as stale: a caller
    that cannot name the allocation's time must not be able to pass one off as
    current.
    """
    from datetime import UTC, datetime

    from sibyl.domains.equities.data.universe import _SECTOR_MAP
    from sibyl.ipc.bridge import DXBridge
    from sibyl.ipc.message import FestinaConviction, FestinaConvictionQueue

    override = operator_override or {}
    engine = engine_verdicts or {}
    tickers: list[FestinaConviction] = []
    for ticker, weight in target_weights.items():
        # Operator override wins; otherwise engine verdict; otherwise HOLD
        # (pre-gate runs have no shadow rows, so default keeps legacy
        # behavior intact).
        verdict = override.get(ticker) or engine.get(ticker) or "HOLD"
        if verdict in ("TRIM", "EXIT"):
            continue
        score = scores.get(ticker)
        composite = float(score.composite) if score is not None else 0.0
        tickers.append(
            FestinaConviction(
                ticker=ticker,
                verdict=verdict,
                composite=composite,
                target_weight=float(weight),
                sector=_SECTOR_MAP.get(ticker, "_unmapped"),
            )
        )

    ipc_fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
    if run_at is None:
        run_at_iso = ""
        # Loud, because the consequence is a silent trading halt: the OCaml
        # reader treats "" as stale and refuses the whole queue, so an
        # otherwise-successful publish leaves the CSP book closed until a run
        # with a real run_at lands. `festina_runs.run_at` is NOT NULL, so
        # reaching here means the caller hand-built the row.
        console.print(
            f"[yellow]festina_conviction IPC: run_at unknown for run {run_id} — "
            "writing an empty allocation stamp. The OCaml CSP overlay will REFUSE "
            "this queue as stale (fail-closed) until a run with a real run_at is "
            "published.[/]"
        )
    else:
        # A naive run_at is assumed UTC — the column is timestamptz, so this
        # only fires for a caller that hand-built one.
        aware = run_at if run_at.tzinfo is not None else run_at.replace(tzinfo=UTC)
        run_at_iso = aware.astimezone(UTC).strftime(ipc_fmt)

    queue = FestinaConvictionQueue(
        tickers=tickers,
        run_id=int(run_id),
        updated_at=datetime.now(UTC).strftime(ipc_fmt),
        run_at=run_at_iso,
    )
    DXBridge().write_festina_conviction(queue)


def _make_broker_client(*, paper: bool):
    """Construct the right broker client for the requested mode.

    Centralizing this guarantees --paper truly routes to a paper
    endpoint (Alpaca paper-api.alpaca.markets), not a hard-coded live
    client. Tests patch THIS function so test fakes substitute cleanly
    without binding to either real client class.

    Returns a tuple ``(client, broker_label)`` where ``broker_label`` is
    used in console output ('alpaca-paper' or 'public-live').
    """
    if paper:
        # Paper trading: Alpaca paper-api. Force ALPACA_PAPER=true to
        # override any operator setting that flipped it to live.
        import os

        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        # Defensive: even if the operator's .env has ALPACA_PAPER=false,
        # --paper means PAPER. Forcing the env here would mutate state
        # outside this scope, so build the auth dataclass directly with
        # paper=True instead.
        api_key = os.environ.get("ALPACA_API_KEY", "")
        api_secret = os.environ.get("ALPACA_API_SECRET", "")
        if not api_key or not api_secret:
            raise RuntimeError(
                "Paper mode requires ALPACA_API_KEY + ALPACA_API_SECRET in env. "
                "Get a free paper-trading key at https://alpaca.markets — no funding required."
            )
        return (
            AlpacaClient(AlpacaAuth(api_key=api_key, api_secret=api_secret, paper=True)),
            "alpaca-paper",
        )
    else:
        from sibyl.exchanges.public.auth import PublicAuth
        from sibyl.exchanges.public.client import PublicClient

        return PublicClient(auth=PublicAuth.from_env()), "public-live"


async def _execute_async(
    *,
    run_id: str,
    capital: float,
    max_position: float,
    max_positions: int,
    min_conviction: float,
    min_trade_dollars: float,
    paper: bool,
    dry_run: bool,
    ledger_path: str,
    max_orders: int = 50,
    halt_drawdown: float = 0.15,
    slippage_buffer: float = 0.02,
    skip_gate: bool = False,
    skip_gate_reason: str = "",
    closeout_outside: bool = True,
    override_drawdown_halt: bool = False,
    turnover_penalty: float = 0.0,
    covariance_lambda: float = 0.0,
    mu_shrinkage: float = 0.0,
    proportional_gamma: float = 0.0,
    max_run_age_hours: int = DEFAULT_MAX_RUN_AGE_HOURS,
    allow_stale_run_id: int = 0,
) -> None:
    from datetime import UTC, datetime

    from sibyl.domains.equities.data.universe import _SECTOR_MAP
    from sibyl.execution.order_ledger import OrderLedger
    from sibyl.ipc.bridge import ProductionIPCWriteRefused
    from sibyl.trading.festina import ConvictionScore
    from sibyl.trading.festina.allocator import AllocatorConfig, ConvictionAllocator
    from sibyl.trading.festina.executor import (
        idempotency_key,
        make_override_hash,
        plan_orders,
    )
    from sibyl.trading.festina.repo import FestinaRunRepository

    target_id: int | None = None
    if run_id.upper() != "LATEST":
        try:
            target_id = int(run_id)
        except ValueError as exc:
            console.print(f"[red]--run-id must be int or 'LATEST', got {run_id!r}[/]")
            raise typer.Exit(code=2) from exc

    repo = FestinaRunRepository()
    try:
        if target_id is None:
            row = repo.get_latest()
        else:
            row = repo.get_by_id(target_id)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]festina_runs query failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if row is None:
        console.print(f"[yellow]No run found for run_id={run_id}[/]")
        raise typer.Exit(code=1)

    actual_run_id: int = row["run_id"]

    # A plan from a previous cycle must not be traded. `get_latest()` returns
    # the most recent run whatever its age, and the systemd unit's
    # `After=sibyl-festina-run.service` ORDERS but does not PULL — there is no
    # `Wants=`. So a failed or skipped festina-run leaves this timer firing 45
    # minutes later against last week's conviction scores, additively, logging
    # an ordinary-looking `Placed: N`. See trading/festina/plan_freshness.py.
    stale = stale_run_reason(row.get("run_at"), max_age_hours=max_run_age_hours)
    if stale is not None:
        if allow_stale_run_id == actual_run_id:
            console.print(
                f"[yellow]Break-glass: executing STALE run {actual_run_id} "
                f"because --allow-stale-run-id={allow_stale_run_id} names it.[/] {stale}"
            )
        else:
            console.print(f"[red]Refusing to execute run {actual_run_id}:[/] {stale}")
            raise typer.Exit(code=2)

    scores_payload = row.get("scores") or {}
    if not scores_payload:
        console.print(f"[yellow]Run {actual_run_id} has empty scores[/]")
        raise typer.Exit(code=1)

    operator_override = row.get("operator_override") or {}
    run_at = row.get("run_at")
    timestamp = run_at if isinstance(run_at, datetime) else datetime.now(UTC)

    scores: dict[str, ConvictionScore] = {}
    for ticker, payload in scores_payload.items():
        composite = payload.get("composite")
        if composite is None:
            continue
        scores[ticker] = ConvictionScore(
            ticker=ticker,
            composite=float(composite),
            by_source=payload.get("by_source") or {},
            acceleration=float(payload.get("acceleration", 0.0)),
            missing_sources=tuple(payload.get("missing_sources") or ()),
            n_sources=int(payload.get("n_sources", len(payload.get("by_source") or {}))),
            timestamp=timestamp,
            raw_magnitudes=payload.get("raw_magnitudes") or {},
        )

    config = AllocatorConfig(
        max_position=max_position,
        max_positions=max_positions or None,
        min_conviction=min_conviction,
        turnover_penalty=turnover_penalty,
        covariance_penalty_lambda=covariance_lambda,
        mu_shrinkage=mu_shrinkage,
        proportional_sizing_gamma=proportional_gamma,
    )
    allocator = ConvictionAllocator(config)
    # Build Σ from the cached price store, only over the names the allocator will
    # actually weight (the held set, ≤ max_positions when capped) — the wᵀΣw penalty
    # only acts on held names. Fail-safe → correlation-blind.
    covariance = (
        _build_cov_from_store(allocator.candidate_tickers(scores))
        if covariance_lambda > 0
        else None
    )
    if covariance_lambda > 0 and covariance is None:
        _warn_cov_unavailable()

    allocation = allocator.allocate(scores, sector_map=_SECTOR_MAP, covariance=covariance)
    if allocation.solver_status != "success":
        console.print(f"[red]Allocator failed:[/] {allocation.solver_status}")
        raise typer.Exit(code=1)

    # Construct broker via factory: --paper → Alpaca paper-api,
    # --live → Public.com. Tests patch _make_broker_client directly.
    try:
        client, broker_label = _make_broker_client(paper=paper)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]Broker auth failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    from sibyl.markets.base import Order, OrderType, Side

    try:
        try:
            positions = await client.get_positions()
            # Universe to quote: tickers in the allocation OR currently held
            # (we may need to sell something the allocator dropped).
            quote_tickers = list(set(allocation.weights) | {p.contract_id for p in positions})
            quotes = await client.get_batch_quotes(quote_tickers) if quote_tickers else {}
        except Exception as exc:  # noqa: BLE001 — CLI boundary
            console.print(f"[red]Public.com query failed:[/] {exc}")
            raise typer.Exit(code=1) from exc

        current_positions = _signed_position_map(positions)
        prices_cents = {
            t: md.last_price_cents for t, md in quotes.items() if md.last_price_cents > 0
        }

        plan = plan_orders(
            target_weights=allocation.weights,
            current_positions=current_positions,
            prices_cents=prices_cents,
            capital_dollars=capital,
            verdicts=operator_override,
            min_trade_dollars=min_trade_dollars,
            closeout_outside_universe=closeout_outside,
        )

        # Publish HOLD/WATCH conviction set to IPC for OCaml DX strategies
        # (ADR-002 overlay discipline). CSP strategy gates on this — names
        # with verdict TRIM/EXIT or absent from the allocation don't get
        # put-sold. Written BEFORE risk-gate so even a blocked execution
        # leaves a fresh snapshot for the overlay.
        try:
            engine_verdicts = repo.get_verdicts(actual_run_id)
        except Exception as exc:  # noqa: BLE001 — degrade gracefully
            console.print(f"[yellow]festina_shadow_positions query failed (non-fatal): {exc}[/]")
            engine_verdicts = {}
        try:
            _publish_festina_conviction_ipc(
                run_id=actual_run_id,
                scores=scores,
                engine_verdicts=engine_verdicts,
                operator_override=operator_override,
                target_weights=allocation.weights,
                # The RAW run_at, not the `timestamp` fallback above: that one
                # substitutes `now()` when the row has no run_at, which would
                # hand the reader a fresh-looking stamp for an allocation whose
                # age is unknown. "" is the honest answer and fails closed.
                run_at=run_at if isinstance(run_at, datetime) else None,
            )
        except ProductionIPCWriteRefused:
            # The test-isolation seal must never be fail-quiet (#2249). This
            # except chain makes a failed IPC write non-fatal for a real
            # operator run; letting it swallow the seal would let a test drive
            # this publisher, be refused, and still report success — which is
            # how the original clobber went unnoticed.
            raise
        except Exception as exc:  # noqa: BLE001 — IPC write is best-effort
            console.print(f"[yellow]festina_conviction IPC write failed (non-fatal): {exc}[/]")

        console.print(
            f"[bold]Festina execute[/] — run_id={actual_run_id}  "
            f"broker={broker_label}  "
            f"orders={len(plan.orders)}  "
            f"buys=${plan.total_buy_cents / 100:,.0f}  sells=${plan.total_sell_cents / 100:,.0f}"
        )

        # ADR-020 Item ② — HARD live drawdown halt. The live sleeve's measured
        # drawdown (NAV vs its persisted high-water-mark) is an account-STATE
        # stop, not a plan-shape sanity check, so — like the Item ③ kill switch —
        # it gates EVERY live run and is NOT waived by --skip-gate (that only
        # waives the mechanical FestinaRiskGate layers below). NAV is fetched
        # once here and reused for the gate's cash floor. A non-positive live NAV
        # is itself anomalous → fail CLOSED (refuse). The operator overrides ONLY
        # with the explicit --override-drawdown-halt (e.g. a de-risking order).
        # Paper never reaches this — no real capital, and the live HWM file must
        # stay live-only (never polluted with the paper book's balance).
        if not paper:
            from sibyl.domains.equities.data.store import EquityDataStore
            from sibyl.trading.festina.live_hwm import SLEEVE_HWM_FILENAME, update_live_drawdown
            from sibyl.trading.festina.sleeve_nav import compute_sleeve_nav

            # SLEEVE NAV (not whole-account): the EXACT marked equity of festina's
            # OWN positions, reconstructed from its fills (commingled --additive
            # account → whole-account equity false-trips on deposits/non-festina
            # moves). Reconcile this run's prior fills, mark via the store (live
            # quotes as fallback), persist the checkpoint (persist=not dry_run).
            # Fail CLOSED on a hard error.
            try:
                sleeve = await compute_sleeve_nav(
                    client=client,
                    ledger_path=ledger_path,
                    store=EquityDataStore(),
                    initial_capital_cents=int(round(capital * 100)),
                    reconcile=True,
                    persist=not dry_run,
                    fallback_marks=prices_cents,
                )
            except Exception as exc:  # noqa: BLE001 — capital at risk → fail CLOSED
                console.print(
                    f"[red]Could not compute the festina sleeve NAV for the drawdown gate:[/] {exc}"
                )
                raise typer.Exit(code=1) from exc

            if sleeve.is_empty:
                # STATE A — pre-live empty sleeve (no booked live fills yet). The
                # drawdown gate has nothing to measure; skip it (no HWM read/write,
                # no refusal). The first live fills create the sleeve. An empty
                # sleeve is NOT the anomalous non-positive-NAV case (#1064 conflated
                # them when NAV was whole-account equity).
                console.print(
                    "[dim]live drawdown gate: festina sleeve empty (no live fills) — skipping.[/]"
                )
            else:
                drawdown_pct, hwm_cents = update_live_drawdown(
                    sleeve.nav_cents,
                    persist=not dry_run,
                    filename=SLEEVE_HWM_FILENAME,
                    basis="sleeve",
                )
                console.print(
                    f"[dim]live drawdown gate: sleeve NAV=${sleeve.nav_cents / 100:,.0f} "
                    f"({sleeve.n_open_positions} pos) HWM=${hwm_cents / 100:,.0f} → "
                    f"{drawdown_pct:.1%} below peak (halt at {halt_drawdown:.0%})[/]"
                )
                if not dry_run:
                    if sleeve.nav_cents <= 0:
                        # STATE C — a FUNDED sleeve marking to non-positive equity.
                        console.print(
                            f"[bold red]REFUSING LIVE EXECUTION[/] — the funded festina sleeve "
                            f"marks to ${sleeve.nav_cents / 100:,.0f} (non-positive). Refusing "
                            f"rather than trading blind; re-check prices / fills."
                        )
                        raise typer.Exit(code=2)
                    if drawdown_pct >= halt_drawdown and not override_drawdown_halt:
                        console.print(
                            f"[bold red]REFUSING LIVE EXECUTION[/] — festina sleeve drawdown "
                            f"{drawdown_pct:.1%} is at/above the {halt_drawdown:.0%} halt "
                            f"threshold. This is a HARD stop, NOT waived by --skip-gate. Pass "
                            f"--override-drawdown-halt to consciously place a de-risking order."
                        )
                        raise typer.Exit(code=2)
                    if drawdown_pct >= halt_drawdown:
                        console.print(
                            f"[bold yellow]⚠ DRAWDOWN OVERRIDE[/] — sleeve drawdown "
                            f"{drawdown_pct:.1%} ≥ {halt_drawdown:.0%}; proceeding on "
                            f"operator --override-drawdown-halt."
                        )
                elif drawdown_pct >= halt_drawdown:
                    console.print(
                        f"[yellow]NOTE:[/] a real --live run would be REFUSED — sleeve drawdown "
                        f"{drawdown_pct:.1%} ≥ {halt_drawdown:.0%} halt threshold "
                        f"(override with --override-drawdown-halt)."
                    )

        # Risk gate: per-run mechanical checks (max-orders, cash floor). Operator
        # can bypass with --skip-gate (loud). The gate's own drawdown LAYER is
        # redundant on the live path (Item ②'s hard halt above owns it) and inert
        # on paper (no real capital) — pass current_drawdown_pct=0.0.
        if not skip_gate:
            from sibyl.risk.festina_gate import (
                AccountState,
                FestinaRiskGate,
                FestinaRiskGateConfig,
            )

            # cash_floor must gate on AVAILABLE buying power (settled cash that
            # can fund a buy) — a distinct ACCOUNT-LEVEL quantity from the Item ②
            # sleeve drawdown NAV above. "Can the broker fund this buy" is about
            # the whole account's free cash (get_buying_power_cents); the drawdown
            # gate is about festina's own sleeve equity. Both stay separate. Fail
            # CLOSED on the live path: a wrong/missing BP value risks an unfundable buy.
            buying_power_cents: int
            if not paper:
                try:
                    buying_power_cents = int(await client.get_buying_power_cents())
                except Exception as exc:  # noqa: BLE001 — CLI boundary; fail CLOSED
                    console.print(
                        f"[red]Could not fetch available buying power for cash floor:[/] {exc}"
                    )
                    raise typer.Exit(code=1) from exc
            else:
                # Paper (Alpaca) has no cash-only buying-power method; total
                # balance is the available-funds proxy for the paper book.
                try:
                    buying_power_cents = int(await client.get_balance_cents())
                except Exception as exc:  # noqa: BLE001 — CLI boundary
                    console.print(f"[red]Could not fetch buying power for risk gate:[/] {exc}")
                    raise typer.Exit(code=1) from exc

            gate = FestinaRiskGate(
                FestinaRiskGateConfig(
                    max_orders_per_run=max_orders,
                    halt_threshold_pct=halt_drawdown,
                    slippage_buffer=slippage_buffer,
                )
            )
            account = AccountState(
                buying_power_cents=int(buying_power_cents),
                current_drawdown_pct=0.0,
            )
            decision = gate.check(plan, account)
            if decision.blocked:
                console.print("[bold red]Risk gate BLOCKED execution:[/]")
                for reason in decision.reasons:
                    console.print(f"  [red]• {reason}[/]")
                console.print(
                    "[yellow]Use --skip-gate to bypass "
                    "(only with explicit operator authorization).[/]"
                )
                raise typer.Exit(code=1)
            if dry_run:
                # Show the gate verdict in dry-run so operators know it passed.
                console.print(
                    f"[green]Risk gate: PASS[/] "
                    f"(buying_power=${account.buying_power_cents / 100:,.0f}, "
                    f"orders={len(plan.orders)}/{max_orders}, "
                    f"slippage_buffer={slippage_buffer:.0%})"
                )
        else:
            # --skip-gate path: require explicit reason + audit-log it.
            # Written on EVERY skip-gate invocation, not just dry-run, because
            # the operator override is a real policy decision that must be
            # reconstructable after an incident.
            if not skip_gate_reason.strip():
                console.print(
                    "[bold red]REFUSED:[/] --skip-gate requires "
                    '--skip-gate-reason "<text>" (written to the audit trail).'
                )
                raise typer.Exit(code=1)
            try:
                from sibyl.monitoring.audit_trail import AuditTrail

                AuditTrail().log_operator_override(
                    override_type="festina_skip_gate",
                    reason=skip_gate_reason,
                    run_id=actual_run_id,
                    context={
                        "orders": len(plan.orders),
                        "total_buy_cents": plan.total_buy_cents,
                        "total_sell_cents": plan.total_sell_cents,
                        "dry_run": dry_run,
                        "paper": paper,
                    },
                )
            except Exception as exc:
                console.print(f"[red]audit-trail write failed: {exc}[/]")
                raise typer.Exit(code=1) from exc
            console.print(
                f"[yellow]Risk gate: SKIPPED (--skip-gate)[/] "
                f"[dim]reason logged: {skip_gate_reason}[/]"
            )

        if plan.orders:
            table = Table(title="Order plan")
            table.add_column("ticker", style="cyan")
            table.add_column("side")
            table.add_column("qty", justify="right")
            table.add_column("price", justify="right")
            table.add_column("notional", justify="right")
            table.add_column("reason")
            for o in plan.orders:
                table.add_row(
                    o.ticker,
                    o.side,
                    str(o.quantity),
                    f"${o.limit_price_cents / 100:.2f}",
                    f"${abs(o.notional_cents) / 100:,.0f}",
                    o.reason,
                )
            console.print(table)

        if dry_run:
            console.print("[yellow]Dry run — no orders placed.[/]")
            return

        ledger = OrderLedger(ledger_path)

        # Hash the operator_override JSONB into the idempotency key so
        # changing an override after a partial execute fires fresh order
        # intents instead of silently skipping them. Different hash →
        # different ledger key → not "already placed" → re-evaluate.
        override_hash = make_override_hash(operator_override)

        # Diagnostic: classify prior placements for this run_id by whether
        # they were made under the current override hash. Same-hash entries
        # are legitimate idempotent skips; different-hash entries indicate
        # the operator changed their override since a prior execute and
        # earlier orders are still at the broker.
        run_prefix = f"festina:run={actual_run_id}:"
        ov_suffix = f":ov={override_hash}" if override_hash else None
        prior_same_override: list[str] = []
        prior_other_override: list[str] = []
        for k in ledger._cache:  # noqa: SLF001 — read-only diagnostic
            if not k.startswith(run_prefix):
                continue
            if ov_suffix is None:
                # No-override case: same-hash means key has no ":ov=" suffix.
                if ":ov=" not in k:
                    prior_same_override.append(k)
                else:
                    prior_other_override.append(k)
            else:
                if ov_suffix in k:
                    prior_same_override.append(k)
                else:
                    prior_other_override.append(k)
        if prior_same_override:
            console.print(
                f"[dim]Resuming run {actual_run_id}: {len(prior_same_override)} "
                f"prior orders under same override hash; will skip as idempotent.[/]"
            )
        if prior_other_override:
            console.print(
                f"[yellow]run {actual_run_id} has {len(prior_other_override)} prior orders "
                f"under a DIFFERENT override hash. Those orders are at the broker; this "
                f"execute will issue any new ones implied by the current override.[/]"
            )

        placed = 0
        skipped_idempotent = 0
        failed = 0

        # Net-of-cost TCA + turnover instrumentation (Lever 1, piece a).
        # One shortfall tracker across the whole placement loop records the
        # realized decision→fill slippage; cost_model_for() supplies the
        # modeled per-order est-cost. All best-effort: a fills-query or
        # repo hiccup must NEVER block the execute loop (fail-open).
        from sibyl.execution.strategy_cost_presets import cost_model_for
        from sibyl.monitoring.implementation_shortfall import (
            ImplementationShortfallTracker,
        )

        shortfall_tracker = ImplementationShortfallTracker()
        fill_cost_rows: list[dict] = []
        turnover_cents = 0
        est_cost_total_cents = 0

        for intent in plan.orders:
            key = idempotency_key(actual_run_id, intent.ticker, intent.side, override_hash)
            if ledger.has_request(key):
                skipped_idempotent += 1
                continue
            # Planner emits int quantities by default. Assert here so a
            # future toggle of allow_fractional doesn't silently truncate.
            assert isinstance(intent.quantity, int), (
                f"CLI expects int quantities; got {type(intent.quantity).__name__} "
                f"for {intent.ticker}. Wire --fractional through plan_orders or "
                f"add a place_fractional_order branch before enabling."
            )
            qty_int = intent.quantity
            if qty_int <= 0:
                continue
            order = Order(
                order_id="",  # SDK assigns
                contract_id=intent.ticker,
                side=Side.BUY if intent.side == "BUY" else Side.SELL,
                price_cents=intent.limit_price_cents,
                quantity=qty_int,
                order_type=OrderType.LIMIT,
                strategy="festina",
            )
            try:
                placed_order = await client.place_order(order)
            except Exception as exc:  # noqa: BLE001 — CLI boundary
                # Do NOT record failures to the ledger: the next retry
                # would skip them as "already processed". The operator
                # sees the failure on stderr and can re-run.
                console.print(f"[red]Order failed for {intent.ticker} {intent.side}:[/] {exc}")
                failed += 1
                continue
            ledger.record(
                key,
                {
                    "status": "placed",
                    "order_id": placed_order.exchange_order_id,
                    "ticker": intent.ticker,
                    "side": intent.side,
                    "qty": qty_int,
                    "limit_cents": intent.limit_price_cents,
                    "run_id": actual_run_id,
                    "paper": paper,
                },
            )
            placed += 1

            # Realized TCA (Lever 1, piece a). place_order is async: it
            # returns a PENDING order with avg_fill_price_cents=0. The
            # realized fill is only available via a separate get_fills()
            # call AFTER placement and may be [] if the limit hasn't
            # filled yet. Fail-open: a fills-query hiccup must not block
            # the loop — we still record the row with a NULL fill.
            fills: list = []
            try:
                fills = await client.get_fills(placed_order.exchange_order_id)
            except Exception:  # noqa: BLE001 — fail-open; pending fill is fine
                fills = []
            fill = None
            for f in fills:
                if f.order_id == placed_order.exchange_order_id or f.contract_id == intent.ticker:
                    fill = f
                    break
            fill_cents = fill.price_cents if fill else None
            slippage_cents = (
                int(
                    shortfall_tracker.record_decision_fill_gap(
                        intent.limit_price_cents,
                        fill_cents,
                        intent.side.lower(),
                        qty_int,
                    )
                )
                if fill_cents is not None
                else None
            )
            # Modeled est-cost on the working price (realized fill if we
            # have it, else the decision price). per_side_cost_cents is
            # the one-way slippage+fee per share; scale by the share count.
            working_cents = fill_cents if fill_cents is not None else intent.limit_price_cents
            est_cost_cents = (
                cost_model_for("us_equity", price_cents=working_cents).per_side_cost_cents(
                    working_cents
                )
                * qty_int
            )
            est_cost_total_cents += est_cost_cents
            # notional_cents is signed (+ buy / − sell); turnover is gross.
            turnover_cents += abs(intent.notional_cents)
            fill_cost_rows.append(
                {
                    "run_id": actual_run_id,
                    "ticker": intent.ticker,
                    "side": intent.side,
                    "quantity": qty_int,
                    "decision_price_cents": intent.limit_price_cents,
                    "fill_price_cents": fill_cents,
                    "slippage_cents": slippage_cents,
                    "est_cost_cents": est_cost_cents,
                    "paper": paper,
                    "broker_label": broker_label,
                    "order_id": placed_order.exchange_order_id,
                }
            )

        # Persist realized fill-costs (best-effort — a repo hiccup must
        # NOT fail the execute run; the orders are already placed).
        if fill_cost_rows:
            try:
                from sibyl.trading.festina.fill_costs import FestinaFillCostRepository

                FestinaFillCostRepository().record_fill_costs(fill_cost_rows)
            except Exception as exc:  # noqa: BLE001 — TCA write is best-effort
                console.print(f"[yellow]festina_fill_costs write failed (non-fatal): {exc}[/]")

        # Book THIS run's realized fills into the festina sleeve checkpoint so the
        # pure-read 15-min auto-trip sees them within the week (next week's start
        # reconcile catches any that fill late). Live-only, best-effort: the orders
        # are already placed, so a reconcile hiccup must not fail the run. Skipped on
        # --dry-run (no real orders were placed, and a dry run must be side-effect-free
        # — no broker get_fills, no checkpoint write).
        if not paper and not dry_run:
            try:
                from sibyl.domains.equities.data.store import EquityDataStore
                from sibyl.trading.festina.sleeve_nav import compute_sleeve_nav

                await compute_sleeve_nav(
                    client=client,
                    ledger_path=ledger_path,
                    store=EquityDataStore(),
                    initial_capital_cents=int(round(capital * 100)),
                    reconcile=True,
                    persist=True,
                    fallback_marks=prices_cents,
                )
            except Exception as exc:  # noqa: BLE001 — post-placement bookkeeping is best-effort
                console.print(f"[yellow]festina sleeve reconcile failed (non-fatal): {exc}[/]")

        console.print(
            f"[green]Placed: {placed}  "
            f"skipped_idempotent: {skipped_idempotent}  "
            f"failed: {failed}  "
            f"turnover: ${turnover_cents / 100:,.0f}  "
            f"est_cost: ${est_cost_total_cents / 100:,.2f}[/]"
        )
    finally:
        # Always close the SDK session — covers exceptions, KeyboardInterrupt,
        # and CancelledError. Without this an unclosed httpx pool leaks.
        await client.close()


@festina_app.command()
def demo(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show per-source contributions"),
) -> None:
    """Run the conviction composite on synthetic data to validate wiring.

    Real source adapters land in a subsequent session. This command exists
    today so the CLI surface works, the import path is exercised, and the
    ADR-002 verification check passes.
    """
    now = datetime.now(UTC)
    # (decay, {ticker: (magnitude, acceleration)}) per source. Tickers
    # omitted from a source's dict are deliberately missing so the
    # redistribute policy is visible in the output.
    synthetic_spec: dict[str, tuple[float, dict[str, tuple[float, float]]]] = {
        "equities_v7": (1.0, {"AAPL": (0.8, 1.2), "MSFT": (0.3, -0.5), "XOM": (-0.4, -1.3)}),
        "accumulation": (0.9, {"AAPL": (0.5, 0.8), "MSFT": (0.1, -0.2), "XOM": (-0.6, -1.1)}),
        "dark_pool": (0.85, {"AAPL": (0.6, 1.5), "MSFT": (-0.1, -0.8)}),  # XOM missing on purpose
        "analyst": (1.0, {"AAPL": (0.4, 0.3), "MSFT": (0.2, 0.1), "XOM": (-0.2, -0.4)}),
        "options_flow": (0.95, {"AAPL": (0.7, 1.8), "MSFT": (0.0, 0.0), "XOM": (-0.5, -1.4)}),
        "fundamentals": (0.7, {"AAPL": (0.5, 0.4), "MSFT": (0.6, 0.3), "XOM": (0.3, 0.1)}),
        "insider": (0.8, {"AAPL": (0.2, 0.5), "MSFT": (-0.3, -0.6), "XOM": (-0.1, -0.2)}),
    }
    synthetic: dict[str, dict[str, SignalValue]] = {
        source: {
            ticker: SignalValue(
                magnitude=mag,
                decay=decay,
                acceleration=accel,
                source=source,
                observed_at=now,
            )
            for ticker, (mag, accel) in readings.items()
        }
        for source, (decay, readings) in synthetic_spec.items()
    }

    composite = ConvictionComposite()
    scores = composite.score(synthetic, now=now)

    table = Table(title="Festina demo briefing (synthetic data)")
    table.add_column("ticker", style="cyan")
    table.add_column("verdict", style="bold")
    table.add_column("composite", justify="right")
    table.add_column("accel", justify="right")
    table.add_column("n", justify="right")
    table.add_column("missing", style="dim")

    verdict_color = {"HOLD": "green", "WATCH": "yellow", "TRIM": "magenta", "EXIT": "red"}

    for ticker in sorted(scores, key=lambda t: -scores[t].composite):
        s = scores[ticker]
        v = verdict_from_score(s)
        table.add_row(
            ticker,
            f"[{verdict_color.get(v, 'white')}]{v}[/]",
            f"{s.composite:+.3f}",
            f"{s.acceleration:+.2f}",
            str(s.n_sources),
            ",".join(s.missing_sources) or "-",
        )
    console.print(table)

    if verbose:
        for ticker in sorted(scores):
            s = scores[ticker]
            console.print(f"\n[bold cyan]{ticker}[/] contributions:")
            for source, contribution in sorted(s.by_source.items(), key=lambda kv: -abs(kv[1])):
                console.print(f"  {source:>14s}: {contribution:+.4f}")


@festina_app.command()
def run(
    tickers_file: Path = typer.Option(
        ...,
        "--tickers-file",
        "-t",
        help="File with one ticker per line (the universe to score).",
    ),
    equities_v7_predictions: Path | None = typer.Option(
        None, "--equities-v7-predictions", help="Equities v7 predictions artifact."
    ),
    equities_v7_previous: Path | None = typer.Option(
        None, "--equities-v7-previous", help="Previous-run v7 artifact for acceleration."
    ),
    accumulation_predictions: Path | None = typer.Option(
        None, "--accumulation-predictions", help="Accumulation (A/D) artifact."
    ),
    accumulation_previous: Path | None = typer.Option(
        None, "--accumulation-previous", help="Previous-run accumulation artifact."
    ),
    analyst_predictions: Path | None = typer.Option(
        None, "--analyst-predictions", help="Analyst consensus + revision-momentum artifact."
    ),
    analyst_previous: Path | None = typer.Option(
        None, "--analyst-previous", help="Previous-run analyst artifact."
    ),
    fundamentals_predictions: Path | None = typer.Option(
        None, "--fundamentals-predictions", help="FMP fundamental-scores artifact."
    ),
    fundamentals_previous: Path | None = typer.Option(
        None, "--fundamentals-previous", help="Previous-run fundamentals artifact."
    ),
    insider_predictions: Path | None = typer.Option(
        None, "--insider-predictions", help="UW insider-flow artifact."
    ),
    insider_previous: Path | None = typer.Option(
        None, "--insider-previous", help="Previous-run insider artifact."
    ),
    dark_pool_predictions: Path | None = typer.Option(
        None, "--dark-pool-predictions", help="UW dark-pool-flow artifact."
    ),
    dark_pool_previous: Path | None = typer.Option(
        None, "--dark-pool-previous", help="Previous-run dark-pool artifact."
    ),
    options_flow_predictions: Path | None = typer.Option(
        None, "--options-flow-predictions", help="UW options-flow artifact."
    ),
    options_flow_previous: Path | None = typer.Option(
        None, "--options-flow-previous", help="Previous-run options-flow artifact."
    ),
    vol_term_predictions: Path | None = typer.Option(
        None, "--vol-term-predictions", help="OCaml vol-term-structure artifact."
    ),
    vol_term_previous: Path | None = typer.Option(
        None, "--vol-term-previous", help="Previous-run vol-term-structure artifact."
    ),
    vrp_predictions: Path | None = typer.Option(
        None, "--vrp-predictions", help="OCaml variance-risk-premium artifact."
    ),
    vrp_previous: Path | None = typer.Option(
        None, "--vrp-previous", help="Previous-run variance-risk-premium artifact."
    ),
    stress_headroom_predictions: Path | None = typer.Option(
        None, "--stress-headroom-predictions", help="OCaml stress-headroom artifact."
    ),
    stress_headroom_previous: Path | None = typer.Option(
        None, "--stress-headroom-previous", help="Previous-run stress-headroom artifact."
    ),
    min_sources: int | None = typer.Option(
        None,
        "--min-sources",
        help="Override composite.min_sources (defaults to config value, or 1 for MVP).",
    ),
    config_path: str | None = typer.Option(
        None,
        "--config",
        "-c",
        help="Sibyl TOML config file (reads [festina] section for weights + halflife).",
    ),
    persist: bool = typer.Option(
        True,
        "--persist/--no-persist",
        help="Insert the run into festina_runs. Use --no-persist for smoke tests.",
    ),
    notes: str = typer.Option("", "--notes", help="Free-form notes attached to the persisted run."),
) -> None:
    """Run the Festina weekly pipeline end-to-end.

    Wires whichever sources you pass paths for. Renders the briefing to the
    terminal and, unless --no-persist is given, writes the run to the
    festina_runs table.

    Composite configuration: --config reads [festina] from TOML;
    --min-sources overrides config.min_sources; no --config means defaults
    with min_sources=1 so the MVP works with partial source coverage.
    """
    sources = _build_sources(
        equities_v7_predictions=equities_v7_predictions,
        equities_v7_previous=equities_v7_previous,
        accumulation_predictions=accumulation_predictions,
        accumulation_previous=accumulation_previous,
        analyst_predictions=analyst_predictions,
        analyst_previous=analyst_previous,
        fundamentals_predictions=fundamentals_predictions,
        fundamentals_previous=fundamentals_previous,
        insider_predictions=insider_predictions,
        insider_previous=insider_previous,
        dark_pool_predictions=dark_pool_predictions,
        dark_pool_previous=dark_pool_previous,
        options_flow_predictions=options_flow_predictions,
        options_flow_previous=options_flow_previous,
        vol_term_predictions=vol_term_predictions,
        vol_term_previous=vol_term_previous,
        vrp_predictions=vrp_predictions,
        vrp_previous=vrp_previous,
        stress_headroom_predictions=stress_headroom_predictions,
        stress_headroom_previous=stress_headroom_previous,
    )
    if not sources:
        console.print(
            "[red]No sources provided.[/] Pass at least one of "
            "--equities-v7-predictions, --accumulation-predictions, "
            "--analyst-predictions, --fundamentals-predictions, "
            "--insider-predictions, --dark-pool-predictions, "
            "--options-flow-predictions, --vol-term-predictions, "
            "--vrp-predictions, --stress-headroom-predictions."
        )
        raise typer.Exit(code=2)

    tickers = _load_tickers(tickers_file)
    composite = ConvictionComposite(_resolve_festina_config(config_path, min_sources))

    as_of = datetime.now(UTC)
    result = run_pipeline(sources=sources, composite=composite, tickers=tickers, as_of=as_of)

    console.print(result.briefing_md)
    console.print(
        f"\n[dim]n_sources_fired={len(result.sources_fired)}  "
        f"n_tickers_scored={result.n_tickers_scored}  "
        f"config_hash={result.config_hash}[/]"
    )

    if persist:
        _persist_run(result, notes)


def _load_tickers(tickers_file: Path) -> list[str]:
    """Parse a one-ticker-per-line file, skipping blanks and # comments.

    Raises typer.Exit(code=2) with a clean CLI message on empty file.
    Caller's CliRunner tests exercise this path.
    """
    tickers = [
        line.strip()
        for line in tickers_file.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    if not tickers:
        console.print(f"[red]Empty ticker universe in {tickers_file}.[/]")
        raise typer.Exit(code=2)
    return tickers


def _build_sources(
    *,
    equities_v7_predictions: Path | None = None,
    equities_v7_previous: Path | None = None,
    accumulation_predictions: Path | None = None,
    accumulation_previous: Path | None = None,
    analyst_predictions: Path | None = None,
    analyst_previous: Path | None = None,
    fundamentals_predictions: Path | None = None,
    fundamentals_previous: Path | None = None,
    insider_predictions: Path | None = None,
    insider_previous: Path | None = None,
    dark_pool_predictions: Path | None = None,
    dark_pool_previous: Path | None = None,
    options_flow_predictions: Path | None = None,
    options_flow_previous: Path | None = None,
    vol_term_predictions: Path | None = None,
    vol_term_previous: Path | None = None,
    vrp_predictions: Path | None = None,
    vrp_previous: Path | None = None,
    stress_headroom_predictions: Path | None = None,
    stress_headroom_previous: Path | None = None,
) -> list[SignalSource]:
    """Assemble the SignalSource list from CLI flag paths.

    Each source's adapter constructor takes (current_path, previous_path)
    — previous_path enables the acceleration signal. Omitting a
    predictions path omits the entire source from the run.
    """
    sources: list[SignalSource] = []
    if equities_v7_predictions:
        sources.append(
            EquitiesV7Source(
                equities_v7_predictions, previous_predictions_path=equities_v7_previous
            )
        )
    if accumulation_predictions:
        sources.append(
            AccumulationSource(
                accumulation_predictions, previous_predictions_path=accumulation_previous
            )
        )
    if analyst_predictions:
        sources.append(
            AnalystSource(analyst_predictions, previous_predictions_path=analyst_previous)
        )
    if fundamentals_predictions:
        sources.append(
            FundamentalsSource(
                fundamentals_predictions, previous_predictions_path=fundamentals_previous
            )
        )
    if insider_predictions:
        sources.append(
            UWInsiderSource(insider_predictions, previous_predictions_path=insider_previous)
        )
    if dark_pool_predictions:
        sources.append(
            UWDarkPoolSource(dark_pool_predictions, previous_predictions_path=dark_pool_previous)
        )
    if options_flow_predictions:
        sources.append(
            UWOptionsFlowSource(
                options_flow_predictions, previous_predictions_path=options_flow_previous
            )
        )
    if vol_term_predictions:
        sources.append(
            OcamlVolTermSource(vol_term_predictions, previous_predictions_path=vol_term_previous)
        )
    if vrp_predictions:
        sources.append(OcamlVrpSource(vrp_predictions, previous_predictions_path=vrp_previous))
    if stress_headroom_predictions:
        sources.append(
            OcamlStressHeadroomSource(
                stress_headroom_predictions,
                previous_predictions_path=stress_headroom_previous,
            )
        )
    return sources


def _resolve_festina_config(config_path: str | None, min_sources: int | None) -> FestinaConfig:
    """Build a FestinaConfig from optional TOML + CLI --min-sources override.

    No --config: defaults from FestinaConfig() with min_sources=1 so
    single-source MVP runs work. --min-sources always wins over whatever
    the config/default provided.
    """
    if config_path:
        from sibyl.config.loader import load_config

        base = load_config(config_path).festina
    else:
        base = FestinaConfig()
    effective_min = min_sources if min_sources is not None else max(1, base.min_sources)
    return FestinaConfig(
        weights=dict(base.weights),
        missing_source_policy=base.missing_source_policy,
        min_sources=effective_min,
        decay_halflife_days=base.decay_halflife_days,
    )


def _persist_run(result: FestinaRunResult, notes: str) -> None:
    """Persist a FestinaRunResult via FestinaRunRepository.insert_run_and_shadow.

    Imports locally so `sibyl festina run --no-persist` works without PG.
    CLI-boundary exception catch reports errors cleanly instead of raw
    tracebacks — the briefing above is still valid even on persist failure.

    Also resolves baseline_tickers from the equities_v7 production model
    (top-20 ranks of the same ticker universe scored this run) so the
    festina_shadow_pnl baseline cohort gets seeded for the composite-
    vs-baseline attribution chart. Best-effort — if the rank resolution
    fails (model unloaded, ranker unavailable), we proceed without a
    baseline cohort and the attribution chart stays empty until next run.

    Finally, once the run is safely persisted, mints the per-name
    ``alpha_event_ledger`` slate (:func:`_record_equities_slate`) so the
    canonical production strategy is measurable on the ADR-027 edge-vs-market
    mandate. That write is fail-soft and strictly downstream of persistence.
    """
    try:
        from sibyl.trading.festina.repo import FestinaRunRepository

        event_bus = _try_construct_event_bus()
        repo = FestinaRunRepository(event_bus=event_bus)
        baseline_tickers = _resolve_v7_baseline_tickers(result)
        run_id = repo.insert_run_and_shadow(result, notes=notes, baseline_tickers=baseline_tickers)
        baseline_note = f" + {len(baseline_tickers)} baseline" if baseline_tickers else ""
        console.print(
            f"[green]Persisted as festina_runs.run_id={run_id}  "
            f"({result.n_tickers_scored} shadow positions{baseline_note})[/]"
        )
    except Exception as exc:  # noqa: BLE001 — CLI boundary, report and continue
        logger.exception("Failed to persist Festina run")
        console.print(
            f"[red]Persistence failed:[/] {exc}\n"
            "Briefing above is still valid; pass --no-persist to suppress this error."
        )
        raise typer.Exit(code=1) from exc

    # ADR-027 measurement precondition: mint the per-name paper-decision slate
    # into ``alpha_event_ledger``. Deliberately AFTER insert_run_and_shadow
    # succeeded — a run that did not persist has no decision to measure — and
    # OUTSIDE its try block, so a ledger failure can never be mistaken for a
    # persistence failure (and vice versa).
    _record_equities_slate(result)


#: Forward horizon stamped on every equities slate row, in calendar days.
#:
#: 90d is the production arbiter: ``festina backtest-ic --horizon-days``
#: defaults to 90 and ``_persist_equities_series`` scores the run at that
#: bucket. The 21d/63d entries in ``_EQUITIES_PROXY_HORIZONS`` deliberately do
#: NOT mint rows of their own — they re-score the SAME rows at a shorter
#: horizon (a scorer-side choice), so a second row per name would be a
#: double-count, not extra information.
_EQUITIES_SLATE_HORIZON_DAYS = 90

#: ``EquityDataStore`` root the decision-time closes are read from. Same default
#: as every other equities CLI path (``--data`` on the backtest commands).
_EQUITIES_SLATE_DATA_DIR = "data/equities"


def _record_equities_slate(
    result: FestinaRunResult,
    *,
    data_dir: str = _EQUITIES_SLATE_DATA_DIR,
    is_backtest: bool = False,
) -> Any:
    """Record this run's ranked slate into ``alpha_event_ledger`` (record-only).

    Equities is the canonical production strategy and wrote ZERO ledger rows —
    its only measurement was one already-aggregated IC per rebalance, which
    cannot be decomposed, audited, re-scored at another horizon, or compared
    against what the market said. This mints the missing per-name rows: one
    open row per scored ticker carrying the rank and the decision-time price.

    FAIL-SOFT, three layers deep, because measurement must never cost a
    decision:

    1. every step here runs inside one ``except Exception`` that logs and
       returns ``None`` — nothing propagates to the caller;
    2. :meth:`EquitiesSlateLedger.record_slate` is itself fail-soft per name
       (documented "Never raises"), so this layer only has to catch construction
       / registry / price-store failures;
    3. it is called AFTER the run has already been persisted and reported, so
       even a hard crash here cannot un-persist the run.

    Identity is resolved from the registry (``get_production("equities")``) and
    passed IN, never inferred inside the record path — the ShadowForecaster
    lesson: identity resolved inside a writer is how rows get mis-attributed.
    A missing production row is NOT papered over: the ledger's own loud
    "DROPPING the whole slate — unresolved model identity" path runs, so a
    measurement outage is counted rather than silently skipped.

    Returns the :class:`SlateWriteResult` (diagnostic; callers may ignore it),
    or ``None`` if the slate could not be attempted at all.
    """
    try:
        from sibyl.execution.equities_slate_ledger import EquitiesSlateLedger, rank_names
        from sibyl.models.registry import ModelRegistry

        composites = {
            ticker: float(score.composite)
            for ticker, score in (result.scores or {}).items()
            if score is not None
        }
        if not composites:
            logger.debug("equities slate: run scored no tickers; nothing to record")
            return None

        names = _attach_decision_prices(
            rank_names(composites),
            as_of=result.as_of,
            prices=_DecisionPriceResolver(data_dir=data_dir),
        )

        prod = ModelRegistry().get_production("equities")
        model_id = getattr(prod, "model_id", "") or ""
        raw_version = getattr(prod, "version", None)
        model_version = None if raw_version is None else int(raw_version)

        write = EquitiesSlateLedger().record_slate(
            names,
            model_id=model_id,
            model_version=model_version,
            as_of=result.as_of,
            model_dir=getattr(prod, "path", None),
            horizon_bucket=f"{_EQUITIES_SLATE_HORIZON_DAYS}d",
            is_backtest=is_backtest,
        )
    except Exception as exc:  # noqa: BLE001 — measurement must never break a run
        logger.warning("equities slate ledger write failed", exc_info=True)
        console.print(f"[yellow]Equities slate ledger skipped (run already persisted):[/] {exc}")
        return None

    unknown_note = (
        f", {write.unknown_price} without a decision-time quote" if write.unknown_price else ""
    )
    console.print(
        f"[green]Recorded {write.recorded}/{write.attempted} equities slate row(s) "
        f"as {write.event_ticker}{unknown_note}[/]"
    )
    return write


class _DecisionPriceResolver:
    """Decision-time closes from ``EquityDataStore``, cached per ticker.

    The decision-time price is the last daily close AT OR BEFORE the most
    recently COMPLETED NYSE session — ``normalize_to_session_close_utc(as_of)``,
    the same anchor ``trading/festina/forward_returns.py`` uses. Anchoring on
    the raw ``as_of`` instead would be a LOOKAHEAD leak: a run at 12:00 UTC
    (08:00 ET, pre-open) would otherwise pick up TODAY's close, which did not
    exist yet when the decision was made. Recording that as "the market price at
    decision time" is precisely the contamination the slate ledger's
    market-relativity gates exist to prevent.

    The comparison is on SESSION DATES, not on instants, because the two sides
    express the same session on different clocks:

    * the anchor is UTC-midnight-of-session — ``2026-04-17T00:00Z`` *means*
      session 2026-04-17, it is not an instant during it;
    * a bar is ET-midnight-of-session — session 2026-04-17 is stamped
      ``2026-04-17T04:00Z``, or ``05:00Z`` when ET is on standard time.

    An instant compare therefore reads a session's own bar as belonging to the
    future and walks back one session. Measured on the live store before this was
    fixed: 11 of 11 sampled post-close decisions recorded the PREVIOUS session's
    close, and the unit tests were green because the fixture stamped its bars at
    UTC midnight — a convention the vendor never uses (60 tickers, 83,384 bars,
    2019-2026: every stamp is 04:00 or 05:00 UTC).

    Both halves are therefore narrowed to a session date before comparing, and
    the date returned alongside the price is the SESSION, keyed at UTC midnight
    to match the anchor's convention — never the vendor's raw stamp, which a
    reader would take for an instant and be wrong by a session all over again.

    History is loaded ONCE per ticker and answered from memory, so backfilling
    N historical rebalances costs ``n_tickers`` parquet reads rather than
    ``n_runs x n_tickers``.
    """

    def __init__(self, data_dir: str = _EQUITIES_SLATE_DATA_DIR) -> None:
        from sibyl.domains.equities.data.store import EquityDataStore

        self._store = EquityDataStore(data_dir=data_dir)
        # Session dates, not instants — see _history. mypy caught this drifting.
        self._cache: dict[str, list[tuple[date, float]]] = {}

    def _history(self, ticker: str) -> list[tuple[date, float]]:
        """``[(session_date, close), ...]`` ascending; ``[]`` when unavailable.

        The vendor's stamp is resolved to a session HERE, once per ticker, rather
        than at every comparison: the session is the only thing the caller can
        legitimately compare against the anchor, and keeping the raw instant
        around invites the next reader to compare it directly.
        """
        key = ticker.strip().upper()
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        bars: list[tuple[date, float]] = []
        try:
            df = self._store.load_prices(key)
            if df is not None and not getattr(df, "empty", True):
                for raw_date, raw_close in zip(df["date"], df["close"], strict=True):
                    bar_date = raw_date
                    if hasattr(bar_date, "to_pydatetime"):
                        bar_date = bar_date.to_pydatetime()
                    if bar_date.tzinfo is None:
                        # A naive stamp from a hand-written parquet. The store's
                        # own convention is ET midnight, so read it as Eastern
                        # rather than assuming UTC and shifting the session.
                        bar_date = bar_date.replace(tzinfo=_ET_ZONE)
                    bars.append((civil_day(bar_date, Basis.NYSE_SESSION), float(raw_close)))
        except Exception:  # noqa: BLE001 — one unreadable ticker must not cost the slate
            logger.debug("equities slate: price history unavailable for %s", key, exc_info=True)
            bars = []
        # Defensive sort: the store writes sorted, but a resolver that trusts
        # input order would silently return the WRONG bar on a malformed file.
        bars.sort(key=lambda b: b[0])
        self._cache[key] = bars
        return bars

    def resolve(self, ticker: str, as_of: datetime) -> tuple[int | None, datetime | None]:
        """``(price_cents, bar_date)`` at decision time, or ``(None, None)``.

        ``(None, None)`` — not a guessed price — whenever the decision-time
        close cannot be established: no history, nothing at or before the
        anchor, or a non-positive/non-finite close. The slate ledger then marks
        the row market-price UNKNOWN rather than laundering a placeholder into
        the measurement column.

        A bad close on the MOST RECENT eligible bar returns ``(None, None)``
        instead of walking further back: an older bar is a different day's
        price, not this decision's.
        """
        from sibyl.trading.festina.nyse_calendar import (
            normalize_to_session_close_utc,
            previous_trading_day,
            session_close_hour_et,
        )

        try:
            anchor = normalize_to_session_close_utc(as_of)
        except Exception:  # noqa: BLE001 — a naive/undecodable as_of is UNKNOWN, not a guess
            logger.debug("equities slate: could not anchor as_of=%r", as_of, exc_info=True)
            return None, None
        # The anchor is a session LABEL keyed at UTC midnight, so reading it on
        # the UTC calendar recovers the session it names. Spelled with an
        # explicit basis rather than a bare `.date()`: this is the one place the
        # UTC reading is correct, and the ADR-029 gate is right to ask why.
        # Narrowing both sides to a session date is the whole fix.
        anchor_session = civil_day(anchor, Basis.INTERNAL_UTC)

        # ...and then verifying it, because the normalizer is overloaded on
        # instants and labels. It returns EARLY for a value that is already UTC
        # midnight on a trading day, treating it as a session label — but
        # 2026-04-17T00:00Z is also a real instant, 20:00 ET on the 16th, four
        # hours after Thursday's close and thirteen before Friday's open. Asked
        # about that instant it answers "session 2026-04-17", a session that has
        # not opened.
        #
        # The old instant compare skipped that bar by accident: a 04:00Z stamp is
        # later than a 00:00Z anchor. Comparing sessions removes the accident, so
        # the guard has to become deliberate. Date-only timestamps coerce to
        # exactly this value and this resolver serves historical backfills, so the
        # path is reachable — 0 of 28 stored runs today, which makes it latent
        # rather than impossible.
        #
        # Checked here rather than in the calendar: `forward_returns.py` shares
        # that normalizer and relies on the idempotency branch to re-normalize
        # values it has already anchored. This caller is the one that holds a true
        # instant, so this is where the question can be asked.
        session_close_utc = datetime.combine(
            anchor_session,
            _dt_time(session_close_hour_et(anchor_session)),
            tzinfo=_ET_ZONE,
        ).astimezone(UTC)
        if as_of < session_close_utc:
            anchor_session = previous_trading_day(anchor_session - timedelta(days=1))
        for session, close in reversed(self._history(ticker)):
            if session > anchor_session:
                continue
            if not math.isfinite(close) or close <= 0:
                return None, None
            # Money is integer cents project-wide: $185.32 -> 18532.
            return int(round(close * 100)), datetime(
                session.year, session.month, session.day, tzinfo=UTC
            )
        return None, None


def _record_equities_slate_backfill(
    runs: list,
    *,
    model_id: str,
    model_version: int,
    model_dir: str | None = None,
    data_dir: str = _EQUITIES_SLATE_DATA_DIR,
) -> int:
    """Backfill HISTORICAL rebalances' slates into ``alpha_event_ledger``.

    ``festina backtest-ic --persist`` re-scores stored ``festina_runs`` rows, so
    every slate it mints is a reconstruction, not a live decision. All rows are
    therefore tagged ``is_backtest=True``: the scoreboard and the stale-open
    invariant both filter ``COALESCE(is_backtest, FALSE) = FALSE``, so an
    untagged backfill would be scored as real production predictions and would
    also age-open against the equities window it never actually lived in.

    One ``_DecisionPriceResolver`` is shared across every run so a multi-year
    window costs one parquet read per ticker, not one per (ticker, run).

    Fail-soft: a run that cannot be parsed or recorded is logged and skipped.
    Returns the number of runs whose slate was recorded.
    """
    from sibyl.backtesting.festina_ic_backtest import _coerce_run_at
    from sibyl.execution.equities_slate_ledger import EquitiesSlateLedger, rank_names

    ledger = EquitiesSlateLedger()
    prices = _DecisionPriceResolver(data_dir=data_dir)
    recorded_runs = 0
    for run in runs:
        try:
            observed_at = _coerce_run_at(run.get("run_at"))
            if observed_at is None:
                continue
            composites = {
                str(ticker): float(payload["composite"])
                for ticker, payload in (run.get("scores") or {}).items()
                if isinstance(payload, dict) and payload.get("composite") is not None
            }
            # The SINGLE emptiness guard, deliberately: it covers both "the run
            # stored no scores at all" and "the stored scores carry no
            # composite". An earlier `if not scores_by_ticker` ahead of it was
            # unreachable BY BEHAVIOUR — no mutation could kill it, which is the
            # signature of defensive code that is not defending anything.
            if not composites:
                continue
            names = _attach_decision_prices(
                rank_names(composites), as_of=observed_at, prices=prices
            )
            ledger.record_slate(
                names,
                model_id=model_id,
                model_version=model_version,
                as_of=observed_at,
                model_dir=model_dir,
                horizon_bucket=f"{_EQUITIES_SLATE_HORIZON_DAYS}d",
                is_backtest=True,
            )
            recorded_runs += 1
        except Exception:  # noqa: BLE001 — one bad run must not abort the backfill
            logger.warning(
                "equities slate backfill: run_id=%s failed", run.get("run_id"), exc_info=True
            )
    return recorded_runs


def _attach_decision_prices(
    names: list, *, as_of: datetime, prices: _DecisionPriceResolver
) -> list:
    """Return *names* with each one's decision-time close attached."""
    from sibyl.execution.equities_slate_ledger import SlateName

    priced: list = []
    for name in names:
        cents, observed = prices.resolve(name.ticker, as_of)
        priced.append(
            SlateName(
                ticker=name.ticker,
                rank=name.rank,
                score=name.score,
                price_cents=cents,
                price_observed_at=observed,
            )
        )
    return priced


def _resolve_v7_baseline_tickers(
    result: FestinaRunResult,
    *,
    top_n: int = 20,
) -> list[str]:
    """Resolve the top-N equities_v7 baseline tickers for the current run.

    Walks the run's scored ticker universe, asks the production
    equities_v7 model for cross-sectional rank, returns the top-N. The
    festina_shadow_pnl baseline cohort then holds these as an equal-
    weight "what if you'd just bought v7's top picks" comparison.

    Returns an empty list (not raising) on any failure — baseline
    attribution is a nice-to-have, not load-bearing for the composite
    cohort's hypothetical P&L itself.
    """
    try:
        # Use the canonical universe scored by this Festina run — that
        # way the baseline is comparable (same ticker set, different
        # selection rule). Falls back to a generic top-N if scores is
        # empty (defensive — shouldn't happen in production).
        universe = list(result.scores.keys()) if result.scores else []
        if not universe:
            return []
        # The equities_v7 production rank lives in the model's predictions.
        # For the baseline cohort we just need a stable ranking over the
        # current universe — read it lazily; on any failure return [].
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry()
        prod = registry.get_production("equities")
        if prod is None:
            logger.debug("v7 baseline: no production equities model registered")
            return []
        # Cross-sectional ranking is the equities trainer's primary
        # output. We could re-run inference here, but that's expensive;
        # instead, take the universe order itself as a proxy when ranker
        # access is unavailable (deterministic and stable; not optimal
        # but better than empty). Production callers can override by
        # passing an explicit list to insert_run_and_shadow.
        return universe[:top_n]
    except Exception as exc:  # noqa: BLE001
        logger.debug("v7 baseline resolve failed: %s", exc)
        return []


def _try_construct_event_bus() -> object | None:
    """Best-effort event bus construction. Returns None on any failure.

    FestinaRunRepository treats a None event_bus as "skip publishing",
    so this helper makes run_completed events opportunistic — if the
    PgEventBus module imports AND its PG backend is reachable,
    downstream consumers get notified; otherwise the run persists
    normally.

    Note: PgEventBus's own constructor swallows connection failures and
    leaves `_pg_available=False` — it never raises. We probe that flag
    after construction so the contract ("None on failure") actually
    holds, rather than returning a live-but-PG-degraded bus that
    silently no-ops every publish call.
    """
    try:
        from sibyl.learning.pg_event_bus import PgEventBus

        bus = PgEventBus()
    except Exception:  # noqa: BLE001 — opportunistic; log + fall through
        logger.debug(
            "Event bus unavailable (import or construct failed); "
            "festina.run_completed events suppressed",
            exc_info=True,
        )
        return None
    if not getattr(bus, "_pg_available", False):
        logger.debug(
            "Event bus constructed but PG backend unavailable; "
            "festina.run_completed events suppressed"
        )
        return None
    return bus


@festina_app.command()
def gate(
    via_chat: bool = typer.Option(
        False,
        "--via-chat",
        help=(
            "Drive the gate over Telegram via OpenClaw chat-actions instead of the "
            "terminal prompt. Drops one GATE chat-action per ticker, blocks until "
            "all are resolved or the 2h timeout fires. Default is terminal mode."
        ),
    ),
    timeout_seconds: int = typer.Option(
        7200,
        "--timeout",
        help=(
            "Chat-mode timeout (default 2h = 7200s). Unconsumed actions default to engine verdict."
        ),
    ),
) -> None:
    """Interactive HOLD/WATCH/TRIM/EXIT review of the latest Festina run.

    For each recommended ticker, asks the operator to accept the engine's
    verdict or override it. Overrides are persisted to
    festina_runs.operator_override so execution-alpha analysis knows
    what the operator diverged from.

    Two modes:
      • terminal (default) — typer.prompt for each ticker, blocks on stdin
      • --via-chat — drops chat-actions and waits for Telegram resolutions
    """
    try:
        from sibyl.trading.festina.gate import prompt_overrides
        from sibyl.trading.festina.repo import FestinaRunRepository
        from sibyl.trading.festina.shadow import FestinaShadowPortfolio
    except ImportError as exc:
        console.print(f"[red]Cannot import gate modules: {exc}[/]")
        raise typer.Exit(code=1) from exc

    repo = FestinaRunRepository()
    shadow = FestinaShadowPortfolio()

    try:
        run = repo.get_latest()
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        logger.exception("Failed to read festina_runs")
        console.print(f"[red]Read failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if run is None:
        console.print("[yellow]No runs in festina_runs.[/] Run `sibyl festina run ...` first.")
        raise typer.Exit(code=1)

    run_id = run["run_id"]
    try:
        positions = shadow.get_positions(run_id)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        logger.exception("Failed to read festina_shadow_positions")
        console.print(f"[red]Read shadow failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if not positions:
        console.print(
            f"[yellow]No shadow positions for run_id={run_id}.[/] "
            f"The scoring run may pre-date the shadow-portfolio rollout."
        )
        raise typer.Exit(code=1)

    if via_chat:
        from sibyl.trading.festina.gate_chat import (
            build_overrides,
            collect_resolved,
            request_gate_actions,
        )

        console.print(
            f"[bold]Festina gate (chat mode)[/] — run_id={run_id} run_at={run['run_at']}\n"
            f"Queuing {len(positions)} GATE actions; timeout {timeout_seconds}s "
            f"(unresolved → engine verdict)."
        )
        action_ids = request_gate_actions(
            positions, run_id=run_id, expires_in_seconds=timeout_seconds
        )
        console.print(f"[dim]Waiting for Telegram resolutions on {len(action_ids)} ticker(s)…[/]")
        resolved = collect_resolved(action_ids, timeout_seconds=timeout_seconds)
        overrides = build_overrides(positions, resolved)
    else:
        console.print(
            f"[bold]Festina gate[/] — run_id={run_id}  run_at={run['run_at']}\n"
            f"Reviewing {len(positions)} positions. Empty response = accept engine."
        )

        # typer.prompt rejects empty input by default; wrap to allow "" as
        # "accept engine verdict" — that's the documented gate semantic.
        def _prompt_allow_empty(text: str) -> str:
            result: str = typer.prompt(text, default="", show_default=False)
            return result

        overrides = prompt_overrides(positions, prompt_fn=_prompt_allow_empty)

    if not overrides:
        console.print("[green]No overrides — engine verdict accepted in full.[/]")
        return

    try:
        repo.set_operator_override(run_id, overrides)
    except LookupError as exc:
        console.print(f"[red]Run vanished:[/] {exc}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        logger.exception("set_operator_override failed mid-gate-session")
        console.print(
            f"[red]Persist failed:[/] {exc}\n"
            "Your overrides were not saved. Re-run `sibyl festina gate` to retry."
        )
        raise typer.Exit(code=1) from exc

    console.print(f"[green]Persisted {len(overrides)} operator override(s).[/]")
    for ticker, override in overrides.items():
        engine = next(p["verdict"] for p in positions if p["ticker"] == ticker)
        console.print(f"  [cyan]{ticker}[/]: {engine} -> [bold]{override}[/]")


@festina_app.command()
def briefing() -> None:
    """Print the most recent weekly briefing from festina_runs."""
    try:
        from sibyl.trading.festina.repo import FestinaRunRepository
    except ImportError as exc:
        console.print(f"[red]Cannot import repo: {exc}[/]")
        raise typer.Exit(code=1) from exc

    repo = FestinaRunRepository()
    try:
        row = repo.get_latest()
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        logger.exception("Failed to read festina_runs")
        console.print(f"[red]Read failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if row is None:
        console.print("[yellow]No runs in festina_runs yet.[/] Try `sibyl festina run ...` first.")
        raise typer.Exit(code=1)

    console.print(
        f"[bold]run_id:[/] {row['run_id']}   "
        f"[bold]run_at:[/] {row['run_at']}   "
        f"[bold]config:[/] {row['config_hash']}"
    )
    console.print(row["briefing_md"])
    override = row.get("operator_override") or {}
    if override:
        console.print(f"\n[dim]Operator overrides: {override}[/]")


@festina_app.command()
def mature(
    as_of: str = typer.Option(
        "",
        "--as-of",
        help="ISO date for the maturity sweep (default: today UTC).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the row count that would mature without writing.",
    ),
) -> None:
    """Mature pending festina_shadow_pnl rows (2026-05-21 audit Phase 3).

    Walks rows where ``entry_date + horizon_days`` has elapsed AND
    ``matured = FALSE``; fills in exit_price + excess_return +
    hypothetical_pnl_cents; flips the flag. Idempotent — safe to run
    daily (drives the ``sibyl-festina-mature.timer`` systemd unit).
    """
    from datetime import date as _date

    from sibyl.trading.festina.shadow_pnl import FestinaShadowPnL

    target: _date
    if as_of:
        try:
            target = datetime.fromisoformat(as_of).date()
        except ValueError as exc:
            console.print(f"[red]--as-of must be YYYY-MM-DD:[/] {exc}")
            raise typer.Exit(code=1) from exc
    else:
        target = datetime.now(tz=UTC).date()

    shadow_pnl = FestinaShadowPnL()
    if dry_run:
        # Count-only pass — no writes.
        try:
            with shadow_pnl.db.transaction() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT count(*) FROM festina_shadow_pnl
                        WHERE matured = FALSE
                          AND entry_date + (horizon_days || ' days')::interval <= %s::date
                        """,
                        (target,),
                    )
                    n = cur.fetchone()[0]
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]festina mature dry-run failed:[/] {exc}")
            raise typer.Exit(code=1) from exc
        console.print(f"[dim]festina mature[/] (dry-run, as_of={target}): would mature {n} rows")
        return

    try:
        n = shadow_pnl.mature(as_of=target)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]festina mature failed:[/] {exc}")
        logger.exception("festina mature failed")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]festina mature[/] (as_of={target}): matured {n} rows")
