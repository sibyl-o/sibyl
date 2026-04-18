"""Supervisor sub-app command implementations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def _load_supervisor_config() -> Any:
    """Load supervisor config from configs/supervisor.toml."""
    from sibyl.supervisor.config import RemoteTrainingConfig, SupervisorConfig

    toml_path = Path("configs/supervisor.toml")
    if not toml_path.exists():
        return SupervisorConfig()

    try:
        import tomli
    except ImportError:
        import tomllib as tomli  # type: ignore[no-redef]

    data = tomli.loads(toml_path.read_text())
    section = data.get("supervisor", {})

    cooldown = section.pop("domain_cooldown_hours", None)
    remote_raw = section.pop("remote_training", None)

    cfg = SupervisorConfig(**{k: v for k, v in section.items() if hasattr(SupervisorConfig, k)})
    if cooldown:
        cfg.domain_cooldown_hours = cooldown
    if remote_raw:
        cfg.remote_training = RemoteTrainingConfig(**remote_raw)
    return cfg


def watch_impl(dry_run: bool) -> None:
    from sibyl.supervisor.watcher import SupervisorWatcher

    config = _load_supervisor_config()
    if dry_run:
        config.dry_run = True

    # Opportunistic Festina staleness probe: construct one if the
    # supervisor package imports cleanly. Absence (dry runs, test envs,
    # pre-migration deployments) surfaces as festina.enabled=False in
    # the summary rather than a hard failure.
    festina_probe = _try_construct_festina_probe()

    watcher = SupervisorWatcher(config=config, festina_probe=festina_probe)
    summary = watcher.run_cycle()

    console.print(f"\n[bold]Supervisor Watch[/] @ {summary['timestamp']}")
    console.print(f"  Domains scanned: {', '.join(summary['domains_scanned']) or 'none'}")
    if summary["new_refits"]:
        console.print(f"  [yellow]New refits queued: {', '.join(summary['new_refits'])}[/]")
    if summary["emergencies"]:
        console.print(f"  [red]Emergencies: {', '.join(summary['emergencies'])}[/]")
    console.print(f"  Pending refits: {summary['pending_refits']}")

    festina = summary.get("festina", {})
    if festina.get("enabled"):
        if festina.get("probe_error"):
            console.print(f"  [yellow]Festina probe error:[/] {festina['message']}")
        elif festina.get("is_stale"):
            console.print(f"  [red]Festina staleness:[/] {festina['message']}")
        else:
            console.print(f"  [green]Festina:[/] {festina['message']}")

    metrics = summary.get("domain_metrics", {})
    if metrics:
        table = Table(title="Domain Metrics")
        table.add_column("Domain", style="cyan")
        table.add_column("Equity")
        table.add_column("Drawdown")
        table.add_column("Trades")
        table.add_column("Win Rate")
        for domain, m in sorted(metrics.items()):
            table.add_row(
                domain,
                f"${m['equity_cents'] / 100:.0f}",
                f"{m['drawdown_pct']:.1%}",
                str(m["trade_count"]),
                f"{m['win_rate']:.1%}" if m["trade_count"] > 0 else "N/A",
            )
        console.print(table)


def _try_construct_festina_probe():
    """Best-effort FestinaStalenessCheck construction.

    Mirrors the festina_cli._try_construct_event_bus pattern: return None
    if construction fails so the watcher surfaces `festina.enabled=False`
    rather than crashing on deployments without the festina_runs table.
    """
    try:
        from sibyl.supervisor.festina_check import FestinaStalenessCheck

        return FestinaStalenessCheck()
    except Exception:  # noqa: BLE001 — opportunistic; silent fall-through
        return None


def supervisor_status_impl() -> None:
    from sibyl.supervisor.intervention_tracker import InterventionTracker
    from sibyl.supervisor.state import SupervisorState

    config = _load_supervisor_config()
    state = SupervisorState.load(config.state_path)

    console.print("\n[bold]Supervisor Status[/]")
    console.print(f"  Last watch: {state.last_watch_cycle or 'never'}")
    console.print(f"  Last analysis: {state.last_analysis or 'never'}")

    if state.pending_refits:
        table = Table(title="Pending Refits")
        table.add_column("Domain", style="cyan")
        table.add_column("Reason")
        table.add_column("Confidence")
        table.add_column("Posterior")
        table.add_column("Obs")
        table.add_column("Queued")
        for r in state.pending_refits:
            table.add_row(
                r.domain,
                r.reason,
                f"{r.confidence:.2f}",
                f"{r.accuracy_posterior:.3f}",
                str(r.n_observations),
                r.queued_at[:19],
            )
        console.print(table)
    else:
        console.print("  [green]No pending refits[/]")

    if state.active_retraining:
        console.print(
            f"  [yellow]Active retrain: {state.active_retraining.get('domain')} "
            f"(started {state.active_retraining.get('started_at', '?')[:19]})[/]",
        )

    active_cooldowns = {
        d: t for d, t in state.domain_cooldowns.items() if state.is_cooldown_active(d)
    }
    if active_cooldowns:
        console.print("\n  [dim]Active cooldowns:[/]")
        for domain, until in sorted(active_cooldowns.items()):
            console.print(f"    {domain}: until {until[:19]}")

    recent = state.refit_history[-5:]
    if recent:
        table = Table(title="Recent Refits (last 5)")
        table.add_column("Domain", style="cyan")
        table.add_column("Status")
        table.add_column("Completed")
        for h in recent:
            table.add_row(
                h.get("domain", "?"), h.get("status", "?"), h.get("completed_at", "?")[:19]
            )
        console.print(table)

    track = InterventionTracker.summarize_track_record(state.interventions)
    if track:
        table = Table(title="Intervention Track Record")
        table.add_column("Trigger", style="cyan")
        table.add_column("Improved", style="green")
        table.add_column("Worsened", style="red")
        table.add_column("Neutral")
        table.add_column("Pending", style="dim")
        for trigger, counts in sorted(track.items()):
            table.add_row(
                trigger,
                str(counts.get("improved", 0)),
                str(counts.get("worsened", 0)),
                str(counts.get("neutral", 0)),
                str(counts.get("pending", 0)),
            )
        console.print(table)


def retrain_impl(dry_run: bool) -> None:
    from sibyl.supervisor.retrainer import SupervisorRetrainer

    config = _load_supervisor_config()
    if dry_run:
        config.dry_run = True
    retrainer = SupervisorRetrainer(config=config)
    result = retrainer.process_queue()

    status_str = result.get("status", "unknown")
    if status_str == "deployed":
        console.print(f"[green]Deployed new model for {result['domain']}[/]")
    elif status_str == "dry_run":
        console.print(
            f"[yellow]DRY RUN: would retrain {result['domain']}[/]\n"
            f"  Reason: {result.get('reason')}\n"
            f"  Command: {result.get('command')}",
        )
    elif status_str == "empty":
        console.print("[dim]No pending refits to process[/]")
    elif status_str == "busy":
        console.print(f"[yellow]{result.get('detail')}[/]")
    else:
        console.print(f"[red]Retrain {status_str}: {result.get('detail', '')}[/]")


def digest_impl() -> None:
    from sibyl.llm_budget import LLMBudgetTracker
    from sibyl.supervisor.analyst import SupervisorAnalyst

    config = _load_supervisor_config()
    budget = LLMBudgetTracker()
    analyst = SupervisorAnalyst(config=config, budget=budget)
    result = analyst.generate_digest()

    console.print(f"\n[bold]Supervisor Digest[/] ({result.get('generated_at', '')[:19]})")
    console.print(f"  LLM: {'yes' if result.get('used_llm') else 'no (heuristic)'}")

    if result.get("daily_summary"):
        console.print(f"\n  {result['daily_summary']}")

    diag = result.get("diagnosis", [])
    if diag:
        console.print("\n  [bold]Diagnosis:[/]")
        for d in diag:
            console.print(
                f"    [{d.get('domain')}] {d.get('issue')} "
                f"(cause: {d.get('likely_cause')}, conf={d.get('confidence', 0):.1f})",
            )

    recs = result.get("recommendations", [])
    if recs:
        console.print("\n  [bold]Recommendations:[/]")
        for r in recs:
            console.print(
                f"    [{r.get('priority', '?')}] {r.get('action')} "
                f"{r.get('domain')}: {r.get('reasoning')}",
            )

    if result.get("meta_observations"):
        console.print(f"\n  [dim]Meta: {result['meta_observations']}[/]")


def approve_impl(domain: str) -> None:
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    staged = registry.list_all(domain=domain, status="staging")
    if not staged:
        console.print(f"[red]No staged models found for {domain}[/]")
        raise typer.Exit(1)

    model = staged[-1]
    registry.promote(model.model_id, to_status="production")
    console.print(f"[green]Promoted {model.model_id} to production[/]")


def rollback_impl(domain: str) -> None:
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry()
    deprecated = registry.list_all(domain=domain, status="deprecated")
    if not deprecated:
        console.print(f"[red]No deprecated models found for {domain}[/]")
        raise typer.Exit(1)

    prev = deprecated[-1]
    registry.promote(prev.model_id, to_status="production")
    console.print(f"[green]Rolled back to {prev.model_id}[/]")
