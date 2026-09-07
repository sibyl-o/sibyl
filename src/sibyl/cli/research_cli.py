"""Research sub-app command implementations."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def research_list_impl(
    status: str | None,
    category: str | None,
    domain: str | None,
    priority: int | None,
    phase: str | None,
) -> None:
    from sibyl.research.registry import ResearchRegistry

    if phase and priority is None:
        if phase == "p5":
            priority = 5

    registry = ResearchRegistry()
    entries = registry.list_items(
        status=status, category=category, domain=domain, priority=priority
    )

    if phase == "p1_p4":
        entries = [e for e in entries if e.priority <= 4]

    if not entries:
        console.print("[yellow]No research items found.[/]")
        return

    table = Table(title="Research Registry")
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("Cat")
    table.add_column("P", justify="right")
    table.add_column("Effort")
    table.add_column("EV")
    table.add_column("Domains")
    table.add_column("Status", style="bold")

    status_styles = {
        "proposed": "[dim]proposed[/]",
        "evaluating": "[yellow]evaluating[/]",
        "implementing": "[blue]implementing[/]",
        "implemented": "[green]implemented[/]",
        "rejected": "[red]rejected[/]",
        "deferred": "[dim italic]deferred[/]",
    }

    for e in entries:
        table.add_row(
            e.item_id,
            e.title,
            e.category,
            str(e.priority),
            e.effort,
            e.ev_impact,
            ", ".join(e.domains),
            status_styles.get(e.status, e.status),
        )
    console.print(table)


def research_show_impl(item_id: str) -> None:
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    entry = registry.get(item_id)
    if entry is None:
        console.print(f"[red]Research item '{item_id}' not found.[/]")
        raise typer.Exit(1)

    console.print(f"\n[bold]{entry.item_id}[/] -- {entry.title}")
    console.print(f"  Category: {entry.category}")
    console.print(f"  Status:   {entry.status}")
    console.print(f"  Priority: {entry.priority}")
    console.print(f"  Effort:   {entry.effort}")
    console.print(f"  EV:       {entry.ev_impact}")
    console.print(f"  Domains:  {', '.join(entry.domains)}")

    if entry.depends_on:
        console.print(f"  Depends:  {', '.join(entry.depends_on)}")
    if entry.blocks:
        console.print(f"  Blocks:   {', '.join(entry.blocks)}")
    if entry.new_deps:
        console.print(f"  New deps: {', '.join(entry.new_deps)}")
    if entry.notes_file:
        console.print(f"  Notes:    {entry.notes_file}")

    if entry.papers:
        console.print("\n[bold]Papers[/]")
        for p in entry.papers:
            title = p.get("title", "?")
            authors = p.get("authors", "?")
            year = p.get("year", "?")
            console.print(f"  - {title} ({authors}, {year})")
            if p.get("url"):
                console.print(f"    {p['url']}")

    if entry.code_targets:
        console.print("\n[bold]Code Targets[/]")
        ct_table = Table(show_header=True, box=None, padding=(0, 2))
        ct_table.add_column("File", style="cyan")
        ct_table.add_column("Symbol")
        ct_table.add_column("Action")
        ct_table.add_column("Notes")
        for ct in entry.code_targets:
            ct_table.add_row(
                ct.get("file", ""), ct.get("symbol", ""), ct.get("action", ""), ct.get("notes", "")
            )
        console.print(ct_table)

    if entry.benchmark:
        console.print("\n[bold]Benchmark[/]")
        bm_table = Table(show_header=False, box=None, padding=(0, 2))
        bm_table.add_column("Metric", style="cyan")
        bm_table.add_column("Value", justify="right")
        for k, v in entry.benchmark.items():
            bm_table.add_row(k, f"{v:.4f}" if isinstance(v, float) else str(v))
        console.print(bm_table)

    console.print(f"\n  Proposed:    {entry.proposed_at}")
    if entry.evaluated_at:
        console.print(f"  Evaluated:   {entry.evaluated_at}")
    if entry.implemented_at:
        sess = entry.implemented_in_session
        console.print(f"  Implemented: {entry.implemented_at} (session {sess})")


def research_roadmap_impl() -> None:
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    roadmap = registry.get_roadmap()
    if not roadmap:
        console.print("[yellow]No research items found.[/]")
        return

    phase_names = {
        1: "Quick Wins",
        2: "Calibration Upgrade",
        3: "Stacking & Regime Detection",
        4: "Advanced",
        5: "Deep Learning, Microstructure & LLM Signals",
    }
    status_icons = {
        "proposed": "[dim]\u25cb[/]",
        "evaluating": "[yellow]\u25d4[/]",
        "implementing": "[blue]\u25d1[/]",
        "implemented": "[green]\u25cf[/]",
        "superseded": "[dim strikethrough]\u25cf[/]",
    }

    for priority, items in roadmap.items():
        name = phase_names.get(priority, f"Phase {priority}")
        console.print(f"\n[bold]Phase {priority}: {name}[/]")
        for e in items:
            icon = status_icons.get(e.status, "\u25cb")
            deps = ""
            if e.depends_on:
                deps = f" [dim]\u2190 {', '.join(e.depends_on)}[/]"
            console.print(f"  {icon} {e.item_id} ({e.effort}/{e.ev_impact}){deps}")


def research_status_impl(item_id: str, new_status: str, session: int | None) -> None:
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    entry = registry.get(item_id)
    if entry is None:
        console.print(f"[red]Research item '{item_id}' not found.[/]")
        raise typer.Exit(1)

    old_status = entry.status
    kwargs: dict = {}
    if session is not None:
        kwargs["session"] = session
    registry.update_status(item_id, new_status, **kwargs)
    console.print(f"[cyan]{item_id}[/]: {old_status} -> [bold]{new_status}[/]")


def research_benchmark_impl(item_id: str, metrics: list[str]) -> None:
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    entry = registry.get(item_id)
    if entry is None:
        console.print(f"[red]Research item '{item_id}' not found.[/]")
        raise typer.Exit(1)

    benchmark: dict = {}
    for kv in metrics:
        if "=" not in kv:
            console.print(f"[red]Invalid metric format: '{kv}'. Use key=value.[/]")
            raise typer.Exit(1)
        k, _, v = kv.partition("=")
        try:
            benchmark[k] = float(v)
        except ValueError:
            benchmark[k] = v

    registry.add_benchmark(item_id, benchmark)
    console.print(f"[green]Benchmark recorded for {item_id}:[/]")
    for k, v in benchmark.items():
        console.print(f"  {k}: {v}")


def research_categories_impl() -> None:
    from sibyl.research.registry import ResearchRegistry

    registry = ResearchRegistry()
    stats = registry.get_category_stats()
    if not stats:
        console.print("[yellow]No research items found.[/]")
        return

    table = Table(title="Research Categories")
    table.add_column("Category", style="cyan")
    table.add_column("Total", justify="right")
    table.add_column("Implemented", justify="right", style="green")
    table.add_column("Proposed", justify="right", style="dim")
    table.add_column("Other", justify="right")

    for cat, counts in stats.items():
        total = sum(counts.values())
        impl = counts.get("implemented", 0)
        prop = counts.get("proposed", 0)
        other = total - impl - prop
        table.add_row(cat, str(total), str(impl), str(prop), str(other) if other else "")
    console.print(table)


def research_scout_impl(run: bool, status: bool, sources: bool) -> None:
    from sibyl.research.scout import ResearchScout

    scout = ResearchScout()

    if sources:
        if not scout.sources:
            console.print("[yellow]No sources configured.[/]")
            return
        table = Table(title="Configured Sources")
        table.add_column("Name", style="cyan")
        table.add_column("Type")
        table.add_column("Access")
        table.add_column("Interval (d)", justify="right")
        table.add_column("Domains")
        for s in scout.sources:
            table.add_row(
                s.name,
                s.type,
                s.access_method,
                str(s.check_interval_days),
                ", ".join(s.domain_focus),
            )
        console.print(table)
        return

    if status:
        if not scout._state:
            console.print("[yellow]No sweep history found.[/]")
            return
        table = Table(title="Scout Sweep History")
        table.add_column("Source", style="cyan")
        table.add_column("Last Checked")
        for name, ts in sorted(scout._state.items()):
            table.add_row(name, ts)
        console.print(table)
        return

    if run:
        due = scout.sources_due()
        if not due:
            console.print("[green]All sources are up to date.[/]")
            return
        console.print(f"[bold]Scanning {len(due)} due source(s)...[/]")
        results = scout.run_sweep()
        out = scout.write_pending(results)
        table = Table(title="Scout Sweep Results")
        table.add_column("Source", style="cyan")
        table.add_column("URLs", justify="right")
        table.add_column("Domains")
        table.add_column("Status")
        for r in results:
            if r.error:
                table.add_row(r.source, "0", "", f"[red]{r.error}[/]")
            else:
                table.add_row(r.source, str(len(r.urls)), ", ".join(r.domain_focus), "[green]OK[/]")
        console.print(table)
        console.print(f"\n[dim]Results written to {out}[/]")
        return

    console.print("[yellow]Use --run, --status, or --sources. See --help.[/]")


# ---- research_queue commands (idle-compute research loop) -------------


def queue_enqueue_impl(kind: str, payload_json: str, priority: int) -> None:
    """sibyl research queue enqueue <kind> <payload-json> --priority N."""
    import json

    from sibyl.research.queue import VALID_KINDS, ResearchQueue

    if kind not in VALID_KINDS:
        console.print(f"[red]invalid kind: {kind}[/] (valid: {sorted(VALID_KINDS)})")
        raise typer.Exit(2)
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as e:
        console.print(f"[red]invalid JSON payload:[/] {e}")
        raise typer.Exit(2)
    if not isinstance(payload, dict):
        console.print(f"[red]payload must be a JSON object, got {type(payload).__name__}[/]")
        raise typer.Exit(2)
    tid = ResearchQueue().enqueue(kind, payload, priority=priority)
    console.print(f"[green]enqueued ticket {tid}[/] kind={kind} priority={priority}")


def queue_claim_impl(kinds: list[str] | None, json_out: bool) -> None:
    """sibyl research queue claim --kind AUDIT [--kind HYPO] --json.

    Exits 0 with claimed-ticket JSON on stdout. Exits 99 (no-content) when
    queue is empty for the requested kinds — shell scripts use this to
    short-circuit cleanly.
    """
    import json
    from dataclasses import asdict

    from sibyl.research.queue import VALID_KINDS, ResearchQueue

    selected = list(kinds) if kinds else sorted(VALID_KINDS)
    for k in selected:
        if k not in VALID_KINDS:
            console.print(f"[red]invalid kind: {k}[/]")
            raise typer.Exit(2)
    ticket = ResearchQueue().claim_next(kinds=selected)
    if ticket is None:
        if json_out:
            print(json.dumps({"empty": True, "kinds": selected}))
        else:
            console.print(f"[yellow]no queued tickets for kinds={selected}[/]")
        raise typer.Exit(99)
    payload = asdict(ticket)
    # Convert datetimes to ISO strings for JSON serialization.
    for k in ("created_at", "claimed_at", "completed_at"):
        if payload.get(k) is not None:
            payload[k] = payload[k].isoformat()
    if json_out:
        print(json.dumps(payload, default=str))
    else:
        console.print(f"[green]claimed ticket {ticket.ticket_id}[/] kind={ticket.kind}")
        console.print(f"  payload: {ticket.payload}")
        console.print(f"  worker: {ticket.claimed_by}")


def queue_complete_impl(
    ticket_id: int,
    outcome_json: str,
    evidence_uri: str | None,
) -> None:
    """sibyl research queue complete <ticket_id> --outcome <json> [--evidence URI]."""
    import json

    from sibyl.research.queue import ResearchQueue

    try:
        outcome = json.loads(outcome_json)
    except json.JSONDecodeError as e:
        console.print(f"[red]invalid JSON outcome:[/] {e}")
        raise typer.Exit(2)
    if not isinstance(outcome, dict):
        console.print("[red]outcome must be a JSON object[/]")
        raise typer.Exit(2)
    ResearchQueue().complete(ticket_id, outcome, evidence_uri=evidence_uri)
    console.print(f"[green]completed ticket {ticket_id}[/]")


def queue_fail_impl(ticket_id: int, error_message: str, retry: bool) -> None:
    """sibyl research queue fail <ticket_id> --error MSG [--retry]."""
    from sibyl.research.queue import ResearchQueue

    ResearchQueue().fail(ticket_id, error_message, retry=retry)
    label = "retried" if retry else "failed"
    console.print(f"[yellow]{label} ticket {ticket_id}[/]: {error_message}")


def queue_list_impl(
    status: str | None,
    kind: str | None,
    limit: int,
    json_out: bool,
) -> None:
    """sibyl research queue list [--status S] [--kind K] [--limit N]."""
    import json
    from dataclasses import asdict

    from sibyl.research.queue import ResearchQueue

    tickets = ResearchQueue().list_tickets(status=status, kind=kind, limit=limit)
    if json_out:
        rows = []
        for t in tickets:
            r = asdict(t)
            for k in ("created_at", "claimed_at", "completed_at"):
                if r.get(k) is not None:
                    r[k] = r[k].isoformat()
            rows.append(r)
        print(json.dumps(rows, default=str))
        return
    if not tickets:
        console.print(f"[yellow]no tickets matching status={status} kind={kind}[/]")
        return
    table = Table(title=f"Research Queue (last {len(tickets)})")
    table.add_column("ID", justify="right", style="cyan")
    table.add_column("Kind")
    table.add_column("Status", style="bold")
    table.add_column("Priority", justify="right")
    table.add_column("Created")
    table.add_column("Worker")
    for t in tickets:
        table.add_row(
            str(t.ticket_id),
            t.kind,
            t.status,
            str(t.priority),
            t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
            (t.claimed_by or "-")[:30],
        )
    console.print(table)


def queue_stats_impl(window_hours: int, json_out: bool) -> None:
    """sibyl research queue stats [--window-hours N]."""
    import json

    from sibyl.research.queue import ResearchQueue

    s = ResearchQueue().stats(window_hours=window_hours)
    if json_out:
        print(json.dumps(s))
        return
    if not s:
        console.print(f"[yellow]no tickets in last {window_hours}h[/]")
        return
    table = Table(title=f"Queue Stats — last {window_hours}h")
    table.add_column("Kind", style="cyan")
    statuses = sorted({st for kind_stats in s.values() for st in kind_stats})
    for st in statuses:
        table.add_column(st, justify="right")
    for kind in sorted(s):
        row = [kind] + [str(s[kind].get(st, 0)) for st in statuses]
        table.add_row(*row)
    console.print(table)


def queue_cancel_impl(ticket_id: int) -> None:
    """sibyl research queue cancel <ticket_id>."""
    from sibyl.research.queue import ResearchQueue

    ResearchQueue().cancel(ticket_id)
    console.print(f"[yellow]cancelled ticket {ticket_id}[/]")


def queue_reclaim_impl(
    claimed_timeout_s: int | None,
    in_progress_timeout_s: int | None,
    max_retries: int | None,
    limit: int | None,
    json_out: bool,
) -> None:
    """sibyl research queue reclaim — recover tickets orphaned by crashed workers.

    Requeues tickets stuck in claimed/in_progress past their age fence
    (presumed-crashed worker), or dead-letters them to status='failed'
    once retry_count hits max_retries. Driven on a cadence by
    sibyl-research-reclaim.timer; also runs opportunistically inside
    claim_next. Omitted options fall back to the SIBYL_RESEARCH_* env
    defaults baked into ResearchQueue.reclaim_stale.
    """
    import json

    from sibyl.research.queue import ResearchQueue

    kwargs: dict = {}
    if claimed_timeout_s is not None:
        kwargs["claimed_timeout_s"] = claimed_timeout_s
    if in_progress_timeout_s is not None:
        kwargs["in_progress_timeout_s"] = in_progress_timeout_s
    if max_retries is not None:
        kwargs["max_retries"] = max_retries
    if limit is not None:
        kwargs["limit"] = limit

    result = ResearchQueue().reclaim_stale(**kwargs)
    if json_out:
        print(json.dumps(result))
        return
    requeued = result["requeued"]
    dead = result["dead_lettered"]
    if not requeued and not dead:
        console.print("[green]no stale claims to reclaim[/]")
        return
    console.print(
        f"[yellow]reclaimed {len(requeued)} stale ticket(s)[/] -> requeued "
        f"{requeued}; [red]dead-lettered {len(dead)}[/] {dead}"
    )


# ---- research promote (4-gate check before status transition) ---------


def queue_promote_impl(
    model_id: str,
    target_status: str,
    force: bool,
    skip_streak: bool,
    *,
    bypass_offline_gate: bool = False,
) -> None:
    """sibyl research promote <model_id> --to shadow_production|production [--force].

    Enforces the 4 promotion gates from the plan:
      1. Model exists in registry
      2. EquityTournament shows mean_ic > baseline + delta
      3. consecutive_lead_rounds >= promotion_streak_required
      4. deflated_sharpe >= 0.5

    --force bypasses gates 2-4 (admin escape hatch). Gate 1 always
    enforced.
    """
    from sibyl.models.registry import ModelRegistry
    from sibyl.research.tournament import EquityTournament

    if target_status not in {"shadow_production", "production", "deprecated"}:
        console.print(
            f"[red]invalid target status: {target_status}[/] "
            f"(use shadow_production|production|deprecated)"
        )
        raise typer.Exit(2)

    # Gate 1: model exists
    registry = ModelRegistry()
    entry = registry.get(model_id) if hasattr(registry, "get") else None
    if entry is None:
        # Fall back to entries dict
        entry = registry._entries.get(model_id) if hasattr(registry, "_entries") else None
    if entry is None:
        console.print(f"[red]Gate 1 FAIL[/]: model_id {model_id!r} not in registry")
        raise typer.Exit(3)
    console.print(f"[green]Gate 1 PASS[/]: model exists, current status={entry.status}")

    if force:
        console.print("[yellow]--force: bypassing tournament gates 2-4[/]")
        from sibyl.domains.crypto.offline_gate import enforce_offline_gate_or_bypass

        allowed, gate_reason = enforce_offline_gate_or_bypass(
            model_id,
            getattr(entry, "path", ""),
            target_status,
            bypass=bypass_offline_gate,
            actor="cli",
        )
        if not allowed:
            console.print(f"[red]REFUSED[/]: offline gate blocked {model_id}: {gate_reason}")
            raise typer.Exit(1)
        registry.promote(model_id, to_status=target_status)
        console.print(f"[green]promoted[/] {model_id} → {target_status}")
        return

    # Gates 2-4: tournament leaderboard
    tournament = EquityTournament()
    board = tournament.compute_leaderboard()
    leaderboard = {e.challenger_name: e for e in board}
    if model_id not in leaderboard:
        console.print(
            f"[red]Gate 2 FAIL[/]: {model_id} not in tournament leaderboard "
            f"(register with EquityTournament + record rounds first, or use --force)"
        )
        raise typer.Exit(4)
    entry_lb = leaderboard[model_id]

    failures: list[str] = []
    if entry_lb.mean_ic is None:
        failures.append("Gate 2 FAIL: mean_ic is None (insufficient rounds)")
    elif tournament.baseline_ic is None:
        # `baseline_ic` became `float | None` under ADR-028: a bar with no
        # resolvable provenance is reported as absent rather than substituted
        # with a fossil. A gate with no threshold is a FAILURE, not a pass —
        # this is the promotion path.
        failures.append(
            "Gate 2 FAIL: no baseline bar could be resolved — refusing to "
            "compare against an unknown threshold"
        )
    else:
        baseline = tournament.baseline_ic + tournament.promotion_ic_delta
        if entry_lb.mean_ic <= baseline:
            failures.append(
                f"Gate 2 FAIL: mean_ic={entry_lb.mean_ic:.4f} <= baseline+delta={baseline:.4f}"
            )
        else:
            console.print(
                f"[green]Gate 2 PASS[/]: mean_ic={entry_lb.mean_ic:.4f}"
                f" > baseline+delta={baseline:.4f}"
            )

    if not skip_streak:
        if entry_lb.consecutive_lead_rounds < tournament.promotion_streak_required:
            failures.append(
                f"Gate 3 FAIL: streak={entry_lb.consecutive_lead_rounds} < "
                f"required={tournament.promotion_streak_required}"
            )
        else:
            console.print(f"[green]Gate 3 PASS[/]: streak={entry_lb.consecutive_lead_rounds}")
    else:
        console.print("[yellow]--skip-streak: bypassing Gate 3[/]")

    if entry_lb.deflated_sharpe is None or entry_lb.deflated_sharpe < 0.5:
        dsr_str = (
            f"{entry_lb.deflated_sharpe:.3f}" if entry_lb.deflated_sharpe is not None else "None"
        )
        failures.append(f"Gate 4 FAIL: deflated_sharpe={dsr_str} < 0.5")
    else:
        console.print(f"[green]Gate 4 PASS[/]: deflated_sharpe={entry_lb.deflated_sharpe:.3f}")

    if failures:
        for f in failures:
            console.print(f"[red]{f}[/]")
        console.print("\n[red]PROMOTION DENIED[/] — fix gates above or use --force")
        raise typer.Exit(5)

    # All 4 gates passed → request Telegram confirmation before writing
    # the registry change. Operator confirms; the chat-ops consumer (or
    # an inline poll) executes the registry.promote call.
    from sibyl.chat_ops.actions import ChatActions

    payload = {
        "model_id": model_id,
        "target_status": target_status,
        "current_status": entry.status,
        "mean_ic": entry_lb.mean_ic,
        "deflated_sharpe": entry_lb.deflated_sharpe,
        "consecutive_lead_rounds": entry_lb.consecutive_lead_rounds,
    }
    # Advisory: annotate with the operator-approval prediction (Honcho
    # analog). Never auto-confirms — ADR-005 operator sign-off preserved.
    from sibyl.learning.operator_model import annotate_promotion_payload

    annotate_promotion_payload(payload)
    aid = ChatActions().request("PROMOTE", payload, expires_in_seconds=900)
    console.print(
        f"[bold yellow]All 4 gates passed.[/] Telegram approval requested (action {aid}). "
        "Confirm within 15 minutes."
    )
    import json as _json

    print(_json.dumps({"action_id": aid, "model_id": model_id, "target_status": target_status}))


# ---- offline gate inspection (read-only) -------------------------------


def offline_gate_impl(model_dir: str, min_folds: int = 4) -> None:
    """sibyl research offline-gate <model_dir> [--min-folds N].

    READ-ONLY inspection of the crypto Phase-2 offline directional-skill
    gate verdict for a model_dir -- the same verdict
    `enforce_offline_gate_or_bypass` consults on a manual `research promote`.
    Lets an operator whose promote was REFUSED see exactly why: which
    failure mode tripped, how many usable folds, and the mean delta-Brier /
    one-sided CI the verdict was computed from. Never mutates the registry.
    Exits 0 if admitted, else 1.
    """
    from sibyl.domains.crypto.offline_gate import evaluate_crypto_offline_gate

    verdict = evaluate_crypto_offline_gate(model_dir, min_folds=min_folds)

    verdict_style = "green" if verdict.admitted else "red"
    mean_db = f"{verdict.mean_delta_brier:.4f}" if verdict.mean_delta_brier is not None else "—"
    ci_low = f"{verdict.ci_low:.4f}" if verdict.ci_low is not None else "—"

    console.print(f"\n[bold]Offline gate verdict[/] -- {model_dir}")
    console.print(f"  admitted:         [{verdict_style}]{verdict.admitted}[/]")
    console.print(f"  reason:           {verdict.reason}")
    console.print(f"  n_folds:          {verdict.n_folds}")
    console.print(f"  mean_delta_brier: {mean_db}")
    console.print(f"  ci_low:           {ci_low}")

    if not verdict.admitted:
        raise typer.Exit(1)
    raise typer.Exit(0)


# ---- auto-promote (strict gates → shadow_production, informs not gates) ----


def auto_promote_impl(
    *,
    dry_run: bool,
    dsr_floor: float,
    streak_required: int,
    ic_delta_required: float,
) -> None:
    """sibyl research auto-promote [--dry-run].

    Drives the closed-loop flywheel: leaderboard → strict-gate check →
    registry promotion + audit + Telegram announcement. Designed to run
    as the last step of `09-research-tournament.sh` (after scoring).
    """
    from sibyl.models.registry import ModelRegistry
    from sibyl.research.tournament import EquityTournament

    tournament = EquityTournament()
    leaderboard = tournament.compute_leaderboard()

    # Dry-run: just print eligibility for every entry, no I/O.
    if dry_run:
        table = Table(title="Auto-promote dry-run")
        table.add_column("Challenger", style="cyan")
        table.add_column("DSR", justify="right")
        table.add_column("Streak", justify="right")
        table.add_column("Mean IC", justify="right")
        table.add_column("Verdict", style="bold")
        for entry in leaderboard:
            eligible, reason = tournament.is_auto_promotable(
                entry,
                dsr_floor=dsr_floor,
                streak_required=streak_required,
                ic_delta_required=ic_delta_required,
            )
            verdict = "[green]ELIGIBLE[/]" if eligible else f"[yellow]skip[/] ({reason})"
            table.add_row(
                entry.challenger_name,
                f"{entry.deflated_sharpe:.3f}" if entry.deflated_sharpe is not None else "—",
                str(entry.consecutive_lead_rounds),
                f"{entry.mean_ic:.4f}" if entry.mean_ic is not None else "—",
                verdict,
            )
        console.print(table)
        return

    registry = ModelRegistry()
    decisions = tournament.auto_promote_eligible(
        leaderboard,
        registry,
        dsr_floor=dsr_floor,
        streak_required=streak_required,
        ic_delta_required=ic_delta_required,
    )
    promoted = [d for d in decisions if d.promoted]
    skipped = [d for d in decisions if not d.promoted]

    # Audit trail entry per promotion. Best-effort.
    if promoted:
        try:
            from sibyl.monitoring.audit_trail import AuditTrail

            audit = AuditTrail.get_instance()
            for d in promoted:
                audit.log_operator_override(
                    override_type="auto_promotion",
                    reason=(
                        f"auto-promoted {d.model_id} to shadow_production "
                        f"(challenger={d.challenger_name}, gate={d.reason})"
                    ),
                    context={
                        "actor": "auto:tournament",
                        "challenger": d.challenger_name,
                        "model_id": d.model_id,
                        "target_status": "shadow_production",
                    },
                )
        except Exception:  # noqa: BLE001
            console.print(
                "[yellow]audit_trail log failed — promotion still recorded in registry[/]"
            )

    # Telegram announcement. Informs, doesn't gate. Failures don't block.
    if promoted:
        try:
            from sibyl.chat_ops.telegram_sender import send_telegram_text

            lines = [
                f"*Auto-promoted {len(promoted)} model(s) to shadow_production*",
                "",
                "_Operator: 24h rollback window via `sibyl chatops request DEPRECATE` or `/halt`._",
                "",
            ]
            for d in promoted:
                lines.append(f"• `{d.model_id}` (challenger: {d.challenger_name})")
            send_telegram_text("\n".join(lines))
        except Exception:  # noqa: BLE001
            console.print("[yellow]Telegram announcement failed — promotions recorded[/]")

    # Console summary.
    if promoted:
        promoted_table = Table(title=f"Auto-promoted ({len(promoted)})")
        promoted_table.add_column("Challenger", style="cyan")
        promoted_table.add_column("Model ID", style="green")
        promoted_table.add_column("Reason", style="dim")
        for d in promoted:
            promoted_table.add_row(d.challenger_name, d.model_id or "—", d.reason)
        console.print(promoted_table)
    else:
        console.print("[dim]no challengers met the strict gates[/]")
    if skipped:
        console.print(f"[dim]{len(skipped)} skipped (insufficient gate scores)[/]")

    # JSON last line for programmatic consumers (cron + tests).
    import json as _json

    print(
        _json.dumps(
            {
                "promoted": [
                    {
                        "challenger_name": d.challenger_name,
                        "model_id": d.model_id,
                        "reason": d.reason,
                    }
                    for d in promoted
                ],
                "skipped_count": len(skipped),
            }
        )
    )
