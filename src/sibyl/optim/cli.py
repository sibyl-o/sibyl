"""``sibyl optimize`` — CLI for the prompt-optimization harness.

Commands:
  * ``list``         — show registered optimizable artifacts.
  * ``build-panel``  — assemble the frozen eval panel for an artifact.
  * ``prompt``       — evolve an artifact's prompt, gate it, open a draft PR.

The Typer layer only parses args + prints; all logic lives in
:func:`sibyl.optim.runner.run_optimization` (testable offline).
"""

from __future__ import annotations

import logging

import typer

logger = logging.getLogger(__name__)

optim_app = typer.Typer(
    help="Prompt/artifact optimization harness (evolve → constraint-gate → draft PR)."
)


@optim_app.command("list")
def list_cmd() -> None:
    """List the optimizable artifacts and their reward status."""
    from rich.console import Console
    from rich.table import Table

    from sibyl.optim.rewards import ARTIFACT_SPECS

    table = Table(title="Optimizable artifacts")
    table.add_column("key", style="cyan")
    table.add_column("reward")
    table.add_column("file")
    table.add_column("description")
    for spec in ARTIFACT_SPECS.values():
        table.add_row(spec.key, spec.reward_status, spec.file_rel, spec.description)
    Console().print(table)


@optim_app.command("build-panel")
def build_panel_cmd(
    artifact_key: str = typer.Argument(..., help="e.g. equities_analysis_prompts"),
    repo_dir: str = typer.Option(".", "--repo-dir", help="repo root"),
) -> None:
    """Assemble (and freeze) the eval panel for an artifact."""
    from sibyl.optim.rewards import build_panel

    try:
        path = build_panel(artifact_key, repo_dir=repo_dir)
    except (KeyError, NotImplementedError, FileNotFoundError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"wrote eval panel: {path}")


@optim_app.command("prompt")
def prompt_cmd(
    artifact_key: str = typer.Argument(..., help="e.g. equities_analysis_prompts"),
    max_generations: int = typer.Option(6, "--max-generations"),
    population: int = typer.Option(4, "--population"),
    max_candidates: int = typer.Option(64, "--max-candidates"),
    rng_seed: int = typer.Option(0, "--seed"),
    open_pr: bool = typer.Option(True, "--open-pr/--no-open-pr"),
    repo_dir: str = typer.Option(".", "--repo-dir", help="repo root"),
) -> None:
    """Evolve a prompt artifact, gate it, and open a draft PR (human review required)."""
    from rich.console import Console

    from sibyl.optim.loop import OptimizeBudget
    from sibyl.optim.rewards import build_artifact, get_reward
    from sibyl.optim.runner import run_optimization

    console = Console()
    try:
        artifact = build_artifact(artifact_key, repo_dir=repo_dir)
        reward = get_reward(artifact_key, repo_dir=repo_dir)
    except (KeyError, NotImplementedError, FileNotFoundError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc

    budget = OptimizeBudget(
        max_generations=max_generations,
        population_size=population,
        max_candidates=max_candidates,
    )
    result = run_optimization(
        artifact=artifact,
        reward=reward,
        repo_dir=repo_dir,
        budget=budget,
        rng_seed=rng_seed,
        open_pr=open_pr,
    )

    _print_result(console, artifact_key, result)
    if not result.gate_report.passed:
        raise typer.Exit(2)


@optim_app.command("enqueue")
def enqueue_cmd(
    artifact_key: str = typer.Argument(..., help="e.g. equities_analysis_prompts"),
    max_generations: int = typer.Option(6, "--max-generations"),
    population: int = typer.Option(4, "--population"),
    open_pr: bool = typer.Option(True, "--open-pr/--no-open-pr"),
) -> None:
    """Enqueue a PROMPT_OPTIMIZE ticket (consumed later by `sibyl optimize consume`)."""
    from sibyl.optim.queue_consumer import enqueue_optimization
    from sibyl.research.queue import ResearchQueue

    try:
        ticket_id = enqueue_optimization(
            ResearchQueue(),
            artifact_key,
            max_generations=max_generations,
            population=population,
            open_pr=open_pr,
        )
    except Exception as exc:  # noqa: BLE001 — DB unavailable etc. → clean CLI error
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"enqueued PROMPT_OPTIMIZE ticket {ticket_id} for {artifact_key}")


@optim_app.command("consume")
def consume_cmd(
    max_tickets: int = typer.Option(1, "--max", help="max tickets to drain this run"),
    repo_dir: str = typer.Option(".", "--repo-dir", help="repo root"),
) -> None:
    """Claim + run queued PROMPT_OPTIMIZE tickets (the autonomous-cadence entrypoint)."""
    from sibyl.optim.queue_consumer import run_consumer
    from sibyl.research.queue import ResearchQueue

    try:
        outcomes = run_consumer(ResearchQueue(), repo_dir=repo_dir, max_tickets=max_tickets)
    except Exception as exc:  # noqa: BLE001 — DB unavailable etc. → clean CLI error
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if not outcomes:
        typer.echo("no PROMPT_OPTIMIZE tickets queued")
        return
    for o in outcomes:
        typer.echo(str(o))


def _print_result(console, artifact_key: str, result) -> None:  # noqa: ANN001 — rich Console
    from rich.table import Table

    rt = Table(title=f"optimize {artifact_key}")
    rt.add_column("metric")
    rt.add_column("value")
    rt.add_row("baseline reward", _fmt(result.baseline_reward))
    rt.add_row("winner dev reward", _fmt(result.winner.reward))
    rt.add_row("winner holdout reward", _fmt(result.holdout_reward))
    rt.add_row("diff size (lines)", str(result.winner.diff_size))
    rt.add_row("candidates", str(result.run.n_candidates))
    console.print(rt)

    gt = Table(title="gate stack")
    gt.add_column("gate")
    gt.add_column("passed")
    gt.add_column("reason")
    for d in result.gate_report.decisions:
        gt.add_row(d.name, "✅" if d.passed else "❌", d.reason)
    console.print(gt)

    if result.pr_url:
        console.print(f"[green]draft PR opened:[/green] {result.pr_url}")
    elif result.gate_report.passed:
        console.print("[yellow]gate passed; PR not opened (--no-open-pr or empty diff)[/yellow]")
    else:
        console.print(
            f"[red]gate failed[/red] at: {result.gate_report.first_failure} — no PR opened"
        )
    console.print(f"run recorded: {result.run.run_id}")


def _fmt(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.6f}"


__all__ = ["optim_app"]
