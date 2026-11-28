"""Training commands: train, calibrate, and all domain-specific training helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def _season_gate(domain: str, what: str) -> None:
    """The seasonality gate (:mod:`sibyl.autopilot.season_gate`) at a training or
    registration boundary. A sports domain with nothing settled in the last 14 days and
    nothing scheduled in the next 7 exits ``EXIT_OUT_OF_SEASON`` (75: an expected skip,
    which the scheduled units declare as success); a schedule that cannot be read exits 1
    (a fault: fail closed, and loud). A domain with no season passes."""
    from sibyl.autopilot.season_gate import EXIT_OUT_OF_SEASON, OutOfSeason, guard_in_season

    try:
        guard_in_season(domain)
    except OutOfSeason as exc:
        console.print(f"Refusing to {what} {domain}: {exc}", style="red", markup=False)
        code = 1 if exc.decision.error is not None else EXIT_OUT_OF_SEASON
        raise typer.Exit(code) from exc


def _auto_register_model(output_dir: str, domain: str, metrics: dict) -> None:
    """Register a newly trained model in the registry as experimental, under ``domain``.

    ``domain`` is the caller's, and it is the row's: the caller ran that trainer. The
    scanner can only infer one from the artifact, and before 2026-11-28 it filed every
    model whose metadata named none and whose dir began with no domain under nfl (27 of
    50 ``sibyl_autopilot_*`` rows on gmk were mlb or nhl). Out of season a sports model
    is not registered at all (:func:`_season_gate`, before anything is scanned).
    """
    _season_gate(domain, "register a model for")
    try:
        from sibyl.models.registry import ModelRegistry, _scan_model_dir

        registry_path = Path(output_dir).parent / "registry.json"
        registry = ModelRegistry(path=registry_path)  # honors SIBYL_REGISTRY_BACKEND
        # Scan ONLY the freshly-trained model's dir, not the whole tree: under
        # the pg backend a full scan_models_dir() would upsert this model first,
        # making the "already registered?" check below see it and skip the
        # experimental default (ADR-011 Phase 1). One dir → no such race.
        entry = _scan_model_dir(Path(output_dir))
        if entry is not None:
            if entry.domain != domain:
                console.print(
                    f"registry: {entry.model_id} scanned as domain {entry.domain!r}; "
                    f"registering it under {domain!r}, the domain its trainer ran for",
                    style="yellow",
                    markup=False,
                )
                entry.domain = domain
            existing = registry.get(entry.model_id)
            if existing is None:
                entry.status = "experimental"
            else:
                # Preserve operator/flywheel-set status on re-register.
                entry.status = existing.status
                entry.description = existing.description or entry.description
                entry.parent_version = existing.parent_version or entry.parent_version
            registry.register(entry)
            console.print(
                f"\n[dim]Registered [cyan]{entry.model_id}[/] ({entry.status}) "
                f"via {registry._backend} backend[/]",
            )
    except Exception as e:
        # Registry failure should never block training
        console.print(f"[dim]Registry update skipped: {e}[/]")


# -- Bayesian R/Stan training dispatch ----------------------------------------

# Per-domain R script resolution and CLI arg conventions
_BAYESIAN_SCRIPTS: dict[str, dict[str, Any]] = {
    "nfl": {
        "script": "train_nfl.R",
        "arg_style": "positional",  # Rscript train_nfl.R <output_dir>
        "has_test": False,
    },
    "crypto": {
        "script": "train_crypto.R",
        "arg_style": "positional",  # Rscript train_crypto.R <output_dir> [--test]
        "has_test": True,
    },
    "mlb": {
        "script": "train_mlb.R",
        "arg_style": "named",  # --output <dir> [--test]
        "has_test": True,
    },
    "nhl": {
        "script": "train_nhl.R",
        "arg_style": "named",
        "has_test": True,
    },
    "weather": {
        "script": "train_weather.R",
        "arg_style": "weather",  # --data <csv> --output <dir>
        "has_test": False,
    },
    "equities": {
        "script": "train_equities_bayesian.R",
        "arg_style": "named",
        "has_test": True,
    },
    "economics": {
        "script": "train_economics_v3.R",
        "arg_style": "named",
        "has_test": True,
    },
}

_BAYESIAN_DEFAULT_OUTPUTS: dict[str, str] = {
    "nfl": "models/nfl_bayesian_v1/bayesian",
    "crypto": "models/crypto_bayesian_v1/bayesian",
    "mlb": "models/mlb_bayesian_v1/bayesian",
    "nhl": "models/nhl_bayesian_v1/bayesian",
    "weather": "models/weather_bayesian_v1/bayesian",
    "equities": "models/equities_bayesian_v1/bayesian",
    "economics": "models/economics_bayesian_v3/bayesian",
}


def _bayesian_metrics_from_posterior(posterior: dict) -> dict[str, Any]:
    """Extract convergence + comparison diagnostics from a posterior.json dict.

    Centralizes the rhat/ess naming-convention fallback (cmdstanr exports
    ``rhat_max``/``ess_bulk_min``; legacy brms wrappers use ``max_rhat``/
    ``min_ess_bulk``) and surfaces the LOO-ELPD that ``export_posterior_*.R``
    computes via ``loo::loo`` but that the CLI previously discarded. Pure, so it
    is unit-tested independently of the R subprocess.
    """
    diagnostics = posterior.get("diagnostics", {})
    max_rhat = diagnostics.get("rhat_max", diagnostics.get("max_rhat", float("inf")))
    min_ess = diagnostics.get("ess_bulk_min", diagnostics.get("min_ess_bulk", 0))
    metrics: dict[str, Any] = {
        "max_rhat": max_rhat,
        "min_ess": min_ess,
        "n_draws": posterior.get("n_draws", 0),
        "n_features": len(posterior.get("feature_names", [])),
        "converged": max_rhat <= 1.01,
    }
    # LOO model-comparison metrics — only present when the R export ran loo::loo.
    for key in ("loo_elpd", "loo_p_eff"):
        value = diagnostics.get(key)
        if value is not None:
            metrics[key] = value
    return metrics


def _train_bayesian(
    domain: str,
    output_dir: str | None = None,
    test_mode: bool = False,
) -> None:
    """Train a Bayesian expert via R/Stan subprocess."""
    import subprocess

    spec = _BAYESIAN_SCRIPTS.get(domain)
    if spec is None:
        console.print(f"[red]No Bayesian training script for domain '{domain}'[/]")
        raise typer.Exit(1)

    # Resolve script path
    script_dir = Path(__file__).resolve().parent.parent / "domains" / domain / "bayesian"
    script_path = script_dir / spec["script"]
    if not script_path.exists():
        console.print(f"[red]R script not found: {script_path}[/]")
        raise typer.Exit(1)

    # Resolve output directory
    out = output_dir or _BAYESIAN_DEFAULT_OUTPUTS[domain]
    # For non-economics domains with XGBoost + Bayesian, nest under bayesian/
    if output_dir and not output_dir.endswith("/bayesian"):
        out = str(Path(output_dir) / "bayesian")

    # The retrain freeze (R2): `sibyl train bayesian` reached `_train_bayesian("weather")`
    # outside the weather boundary and auto-registered a row while frozen. A guarded
    # domain is routed through the same guard (a served dir, or an unloadable config, is
    # refused), and while it is frozen its DEFAULT Bayesian train is refused too; only an
    # explicit research --output may run, as it may for `sibyl train weather`.
    from sibyl.autopilot.retrain_freeze import (
        SERVING_BOOK_CONFIGS,
        TrainingRefused,
        guard_training_output,
    )

    # The seasonality gate: R/Stan runs up to 2 h, so refuse before it, not at registration.
    _season_gate(domain, "train (Bayesian)")

    if domain in SERVING_BOOK_CONFIGS:
        try:
            freeze = guard_training_output(domain, Path(out).parent)
            if freeze is not None and output_dir is None:
                raise TrainingRefused(
                    f"refusing {domain}'s default Bayesian train (it registers a model): "
                    f"{freeze.message}"
                )
        except TrainingRefused as exc:
            console.print(f"[red]Refusing to train {domain} (Bayesian): {exc}[/]")
            raise typer.Exit(1) from exc

    # Build command based on arg convention
    cmd: list[str] = ["Rscript", str(script_path)]
    arg_style = spec["arg_style"]

    if arg_style == "positional":
        cmd.append(out)
    elif arg_style == "named":
        cmd.extend(["--output", out])
    elif arg_style == "weather":
        data_path = "data/weather/training_residuals.csv"
        if test_mode:
            # Generate minimal synthetic CSV for smoke test
            _generate_weather_test_csv(data_path)
        elif not Path(data_path).exists():
            console.print(
                f"[red]Weather training data not found: {data_path}[/]\n"
                "Run: python scripts/generate_weather_residuals.py"
            )
            raise typer.Exit(1)
        cmd.extend(["--data", data_path, "--output", out])

    if test_mode and spec["has_test"]:
        cmd.append("--test")

    console.print(f"[bold green]Sibyl Train[/] -- {domain.upper()} Bayesian expert (R/Stan)")
    console.print(f"  Script:   [cyan]{script_path.name}[/]")
    console.print(f"  Output:   [cyan]{out}[/]")
    console.print(f"  Test:     [cyan]{test_mode}[/]")
    console.print(f"  Command:  [dim]{' '.join(cmd)}[/]")
    console.print()

    # Run R subprocess
    try:
        subprocess.run(
            cmd,
            check=True,
            capture_output=False,
            timeout=7200,  # 2 hours max for MCMC
        )
    except FileNotFoundError:
        console.print(
            "[red]Rscript not found. Install R:[/]\n"
            "  pacman -S r\n"
            '  Rscript -e "renv::restore()"\n'
            '  Rscript -e "cmdstanr::install_cmdstan()"'
        )
        raise typer.Exit(1)
    except subprocess.CalledProcessError as e:
        console.print(f"[red]Bayesian training failed (exit {e.returncode})[/]")
        raise typer.Exit(1) from e
    except subprocess.TimeoutExpired:
        console.print("[red]Bayesian training timed out (2h limit)[/]")
        raise typer.Exit(1)

    # Validate output
    posterior_path = Path(out) / "posterior.json"
    if not posterior_path.exists():
        console.print(f"[yellow]Warning: posterior.json not found at {posterior_path}[/]")
        console.print("[yellow]Training may have succeeded but export step was skipped.[/]")
        return

    posterior = json.loads(posterior_path.read_text())
    metrics = _bayesian_metrics_from_posterior(posterior)
    max_rhat = metrics["max_rhat"]
    min_ess = metrics["min_ess"]
    n_draws = metrics["n_draws"]
    n_features = metrics["n_features"]
    converged = metrics["converged"]

    # Validate convergence
    if not converged:
        console.print(f"[red]Convergence check FAILED: max Rhat = {max_rhat:.4f} > 1.01[/]")
        console.print("[red]Model may not have converged. Inspect diagnostics.[/]")
    else:
        console.print(f"[green]Convergence OK: max Rhat = {max_rhat:.4f}[/]")

    # Summary table
    table = Table(title=f"{domain.upper()} Bayesian Training Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")
    table.add_row("Max Rhat", f"{max_rhat:.4f}")
    table.add_row("Min ESS (bulk)", str(min_ess))
    table.add_row("Draws", str(n_draws))
    table.add_row("Features", str(n_features))
    # LOO-ELPD is computed by export_posterior_*.R (loo::loo) but was previously
    # discarded here — surface it so Bayesian-vs-XGBoost model comparison is
    # visible (higher ELPD = better expected out-of-sample fit).
    if "loo_elpd" in metrics:
        table.add_row("LOO-ELPD", f"{metrics['loo_elpd']:.1f}")
    if "loo_p_eff" in metrics:
        table.add_row("LOO p_eff", f"{metrics['loo_p_eff']:.1f}")
    table.add_row("Output", out)
    console.print(table)

    # Auto-register Bayesian models so the `domains/ingestion_to_model_wiring`
    # audit can see a fresh artifact. Bayesian output layout is
    # `models/<model_id>/bayesian/posterior.json`; the registry scanner
    # at `_scan_bayesian_model()` reads this when pointed at the
    # `<model_id>` parent dir. The XGBoost trainer paths register via
    # `_auto_register_model(output_dir, ...)`, but `output_dir` there is
    # the model-id dir; here we pass `Path(out).parent` to align.
    #
    # Skip registration when the model didn't converge — the artifact
    # exists but isn't safe to scan as `experimental`.
    if converged:
        registry_metrics: dict[str, Any] = {"max_rhat": max_rhat, "min_ess": min_ess}
        for key in ("loo_elpd", "loo_p_eff"):
            if key in metrics:
                registry_metrics[key] = metrics[key]
        _auto_register_model(str(Path(out).parent), domain, registry_metrics)


def _train_all_bayesian(test_mode: bool = False) -> None:
    """Train every domain's Bayesian expert (R/Stan) in one pass.

    Iterates ``_BAYESIAN_SCRIPTS`` so a newly-added Bayesian domain is picked up
    automatically — economics was previously the only Bayesian-only path and
    there was no all-domain orchestrator (roadmap B0). Per-domain failures are
    collected and reported at the end rather than aborting the whole batch on
    the first bad domain, then surfaced as a non-zero exit.

    Invoked via ``sibyl train bayesian`` (the ``domain`` argument doubles as the
    selector; ``--bayesian-test`` runs every domain in fast synthetic mode).
    """
    from sibyl.autopilot.season_gate import EXIT_OUT_OF_SEASON

    domains = list(_BAYESIAN_SCRIPTS)
    failures: list[str] = []
    skipped: list[str] = []
    for dom in domains:
        console.print(f"\n[bold]── Bayesian: {dom} ──[/]")
        try:
            _train_bayesian(dom, test_mode=test_mode)
        except typer.Exit as exc:
            # _train_bayesian raises typer.Exit(1) on a per-domain failure
            # (missing Rscript, non-convergence export skip, etc.). Keep going.
            # An out-of-season sports domain (the seasonality gate) is a skip.
            if exc.exit_code == EXIT_OUT_OF_SEASON:
                skipped.append(dom)
            elif exc.exit_code not in (0, None):
                failures.append(dom)
                console.print(f"[red]Bayesian training failed for {dom}[/]")
    if failures:
        console.print(
            f"[red]Bayesian (all): {len(failures)}/{len(domains)} domain(s) "
            f"failed: {', '.join(failures)}[/]"
        )
        raise typer.Exit(1)
    trained = len(domains) - len(skipped)
    note = f"; skipped out of season: {', '.join(skipped)}" if skipped else ""
    console.print(f"[green]Bayesian (all): trained {trained} domain(s){note}[/]")


def _generate_weather_test_csv(path: str) -> None:
    """Generate a minimal synthetic weather CSV for --bayesian-test smoke tests."""
    import csv

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    cities = ["NYC", "LAX", "ORD", "DFW"]
    seasons = ["winter", "summer"]
    rows = []
    import random

    rng = random.Random(42)
    for city in cities:
        bias = {"NYC": 1.5, "LAX": -0.5, "ORD": 2.0, "DFW": -1.0}[city]
        for season in seasons:
            seasonal = 1.0 if season == "summer" else -0.5
            for _ in range(25):
                forecast = rng.gauss(70.0, 15.0)
                observed = forecast - bias - seasonal + rng.gauss(0, 2.0)
                rows.append(
                    {
                        "city": city,
                        "season": season,
                        "forecast_temp": round(forecast, 1),
                        "observed_temp": round(observed, 1),
                    }
                )

    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["city", "season", "forecast_temp", "observed_temp"])
        writer.writeheader()
        writer.writerows(rows)

    console.print(f"[dim]Generated synthetic weather CSV: {path} ({len(rows)} rows)[/]")


def _train_crypto(
    val_year: int | None = None,
    val_window_days: int | None = None,
    output: str | None = None,
    data_dir: str = "data/crypto",
    mlflow: bool = False,
    experiment: str = "sibyl-training",
    tune: bool = False,
    include_fg: bool = False,
    use_boruta: bool = False,
    use_rfe_stability: bool = False,
    denoise: bool = False,
    compute_pbo: bool = False,
    use_target_perm: bool = False,
    use_frac_diff: bool = False,
    use_regime_moe: bool = False,
    use_regime_conformal: bool = False,
    use_sample_uniqueness: bool = False,
    use_cusum_features: bool = False,
    use_tail_augmentation: bool = False,
    use_tft: bool = False,
    use_chronos: bool = False,
    use_neural_regime: bool = False,
    use_itransformer: bool = False,
    use_patch_tst: bool = False,
    use_mamba: bool = False,
    use_kan: bool = False,
    use_wavenet: bool = False,
    use_diffusion: bool = False,
    use_transformer_xl: bool = False,
    use_fincast: bool = False,
    use_gnn: bool = False,
    use_neural_stacker: bool = False,
    use_pretrain: bool = False,
    pretrain_only: bool = False,
    target_mode: str = "outcome",
    nan_filter: bool = False,
    use_consensus: bool = False,
    use_mev_features: bool = False,
) -> None:
    """Train crypto XGBoost model."""
    from sibyl.domains.crypto.trainer import CryptoModelTrainer

    output_dir = output or "models/crypto_v1"

    console.print("[bold green]Sibyl Train[/] -- CRYPTO domain")
    console.print(f"  Data dir:   [cyan]{data_dir}[/]")
    console.print(f"  Validation: [cyan]{val_year}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if include_fg:
        console.print("  Fear&Greed: [cyan]included[/]")
    if use_boruta:
        console.print("  Boruta:     [cyan]enabled[/]")
    if use_rfe_stability:
        console.print("  RFE Stab:   [cyan]enabled[/]")
    if denoise:
        console.print("  Denoise:    [cyan]enabled[/]")
    if compute_pbo:
        console.print("  PBO:        [cyan]enabled[/]")
    if use_target_perm:
        console.print("  TargetPerm: [cyan]enabled[/]")
    if use_frac_diff:
        console.print("  FracDiff:   [cyan]enabled[/]")
    if use_regime_moe:
        console.print("  RegimeMOE:  [cyan]enabled[/]")
    if use_regime_conformal:
        console.print("  RegimeConf: [cyan]enabled[/]")
    if use_sample_uniqueness:
        console.print("  Uniqueness: [cyan]enabled[/]")
    if use_cusum_features:
        console.print("  CUSUM:      [cyan]enabled[/]")
    if use_tail_augmentation:
        console.print("  TailGAN:    [cyan]enabled[/]")
    if use_tft:
        console.print("  TFT:        [cyan]enabled[/]")
    if use_chronos:
        console.print("  Chronos:    [cyan]enabled[/]")
    if use_neural_regime:
        console.print("  NeuralReg:  [cyan]enabled[/]")
    if use_itransformer:
        console.print("  iTransfmr:  [cyan]enabled[/]")
    if use_patch_tst:
        console.print("  PatchTST:   [cyan]enabled[/]")
    if use_mamba:
        console.print("  Mamba:      [cyan]enabled[/]")
    if use_kan:
        console.print("  KAN:        [cyan]enabled[/]")
    if use_wavenet:
        console.print("  WaveNet:    [cyan]enabled[/]")
    if use_diffusion:
        console.print("  Diffusion:  [cyan]enabled[/]")
    if use_transformer_xl:
        console.print("  TXL:        [cyan]enabled[/]")
    if use_fincast:
        console.print("  FinCast:    [cyan]enabled[/]")
    if use_gnn:
        console.print("  GNN:        [cyan]enabled[/]")
    if use_neural_stacker:
        console.print("  NeuStacker: [cyan]enabled[/]")
    if use_pretrain:
        console.print("  Pretrain:   [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: uv pip install 'sibyl[mlflow]'[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "crypto", "val_year": str(val_year)},
        )

    trainer = CryptoModelTrainer(data_dir=data_dir, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training crypto model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task, total=total, completed=current, description=f"Processing ({current}/{total})"
            )

        try:
            train_kwargs: dict = dict(
                val_year=val_year,
                val_window_days=val_window_days,
                progress_cb=progress_cb,
                tune=tune,
                include_fear_greed=include_fg,
                use_boruta=use_boruta,
                use_rfe_stability=use_rfe_stability,
                denoise=denoise,
                compute_pbo=compute_pbo,
                use_target_permutation=use_target_perm,
                use_frac_diff=use_frac_diff,
                use_regime_moe=use_regime_moe,
                use_regime_conformal=use_regime_conformal,
                use_sample_uniqueness=use_sample_uniqueness,
                use_cusum_features=use_cusum_features,
                use_tail_augmentation=use_tail_augmentation,
                use_tft=use_tft,
                use_chronos=use_chronos,
                use_neural_regime=use_neural_regime,
                use_itransformer=use_itransformer,
                use_patch_tst=use_patch_tst,
                use_mamba=use_mamba,
                use_kan=use_kan,
                use_wavenet=use_wavenet,
                use_diffusion=use_diffusion,
                use_transformer_xl=use_transformer_xl,
                use_fincast=use_fincast,
                use_gnn=use_gnn,
                use_neural_stacker=use_neural_stacker,
                use_pretrain=use_pretrain,
                pretrain_only=pretrain_only,
                target_mode=target_mode,
                nan_filter=nan_filter,
                use_consensus=use_consensus,
                use_mev_features=use_mev_features,
            )
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(**train_kwargs, tracker=tracker)
            else:
                metrics = trainer.train(**train_kwargs)
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e

    console.print()
    table = Table(title="Crypto Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "crypto", metrics)


def _train_mlb(
    seasons: str = "2022,2023,2024",
    val_season: int = 2025,
    output: str | None = None,
    mlflow: bool = False,
    experiment: str = "sibyl-training",
    tune: bool = False,
) -> None:
    """Train MLB XGBoost model."""
    _season_gate("mlb", "train")
    from sibyl.domains.mlb.db import MLBDatabase
    from sibyl.domains.mlb.trainer import MLBModelTrainer

    db = MLBDatabase()
    season_list = [int(s.strip()) for s in seasons.split(",")]
    output_dir = output or "models/mlb_v1"

    console.print("[bold green]Sibyl Train[/] -- MLB domain")
    console.print(f"  Seasons:    [cyan]{season_list}[/]")
    console.print(f"  Validation: [cyan]{val_season}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: pip install mlflow[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "mlb", "val_season": str(val_season)},
        )

    trainer = MLBModelTrainer(db=db, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training MLB model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(
                        seasons=season_list,
                        val_season=val_season,
                        progress_cb=progress_cb,
                        tune=tune,
                        min_feature_importance=0.005,
                        tracker=tracker,
                    )
            else:
                metrics = trainer.train(
                    seasons=season_list,
                    val_season=val_season,
                    progress_cb=progress_cb,
                    tune=tune,
                    min_feature_importance=0.005,
                )
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            db.close()

    console.print()
    table = Table(title="MLB Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "mlb", metrics)


def _train_nhl(
    seasons: str = "2023,2024,2025",
    val_season: int = 2026,
    output: str | None = None,
    mlflow: bool = False,
    experiment: str = "sibyl-training",
    tune: bool = False,
) -> None:
    """Train NHL XGBoost model."""
    _season_gate("nhl", "train")
    from sibyl.domains.nhl.db import NHLDatabase
    from sibyl.domains.nhl.trainer import NHLModelTrainer

    db = NHLDatabase()
    season_list = [int(s.strip()) for s in seasons.split(",")]
    output_dir = output or "models/nhl_v1"

    console.print("[bold green]Sibyl Train[/] -- NHL domain")
    console.print(f"  Seasons:    [cyan]{season_list}[/]")
    console.print(f"  Validation: [cyan]{val_season}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: pip install mlflow[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "nhl", "val_season": str(val_season)},
        )

    trainer = NHLModelTrainer(db=db, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training NHL model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(
                        seasons=season_list,
                        val_season=val_season,
                        progress_cb=progress_cb,
                        tune=tune,
                        min_feature_importance=0.005,
                        tracker=tracker,
                    )
            else:
                metrics = trainer.train(
                    seasons=season_list,
                    val_season=val_season,
                    progress_cb=progress_cb,
                    tune=tune,
                    min_feature_importance=0.005,
                )
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            db.close()

    console.print()
    table = Table(title="NHL Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "nhl", metrics)


def _train_weather(
    output: str | None = None,
    n_days: int = 90,
    xgboost: bool = False,
    tune: bool = False,
) -> None:
    """Train weather models from historical data."""
    import asyncio

    from sibyl.autopilot.retrain_freeze import TrainingRefused, guard_training_output

    # THE WEATHER TRAINING BOUNDARY (monday audit S5, R1 W1): every door that trains
    # weather reaches here. While the domain is frozen, nothing writes a model_dir a
    # serving book loads (models/weather_v2 is the XGBoost default); a config that cannot
    # be loaded refuses every weather train.
    target = output or ("models/weather_v2" if xgboost else "models/weather_v1")
    try:
        guard_training_output("weather", target)
    except TrainingRefused as exc:
        console.print(f"[red]Refusing to train weather: {exc}[/]")
        raise typer.Exit(1) from exc

    if xgboost:
        from sibyl.domains.weather.trainer import WeatherModelTrainer

        output_dir = output or "models/weather_v2"
        n_days = max(n_days, 180)  # XGBoost needs more data

        console.print("[bold green]Sibyl Train[/] -- Weather domain (XGBoost + bias)")
        console.print(f"  Lookback:   [cyan]{n_days} days[/]")
        console.print(f"  Output:     [cyan]{output_dir}[/]")
        console.print(f"  Tune:       [cyan]{tune}[/]")
        console.print()

        trainer = WeatherModelTrainer(output_dir=output_dir)
        try:
            result = asyncio.run(trainer.train_from_api(n_days=n_days, tune=tune))
        except Exception as e:
            console.print(f"[red]XGBoost training failed: {e}[/]")
            raise typer.Exit(1) from e

        console.print()
        table = Table(title="Weather XGBoost Training Results")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", justify="right")
        for key, value in result.items():
            if isinstance(value, float):
                table.add_row(key, f"{value:.4f}")
            else:
                table.add_row(key, str(value))

        console.print(table)
        console.print(f"\n[green]Artifacts saved to {output_dir}[/]")
        _auto_register_model(output_dir, "weather", result)
    else:
        from sibyl.domains.weather.bias_trainer import train_bias

        output_dir = output or "models/weather_v1"

        console.print("[bold green]Sibyl Train[/] -- Weather domain (bias correction)")
        console.print(f"  Lookback:   [cyan]{n_days} days[/]")
        console.print(f"  Output:     [cyan]{output_dir}[/]")
        console.print()

        try:
            result = asyncio.run(
                train_bias(
                    n_days=n_days,
                    output_dir=output_dir,
                )
            )
        except Exception as e:
            console.print(f"[red]Bias training failed: {e}[/]")
            raise typer.Exit(1) from e

        console.print()
        table = Table(title="Weather Bias Training Results")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", justify="right")

        for key, value in result.items():
            if isinstance(value, float):
                table.add_row(key, f"{value:.4f}")
            else:
                table.add_row(key, str(value))

        console.print(table)
        console.print(f"\n[green]Bias corrections saved to {result['output_path']}[/]")


def _train_equities(
    output: str | None = None,
    use_boruta: bool = False,
    v6: bool = False,
    universe_file: str | None = None,
    feature_allowlist_file: str | None = None,
    horizon_days: int = 21,
    model_type: str = "xgboost",
    preset: str = "",
    expanding_window: bool = False,
    use_causal: bool = False,
    multi_horizon: bool = False,
    multi_horizon_set: tuple[int, ...] | None = None,
    quality_gate_pct: float = 0.0,
    residualize_target: bool = False,
    rank_normalize: bool = False,
    use_meta_features: bool = False,
    compute_pbo: bool = False,
    pretrain_only: bool = False,
    pretrain_window_days: int = 30,
    val_years: int | None = None,
    seed: int | None = None,
    data_dir: str | None = None,
    data_end_date: str | None = None,
    lgbm_deterministic: bool = False,
    window_purge: bool = False,
    register: bool = True,
) -> None:
    """Train equities XGBoost model for stock outperformance prediction."""
    from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig

    output_dir = output or "models/equities_v1"

    # Stage 3g: --pretrain-only short-circuit. Skips the full equities
    # training pipeline; runs only the MAE pretrainer on recent
    # (ticker, date) feature sequences. Encoder weights are saved at
    # output_dir/equities_pretrained_encoder.pt for transfer into
    # downstream DL experts (PatchTST etc.) on the next labeled retrain.
    if pretrain_only:
        from sibyl.domains.equities.pretrainer import pretrain_equities

        console.print("[bold green]Sibyl Pretrain[/] -- Equities domain (MAE-only)")
        console.print(f"  Output:        [cyan]{output_dir}[/]")
        console.print(f"  Window (days): [cyan]{pretrain_window_days}[/]")
        try:
            summary = pretrain_equities(
                output_dir=output_dir,
                window_days=pretrain_window_days,
                data_dir="data/equities",
                universe_file=universe_file,
            )
        except ImportError as e:
            console.print(f"[yellow]Equities MAE pretrain skipped: {e}[/]")
            return
        except Exception as e:
            console.print(f"[red]Equities MAE pretrain failed: {e}[/]")
            raise typer.Exit(1) from e

        console.print()
        console.print(
            f"[green]Pretrain encoder saved to {summary['encoder_path']}[/] "
            f"(n_samples={summary['n_samples']}, n_features={summary['n_features']})"
        )
        return

    # v8 alpha preset: all alpha levers enabled by default
    if preset == "v8":
        overrides: dict = {"output_dir": output_dir}
        if universe_file:
            overrides["universe_file"] = universe_file
        if feature_allowlist_file:
            overrides["feature_allowlist_file"] = feature_allowlist_file
        # Forward CLI overrides for the v8 alpha levers — pre-fix the v8
        # preset ignored these params and always trained with the preset's
        # defaults (residualize=True, rank_normalize=False, use_meta=False).
        # That made `sibyl train equities --preset v8 --rank-normalize`
        # silently no-op. P1-1 validation needs these to actually toggle.
        if residualize_target:
            overrides["residualize_target"] = True
        if rank_normalize:
            overrides["rank_normalize"] = True
        if use_meta_features:
            overrides["use_meta_features"] = True
        config = EquitiesTrainerConfig.v8_alpha_preset(**overrides)
    elif preset == "value":
        # Start from value preset, then overlay explicit CLI flags
        overrides = {"output_dir": output_dir, "use_boruta": use_boruta}
        if universe_file:
            overrides["universe_file"] = universe_file
        if feature_allowlist_file:
            overrides["feature_allowlist_file"] = feature_allowlist_file
        if horizon_days != 21:
            overrides["target_horizon_days"] = horizon_days
        if model_type != "xgboost":
            overrides["model_type"] = model_type
        if expanding_window:
            overrides["expanding_window"] = True
        if use_causal:
            overrides["use_causal"] = True
        if quality_gate_pct > 0:
            overrides["quality_gate_pct"] = quality_gate_pct
        config = EquitiesTrainerConfig.value_preset(**overrides)
    else:
        # lambdarank requires cross-sectional mode
        mode = "cross_sectional" if (v6 or model_type == "lambdarank") else "binary"
        config = EquitiesTrainerConfig(
            output_dir=output_dir,
            use_boruta=use_boruta,
            mode=mode,
            universe_file=universe_file,
            feature_allowlist_file=feature_allowlist_file,
            target_horizon_days=horizon_days,
            model_type=model_type,
            expanding_window=expanding_window,
            use_causal=use_causal,
            quality_gate_pct=quality_gate_pct,
            residualize_target=residualize_target,
            rank_normalize=rank_normalize,
            use_meta_features=use_meta_features,
            compute_pbo=compute_pbo,
            multi_horizon_set=multi_horizon_set,
        )
    if val_years is not None:
        # Applied after every preset so no branch can drop it (the v8 branch once
        # silently ignored CLI levers). Default None keeps each preset's own value.
        import dataclasses

        config = dataclasses.replace(config, val_years=val_years)
    # Run pins for repeatable K-seed measurements (the gate-bar re-measure). Same
    # placement as val_years, for the same reason. Each is applied only when given,
    # so an invocation without them builds the config it always built.
    run_pins: dict[str, Any] = {}
    if seed is not None:
        run_pins["random_state"] = seed
    if data_dir is not None:
        run_pins["data_dir"] = data_dir
    if data_end_date is not None:
        run_pins["data_end_date"] = data_end_date
    if lgbm_deterministic:
        run_pins["lgbm_deterministic"] = True
    if window_purge:
        run_pins["window_purge"] = True
    if run_pins:
        import dataclasses

        config = dataclasses.replace(config, **run_pins)

    console.print("[bold green]Sibyl Train[/] -- Equities domain")
    if preset:
        console.print(f"  Preset:     [cyan]{preset}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    console.print(f"  Mode:       [cyan]{config.mode}[/]")
    console.print(f"  Horizon:    [cyan]{config.target_horizon_days}d[/]")
    console.print(f"  Val years:  [cyan]{config.val_years}[/]")
    console.print(f"  Ranker:     [cyan]{config.model_type}[/]")
    console.print(f"  Boruta:     [cyan]{config.use_boruta}[/]")
    console.print(f"  QualGate:   [cyan]{config.quality_gate_pct:.0%}[/]")
    if config.residualize_target:
        console.print("  [bold yellow]v8 Alpha:[/] residualize + rank_norm + meta_features + PBO")
    console.print(f"  Universe:   [cyan]{config.universe_file or 'default'}[/]")
    console.print(f"  Features:   [cyan]{config.feature_allowlist_file or 'default'}[/]")
    # Printed only when pinned, so a run without the pins logs what it always logged.
    if seed is not None:
        console.print(f"  Seed:       [cyan]{config.random_state}[/]")
    if data_dir is not None:
        console.print(f"  Data dir:   [cyan]{config.data_dir}[/]")
    if data_end_date is not None:
        console.print(f"  Data end:   [cyan]{config.data_end_date}[/]")
    if lgbm_deterministic:
        console.print(f"  LGBM deterministic: [cyan]{config.lgbm_deterministic}[/]")
    if window_purge:
        from sibyl.domains.equities.trainer import split_algorithm_for

        console.print(f"  Split:      [cyan]{split_algorithm_for(config)}[/]")
    if not register:
        console.print("  Registry:   [cyan]skipped (--no-register)[/]")
    console.print()
    trainer = EquitiesModelTrainer(config=config)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training equities model...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            metrics = trainer.train(progress_cb=progress_cb)
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e

    console.print()
    table = Table(title="Equities Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    if not register:
        return
    _auto_register_model(output_dir, "equities", metrics)

    # Multi-horizon shadow (#37): when --multi-horizon was set, walk
    # the sibling output dirs (<output_dir>_<N>d) the trainer wrote and
    # auto-register each one. Status defaults to experimental — these
    # are shadow models, never auto-promoted to live routing.
    if multi_horizon:
        base_path = Path(output_dir)
        sibling_root = base_path.parent
        for sibling_dir in sorted(sibling_root.glob(f"{base_path.name}_*d")):
            if sibling_dir.is_dir() and sibling_dir != base_path:
                _auto_register_model(str(sibling_dir), "equities", {})
                console.print(
                    f"[dim]  ↳ multi-horizon sibling: registered [cyan]{sibling_dir.name}[/][/]"
                )


# Per-domain "completed game" predicates, mirroring each trainer's
# _query_completed_games. Used to clamp the default val_season to the latest
# season that actually has data, so an offseason calendar year doesn't select
# an empty temporal-validation split. Table/predicate strings are constants
# (never user input) — safe to interpolate.
_COMPLETED_SEASON_QUERY: dict[str, tuple[str, str]] = {
    "nfl": ("games", "game_type = 'REG'"),
    "mlb": ("mlb_games", "status = 'Final'"),
    "nhl": ("nhl_games", "game_state = 'OFF' AND game_type = 'R'"),
}


def _resolve_max_completed_season(domain: str) -> int | None:
    """Latest season with completed games for a sports domain (fail-soft).

    Returns ``None`` for non-sports domains or on any DB error, so callers
    fall back to the calendar-year default. This is what lets the NFL weekly
    retrain stop failing during the Jan–Aug offseason: the calendar year
    (e.g. 2026) has no completed games yet, so ``val_season=2026`` would empty
    the validation split (``ValueError: Validation set is empty``).
    """
    spec = _COMPLETED_SEASON_QUERY.get(domain)
    if spec is None:
        return None
    table, predicate = spec
    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
        rows = db.fetch_all(
            f"SELECT MAX(season) FROM {table} "  # noqa: S608 — constants, not user input
            f"WHERE {predicate} AND home_score IS NOT NULL AND away_score IS NOT NULL"
        )
        if rows and rows[0] and rows[0][0] is not None:
            return int(rows[0][0])
    except Exception:
        # Fail-soft: DB unreachable / table missing → caller keeps the
        # calendar-year default. Never block a retrain on this lookup.
        return None
    return None


def _clamp_val_season(
    requested: int | None,
    now_year: int,
    max_completed: int | None,
    *,
    seasonal: bool = False,
) -> int:
    """Resolve the default validation season.

    An explicit ``--val-season`` passes through untouched. Otherwise default
    to the calendar year but never advance past the latest season with
    completed data (``max_completed``) — the NFL offseason calendar year has
    no games, which would empty the temporal-validation split.

    When the data max is unknown the fallback depends on the domain. For a
    non-seasonal domain (non-sports, or a domain with no data-max lookup) keep
    the calendar year. For a ``seasonal`` sports domain, ``max_completed`` comes
    from a separate best-effort DB query (``_resolve_max_completed_season``)
    that can return ``None`` on a *transient* failure — a connection blip / pool
    contention at the 04:00 weekly-retrain window — even when the trainer's own
    later data load succeeds. Falling back to ``now_year`` there re-creates the
    exact offseason failure this clamp exists to prevent: the calendar year
    leads the data by a season through the offseason, so its temporal-validation
    split is empty (``ValueError: Validation set is empty`` → exit 1;
    OPS_TICKET #1743/#1762, the sibyl-train.service NFL weekly retrain, which
    failed in ~4 min after a transient max-season lookup returned ``None`` mid
    offseason). Step back one season instead: an established league always has
    completed games for the prior year, so a transient lookup failure degrades
    to a stale-but-valid split rather than crashing the retrain. The next run,
    with the lookup succeeding, resolves cleanly via ``max_completed``. A crash
    that produces no model is strictly worse than a one-run-stale split that
    self-corrects.
    """
    if requested is not None:
        return requested
    if max_completed is not None:
        return min(now_year, max_completed)
    return now_year - 1 if seasonal else now_year


def train_impl(
    domain: str,
    seasons: str | None,
    val_season: int | None,
    output: str | None,
    data_dir: str,
    mlflow: bool,
    experiment: str,
    tune: bool,
    include_fg: bool,
    use_boruta: bool,
    use_rfe_stability: bool,
    denoise: bool,
    compute_pbo: bool,
    use_target_perm: bool,
    use_frac_diff: bool,
    regime_moe: bool,
    regime_conformal: bool,
    sample_uniqueness: bool,
    cusum_features: bool,
    tail_augment: bool,
    use_tft: bool,
    use_chronos: bool,
    use_neural_regime: bool,
    use_itransformer: bool,
    use_patch_tst: bool,
    use_mamba: bool,
    use_kan: bool,
    use_diffusion: bool,
    use_transformer_xl: bool,
    use_fincast: bool,
    use_gnn: bool,
    use_wavenet: bool,
    use_neural_stacker: bool,
    use_pretrain: bool,
    pretrain_only: bool,
    target_mode: str,
    nan_filter: bool,
    use_consensus: bool,
    v6: bool,
    universe_file: str | None,
    feature_allowlist_file: str | None,
    bayesian: bool,
    bayesian_test: bool,
    horizon: int,
    ranker: str,
    preset: str,
    expanding: bool,
    causal: bool,
    multi_horizon: bool,
    quality_gate: float = 0.0,
    val_window_days: int | None = None,
    val_years: int | None = None,
    residualize_target: bool = False,
    rank_normalize: bool = False,
    use_meta_features: bool = False,
    use_mev_features: bool = False,
    min_feature_importance: float = 0.005,
    horizons: str | None = None,
    seed: int | None = None,
    equities_data_dir: str | None = None,
    data_end_date: str | None = None,
    lgbm_deterministic: bool = False,
    window_purge: bool = False,
    no_register: bool = False,
) -> None:
    """Implementation of the 'train' command."""
    # `--window-purge` is a split of the equities trainer only (#2143). Any other
    # target would accept it and silently ignore it, so it refuses before anything runs.
    if window_purge and domain != "equities":
        console.print(
            f"[red]--window-purge is equities-only (the window_purge_v1 split exists only "
            f"in the equities trainer); refusing to train {domain!r} with a flag it "
            f"would ignore.[/]"
        )
        raise typer.Exit(1)
    # `--horizons 21,42,63` (equities multi-horizon sibling training, #37).
    # Parses to a sorted unique tuple of ints and flips `multi_horizon` on
    # so the equities branch takes the sibling-training path.
    multi_horizon_set: tuple[int, ...] | None = None
    if horizons:
        parsed = sorted({int(part.strip()) for part in horizons.split(",") if part.strip()})
        if parsed:
            multi_horizon_set = tuple(parsed)
            multi_horizon = True
    # Under --window-purge a sibling above the measured horizon would refuse only after
    # the primary model trained, and the trainer's sibling loop swallows that refusal
    # into a warning (exit 0). Refuse it here, before anything trains.
    if window_purge and multi_horizon_set:
        from sibyl.domains.equities.trainer import WINDOW_PURGE_MEASURED_HORIZON_DAYS

        above = [h for h in multi_horizon_set if h > WINDOW_PURGE_MEASURED_HORIZON_DAYS]
        if above:
            console.print(
                f"[red]--window-purge refuses --horizons {above}: the window purge is "
                f"measured only up to h={WINDOW_PURGE_MEASURED_HORIZON_DAYS}, and a "
                f"sibling above it would fail after the primary model trained.[/]"
            )
            raise typer.Exit(1)
    # --bayesian-test implies --bayesian
    if bayesian_test:
        bayesian = True

    # `sibyl train bayesian` trains every domain's Bayesian expert in one pass
    # (the domain selector doubles as the all-domains sentinel). No XGBoost.
    if domain in ("bayesian", "all-bayesian"):
        _train_all_bayesian(test_mode=bayesian_test)
        return

    # Audit 2026-05-02 Phase L: wire structured logging so log_timing
    # context managers and INFO-level logger.info() calls in trainers
    # actually print. Without this, root logger defaults to WARNING and
    # all "TFT expert saved", "ChronosLite finished", "MAE pretrain"
    # messages are silently dropped — the training succeeds but appears
    # to do nothing (P3A invisible-DL-training bug 2026-05-02).
    # SIBYL_TRAIN_LOG_LEVEL env var can override (default INFO; set to
    # WARNING to suppress in CI test runs).
    import os as _os

    from sibyl.log_config import configure_logging

    configure_logging(
        level=_os.environ.get("SIBYL_TRAIN_LOG_LEVEL", "INFO"),
        json_output=False,
    )

    # Default val_season + seasons to the current calendar year, so
    # MLB/NHL/NFL retrains scheduled past Jan 1 don't freeze on the
    # previous-season holdout (every retrain produced byte-identical
    # output until val_season was bumped manually). Crypto path consumes
    # val_season only when val_window_days is unset; equities/weather
    # ignore both (their splits are anchored to data dates).
    #
    # 2026-06-05 NFL-offseason fix: the calendar year leads the data by a full
    # season for NFL during Jan–Aug (the 2026 season starts ~September), so a
    # raw calendar-year default emptied the temporal-validation split and the
    # weekly retrain failed every Tuesday. Clamp the *default* to the latest
    # season with completed data (fail-soft; explicit --val-season untouched),
    # and anchor the rolling window to the resolved season.
    from datetime import UTC, datetime

    _now_year = datetime.now(UTC).year
    _val_was_explicit = val_season is not None
    val_season = _clamp_val_season(
        val_season,
        _now_year,
        _resolve_max_completed_season(domain),
        # Sports domains (those with a completed-season query) have an offseason
        # where the calendar year has no games; a transient None from the lookup
        # must not fall back to that empty-split year. See _clamp_val_season.
        seasonal=domain in _COMPLETED_SEASON_QUERY,
    )
    if not _val_was_explicit and val_season != _now_year:
        console.print(
            f"[dim]val_season clamped to latest completed season "
            f"[cyan]{val_season}[/] (calendar year {_now_year} has no completed "
            f"{domain} data yet)[/]"
        )
    if seasons is None:
        # Rolling 5-season window ending at the (resolved) validation season,
        # so training data always precedes the holdout even after clamping.
        seasons = ",".join(str(y) for y in range(val_season - 4, val_season + 1))

    # Economics is Bayesian-only (no XGBoost model)
    if domain == "economics":
        if not bayesian:
            console.print("[yellow]Economics only supports --bayesian training[/]")
            console.print("Usage: sibyl train economics --bayesian")
            raise typer.Exit(1)
        _train_bayesian("economics", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "crypto":
        _train_crypto(
            val_year=val_season,
            val_window_days=val_window_days,
            output=output,
            data_dir=data_dir,
            mlflow=mlflow,
            experiment=experiment,
            tune=tune,
            include_fg=include_fg,
            use_boruta=use_boruta,
            use_rfe_stability=use_rfe_stability,
            denoise=denoise,
            compute_pbo=compute_pbo,
            use_target_perm=use_target_perm,
            use_frac_diff=use_frac_diff,
            use_regime_moe=regime_moe,
            use_regime_conformal=regime_conformal,
            use_sample_uniqueness=sample_uniqueness,
            use_cusum_features=cusum_features,
            use_tail_augmentation=tail_augment,
            use_tft=use_tft,
            use_chronos=use_chronos,
            use_neural_regime=use_neural_regime,
            use_itransformer=use_itransformer,
            use_patch_tst=use_patch_tst,
            use_mamba=use_mamba,
            use_kan=use_kan,
            use_wavenet=use_wavenet,
            use_diffusion=use_diffusion,
            use_transformer_xl=use_transformer_xl,
            use_fincast=use_fincast,
            use_gnn=use_gnn,
            use_neural_stacker=use_neural_stacker,
            use_pretrain=use_pretrain or pretrain_only,
            pretrain_only=pretrain_only,
            target_mode=target_mode,
            nan_filter=nan_filter,
            use_consensus=use_consensus,
            use_mev_features=use_mev_features,
        )
        if bayesian:
            _train_bayesian("crypto", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "mlb":
        _train_mlb(
            seasons=seasons,
            val_season=val_season,
            output=output,
            mlflow=mlflow,
            experiment=experiment,
            tune=tune,
        )
        if bayesian:
            _train_bayesian("mlb", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "nhl":
        _train_nhl(
            seasons=seasons,
            val_season=val_season,
            output=output,
            mlflow=mlflow,
            experiment=experiment,
            tune=tune,
        )
        if bayesian:
            _train_bayesian("nhl", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "weather":
        _train_weather(output=output, xgboost=tune, tune=tune)
        if bayesian:
            _train_bayesian("weather", output_dir=output, test_mode=bayesian_test)
        return

    if domain == "equities":
        _train_equities(
            output=output,
            use_boruta=use_boruta,
            v6=v6,
            universe_file=universe_file,
            feature_allowlist_file=feature_allowlist_file,
            horizon_days=horizon,
            model_type=ranker,
            preset=preset,
            expanding_window=expanding,
            use_causal=causal,
            multi_horizon=multi_horizon,
            multi_horizon_set=multi_horizon_set,
            quality_gate_pct=quality_gate,
            compute_pbo=compute_pbo,
            pretrain_only=pretrain_only,
            residualize_target=residualize_target,
            rank_normalize=rank_normalize,
            use_meta_features=use_meta_features,
            val_years=val_years,
            seed=seed,
            data_dir=equities_data_dir,
            data_end_date=data_end_date,
            lgbm_deterministic=lgbm_deterministic,
            window_purge=window_purge,
            register=not no_register,
        )
        if bayesian and not pretrain_only:
            _train_bayesian("equities", output_dir=output, test_mode=bayesian_test)
        return

    if domain != "nfl":
        valid = "nfl, crypto, mlb, nhl, weather, equities, economics"
        console.print(f"[red]Unknown domain: {domain}. Valid: {valid}[/]")
        raise typer.Exit(1)

    # THE NFL TRAINING BOUNDARY (no _train_nfl: the path is inline here).
    _season_gate("nfl", "train")

    season_list = [int(s.strip()) for s in seasons.split(",")]

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.trainer import NFLModelTrainer

    db_config = NFLDatabaseConfig.from_env()
    database = NFLDatabase(db_config)

    if output:
        output_dir = output
    else:
        output_dir = str(
            Path(__file__).resolve().parent.parent
            / "domains"
            / "nfl"
            / "models"
            / "game_outcome_v2"
        )

    console.print(f"[bold green]Sibyl Train[/] -- {domain.upper()} domain")
    console.print(f"  Seasons:    [cyan]{season_list}[/]")
    console.print(f"  Validation: [cyan]{val_season}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    if tune:
        console.print("  Tuning:     [cyan]enabled[/]")
    if mlflow:
        console.print(f"  MLflow:     [cyan]{experiment}[/]")
    console.print()

    # Set up MLflow tracker
    tracker_ctx = None
    if mlflow:
        from sibyl.integrations import has_mlflow

        if not has_mlflow():
            console.print("[red]MLflow not installed. Run: pip install mlflow[/]")
            raise typer.Exit(1)
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker_ctx = SibylMLflowTracker(
            experiment_name=experiment,
            run_name=Path(output_dir).name,
            tags={"domain": "nfl", "val_season": str(val_season)},
        )

    trainer = NFLModelTrainer(db=database, output_dir=output_dir)

    # NFL allowlist (ADR-024 LF-v4 rebaseline): JSON array (a predecessor
    # model dir's feature_names.json) or one name per line.
    nfl_allowlist: list[str] | None = None
    if feature_allowlist_file:
        try:
            raw = Path(feature_allowlist_file).read_text()
        except OSError as exc:
            console.print(f"[red]Cannot read --feature-allowlist-file: {exc}[/]")
            raise typer.Exit(1) from exc
        allow_parsed: Any
        if raw.lstrip()[:1] in ("[", "{"):
            # Looks like JSON — a syntax error here must surface, not fall
            # back to line-parsing the broken JSON into garbage names.
            try:
                allow_parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                console.print(f"[red]Invalid JSON in --feature-allowlist-file: {exc}[/]")
                raise typer.Exit(1) from exc
        else:
            allow_parsed = [line.strip() for line in raw.splitlines() if line.strip()]
        if (
            not isinstance(allow_parsed, list)
            or not allow_parsed
            or not all(isinstance(n, str) for n in allow_parsed)
        ):
            console.print(
                "[red]--feature-allowlist-file must be a JSON array of "
                "strings or one feature name per line[/]"
            )
            raise typer.Exit(1)
        # Normalize: strip whitespace, drop empties, dedupe order-preserving.
        nfl_allowlist = list(dict.fromkeys(n.strip() for n in allow_parsed if n.strip()))
        if not nfl_allowlist:
            console.print("[red]--feature-allowlist-file contains no feature names[/]")
            raise typer.Exit(1)
        console.print(
            f"Feature allowlist: [cyan]{len(nfl_allowlist)}[/] names from {feature_allowlist_file}"
        )

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(
                task,
                total=total,
                completed=current,
                description=f"Extracting features ({current}/{total})",
            )

        try:
            if tracker_ctx is not None:
                with tracker_ctx as tracker:
                    metrics = trainer.train(
                        seasons=season_list,
                        val_season=val_season,
                        progress_cb=progress_cb,
                        tune=tune,
                        min_feature_importance=min_feature_importance,
                        tracker=tracker,
                        feature_allowlist=nfl_allowlist,
                    )
            else:
                metrics = trainer.train(
                    seasons=season_list,
                    val_season=val_season,
                    progress_cb=progress_cb,
                    tune=tune,
                    min_feature_importance=min_feature_importance,
                    feature_allowlist=nfl_allowlist,
                )
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            database.close()

    # Display metrics
    console.print()
    table = Table(title="Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    for key, value in metrics.items():
        if isinstance(value, float):
            table.add_row(key, f"{value:.4f}")
        else:
            table.add_row(key, str(value))

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")

    # Auto-register in model registry
    _auto_register_model(output_dir, "nfl", metrics)

    if bayesian:
        _train_bayesian("nfl", output_dir=output, test_mode=bayesian_test)


def calibrate_impl(
    domain: str,
    output: str | None,
    bins: int,
    data_dir: str,
    start_year: int,
    end_year: int,
) -> None:
    """Implementation of the 'calibrate' command."""
    from sibyl.monitoring.calibration_audit import CalibrationAuditor

    console.print(f"[bold green]Sibyl Calibration Audit[/] -- {domain.upper()} domain")
    console.print()

    auditor = CalibrationAuditor()

    if domain == "crypto":
        _calibrate_crypto(auditor, data_dir, start_year, end_year, bins, output)
    elif domain == "nfl":
        _calibrate_nfl(auditor, start_year, end_year, bins, output)
    else:
        console.print(
            f"[yellow]{domain} calibration not yet supported. "
            f"Run a backtest first to generate predictions.[/]"
        )
        raise typer.Exit(1)


def _calibrate_crypto(
    auditor: Any,
    data_dir: str,
    start_year: int,
    end_year: int,
    bins: int,
    output: str | None,
) -> None:
    """Run crypto calibration audit from backtest predictions."""
    from sibyl.domains.crypto.backtest import CryptoBacktester

    console.print("  Running backtest to collect predictions...")
    backtester = CryptoBacktester(data_dir=data_dir)

    try:
        result = backtester.run(start_year=start_year, end_year=end_year)
    except Exception as e:
        console.print(f"[red]Backtest failed: {e}[/]")
        raise typer.Exit(1) from e

    if not result.all_ml_preds or not result.all_labels:
        console.print("[red]No predictions collected from backtest.[/]")
        raise typer.Exit(1)

    audit = auditor.audit(
        predictions=result.all_ml_preds,
        outcomes=result.all_labels,
        bins=bins,
        domain="crypto",
    )

    console.print(auditor.format_report(audit))

    if output:
        audit.save(output)
        console.print(f"\n[green]Audit saved to {output}[/]")


def _calibrate_nfl(
    auditor: Any,
    start_year: int,
    end_year: int,
    bins: int,
    output: str | None,
) -> None:
    """Run NFL calibration audit from backtest predictions."""
    from sibyl.domains.nfl.backtest import NFLBacktester
    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

    console.print("  Connecting to NFL database...")
    try:
        db = NFLDatabase(NFLDatabaseConfig.from_env())
    except Exception as e:
        console.print(f"[red]Cannot connect to NFL database: {e}[/]")
        raise typer.Exit(1) from e

    console.print("  Running backtest to collect predictions...")
    backtester = NFLBacktester(db=db)
    test_seasons = list(range(start_year, end_year + 1))

    try:
        report = backtester.run(train_start=start_year - 2, test_seasons=test_seasons)
    except Exception as e:
        console.print(f"[red]Backtest failed: {e}[/]")
        raise typer.Exit(1) from e

    # Extract predictions and outcomes from season reports
    preds: list[float] = []
    outcomes: list[bool] = []
    for season_report in report.season_reports:
        for pred in season_report.predictions:
            preds.append(pred.predicted_win_prob)
            outcomes.append(pred.home_won)

    if not preds:
        console.print(
            "[yellow]NFL backtest report does not expose per-prediction data. "
            "Calibration audit requires individual predictions and outcomes.[/]"
        )
        raise typer.Exit(1)

    audit = auditor.audit(
        predictions=preds,
        outcomes=outcomes,
        bins=bins,
        domain="nfl",
    )

    console.print(auditor.format_report(audit))

    if output:
        audit.save(output)
        console.print(f"\n[green]Audit saved to {output}[/]")
