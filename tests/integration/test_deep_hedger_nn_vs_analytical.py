"""Integration test: NN-path CVaR < analytical BS-delta CVaR (T1.3).

Skipped unless ``SIBYL_DEEP_HEDGER_WEIGHTS`` points to an exported OCaml
binary produced by ``scripts/train_deep_hedger.py export-ocaml``.

The assertion mirrors the canonical Bühler et al. (2019) result: under
transaction costs, a learned CVaR-minimizing policy beats naive BS-delta
hedging on tail risk by at least 5%.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.integration


_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "train_deep_hedger.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("train_deep_hedger", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def trainer_module():
    return _load_script_module()


@pytest.fixture(scope="module")
def weights_path() -> Path:
    env = os.environ.get("SIBYL_DEEP_HEDGER_WEIGHTS")
    if not env:
        pytest.skip("SIBYL_DEEP_HEDGER_WEIGHTS not set")
    p = Path(env)
    if not p.exists():
        pytest.skip(f"weights file missing: {p}")
    return p


def test_nn_beats_analytical_cvar(weights_path: Path, trainer_module) -> None:  # noqa: D103
    # Import deep hedge trainer lazily — keeps the test skippable without torch.
    from sibyl.domains.crypto.deep_hedge_trainer import DeepHedgeTrainer

    cfg = trainer_module._underlying_config("SPX")
    trainer = DeepHedgeTrainer()
    n_paths = 2000
    n_steps = 60
    tte = 30.0 / 365.0
    dt = tte / n_steps
    cost_bps = 5.0
    max_lots = 10
    window_size = 10

    # Fixed seed — deterministic Heston paths.
    np.random.seed(20260424)
    spots, vols = trainer.simulate_heston_paths(
        n_paths=n_paths,
        n_steps=n_steps,
        spot=cfg["spot"],
        v0=cfg["v0"],
        kappa=cfg["kappa"],
        theta=cfg["theta"],
        sigma=cfg["sigma"],
        rho=cfg["rho"],
        rate=cfg["rate"],
        dt=dt,
    )

    # ── NN-path: read the same OCaml binary the dune test consumes ────
    layers = trainer_module.read_ocaml_binary(weights_path)
    positions_nn = np.zeros((n_paths, n_steps), dtype=np.float32)
    features = trainer.build_features(
        spots, vols, positions_nn, cfg["strike"], tte, max_lots, window_size, dt
    )
    for t in range(n_steps):
        out = trainer_module.nn_forward(layers, features[:, t, :].astype(np.float32))
        # The trained policy uses a terminal Tanh in Python; the exported
        # binary drops it. Apply Tanh here so the policy stays in [-1, 1].
        positions_nn[:, t] = np.tanh(out.squeeze(-1)) * max_lots

    nn_pnl = trainer.compute_hedge_pnl(spots, positions_nn, cfg["strike"], cost_bps)

    # ── Analytical BS-delta baseline ────────────────────────────────
    rng = np.random.default_rng(20260424)
    positions_bs = trainer_module._analytical_delta_positions(
        spots=spots,
        strike=cfg["strike"],
        rate=cfg["rate"],
        tte=tte,
        iv=float(np.sqrt(cfg["v0"])),
        max_lots=max_lots,
        rng=rng,
    )
    bs_pnl = trainer.compute_hedge_pnl(spots, positions_bs, cfg["strike"], cost_bps)

    nn_cvar = trainer_module._cvar95(nn_pnl)
    bs_cvar = trainer_module._cvar95(bs_pnl)
    improvement = (bs_cvar - nn_cvar) / abs(bs_cvar)

    # Bühler 2019 typical: NN beats BS-delta by 5-15% on CVaR_95 under costs.
    assert improvement > 0.05, (
        f"NN CVaR {nn_cvar:.4f} not >5% better than analytical {bs_cvar:.4f} "
        f"(improvement {improvement * 100:.2f}%)"
    )
