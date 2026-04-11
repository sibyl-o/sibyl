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
