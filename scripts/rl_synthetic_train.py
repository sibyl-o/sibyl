#!/usr/bin/env python3
"""Train the RL execution agent on synthetic LOB data.

Companion to ``scripts/rl_execution_eval.py`` and
``src/sibyl/autopilot/rl_trainer.py``. The blocker on real training has
been waiting for ~30 days of captured LOB ticks (T1.4 corpus). We don't
need to wait — this script generates a synthetic LOB stream (Hawkes
intensity arrival times + symmetric mid-price drift + uniform spread)
and feeds it through ``LOBReplayEngine`` so the existing
``RLExecutionAgent`` PPO loop has something to chew on.

Output: SBDH-format weights at
``models/rl_execution/synthetic_v1/weights.bin`` (matches the on-disk
layout the OCaml DX loader expects, see ``RLExecutionTrainer.export_weights``).

Usage::

    uv run python scripts/rl_synthetic_train.py --epochs 5 --episodes 20
    uv run python scripts/rl_synthetic_train.py --output models/rl_execution/synthetic_v2/weights.bin

Synthetic generator
-------------------
* Inter-arrival times follow a Hawkes self-exciting point process with
  a single exponential kernel ``alpha * exp(-beta * dt)``. Background
  intensity ``mu``. Falls back to homogeneous Poisson if ``alpha == 0``.
* Mid price drifts via Brownian motion with no drift bias (symmetric).
* Spread sampled per tick from ``Uniform(spread_min, spread_max)`` and
  applied symmetrically around the mid.
* Bid/ask depths drawn from ``LogNormal(mean=ln(depth_mean), sigma=0.3)``
  to keep them positive without exotic dependencies.

The generator is deliberately simple: synthetic data should let the
agent converge on the *plumbing* (gradient flows, weight export, SBDH
serialization) but is no substitute for real LOB capture for production.
``RLTrainConfig.min_corpus_days`` still gates the production
(corpus-based) trainer.
"""

from __future__ import annotations

import logging
import math
import random
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import typer

from sibyl.autopilot.rl_trainer import (
    EpisodeContext,
    RLExecutionTrainer,
    RLTrainConfig,
)
from sibyl.execution.lob_replay import LOBSnapshot
from sibyl.execution.rl_execution import RLExecutionAgent, RLExecutionConfig

logger = logging.getLogger(__name__)

app = typer.Typer(add_completion=False, no_args_is_help=False)


# ── Synthetic LOB generator ──────────────────────────────────────────


@dataclass
class SyntheticLOBConfig:
    """Knobs for the synthetic LOB stream.

    Attributes:
        n_ticks: How many snapshots to emit per episode.
        base_price: Starting mid price (USD).
        price_vol: Per-tick mid-price standard deviation.
        spread_min: Minimum spread, in price units.
        spread_max: Maximum spread, in price units.
        depth_mean: Geometric mean of bid/ask depth (size units).
        hawkes_mu: Background intensity (events / second).
        hawkes_alpha: Self-excitation kernel weight (0 = pure Poisson).
        hawkes_beta: Self-excitation decay rate.
        seed: PRNG seed.
    """

    n_ticks: int = 200
    base_price: float = 95_000.0
    price_vol: float = 5.0
    spread_min: float = 0.5
    spread_max: float = 2.5
    depth_mean: float = 5.0
    hawkes_mu: float = 1.0
    hawkes_alpha: float = 0.5
    hawkes_beta: float = 1.5
    seed: int = 0


def _hawkes_intensity(t: float, history: list[float], cfg: SyntheticLOBConfig) -> float:
    """Hawkes intensity at time ``t`` given prior arrival times ``history``."""
    excitement = 0.0
    if cfg.hawkes_alpha > 0:
        for s in history:
            if s < t:
                excitement += math.exp(-cfg.hawkes_beta * (t - s))
        excitement *= cfg.hawkes_alpha
    return cfg.hawkes_mu + excitement


