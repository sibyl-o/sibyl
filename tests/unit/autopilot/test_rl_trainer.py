"""Tests for the RL execution training scaffolding.

These tests exercise:
  - the corpus-readiness gate (false → true transitions)
  - SBDH weights-binary round-trip (header + layer buffers)
  - a 1-epoch smoke run on a tiny synthetic corpus (must be NaN-free)
  - the --force flag bypassing the corpus gate
  - the two CLI subcommands rendering --help cleanly

No actual training is performed beyond the smoke test.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from typer.testing import CliRunner

from sibyl.autopilot.rl_trainer import RLExecutionTrainer, RLTrainConfig
from sibyl.cli.rl_train_cli import rl_train_app
from sibyl.execution.rl_execution import RLExecutionAgent, RLExecutionConfig
from sibyl.ingestion.lob_capture import _book_schema

# ---------------------------------------------------------------------------
# Helpers: synthetic LOB parquet fixtures
# ---------------------------------------------------------------------------


def _make_book_parquet(path: Path, *, n_snapshots: int = 20, symbol: str = "BTC") -> None:
    """Write a tiny per-day book parquet matching LOBCapturer's schema."""
    rows: list[dict] = []
    t0 = 1_700_000_000_000_000_000  # arbitrary ns epoch
    for i in range(n_snapshots):
        ts = t0 + i * 1_000_000_000  # 1 Hz
        # two-level book around a drifting mid
        mid = 100.0 + i * 0.01
        rows.extend(
            [
                {
                    "ts_ns": ts,
                    "symbol": symbol,
                    "side": "bid",
                    "price": mid - 0.1,
                    "size": 1.0,
                    "seq": i * 4,
                    "update_type": "snapshot",
                },
                {
                    "ts_ns": ts,
                    "symbol": symbol,
                    "side": "bid",
                    "price": mid - 0.2,
                    "size": 2.0,
                    "seq": i * 4 + 1,
                    "update_type": "snapshot",
                },
                {
                    "ts_ns": ts,
                    "symbol": symbol,
                    "side": "ask",
                    "price": mid + 0.1,
                    "size": 1.5,
                    "seq": i * 4 + 2,
                    "update_type": "snapshot",
                },
                {
                    "ts_ns": ts,
                    "symbol": symbol,
                    "side": "ask",
                    "price": mid + 0.2,
                    "size": 2.5,
                    "seq": i * 4 + 3,
                    "update_type": "snapshot",
                },
            ]
        )
    table = pa.Table.from_pydict(
        {
            "ts_ns": [r["ts_ns"] for r in rows],
            "symbol": [r["symbol"] for r in rows],
            "side": [r["side"] for r in rows],
            "price": [r["price"] for r in rows],
            "size": [r["size"] for r in rows],
            "seq": [r["seq"] for r in rows],
            "update_type": [r["update_type"] for r in rows],
        },
        schema=_book_schema(),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)


def _make_corpus(root: Path, *, n_dates: int, symbol: str = "BTC") -> None:
    """Create ``n_dates`` synthetic daily book parquets under ``root/ex/``."""
    exch_dir = root / "testex"
    exch_dir.mkdir(parents=True, exist_ok=True)
    for day in range(n_dates):
        date = f"2026-01-{day + 1:02d}"
        path = exch_dir / f"{symbol}_{date}_book.parquet"
        _make_book_parquet(path, n_snapshots=8, symbol=symbol)


# ---------------------------------------------------------------------------
# Corpus readiness
# ---------------------------------------------------------------------------


def test_check_corpus_readiness_empty(tmp_path: Path) -> None:
    """An empty corpus reports not-ready with a reason mentioning the corpus."""
    cfg = RLTrainConfig(
        corpus_dir=tmp_path / "data/lob",
        symbols=["BTC"],
        output_path=tmp_path / "weights.bin",
        min_corpus_days=30,
        n_epochs=1,
    )
    trainer = RLExecutionTrainer(RLExecutionAgent(RLExecutionConfig(enabled=True)), cfg)
    ready, n_days, reason = trainer.check_corpus_readiness()
    assert not ready
    assert n_days == 0
    assert "corpus" in reason.lower()


def test_check_corpus_readiness_satisfied(tmp_path: Path) -> None:
    """35 distinct date parquets satisfies the default 30-day gate."""
    corpus = tmp_path / "data/lob"
    _make_corpus(corpus, n_dates=35)
    cfg = RLTrainConfig(
        corpus_dir=corpus,
        symbols=["BTC"],
        output_path=tmp_path / "weights.bin",
        min_corpus_days=30,
        n_epochs=1,
    )
    trainer = RLExecutionTrainer(RLExecutionAgent(RLExecutionConfig(enabled=True)), cfg)
    ready, n_days, reason = trainer.check_corpus_readiness()
    assert ready
    assert n_days == 35
    assert reason == ""


# ---------------------------------------------------------------------------
# SBDH weights export round-trip
# ---------------------------------------------------------------------------


def _read_sbdh(path: Path) -> tuple[int, int, list[tuple[np.ndarray, np.ndarray]]]:
    """Minimal SBDH reader — mirrors the format spec."""
    raw = path.read_bytes()
    magic = raw[:4]
    assert magic == b"SBDH"
    version, n_layers = struct.unpack("<HH", raw[4:8])
    offset = 8
    layers: list[tuple[np.ndarray, np.ndarray]] = []
    for _ in range(n_layers):
        in_dim, out_dim = struct.unpack("<II", raw[offset : offset + 8])
        offset += 8
        w_bytes = raw[offset : offset + in_dim * out_dim * 4]
        offset += in_dim * out_dim * 4
        b_bytes = raw[offset : offset + out_dim * 4]
        offset += out_dim * 4
        weights = np.frombuffer(w_bytes, dtype="<f4").reshape(out_dim, in_dim).copy()
        biases = np.frombuffer(b_bytes, dtype="<f4").copy()
        layers.append((weights, biases))
    return version, n_layers, layers


