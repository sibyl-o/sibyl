"""Unit tests for ``scripts/rl_synthetic_train.py``.

Exercises the synthetic LOB generator (Hawkes arrivals + symmetric mid
drift) and a tiny end-to-end "1 epoch x 2 episodes x 20 ticks" PPO loop
that emits SBDH weights — the same format the OCaml DX loader consumes.

We import via ``importlib`` so the script's ``if __name__ == "__main__"``
guard doesn't fire and so we can hold a handle to the module-level
``app`` (Typer CLI). All tests are pure-Python with no I/O outside
``tmp_path``.
"""

from __future__ import annotations

import importlib
import struct
import sys
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rl_synthetic_train.py"


@pytest.fixture(scope="module")
def synth_module() -> types.ModuleType:
    """Import scripts/rl_synthetic_train.py as a module for direct access."""
    spec = importlib.util.spec_from_file_location("rl_synthetic_train", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["rl_synthetic_train"] = mod
    spec.loader.exec_module(mod)
    return mod


# ── Synthetic LOB generator ──────────────────────────────────────────


def test_generate_synthetic_snapshots_basic_shape(synth_module) -> None:
    """Generator emits the configured number of well-formed snapshots."""
    cfg = synth_module.SyntheticLOBConfig(n_ticks=20, seed=42)
    snaps = synth_module.generate_synthetic_snapshots(cfg)
    assert len(snaps) == 20
    for s in snaps:
        assert s.bids and s.asks
        # Two levels per side by construction.
        assert len(s.bids) == 2
        assert len(s.asks) == 2
        # Each level is (price, size) tuple with positive entries.
        for p, sz in s.bids + s.asks:
            assert p > 0
            assert sz > 0


def test_synthetic_snapshots_are_chronological(synth_module) -> None:
    """Hawkes draw must produce monotonic timestamps."""
    cfg = synth_module.SyntheticLOBConfig(n_ticks=50, seed=7)
    snaps = synth_module.generate_synthetic_snapshots(cfg)
    for prev, cur in zip(snaps, snaps[1:]):
        assert cur.timestamp >= prev.timestamp


def test_synthetic_snapshots_spreads_within_bounds(synth_module) -> None:
    """Top-of-book spreads must fall within the configured uniform range."""
    cfg = synth_module.SyntheticLOBConfig(n_ticks=200, seed=11, spread_min=0.5, spread_max=2.5)
    snaps = synth_module.generate_synthetic_snapshots(cfg)
    spreads = [s.asks[0][0] - s.bids[0][0] for s in snaps]
    assert min(spreads) >= 0.4  # tiny float slack
    assert max(spreads) <= 2.6


def test_synthetic_seed_is_deterministic(synth_module) -> None:
    """Same seed => identical mid-price trajectory."""
    cfg = synth_module.SyntheticLOBConfig(n_ticks=30, seed=123)
    a = synth_module.generate_synthetic_snapshots(cfg)
    b = synth_module.generate_synthetic_snapshots(cfg)
    assert [round(s.last_trade_price, 6) for s in a] == [round(s.last_trade_price, 6) for s in b]


def test_hawkes_intensity_is_positive(synth_module) -> None:
    """The Hawkes lambda function must stay strictly positive."""
    cfg = synth_module.SyntheticLOBConfig(seed=0)
    history = [0.1, 0.4, 1.2, 2.0]
    intensity = synth_module._hawkes_intensity(2.5, history, cfg)
    assert intensity > 0
    # With alpha > 0 the intensity right after an event must exceed mu.
    boost = synth_module._hawkes_intensity(2.0001, history, cfg)
    assert boost > cfg.hawkes_mu


def test_hawkes_zero_alpha_collapses_to_poisson(synth_module) -> None:
    """alpha=0 => intensity is constant mu regardless of history."""
    cfg = synth_module.SyntheticLOBConfig(seed=0, hawkes_alpha=0.0)
    history = [0.5, 1.0, 1.5]
    assert synth_module._hawkes_intensity(2.0, history, cfg) == pytest.approx(cfg.hawkes_mu)


# ── End-to-end tiny train ────────────────────────────────────────────


def test_tiny_train_writes_sbdh_weights(synth_module, tmp_path: Path) -> None:
    """1 epoch, 2 episodes, 20 ticks -> SBDH weights file with valid header."""
    output = tmp_path / "synthetic_v1" / "weights.bin"
    runner = CliRunner()
    result = runner.invoke(
        synth_module.app,
        [
            "--epochs",
            "1",
            "--episodes",
            "2",
            "--n-ticks",
            "20",
            "--output",
            str(output),
            "--seed",
            "0",
            "--log-level",
            "WARNING",
        ],
    )
    assert result.exit_code == 0, result.output
    assert output.exists(), "weights.bin not written"

    # Verify SBDH magic + version + n_layers header.
    raw = output.read_bytes()
    assert len(raw) >= 8
    magic, version, n_layers = struct.unpack_from("<4sHH", raw, 0)
    assert magic == b"SBDH"
    assert version == 1
    # The exporter writes the policy chain: shared W1 + policy W2_p + W3_p
    # (3 layers, matching RLExecutionTrainer.export_weights).
    assert n_layers == 3


def test_tiny_train_layer_dims_chain(synth_module, tmp_path: Path) -> None:
    """SBDH layers chain: W1.in_dim=state_dim, W3.out_dim=n_actions."""
    output = tmp_path / "weights.bin"
    runner = CliRunner()
    result = runner.invoke(
        synth_module.app,
        [
            "--epochs",
            "1",
            "--episodes",
            "1",
            "--n-ticks",
            "10",
            "--output",
            str(output),
            "--seed",
            "0",
            "--log-level",
            "WARNING",
        ],
    )
    assert result.exit_code == 0, result.output

    raw = output.read_bytes()
    pos = struct.calcsize("<4sHH")  # past the header

    layer_dims: list[tuple[int, int]] = []
    for _ in range(3):
        in_dim, out_dim = struct.unpack_from("<II", raw, pos)
        pos += struct.calcsize("<II")
        layer_dims.append((in_dim, out_dim))
        # Skip weights (out_dim*in_dim float32) + biases (out_dim float32).
        pos += in_dim * out_dim * 4 + out_dim * 4
    # All bytes consumed.
    assert pos == len(raw)
    # Default RLExecutionConfig: state_dim=7, hidden_dim=32, n_actions=9.
    assert layer_dims[0][0] == 7  # state_dim feeds W1
    assert layer_dims[-1][1] == 9  # last layer outputs n_actions
    # Hidden chain matches: W1.out == W2.in == W3.in.
    assert layer_dims[0][1] == layer_dims[1][0]
    assert layer_dims[1][1] == layer_dims[2][0]


def test_synthetic_trainer_subclass_iter_episodes(synth_module) -> None:
    """_SyntheticTrainer.iter_episodes yields the configured episode count."""
    from sibyl.autopilot.rl_trainer import RLTrainConfig
    from sibyl.execution.rl_execution import RLExecutionAgent, RLExecutionConfig

    train_cfg = RLTrainConfig(
        corpus_dir=Path("/tmp/_doesnt_matter"),
        symbols=["SYNTH"],
        output_path=Path("/tmp/_doesnt_matter/weights.bin"),
        n_epochs=1,
    )
    synth_cfg = synth_module.SyntheticLOBConfig(n_ticks=15, seed=1)
    agent = RLExecutionAgent(RLExecutionConfig(enabled=True), seed=1)
    trainer = synth_module._SyntheticTrainer(
        agent=agent, config=train_cfg, synth_cfg=synth_cfg, n_episodes=4
    )
    # Bypasses the 30-day corpus gate.
    ready, n, _ = trainer.check_corpus_readiness()
    assert ready
    assert n == 4

    eps = list(trainer.iter_episodes())
    assert len(eps) == 4
    for ep in eps:
        assert ep.symbol == "SYNTH"
        assert len(ep.snapshots) == 15
        assert ep.side in ("buy", "sell")


def test_help_renders(synth_module) -> None:
    """--help should exit cleanly and mention synthetic-train flags."""
    runner = CliRunner()
    result = runner.invoke(synth_module.app, ["--help"])
    assert result.exit_code == 0
    assert "epochs" in result.output.lower()
    assert "synth" in result.output.lower() or "synthetic" in result.output.lower()