def _draw_next_arrival(
    t: float,
    history: list[float],
    cfg: SyntheticLOBConfig,
    rng: random.Random,
) -> float:
    """Thinning algorithm draw for the next Hawkes arrival.

    Standard Ogata thinning: propose with intensity equal to current
    upper bound, accept with prob lambda(t) / lambda_bar. For our
    monotone-decreasing exponential kernel an upper bound is the
    intensity at the latest event (or at t).
    """
    lam_bar = max(_hawkes_intensity(t, history, cfg), 1e-6)
    while True:
        u1 = rng.random()
        proposed_dt = -math.log(max(u1, 1e-12)) / lam_bar
        t_prop = t + proposed_dt
        u2 = rng.random()
        lam_prop = _hawkes_intensity(t_prop, history, cfg)
        if u2 * lam_bar <= lam_prop:
            return t_prop
        # Otherwise: tighten the bound (still <= original) and resample.
        lam_bar = max(lam_prop, 1e-6)


def generate_synthetic_snapshots(
    cfg: SyntheticLOBConfig,
) -> list[LOBSnapshot]:
    """Generate a synthetic LOB snapshot stream.

    Returns:
        A chronologically sorted list of ``LOBSnapshot``.
    """
    rng = random.Random(cfg.seed)
    np_rng = np.random.default_rng(cfg.seed)

    snapshots: list[LOBSnapshot] = []
    arrivals: list[float] = []
    t = 0.0
    mid = cfg.base_price

    log_depth_sigma = 0.3
    log_depth_mu = math.log(max(cfg.depth_mean, 1e-9))

    for _ in range(cfg.n_ticks):
        t = _draw_next_arrival(t, arrivals, cfg, rng)
        arrivals.append(t)

        # Symmetric mid drift (no bias).
        mid = max(mid + float(np_rng.normal(0.0, cfg.price_vol)), 1e-3)

        spread = rng.uniform(cfg.spread_min, cfg.spread_max)
        best_bid = mid - spread / 2.0
        best_ask = mid + spread / 2.0

        # Keep two levels per side so the replay engine has something to
        # walk if the top tier is shallow.
        bids = [
            (best_bid, float(np_rng.lognormal(log_depth_mu, log_depth_sigma))),
            (best_bid - spread, float(np_rng.lognormal(log_depth_mu, log_depth_sigma))),
        ]
        asks = [
            (best_ask, float(np_rng.lognormal(log_depth_mu, log_depth_sigma))),
            (best_ask + spread, float(np_rng.lognormal(log_depth_mu, log_depth_sigma))),
        ]

        snapshots.append(
            LOBSnapshot(
                timestamp=float(t),
                bids=bids,
                asks=asks,
                last_trade_price=float(mid),
                last_trade_size=float(np_rng.lognormal(log_depth_mu, log_depth_sigma)),
            )
        )

    return snapshots


# ── Trainer wrapper that feeds synthetic episodes ─────────────────────


class _SyntheticTrainer(RLExecutionTrainer):
    """Override ``iter_episodes`` to yield synthetic-data episodes.

    We sub-class instead of monkeypatching so the SBDH export path
    (``export_weights``) and the PPO step machinery (``_step_episode``,
    ``train``) are reused verbatim.
    """

    def __init__(
        self,
        agent: RLExecutionAgent,
        config: RLTrainConfig,
        synth_cfg: SyntheticLOBConfig,
        n_episodes: int,
    ) -> None:
        super().__init__(agent=agent, config=config)
        self._synth_cfg = synth_cfg
        self._n_episodes = n_episodes

    def iter_episodes(self):  # type: ignore[override]
        for i in range(self._n_episodes):
            sub_cfg = SyntheticLOBConfig(
                **{**self._synth_cfg.__dict__, "seed": self._synth_cfg.seed + i}
            )
            snapshots = generate_synthetic_snapshots(sub_cfg)
            if len(snapshots) < 2:
                continue
            side = "buy" if self._rng.random() < 0.5 else "sell"
            size = self._sample_parent_size()
            yield EpisodeContext(
                symbol="SYNTH",
                date="2026-04-24",
                snapshots=snapshots,
                side=side,
                size=size,
            )

    def check_corpus_readiness(self) -> tuple[bool, int, str]:  # type: ignore[override]
        # Synthetic data is always "ready" — bypass the 30-day gate.
        return True, self._n_episodes, ""


