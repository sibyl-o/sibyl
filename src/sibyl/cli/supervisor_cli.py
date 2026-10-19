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
    import os

    from sibyl.supervisor.watcher import SupervisorWatcher

    config = _load_supervisor_config()
    if dry_run:
        config.dry_run = True

    # If the architect daemon is currently driving the cycle (fresh
    # heartbeat under data_dir), this timer-driven invocation is a
    # double-runner — skip to keep the orchestrator unified.
    # Set SIBYL_SUPERVISOR_FORCE=1 to bypass (manual debugging).
    if not os.environ.get("SIBYL_SUPERVISOR_FORCE"):
        try:
            from sibyl.architect.heartbeat import (
                DEFAULT_STALE_AFTER_S,
                is_active,
                read_heartbeat,
            )

            data_dir = getattr(config, "data_dir", None) or "data"
            if is_active(data_dir, max_age_s=DEFAULT_STALE_AFTER_S):
                hb = read_heartbeat(data_dir) or {}
                console.print(
                    "[dim]Architect heartbeat fresh "
                    f"(tick={hb.get('tick')}, ts={hb.get('ts')}); "
                    "supervisor-watch skipping cycle.[/]"
                )
                return
        except Exception:  # noqa: BLE001 — never block the watch path
            pass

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


def outcomes_impl(ledger_path: str) -> None:
    """Render the per (domain, trigger) outcome ledger summary."""
    from sibyl.supervisor.outcome_ledger import load_ledger, summarize

    rows = load_ledger(ledger_path)
    if not rows:
        console.print(f"[yellow]No rows in ledger at {ledger_path}[/]")
        return

    summary = summarize(rows)
    table = Table(title=f"Intervention Outcomes — {len(rows)} rows from {ledger_path}")
    table.add_column("Domain", style="cyan")
    table.add_column("Trigger")
    table.add_column("N", justify="right")
    table.add_column("Improved", style="green", justify="right")
    table.add_column("Worsened", style="red", justify="right")
    table.add_column("Neutral", justify="right")
    table.add_column("Improve %", justify="right")
    table.add_column("ΔDD", justify="right")
    table.add_column("ΔEquity ($)", justify="right")
    for key, b in sorted(summary.items()):
        domain, trigger = key.split(":", 1)
        table.add_row(
            domain,
            trigger,
            str(b["n"]),
            str(b["improved"]),
            str(b["worsened"]),
            str(b["neutral"]),
            f"{b['improve_rate'] * 100:5.1f}",
            f"{b['mean_dd_delta'] * 100:+5.2f}%",
            f"{b['mean_equity_delta_cents'] / 100:+9.2f}",
        )
    console.print(table)


def backfill_outcomes_impl(dry_run: bool) -> None:
    """Re-evaluate every pending intervention against the current watcher cycle.

    Loads the current per-domain metrics straight from the paper-state files
    (without running a full watch cycle, which would also record new
    interventions), then calls ``InterventionTracker.evaluate_pending`` —
    which writes ledger rows for every pending intervention whose
    per-trigger horizon has elapsed. Idempotent on the natural key.
    """
    from sibyl.supervisor.intervention_tracker import InterventionTracker
    from sibyl.supervisor.state import locked_state
    from sibyl.supervisor.watcher import _load_paper_states

    config = _load_supervisor_config()
    metrics = _load_paper_states(Path(config.state_path).parent)
    tracker = InterventionTracker()

    if dry_run:
        from datetime import UTC, datetime, timedelta

        from sibyl.supervisor.outcome_ledger import horizon_hours_for
        from sibyl.supervisor.state import SupervisorState

        state_ro = SupervisorState.load(config.state_path)
        now = datetime.now(UTC)
        eligible = 0
        for iv in state_ro.interventions:
            if iv.outcome != "pending":
                continue
            try:
                age = now - datetime.fromisoformat(iv.timestamp)
            except ValueError:
                eligible += 1
                continue
            if age >= timedelta(hours=horizon_hours_for(iv.trigger)):
                eligible += 1
        console.print(
            f"[yellow]DRY RUN:[/] {eligible} pending interventions ready for evaluation"
            f" ({len(state_ro.interventions)} total in state)"
        )
        return

    with locked_state(config.state_path) as state:
        n = tracker.evaluate_pending(state, metrics)

    console.print(
        f"[green]Backfill complete:[/] evaluated {n} interventions; "
        f"ledger at data/intervention_outcomes.jsonl"
    )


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

    # Fail loud on an AUTH failure only, and only AFTER the heuristic digest is
    # written: readers of supervisor_digest.json still get a digest, while the
    # oneshot unit goes `failed` so the failed-unit scanners (service-failure
    # digest, dashboard INC triage) surface it. A transient model error stays
    # exit 0 — the heuristic is the designed degradation for that.
    llm_error = result.get("llm_error")
    if isinstance(llm_error, dict) and llm_error.get("kind") == "auth":
        detail = llm_error.get("detail", "")
        console.print(f"\n  [red]LLM auth failure — heuristic digest written: {detail}[/]")
        raise typer.Exit(1)


def service_failure_digest_impl(
    *,
    pattern: str,
    journal_tail_n: int,
    dry_run: bool,
) -> None:
    """Walk failed Sibyl systemd units; enqueue OPS_TICKETs (de-duped)."""
    from sibyl.research.service_failure_digest import run_digest

    queue = None
    if not dry_run:
        try:
            from sibyl.research.queue import ResearchQueue

            queue = ResearchQueue()
        except Exception as exc:  # noqa: BLE001 — surface, don't crash
            console.print(f"[red]Cannot reach research_queue:[/] {exc}")
            raise typer.Exit(2) from exc

    summary = run_digest(
        pattern=pattern,
        journal_tail_n=journal_tail_n,
        queue=queue,
        dry_run=dry_run,
    )

    units_failing = summary.get("units_failing", [])
    console.print(
        f"\n[bold]Service-failure digest[/] ({'[yellow]DRY RUN[/]' if dry_run else 'live'})"
    )
    console.print(f"  Units scanned matching {pattern!r}")
    console.print(f"  Failing units: {len(units_failing)}")
    if units_failing:
        for u in units_failing:
            console.print(f"    [red]✗[/] {u}")
    console.print(f"  Tickets enqueued: {summary['enqueued']}")
    console.print(f"  Skipped (existing open ticket): {summary['skipped_existing']}")
    stale = summary.get("skipped_stale_recurrence", 0)
    if stale:
        console.print(f"  Skipped (stale recurrence, already resolved): {stale}")
    if summary["ticket_ids"]:
        console.print(f"  ticket_ids: {summary['ticket_ids']}")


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
