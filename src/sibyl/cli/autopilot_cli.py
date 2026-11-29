"""CLI: ``sibyl autopilot {retrain, canary, status}``.

Thin wrappers around ``sibyl.autopilot.retrain_loop`` so the operator
can invoke the autopilot from the shell or systemd. Each command
respects ``--dry-run`` and emits a Rich table summarising the outcome.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import typer
from rich.console import Console
from rich.table import Table

if TYPE_CHECKING:
    from sibyl.autopilot.retrain_loop import AutopilotConfig, RetrainOutcome
    from sibyl.models.registry import ModelEntry

console = Console()
autopilot_app = typer.Typer(help="Walk-forward retraining autopilot (shadow + canary).")

_VALID_DOMAINS: tuple[str, ...] = (
    "nfl",
    "crypto",
    "economics",
    "mlb",
    "nhl",
    "weather",
    "equities",
)


def _resolve_domains(domain: str | None, all_domains: bool) -> list[str]:
    """Convert --domain / --all into a concrete list of domain names."""
    if all_domains:
        return list(_VALID_DOMAINS)
    if domain is None:
        console.print("[red]Specify --domain <name> or --all[/]")
        raise typer.Exit(1)
    if domain not in _VALID_DOMAINS:
        valid = ", ".join(_VALID_DOMAINS)
        console.print(f"[red]Unknown domain '{domain}'.[/] Valid: {valid}")
        raise typer.Exit(1)
    return [domain]


def _resolve_domain_list(domains: list[str] | None, all_domains: bool) -> list[str]:
    """``--domain`` repeated (``--domain crypto --domain nfl``) or ``--all``: each name is
    validated as :func:`_resolve_domains` does, in the order given, once each."""
    if all_domains or not domains:
        return _resolve_domains(None, all_domains)
    out: list[str] = []
    for d in domains:
        for resolved in _resolve_domains(d, False):
            if resolved not in out:
                out.append(resolved)
    return out


def _load_config(
    config_path: str | None, dry_run_override: bool, *, required: bool = False
) -> AutopilotConfig:
    """A relative ``--config`` resolves from the repo root, never the cwd (R1 W2).
    ``required``: a config that cannot be loaded exits 1 instead of falling back to the
    defaults, which hold no retrain freeze. With ``required`` and a ``--config`` OTHER than
    the canonical one, a domain is frozen if EITHER config freezes it (R2): an override
    file is never a way around the freeze, and an unloadable canonical config refuses."""
    import dataclasses
    import tomllib

    from sibyl.autopilot.retrain_freeze import AUTOPILOT_CONFIG, resolve_config_path
    from sibyl.autopilot.retrain_loop import AutopilotConfig

    path = resolve_config_path(config_path)
    errors = (OSError, ValueError, TypeError, tomllib.TOMLDecodeError)
    try:
        cfg = AutopilotConfig.load(path, required=required)
        canonical = (
            AutopilotConfig.load(AUTOPILOT_CONFIG, required=True)
            if required and path.resolve() != AUTOPILOT_CONFIG.resolve()
            else None
        )
    except errors as exc:
        if not required:
            raise
        console.print(f"[red]Refusing to retrain: an autopilot config cannot be loaded ({path})[/]")
        console.print(f"[red]{type(exc).__name__}: {exc}[/]")
        raise typer.Exit(1) from exc
    if canonical is not None:
        for dname, dcfg in canonical.domains.items():
            if dcfg.retrain_frozen_until is not None and (
                cfg.for_domain(dname).retrain_frozen_until is None
            ):
                cfg.domains[dname] = dataclasses.replace(
                    cfg.for_domain(dname),
                    retrain_frozen_until=dcfg.retrain_frozen_until,
                    retrain_frozen_reason=dcfg.retrain_frozen_reason,
                )
    if dry_run_override:
        cfg.dry_run = True
    return cfg


def _render_outcome_row(table: Table, outcome: RetrainOutcome) -> None:
    decision_style = {
        "promoted_to_shadow": "[green]promoted[/]",
        "no_production": "[cyan]no_prod[/]",
        "rejected": "[yellow]rejected[/]",
        "train_failed": "[red]train_failed[/]",
    }.get(outcome.decision, outcome.decision)
    table.add_row(
        outcome.domain,
        decision_style,
        outcome.production_model_id or "-",
        outcome.candidate_model_id or "-",
        outcome.reason[:80],
    )


@autopilot_app.command("retrain")
def retrain_cmd(
    domain: list[str] = typer.Option(  # noqa: B008 - typer idiom
        None, "--domain", "-d", help="Domain to retrain (repeatable: -d crypto -d nfl)"
    ),
    all_domains: bool = typer.Option(False, "--all", help="Retrain every configured domain"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Skip registry mutations"),
    config: str | None = typer.Option(
        "configs/autopilot.toml", "--config", help="Autopilot TOML config"
    ),
) -> None:
    """Train candidate(s), backtest vs production, promote winners to shadow."""
    from sibyl.autopilot.retrain_loop import run_once
    from sibyl.models.registry import ModelRegistry

    cfg = _load_config(config, dry_run, required=True)
    domains = _resolve_domain_list(domain, all_domains)
    registry = ModelRegistry()

    table = Table(title=f"Autopilot retrain ({'DRY RUN' if cfg.dry_run else 'LIVE'})")
    table.add_column("domain", style="cyan")
    table.add_column("decision")
    table.add_column("production")
    table.add_column("candidate")
    table.add_column("reason")

    for d in domains:
        try:
            outcome = run_once(d, cfg, registry)
        except Exception as exc:  # noqa: BLE001 — surface to operator
            console.print(f"[red]Failed retrain for {d}: {exc}[/]")
            continue
        _render_outcome_row(table, outcome)

    console.print(table)


@autopilot_app.command("canary")
def canary_cmd(
    domain: str | None = typer.Option(None, "--domain", "-d", help="Single domain to evaluate"),
    all_domains: bool = typer.Option(False, "--all", help="Evaluate every configured domain"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Skip registry mutations"),
    config: str | None = typer.Option(
        "configs/autopilot.toml", "--config", help="Autopilot TOML config"
    ),
) -> None:
    """Promote shadow_production -> production once age + canary metric clear."""
    from sibyl.autopilot.retrain_loop import canary_check
    from sibyl.models.registry import ModelRegistry

    cfg = _load_config(config, dry_run)
    domains = _resolve_domains(domain, all_domains)
    registry = ModelRegistry()

    table = Table(title=f"Autopilot canary ({'DRY RUN' if cfg.dry_run else 'LIVE'})")
    table.add_column("domain", style="cyan")
    table.add_column("decision")
    table.add_column("shadow")
    table.add_column("age (wks)", justify="right")
    table.add_column("reason")

    for d in domains:
        try:
            result = canary_check(d, cfg, registry)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Canary check failed for {d}: {exc}[/]")
            continue
        decision_style = {
            "promoted": "[green]promoted[/]",
            "hold": "[yellow]hold[/]",
            "no_shadow": "[dim]no shadow[/]",
        }.get(result.get("decision", ""), result.get("decision", ""))
        table.add_row(
            d,
            decision_style,
            result.get("shadow_id") or "-",
            f"{result.get('shadow_age_weeks', 0.0):.1f}",
            (result.get("reason") or "")[:80],
        )

    console.print(table)


@autopilot_app.command("shadow-ic-log")
def shadow_ic_log_cmd(
    domain: str = typer.Option("equities", "--domain", "-d", help="Domain (equities only)"),
    as_of: str | None = typer.Option(
        None, "--as-of", help="ISO end date for the settle window (default: today UTC)"
    ),
    max_points: int | None = typer.Option(
        None, "--max-points", help="Cap rebalances scored per horizon (default: full OOS window)"
    ),
    data_dir: str = typer.Option("data/equities", "--data", help="EquityDataStore base directory"),
) -> None:
    """Accrue live-settled rank-IC points for the production + shadow models (ADR-021 A5).

    Scores BOTH the production and current shadow_production model at each settle-able,
    out-of-sample rebalance and persists one model_performance_series rank-IC point per
    model per horizon — feeding the shadow→production live-confirmation gate, which is
    otherwise starved (no shadow series → INSUFFICIENT forever). Idempotent; run weekly.
    """
    from sibyl.autopilot.shadow_ic_logger import record_shadow_ic_series
    from sibyl.db import SibylDatabase
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    # from_env() reads DB_PASSWORD from the environment/.env; the bare constructor
    # defaults to an empty password and fails on any password-required deploy (gmk).
    db = SibylDatabase.from_env()
    summary = record_shadow_ic_series(
        db,
        registry,
        domain=domain,
        as_of_end=as_of,
        data_dir=data_dir,
        max_points_per_horizon=max_points,
    )
    d = summary.to_dict()
    errs = d["skipped_score_error"] + d["skipped_persist_error"]
    style = "red" if (d["total_written"] == 0 and errs) else "green"
    console.print(
        f"[bold]shadow-ic-log[/] prod={d['production_id']} shadow={d['shadow_id']} "
        f"→ wrote [{style}]{d['total_written']}[/] points "
        f"(skipped_no_ic={d['skipped_no_ic']}, score_err={d['skipped_score_error']}, "
        f"persist_err={d['skipped_persist_error']}, reason={d['reason']})"
    )
    for model_id, by_h in d["points_written"].items():
        console.print(f"  {model_id}: {by_h}")


def _format_metric(entry: ModelEntry | None, key: str) -> str:
    if entry is None:
        return "-"
    val = entry.metrics.get(key)
    if isinstance(val, (int, float)):
        return f"{float(val):.4f}"
    return "-"


@autopilot_app.command("compare")
def compare_cmd(
    domain: str = typer.Option(..., "--domain", "-d", help="Domain to query runs for"),
    last: int = typer.Option(5, "--last", "-n", help="How many recent runs to show"),
    tracking_uri: str | None = typer.Option(
        None, "--tracking-uri", help="Override MLFLOW_TRACKING_URI"
    ),
) -> None:
    """Print recent MLflow autopilot runs for a domain.

    Queries the ``sibyl-autopilot-<domain>`` MLflow experiment and renders
    a table of the ``--last N`` runs sorted by start time (newest first),
    showing candidate IC / Sharpe / decision side-by-side with production.
    """
    if domain not in _VALID_DOMAINS:
        console.print(f"[red]Unknown domain '{domain}'.[/] Valid: {', '.join(_VALID_DOMAINS)}")
        raise typer.Exit(1)

    try:
        import mlflow
        from mlflow.tracking import MlflowClient
    except ImportError:
        console.print(
            "[red]mlflow is not installed.[/] "
            "Install with `uv pip install mlflow` to use `compare`."
        )
        raise typer.Exit(1) from None

    if tracking_uri:
        mlflow.set_tracking_uri(tracking_uri)

    exp_name = f"sibyl-autopilot-{domain}"
    client = MlflowClient()
    experiment = client.get_experiment_by_name(exp_name)
    if experiment is None:
        console.print(f"[yellow]No MLflow experiment '{exp_name}' found.[/]")
        raise typer.Exit(0)

    runs = client.search_runs(
        experiment_ids=[experiment.experiment_id],
        order_by=["attributes.start_time DESC"],
        max_results=max(1, int(last)),
    )
    if not runs:
        console.print(f"[yellow]No runs logged yet for {domain}.[/]")
        raise typer.Exit(0)

    table = Table(title=f"Autopilot runs — {domain} (last {len(runs)})")
    table.add_column("run_id", style="cyan")
    table.add_column("candidate")
    table.add_column("cand IC", justify="right")
    table.add_column("cand Sharpe", justify="right")
    table.add_column("prod IC", justify="right")
    table.add_column("prod Sharpe", justify="right")
    table.add_column("decision")

    def _fmt(val: float | None) -> str:
        return f"{val:.4f}" if isinstance(val, (int, float)) else "-"

    decision_colors = {
        "promoted_to_shadow": "[green]promoted_to_shadow[/]",
        "promoted_to_production": "[green]promoted_to_production[/]",
        "rejected": "[yellow]rejected[/]",
        "train_failed": "[red]train_failed[/]",
    }

    for r in runs:
        metrics = r.data.metrics or {}
        tags = r.data.tags or {}
        params = r.data.params or {}
        decision_raw = tags.get("decision", "-")
        decision_style = decision_colors.get(decision_raw, decision_raw)
        table.add_row(
            r.info.run_id[:8],
            params.get("candidate_model_id", "-") or "-",
            _fmt(metrics.get("candidate_ic")),
            _fmt(metrics.get("candidate_sharpe")),
            _fmt(metrics.get("production_ic")),
            _fmt(metrics.get("production_sharpe")),
            decision_style,
        )

    console.print(table)


@autopilot_app.command("status")
def status_cmd(
    domain: str | None = typer.Option(None, "--domain", "-d", help="Single domain to inspect"),
) -> None:
    """Show production + shadow per domain with their key metrics."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    domains = [domain] if domain else list(_VALID_DOMAINS)

    table = Table(title="Autopilot status")
    table.add_column("domain", style="cyan")
    table.add_column("production")
    table.add_column("prod IC", justify="right")
    table.add_column("prod Sharpe", justify="right")
    table.add_column("shadow")
    table.add_column("shadow IC", justify="right")
    table.add_column("shadow Sharpe", justify="right")

    for d in domains:
        prod = registry.get_production(d)
        shadow = registry.get_shadow_production(d)
        table.add_row(
            d,
            prod.model_id if prod else "-",
            _format_metric(prod, "ic"),
            _format_metric(prod, "sharpe"),
            shadow.model_id if shadow else "-",
            _format_metric(shadow, "ic"),
            _format_metric(shadow, "sharpe"),
        )

    console.print(table)
