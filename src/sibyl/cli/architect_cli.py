"""Architect command implementation."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def architect_impl(
    action: str,
    once: bool,
    dry_run: bool,
    config_path: str,
    query: str,
) -> None:
    import asyncio

    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]

    from sibyl.architect.config import ArchitectConfig
    from sibyl.architect.daemon import ArchitectDaemon

    cfg = ArchitectConfig()
    config_file = Path(config_path)
    if config_file.exists():
        with config_file.open("rb") as f:
            toml_data = tomllib.load(f)
        arch_section = toml_data.get("architect", {})
        if arch_section:
            cfg = ArchitectConfig.from_dict(dict(arch_section))

    if action == "start":
        daemon = ArchitectDaemon(config=cfg, once=once, dry_run=dry_run)

        from sibyl.supervisor.config import SupervisorConfig
        from sibyl.supervisor.watcher import SupervisorWatcher

        watcher = SupervisorWatcher(config=SupervisorConfig(), data_dir=cfg.data_dir)
        daemon.wire_watcher(watcher)

        from sibyl.architect.cross_domain import CrossDomainCorrelator

        daemon.wire_cross_domain(
            CrossDomainCorrelator(
                pnl_correlation_threshold=cfg.cross_domain.pnl_correlation_threshold,
                regime_alignment_window_days=cfg.cross_domain.regime_alignment_window_days,
            )
        )

        from sibyl.architect.decision_engine import DecisionEngine

        daemon.wire_decision_engine(DecisionEngine())

        from sibyl.architect.reasoning import ReasoningEngine

        budget = None
        try:
            from sibyl.llm_budget import LLMBudgetTracker

            budget = LLMBudgetTracker()
        except Exception:
            pass
        daemon.wire_reasoning(ReasoningEngine(config=cfg.llm, budget=budget))

        from sibyl.architect.feedback import FeedbackLoop

        daemon.wire_feedback(
            FeedbackLoop(
                confounder_window_days=cfg.feedback.confounder_window_days,
                causal_confidence_threshold=cfg.feedback.causal_confidence_threshold,
            )
        )

        from sibyl.architect.actions import ActionCatalog

        daemon.wire_actions(ActionCatalog(guardrails=cfg.guardrails, dry_run=dry_run))

        async def _run() -> None:
            await daemon.start()
            try:
                await daemon.run()
            finally:
                await daemon.stop()

        console.print(
            f"[bold]Architect daemon[/] "
            f"({'single tick' if once else 'continuous'}, "
            f"{'dry run' if dry_run else '[red]LIVE[/]'})"
        )
        asyncio.run(_run())

    elif action == "status":
        from sibyl.architect.knowledge_graph import KnowledgeGraph

        kg = KnowledgeGraph(db_path=cfg.db_path)
        table = Table(title="Architect Status")
        table.add_column("Metric", style="bold")
        table.add_column("Value", justify="right")
        table.add_row("Snapshots stored", str(kg.snapshot_count()))
        table.add_row("Decisions logged", str(kg.decision_count()))

        decisions = kg.recent_decisions(limit=5)
        table.add_row("Recent decisions", str(len(decisions)))
        console.print(table)

        if decisions:
            dt = Table(title="Recent Decisions")
            dt.add_column("Time")
            dt.add_column("Category")
            dt.add_column("Domain")
            dt.add_column("Action")
            dt.add_column("LLM")
            for d in decisions:
                dt.add_row(
                    d["ts"][:19],
                    d["category"],
                    d.get("domain") or "-",
                    d.get("action_taken") or "-",
                    "yes" if d.get("llm_used") else "no",
                )
            console.print(dt)

        corrs = kg.cross_correlations()
        if corrs:
            ct = Table(title="Cross-Domain Correlations")
            ct.add_column("Domain A")
            ct.add_column("Domain B")
            ct.add_column("PnL Corr", justify="right")
            for c in corrs:
                ct.add_row(c["domain_a"], c["domain_b"], f"{c['pnl_correlation']:.3f}")
            console.print(ct)
        kg.close()

    elif action == "reason":
        if not query:
            console.print("[red]--query required for 'reason' action[/]")
            raise typer.Exit(1)

        from sibyl.architect.knowledge_graph import KnowledgeGraph
        from sibyl.architect.reasoning import ReasoningEngine
        from sibyl.architect.state_collector import StateCollector

        collector = StateCollector(data_dir=cfg.data_dir)
        snapshot = collector.collect()
        kg = KnowledgeGraph(db_path=cfg.db_path)

        budget = None
        try:
            from sibyl.llm_budget import LLMBudgetTracker

            budget = LLMBudgetTracker()
        except Exception:
            pass

        engine = ReasoningEngine(config=cfg.llm, budget=budget)
        result = engine.reason_manual(query, snapshot, kg)

        if result.get("llm_used"):
            console.print(f"\n[bold]Model:[/] {result.get('llm_model', '?')}")
            if result.get("diagnosis"):
                console.print(f"\n[bold]Diagnosis:[/]\n{result['diagnosis']}")
            if result.get("summary"):
                console.print(f"\n[bold]Summary:[/]\n{result['summary']}")
            actions = result.get("actions", [])
            if actions:
                console.print(f"\n[bold]Recommended actions ({len(actions)}):[/]")
                for a in actions:
                    conf = a.get("confidence", 0)
                    console.print(
                        f"  [{conf:.0%}] {a.get('type', '?')}"
                        f" -> {a.get('domain', '?')}: {a.get('reasoning', '')}"
                    )
            confounders = result.get("confounders", [])
            if confounders:
                console.print("\n[bold]Confounders:[/]")
                for c in confounders:
                    console.print(f"  * {c}")
            if result.get("follow_up_in_hours"):
                console.print(f"\n[dim]Suggested re-check: {result['follow_up_in_hours']}h[/]")
        else:
            console.print("\n[bold]Reasoning result (heuristic):[/]")
            console.print(json.dumps(result, indent=2, default=str))
        kg.close()

    else:
        console.print(f"[red]Unknown action: {action}[/]")
        console.print("Valid actions: start, status, reason")
        raise typer.Exit(1)