def test_export_weights_round_trip(tmp_path: Path) -> None:
    """Written file has valid SBDH magic, version, layer count, and buffers."""
    cfg = RLTrainConfig(
        corpus_dir=tmp_path / "data/lob",
        symbols=["BTC"],
        output_path=tmp_path / "weights.bin",
        min_corpus_days=1,
        n_epochs=1,
    )
    agent = RLExecutionAgent(RLExecutionConfig(enabled=True, hidden_dim=8))
    trainer = RLExecutionTrainer(agent, cfg)

    trainer.export_weights(cfg.output_path)
    assert cfg.output_path.exists()
    assert cfg.output_path.stat().st_size > 0

    version, n_layers, layers = _read_sbdh(cfg.output_path)
    assert version == 1
    # Policy chain = W1 + W2_p + W3_p
    assert n_layers == 3

    # Dims chain: 7 (state) → 8 (hidden) → 8 (hidden) → 9 (actions).
    (w1, b1), (w2, b2), (w3, b3) = layers
    assert w1.shape == (8, 7)  # (out_dim, in_dim)
    assert b1.shape == (8,)
    assert w2.shape == (8, 8)
    assert b2.shape == (8,)
    assert w3.shape == (9, 8)
    assert b3.shape == (9,)
    # Buffers must be finite floats.
    for arr in (w1, b1, w2, b2, w3, b3):
        assert np.isfinite(arr).all()


# ---------------------------------------------------------------------------
# Training loop smoke test
# ---------------------------------------------------------------------------


def test_train_smoke_no_nan(tmp_path: Path) -> None:
    """One epoch over a tiny synthetic corpus runs without NaN reward/loss."""
    corpus = tmp_path / "data/lob"
    _make_corpus(corpus, n_dates=3)
    cfg = RLTrainConfig(
        corpus_dir=corpus,
        symbols=["BTC"],
        output_path=tmp_path / "weights.bin",
        min_corpus_days=30,
        n_epochs=1,
        update_every_n_steps=4,
        max_snapshots_per_day=50,
    )
    agent = RLExecutionAgent(RLExecutionConfig(enabled=True, update_every_n_fills=4))
    trainer = RLExecutionTrainer(agent, cfg)
    result = trainer.train()

    assert isinstance(result, dict)
    assert result["n_episodes"] > 0
    assert all(np.isfinite(r) for r in result["epoch_rewards"])
    assert all(np.isfinite(loss) for loss in result["epoch_losses"])


def test_force_bypasses_corpus_gate(tmp_path: Path) -> None:
    """--force bypasses the *corpus* gate so training runs on an incomplete corpus.

    Per ADR-005 §5 the trained weights are *staged*, not promoted: --force only
    waives the corpus-readiness training precondition, not the deploy gate. With
    no DL experts serving the deploy gate holds fail-closed, so the weights land
    in the staging sibling and the OCaml-consumed output path stays absent.
    """
    corpus = tmp_path / "data/lob"
    _make_corpus(corpus, n_dates=2)  # < 30 days
    output = tmp_path / "models/rl_execution/v1/weights.bin"

    runner = CliRunner()
    result = runner.invoke(
        rl_train_app,
        [
            "train",
            "--corpus-dir",
            str(corpus),
            "--symbols",
            "BTC",
            "--epochs",
            "1",
            "--output",
            str(output),
            "--force",
        ],
    )
    assert result.exit_code == 0, result.output
    # Corpus gate bypassed → training ran and produced staged weights.
    staged = output.parent / "staging" / output.name
    assert staged.exists()
    # Deploy gate (§5) held fail-closed → not promoted to the production path.
    assert not output.exists()


# ---------------------------------------------------------------------------
# CLI help rendering (no args, no side-effects)
# ---------------------------------------------------------------------------


def test_cli_train_help_renders() -> None:
    # CI runs in an 80-col terminal; rich-typer wraps long flag names mid-word
    # ("corpus-\ndir") which breaks the substring assertions below. Force a
    # wide terminal so the help text renders on single lines.
    runner = CliRunner(env={"COLUMNS": "200", "TERM": "dumb"})
    result = runner.invoke(rl_train_app, ["train", "--help"])
    assert result.exit_code == 0
    assert "corpus-dir" in result.output
    assert "force" in result.output


def test_cli_eval_help_renders() -> None:
    runner = CliRunner(env={"COLUMNS": "200", "TERM": "dumb"})
    result = runner.invoke(rl_train_app, ["eval", "--help"])
    assert result.exit_code == 0
    assert "weights" in result.output
    assert "holdout-days" in result.output


def test_cli_corpus_gate_fails_without_force(tmp_path: Path) -> None:
    """Without --force, the command exits non-zero when corpus is empty."""
    runner = CliRunner()
    result = runner.invoke(
        rl_train_app,
        [
            "train",
            "--corpus-dir",
            str(tmp_path / "empty"),
            "--symbols",
            "BTC",
            "--epochs",
            "1",
            "--output",
            str(tmp_path / "w.bin"),
        ],
    )
    assert result.exit_code != 0
    assert "not ready" in result.output.lower() or "force" in result.output.lower()
