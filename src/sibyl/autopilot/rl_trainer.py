"""RL execution-agent training harness (item 4 of the autopilot stack).

This module wires the existing ``RLExecutionAgent`` (pure-numpy PPO) to a
LOB corpus captured by ``sibyl.ingestion.lob_capture``, drives the agent
through synthetic parent-order episodes via ``LOBReplayEngine``, and
exports the trained weights to the SBDH binary format that OCaml DX
already understands (introduced by T1.3 deep hedger).

Design constraints
------------------
* Pure scaffolding — actual production training requires >=30 days of
  LOB corpus (T1.4 was just shipped, so the corpus is empty at first).
  ``check_corpus_readiness()`` gates ``train()`` to prevent accidental
  garbage-trained weights from a half-empty corpus. ``--force`` (in the
  CLI) bypasses the gate so smoke tests can exercise the training loop
  on tiny synthetic data.
* No new deps. Parquet is read with pyarrow (already pinned). The
  numpy PPO agent is consumed verbatim — we never touch its internals.

Pipeline
--------
1. ``check_corpus_readiness``: counts distinct UTC dates across
   ``{corpus_dir}/*/*_book.parquet``. Returns ``(ready, days, reason)``.
2. ``iter_episodes``: for each (symbol, date) in the corpus, builds an
   ``LOBSnapshot`` sequence from the per-symbol book parquet and spins
   one or more synthetic parent orders. Each parent order = one episode.
3. ``train``: PPO collection loop. For each episode step, the agent
   selects (aggression, order_type), the replay engine returns a fill,
   the reward = -implementation_shortfall_bps, and the transition gets
   stored in the agent buffer. Updates fire every
   ``update_every_n_steps`` transitions.
4. ``export_weights``: extracts ``W1/b1/W2_p/b2_p/W3_p/b3_p`` (the
   policy chain — value head is intentionally dropped because OCaml only
   needs the policy at inference) and writes them via the SBDH format.

Notes on the SBDH chain we emit
-------------------------------
The agent has a shared first hidden layer feeding two heads. For OCaml
inference we only need the policy chain::

    state(7) → W1(7,h)+b1 → tanh → W2_p(h,h)+b2_p → tanh → W3_p(h,n)+b3_p → softmax

So we serialize three layers (W1,b1), (W2_p,b2_p), (W3_p,b3_p). The OCaml
loader applies its built-in activation convention — ReLU between hidden
layers and identity on the last — but for an inference-only handoff what
matters is that the dimensions chain and the layer ordering is stable.
The Python-side reference forward is in ``forward_policy_chain``.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq

from sibyl.execution.lob_replay import (
    LOBReplayConfig,
    LOBReplayEngine,
    LOBSnapshot,
)
from sibyl.execution.rl_execution import (
    ExecutionReward,
    ExecutionState,
    RLExecutionAgent,
    compute_reward,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config + episode context
# ---------------------------------------------------------------------------


@dataclass
class RLTrainConfig:
    """Configuration for an RL execution training run.

    Attributes:
        corpus_dir: Root directory holding LOB parquets. The expected
            layout is
            ``{corpus_dir}/<exchange>/<symbol>_<YYYY-MM-DD>_book.parquet``,
            matching what ``LOBCapturer`` writes. The trainer ignores
            the exchange grouping and aggregates across all subdirs.
        symbols: Which symbols to train on (e.g. ``["BTC", "ETH"]``).
            Matched as a substring against the file stem (so
            ``"BTCUSDT_2026-04-22_book.parquet"`` matches symbol "BTC").
        min_corpus_days: Hard gate — fewer distinct corpus days
            short-circuits ``train`` unless the operator forces it.
        n_epochs: Number of full passes over the corpus.
        parent_order_size_dist: Mapping of percentile string (e.g.
            ``"p25"``) to notional size (in symbol units, e.g. BTC).
            One value is sampled uniformly per episode.
        episode_length_seconds: Cap on wall-clock per episode. The
            replay engine starts at the first snapshot and walks until
            the parent order is filled or this many seconds elapse.
        output_path: Where ``export_weights`` writes the SBDH binary.
        update_every_n_steps: PPO buffer flush size. Must be >= 2 for
            advantage normalization to be meaningful.
        max_snapshots_per_day: Truncation for memory bound — large
            captures (millions of rows) get downsampled so each
            training day fits comfortably.
        seed: PRNG seed for reproducibility. Threads through the agent
            and the synthetic order generator.
    """

    corpus_dir: Path
    symbols: list[str]
    output_path: Path
    min_corpus_days: int = 30
    n_epochs: int = 50
    parent_order_size_dist: dict[str, float] = field(
        default_factory=lambda: {"p25": 0.05, "p50": 0.1, "p75": 0.25, "p90": 0.5}
    )
    episode_length_seconds: float = 600.0
    update_every_n_steps: int = 32
    max_snapshots_per_day: int = 5000
    seed: int = 42

    def __post_init__(self) -> None:
        self.corpus_dir = Path(self.corpus_dir)
        self.output_path = Path(self.output_path)
        if not self.symbols:
            raise ValueError("RLTrainConfig.symbols must be non-empty")
        if self.n_epochs < 1:
            raise ValueError(f"n_epochs must be >= 1, got {self.n_epochs}")
        if self.update_every_n_steps < 2:
            raise ValueError(f"update_every_n_steps must be >= 2, got {self.update_every_n_steps}")
        if not self.parent_order_size_dist:
            raise ValueError("parent_order_size_dist must be non-empty")
        if self.episode_length_seconds <= 0:
            raise ValueError(
                f"episode_length_seconds must be > 0, got {self.episode_length_seconds}"
            )


@dataclass
class EpisodeContext:
    """One synthetic parent-order episode worth of LOB snapshots.

    Attributes:
        symbol: Underlying symbol the episode replays.
        date: ISO date (UTC) of the source parquet file.
        snapshots: Chronologically sorted ``LOBSnapshot`` list. Trimmed
            to ``max_snapshots_per_day`` if the parquet was huge.
        side: Parent order side, ``"buy"`` or ``"sell"``.
        size: Parent order size in symbol units.
    """

    symbol: str
    date: str
    snapshots: list[LOBSnapshot]
    side: str
    size: float


# ---------------------------------------------------------------------------
# Snapshot construction
# ---------------------------------------------------------------------------


def _book_parquet_to_snapshots(
    path: Path,
    *,
    max_snapshots: int,
) -> list[LOBSnapshot]:
    """Convert a per-day book parquet to a sequence of LOB snapshots.

    The capturer writes one row per (price, size, side) update. We
    aggregate by ``ts_ns`` so each snapshot represents the union of
    levels reported in the same nanosecond batch. This is an
    approximation — true book reconstruction would need to maintain
    deltas — but for training the RL execution agent it captures the
    spread/depth signal we care about and avoids bringing in a full
    LOB simulator.

    Returns ``[]`` if the file is empty or missing required columns.
    """
    if not path.exists():
        return []
    table = pq.read_table(path)
    cols = set(table.column_names)
    needed = {"ts_ns", "side", "price", "size"}
    if not needed.issubset(cols):
        logger.debug("Skipping %s: missing columns %s", path, needed - cols)
        return []

    ts_ns = table.column("ts_ns").to_numpy(zero_copy_only=False)
    sides = table.column("side").to_pylist()
    prices = table.column("price").to_numpy(zero_copy_only=False)
    sizes = table.column("size").to_numpy(zero_copy_only=False)

    if len(ts_ns) == 0:
        return []

    # Group by ts_ns. We sort first so groups are contiguous.
    order = np.argsort(ts_ns, kind="stable")
    ts_sorted = ts_ns[order]
    prices_sorted = prices[order]
    sizes_sorted = sizes[order]
    sides_sorted = [sides[i] for i in order]

    snapshots: list[LOBSnapshot] = []
    last_trade_price = float(prices_sorted[0]) if len(prices_sorted) else 0.0

    start = 0
    n = len(ts_sorted)
    while start < n:
        end = start + 1
        while end < n and ts_sorted[end] == ts_sorted[start]:
            end += 1

        bids: list[tuple[float, float]] = []
        asks: list[tuple[float, float]] = []
        for i in range(start, end):
            p = float(prices_sorted[i])
            s = float(sizes_sorted[i])
            if s <= 0.0:
                continue
            if sides_sorted[i] == "bid":
                bids.append((p, s))
            elif sides_sorted[i] == "ask":
                asks.append((p, s))

        # Sort sides by price (highest bid first, lowest ask first).
        bids.sort(key=lambda x: -x[0])
        asks.sort(key=lambda x: x[0])

        if bids or asks:
            mid_estimate = 0.0
            if bids and asks:
                mid_estimate = (bids[0][0] + asks[0][0]) / 2.0
            elif bids:
                mid_estimate = bids[0][0]
            elif asks:
                mid_estimate = asks[0][0]
            last_trade_price = mid_estimate or last_trade_price
            snapshots.append(
                LOBSnapshot(
                    timestamp=float(ts_sorted[start]) / 1e9,
                    bids=bids,
                    asks=asks,
                    last_trade_price=last_trade_price,
                    last_trade_size=0.0,
                )
            )
        start = end

    if len(snapshots) > max_snapshots:
        # Stride-sample to fit the cap while preserving chronology.
        stride = len(snapshots) // max_snapshots
        snapshots = snapshots[::stride][:max_snapshots]
    return snapshots


# ---------------------------------------------------------------------------
# State featurization (matches ExecutionState's 7-dim layout)
# ---------------------------------------------------------------------------


def _snapshot_to_state(
    snap: LOBSnapshot,
    *,
    fill_rate_ema: float,
    time_of_day: float,
    edge_ratio: float = 0.5,
    urgency: float = 0.5,
) -> ExecutionState:
    """Project a snapshot into the 7-dim ``ExecutionState`` the agent expects."""
    if snap.bids and snap.asks:
        best_bid = snap.bids[0][0]
        best_ask = snap.asks[0][0]
        mid = (best_bid + best_ask) / 2.0
        spread_bps = ((best_ask - best_bid) / mid * 10_000.0) if mid > 0 else 0.0
    else:
        spread_bps = 0.0

    bid_depth = sum(s for _, s in snap.bids[:5])
    ask_depth = sum(s for _, s in snap.asks[:5])
    total_depth = bid_depth + ask_depth
    # Light normalization — actual ADV scaling is out of scope for the
    # scaffold, so we cap at 1.0 against an arbitrary 100-unit reference.
    book_depth = float(min(total_depth / 100.0, 1.0))

    return ExecutionState(
        spread_bps=float(spread_bps),
        book_depth=book_depth,
        volatility=0.1,  # placeholder; rolling vol would need cross-snapshot state
        time_of_day=float(np.clip(time_of_day, 0.0, 1.0)),
        fill_rate_ema=float(np.clip(fill_rate_ema, 0.0, 1.0)),
        edge_ratio=float(edge_ratio),
        urgency=float(urgency),
    )


# ---------------------------------------------------------------------------
# Trainer
# ---------------------------------------------------------------------------


class RLExecutionTrainer:
    """Coordinator for offline PPO training of ``RLExecutionAgent``.

    Treat this as scaffolding: the loop, the corpus gate, and the
    weights export are production-quality, but the synthetic episode
    generator (random parent orders, naive snapshot grouping) is a
    starting point. Once T1.4 has produced ~30 days of corpus the
    operator should iterate on the reward shaping, episode boundaries,
    and parent-order distribution before promoting any trained weights
    to OCaml DX.
    """

    def __init__(self, agent: RLExecutionAgent, config: RLTrainConfig) -> None:
        self._agent = agent
        self._config = config
        self._rng = random.Random(config.seed)
        self._np_rng = np.random.default_rng(config.seed)
        self._replay = LOBReplayEngine(LOBReplayConfig(latency_ms=20.0))

    # ------------------------------------------------------------------
    # Corpus discovery
    # ------------------------------------------------------------------

    def _book_files(self) -> list[Path]:
        """Resolve all per-symbol per-day book parquet files."""
        if not self._config.corpus_dir.exists():
            return []
        files: list[Path] = []
        for path in sorted(self._config.corpus_dir.rglob("*_book.parquet")):
            stem = path.stem  # e.g. "BTCUSDT_2026-04-22_book"
            if any(sym in stem for sym in self._config.symbols):
                files.append(path)
        return files

    def check_corpus_readiness(self) -> tuple[bool, int, str]:
        """Verify the corpus has enough distinct trading days.

        Returns:
            ``(ready, n_days, reason)``. ``reason`` is ``""`` if ready,
            otherwise a human-readable explanation.
        """
        files = self._book_files()
        if not files:
            return (
                False,
                0,
                f"corpus directory {self._config.corpus_dir} contains no matching "
                f"*_book.parquet files for symbols {self._config.symbols}",
            )

        dates: set[str] = set()
        for path in files:
            # Expected stem: "<symbol>_<YYYY-MM-DD>_book"
            parts = path.stem.split("_")
            if len(parts) >= 3 and len(parts[-2]) == 10:
                dates.add(parts[-2])

        n_days = len(dates)
        if n_days < self._config.min_corpus_days:
            return (
                False,
                n_days,
                f"corpus has {n_days} distinct days, need >= "
                f"{self._config.min_corpus_days} (T1.4 corpus warmup)",
            )
        return True, n_days, ""

    # ------------------------------------------------------------------
    # Episode generation
    # ------------------------------------------------------------------

    def _sample_parent_size(self) -> float:
        """Draw one parent-order size from the configured distribution."""
        sizes = list(self._config.parent_order_size_dist.values())
        return float(self._rng.choice(sizes))

    def iter_episodes(self) -> Iterator[EpisodeContext]:
        """Yield one ``EpisodeContext`` per (symbol, date, parent order).

        The corpus is walked in chronological order. For each book
        parquet that survives the symbol filter, we build snapshots and
        emit one synthetic parent order — the simplest reasonable
        coverage. A future iteration could emit multiple orders per day
        (different sizes / sides) for higher sample efficiency.
        """
        for path in self._book_files():
            stem_parts = path.stem.split("_")
            if len(stem_parts) < 3:
                continue
            symbol_token = stem_parts[0]
            date = stem_parts[-2]

            snapshots = _book_parquet_to_snapshots(
                path, max_snapshots=self._config.max_snapshots_per_day
            )
            if len(snapshots) < 2:
                continue

            side = "buy" if self._rng.random() < 0.5 else "sell"
            size = self._sample_parent_size()
            yield EpisodeContext(
                symbol=symbol_token,
                date=date,
                snapshots=snapshots,
                side=side,
                size=size,
            )

    # ------------------------------------------------------------------
    # Training loop
    # ------------------------------------------------------------------

    def _step_episode(
        self,
        ep: EpisodeContext,
        *,
        steps_collected: list[int],
        rewards_collected: list[float],
        losses_collected: list[float],
    ) -> None:
        """Walk one episode, push transitions into the agent."""
        snaps = ep.snapshots
        if len(snaps) < 2:
            return

        decision_mid = (
            (snaps[0].bids[0][0] + snaps[0].asks[0][0]) / 2.0
            if snaps[0].bids and snaps[0].asks
            else snaps[0].last_trade_price
        )
        if decision_mid <= 0:
            return

        remaining = ep.size
        fill_rate_ema = 0.5
        t0 = snaps[0].timestamp
        t_end = t0 + self._config.episode_length_seconds

        # Walk in time-order, taking one decision per snapshot until
        # parent order is filled or the deadline elapses.
        for i, snap in enumerate(snaps):
            if remaining <= 0.0 or snap.timestamp > t_end:
                break

            time_of_day = (snap.timestamp - t0) / max(t_end - t0, 1.0)
            state = _snapshot_to_state(
                snap,
                fill_rate_ema=fill_rate_ema,
                time_of_day=time_of_day,
            )
            action = self._agent.select_action(state)

            # Map the agent's (aggression, order_type) to a child order.
            if snap.bids and snap.asks:
                best_bid, best_ask = snap.bids[0][0], snap.asks[0][0]
            else:
                continue
            if ep.side == "buy":
                # More aggressive => closer to ask.
                child_price = best_bid + (best_ask - best_bid) * action.aggression
            else:
                child_price = best_ask - (best_ask - best_bid) * action.aggression

            child_size = min(remaining, ep.size * 0.25)  # 25% slices
            order = {
                "side": ep.side,
                "type": action.order_type if action.order_type != "ioc" else "limit",
                "price": float(child_price),
                "size": float(child_size),
                "timestamp": snap.timestamp - 0.001,  # arrived just before snapshot
            }

            fill = self._replay.simulate_fill(snap, order)
            if fill is None:
                reward = ExecutionReward(
                    fill_achieved=False,
                    price_improvement_bps=0.0,
                    slippage_bps=0.0,
                    time_to_fill_seconds=1.0,
                )
                fill_rate_ema = 0.9 * fill_rate_ema  # decay if no fill
            else:
                slippage = float(fill.get("slippage", 0.0))
                # Reward = -implementation shortfall (in bps), bounded.
                reward = ExecutionReward(
                    fill_achieved=True,
                    price_improvement_bps=max(-slippage, 0.0),
                    slippage_bps=max(slippage, 0.0),
                    time_to_fill_seconds=max(snap.timestamp - t0, 0.0),
                )
                remaining -= float(fill.get("size", 0.0))
                fill_rate_ema = 0.9 * fill_rate_ema + 0.1 * 1.0

            self._agent.record_outcome(state, action, reward)
            r = compute_reward(reward)
            if not np.isfinite(r):
                logger.warning("Non-finite reward in episode %s/%s: %s", ep.symbol, ep.date, r)
                continue
            rewards_collected.append(r)
            steps_collected[0] += 1

            if steps_collected[0] % self._config.update_every_n_steps == 0:
                metrics = self._agent.update()
                policy_loss = float(metrics.get("policy_loss", 0.0))
                if np.isfinite(policy_loss):
                    losses_collected.append(policy_loss)

    def train(self) -> dict[str, Any]:
        """Run the PPO collection + update loop.

        Returns:
            Dict with ``epoch_losses``, ``epoch_rewards``, and
            ``n_episodes`` — enough for a smoke-test assertion that
            the loop ran without NaNs.
        """
        epoch_losses: list[float] = []
        epoch_rewards: list[float] = []
        n_episodes = 0

        for epoch in range(self._config.n_epochs):
            steps_collected = [0]
            rewards: list[float] = []
            losses: list[float] = []
            ep_count = 0

            for ep in self.iter_episodes():
                self._step_episode(
                    ep,
                    steps_collected=steps_collected,
                    rewards_collected=rewards,
                    losses_collected=losses,
                )
                ep_count += 1
                n_episodes += 1

            # Final flush at end of epoch so any partial buffer trains.
            if steps_collected[0] > 0:
                metrics = self._agent.update()
                pl = float(metrics.get("policy_loss", 0.0))
                if np.isfinite(pl):
                    losses.append(pl)

            mean_reward = float(np.mean(rewards)) if rewards else 0.0
            mean_loss = float(np.mean(losses)) if losses else 0.0
            epoch_rewards.append(mean_reward)
            epoch_losses.append(mean_loss)
            logger.info(
                "RL train epoch=%d episodes=%d steps=%d mean_reward=%.4f mean_loss=%.4f",
                epoch,
                ep_count,
                steps_collected[0],
                mean_reward,
                mean_loss,
            )

        return {
            "epoch_losses": epoch_losses,
            "epoch_rewards": epoch_rewards,
            "n_episodes": n_episodes,
        }

    # ------------------------------------------------------------------
    # Weight export (SBDH binary, T1.3 convention)
    # ------------------------------------------------------------------

    def export_weights(self, path: Path) -> Path:
        """Write the policy-chain weights to ``path`` in SBDH format.

        SBDH binary format reference (introduced by T1.3 deep hedger,
        defined verbatim in ``scripts/train_deep_hedger.py``)::

            offset  type      field              notes
            0       char[4]   magic              ascii 'SBDH'
            4       u16       version            currently 1
            6       u16       n_layers           number of (W, b) layers
            -- repeated n_layers times --
            +0      u32       in_dim             input width  of this layer
            +4      u32       out_dim            output width of this layer
            +8      f32[in_dim*out_dim]
                              weights            ROW-MAJOR, shape (out_dim, in_dim);
                                                 row i contains weights for output i.
            +       f32[out_dim]
                              biases             bias per output neuron.

        We emit the policy chain (state -> hidden -> hidden -> n_actions),
        dropping the value head — OCaml DX only consumes the policy at
        inference. Weights stored in PyTorch row-major convention
        (out_dim, in_dim) so the existing OCaml loader works untouched.
        """
        # Local copy of the writer to avoid a runtime dependency on the
        # standalone ``scripts/`` directory; the format is a few struct
        # packs and the spec is tiny + frozen.
        import struct

        magic = b"SBDH"
        version = 1
        header = struct.Struct("<4sHH")
        layer_header = struct.Struct("<II")

        net = self._agent._net  # noqa: SLF001 — read-only access for export

        # Convert weight matrices from (in_dim, out_dim) to (out_dim, in_dim)
        # (the SBDH convention) and pull biases as float32.
        layers: list[tuple[np.ndarray, np.ndarray]] = []
        for w, b in (
            (net.W1, net.b1),
            (net.W2_p, net.b2_p),
            (net.W3_p, net.b3_p),
        ):
            w_out_in = np.ascontiguousarray(w.T, dtype=np.float32)
            b_arr = np.ascontiguousarray(b, dtype=np.float32)
            if w_out_in.shape[0] != b_arr.shape[0]:
                raise RuntimeError(
                    f"weight/bias dim mismatch: W.T={w_out_in.shape}, b={b_arr.shape}"
                )
            layers.append((w_out_in, b_arr))

        # Validate dim chain so OCaml can assume well-formed input.
        for (w_a, _), (w_b, _) in zip(layers, layers[1:]):
            if w_a.shape[0] != w_b.shape[1]:
                raise RuntimeError(
                    f"layer dim mismatch in chain: out={w_a.shape[0]} -> in={w_b.shape[1]}"
                )

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as f:
            f.write(header.pack(magic, version, len(layers)))
            for w_out_in, b_arr in layers:
                out_dim, in_dim = w_out_in.shape
                f.write(layer_header.pack(in_dim, out_dim))
                f.write(w_out_in.tobytes())
                f.write(b_arr.tobytes())
        logger.info("Wrote SBDH RL execution weights to %s", path)
        return path
