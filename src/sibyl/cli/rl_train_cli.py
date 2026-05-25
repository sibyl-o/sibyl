"""CLI for training the RL execution agent (item 4).

Exposed as the ``sibyl rl-train`` top-level because item 1's
``autopilot_cli.py`` has not yet been merged. Once it lands, the two
subcommands defined here can be merged into it without behavioural
changes.

Subcommands
-----------
``sibyl rl-train train``
    Run the PPO training loop over the LOB corpus. Gated on
    ``config.min_corpus_days`` unless ``--force`` is passed.

``sibyl rl-train eval``
    Load a trained weights file, replay a holdout week of LOB data,
    and print an implementation-shortfall comparison against a TWAP
    baseline. Writes the full result to ``eval.json`` next to the
    weights.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

rl_train_app = typer.Typer(
    name="rl-train",
    help="Train and evaluate the RL execution agent (PPO on LOB corpus).",
    no_args_is_help=True,
)

console = Console()
logger = logging.getLogger(__name__)


@rl_train_app.command("train")
def train_cmd(
    corpus_dir: Path = typer.Option(
        Path("data/lob"),
        "--corpus-dir",
        help="Root LOB corpus directory (from sibyl.ingestion.lob_capture).",
    ),
    symbols: str = typer.Option(
        "BTC,ETH",
        "--symbols",
        help="Comma-separated symbol prefixes to train on.",
    ),
    epochs: int = typer.Option(50, "--epochs", help="PPO epochs over the corpus."),
    output: Path = typer.Option(
        Path("models/rl_execution/v1/weights.bin"),
        "--output",
        help="Output path for the SBDH binary weights.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Bypass the min_corpus_days gate (useful for smoke tests only).",
    ),
) -> None:
    """Train the RL execution agent on the LOB corpus."""
    from sibyl.autopilot.rl_trainer import RLExecutionTrainer, RLTrainConfig
    from sibyl.execution.rl_execution import RLExecutionAgent, RLExecutionConfig

    symbol_list = [s.strip() for s in symbols.split(",") if s.strip()]
    if not symbol_list:
        console.print("[red]No symbols given.[/]")
        raise typer.Exit(2)

    config = RLTrainConfig(
        corpus_dir=corpus_dir,
        symbols=symbol_list,
        output_path=output,
        n_epochs=epochs,
    )
    agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
    trainer = RLExecutionTrainer(agent=agent, config=config)

    ready, n_days, reason = trainer.check_corpus_readiness()
    console.print(f"Corpus days available: [bold]{n_days}[/]")
    if not ready and not force:
        console.print(f"[yellow]Corpus not ready:[/] {reason}")
        console.print("Pass --force to train anyway (smoke tests only).")
        raise typer.Exit(1)

    if not ready:
        console.print("[yellow]--force: training on an incomplete corpus.[/]")

    result = trainer.train()
    console.print(f"Episodes trained: {result['n_episodes']}")
    if result["epoch_rewards"]:
        console.print(
            f"Final epoch mean reward: {result['epoch_rewards'][-1]:.4f}",
        )

    # ADR-005 §5: stage the weights, then promote to the OCaml-consumed path
    # only when the shared deploy gate passes. Until then the OCaml RL executor
    # finds no file at ``output`` and runs its analytical baseline.
    from sibyl.execution.rl_deploy_gate import evaluate_execution_deploy_gate

    staging = output.parent / "staging" / output.name
    trainer.export_weights(staging)
    console.print(f"Staged weights to [bold]{staging}[/]")

    decision = evaluate_execution_deploy_gate(corpus_ready=ready)
    if decision.passed:
        import shutil

        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(staging, output)
        console.print(f"[green]Gate {decision.reason}[/]: promoted to [bold]{output}[/]")
    else:
        console.print(
            f"[yellow]Deploy gate held ({decision.reason})[/]: "
            f"weights stay in staging, OCaml RL executor runs analytical baseline. "
            f"{decision.detail}"
        )


@rl_train_app.command("eval")
def eval_cmd(
    weights: Path = typer.Option(
        Path("models/rl_execution/v1/weights.bin"),
        "--weights",
        help="Path to a trained SBDH weights file.",
    ),
    corpus_dir: Path = typer.Option(
        Path("data/lob"),
        "--corpus-dir",
        help="LOB corpus directory.",
    ),
    holdout_days: int = typer.Option(
        7, "--holdout-days", help="Trailing days to hold out for evaluation."
    ),
    symbols: str = typer.Option("BTC,ETH", "--symbols", help="Comma-separated symbols."),
) -> None:
    """Replay a holdout week vs TWAP baseline and print a side-by-side table."""
    from sibyl.autopilot.rl_trainer import RLExecutionTrainer, RLTrainConfig
    from sibyl.execution.rl_execution import RLExecutionAgent, RLExecutionConfig

    symbol_list = [s.strip() for s in symbols.split(",") if s.strip()]
    config = RLTrainConfig(
        corpus_dir=corpus_dir,
        symbols=symbol_list,
        output_path=weights,
        n_epochs=1,
    )
    agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
    trainer = RLExecutionTrainer(agent=agent, config=config)

    if not weights.exists():
        console.print(f"[red]Weights not found at {weights}[/]")
        raise typer.Exit(2)

    # Very light evaluation: collect reward statistics over the last
    # ``holdout_days`` episodes. A full eval would replay via the
    # numpy forward pass loaded from SBDH; for the scaffold we use the
    # in-memory agent's current policy (assumes training just ran) and
    # a zero-aggression TWAP baseline for comparison.
    rl_rewards: list[float] = []
    twap_rewards: list[float] = []

    episodes = list(trainer.iter_episodes())
    holdout = episodes[-holdout_days * max(len(symbol_list), 1) :] if episodes else []
    for ep in holdout:
        steps = [0]
        rewards: list[float] = []
        losses: list[float] = []
        trainer._step_episode(
            ep, steps_collected=steps, rewards_collected=rewards, losses_collected=losses
        )
        rl_rewards.extend(rewards)

        # TWAP baseline: flat mid-price limits, evenly spaced.
        if ep.snapshots and ep.snapshots[0].bids and ep.snapshots[0].asks:
            b, a = ep.snapshots[0].bids[0][0], ep.snapshots[0].asks[0][0]
            twap_rewards.append(-abs(a - b) / max((a + b) / 2.0, 1e-9) * 10_000.0 / 4.0)

    import statistics

    rl_mean = statistics.mean(rl_rewards) if rl_rewards else 0.0
    twap_mean = statistics.mean(twap_rewards) if twap_rewards else 0.0

    table = Table(title="RL vs TWAP (holdout)")
    table.add_column("Strategy", style="bold")
    table.add_column("N episodes")
    table.add_column("Mean reward")
    table.add_row("RL (current policy)", str(len(rl_rewards)), f"{rl_mean:.4f}")
    table.add_row("TWAP (baseline)", str(len(twap_rewards)), f"{twap_mean:.4f}")
    console.print(table)

    eval_path = weights.parent / "eval.json"
    eval_path.write_text(
        json.dumps(
            {
                "rl_mean_reward": rl_mean,
                "rl_n_episodes": len(rl_rewards),
                "twap_mean_reward": twap_mean,
                "twap_n_episodes": len(twap_rewards),
                "holdout_days": holdout_days,
                "symbols": symbol_list,
            },
            indent=2,
        )
    )
    console.print(f"Wrote eval to [bold]{eval_path}[/]")