# ── CLI ──────────────────────────────────────────────────────────────


@app.command()
def main(
    epochs: int = typer.Option(3, "--epochs", help="PPO passes over the synthetic corpus."),
    episodes: int = typer.Option(20, "--episodes", help="Synthetic episodes per epoch."),
    n_ticks: int = typer.Option(200, "--n-ticks", help="LOB snapshots per episode."),
    output: Path = typer.Option(
        Path("models/rl_execution/synthetic_v1/weights.bin"),
        "--output",
        help="Output path for SBDH-format policy weights.",
    ),
    seed: int = typer.Option(0, "--seed", help="PRNG seed for reproducibility."),
    base_price: float = typer.Option(95_000.0, "--base-price", help="Starting mid price."),
    price_vol: float = typer.Option(5.0, "--price-vol", help="Per-tick mid std dev."),
    spread_min: float = typer.Option(0.5, "--spread-min", help="Minimum spread."),
    spread_max: float = typer.Option(2.5, "--spread-max", help="Maximum spread."),
    depth_mean: float = typer.Option(5.0, "--depth-mean", help="Mean book depth (geometric)."),
    hawkes_mu: float = typer.Option(1.0, "--hawkes-mu", help="Hawkes background intensity."),
    hawkes_alpha: float = typer.Option(
        0.5, "--hawkes-alpha", help="Hawkes excitation weight (0 = Poisson)."
    ),
    hawkes_beta: float = typer.Option(1.5, "--hawkes-beta", help="Hawkes decay rate."),
    log_level: str = typer.Option("INFO", "--log-level", help="Logging level."),
) -> None:
    """Train RLExecutionAgent on synthetic LOB and export SBDH weights."""
    logging.basicConfig(
        level=getattr(logging, log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)

    synth_cfg = SyntheticLOBConfig(
        n_ticks=n_ticks,
        base_price=base_price,
        price_vol=price_vol,
        spread_min=spread_min,
        spread_max=spread_max,
        depth_mean=depth_mean,
        hawkes_mu=hawkes_mu,
        hawkes_alpha=hawkes_alpha,
        hawkes_beta=hawkes_beta,
        seed=seed,
    )

    train_cfg = RLTrainConfig(
        corpus_dir=output.parent,  # unused, but RLTrainConfig requires a Path
        symbols=["SYNTH"],
        output_path=output,
        n_epochs=epochs,
        seed=seed,
    )

    agent = RLExecutionAgent(
        config=RLExecutionConfig(enabled=True),
        seed=seed,
    )
    trainer = _SyntheticTrainer(
        agent=agent,
        config=train_cfg,
        synth_cfg=synth_cfg,
        n_episodes=episodes,
    )

    logger.info(
        "Starting synthetic RL training: epochs=%d episodes/epoch=%d ticks/episode=%d",
        epochs,
        episodes,
        n_ticks,
    )
    result = trainer.train()
    logger.info(
        "Training complete: n_episodes=%d final_mean_reward=%.4f",
        result["n_episodes"],
        result["epoch_rewards"][-1] if result["epoch_rewards"] else 0.0,
    )

    weights_path = trainer.export_weights(output)
    logger.info("SBDH weights written to %s", weights_path)
    typer.echo(f"OK: wrote synthetic-trained weights to {weights_path}")


if __name__ == "__main__":
    app()
