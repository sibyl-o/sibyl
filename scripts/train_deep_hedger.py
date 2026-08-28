#!/usr/bin/env python3
"""Deep hedger training CLI + OCaml weights exporter (T1.3).

Thin operator-facing wrapper around ``sibyl.domains.crypto.deep_hedge_trainer``:

Subcommands
-----------
    train         Simulate Heston paths, train the CVaR-minimizing MLP policy,
                  save PyTorch state_dict to ``--output`` (e.g. ``models/deep_hedger/v1/weights.pt``).
    evaluate      Load weights, run Heston MC, report NN-path CVaR_95 vs
                  analytical Black-Scholes delta-hedge CVaR_95 side-by-side.
                  Writes ``eval.json`` next to the weights.
    export-ocaml  Convert the PyTorch state_dict to the compact binary format
                  consumed by ``ocaml/lib/deep_hedger/weights_loader.ml``.

OCaml Weights Binary Format (v1)
--------------------------------
Little-endian. All offsets in bytes.

    offset  type      field              notes
    0       char[4]   magic              ascii 'SBDH'
    4       u16       version            currently 1
    6       u16       n_layers           number of (W, b) layers
    -- repeated n_layers times --
    +0      u32       in_dim             input width  of this layer
    +4      u32       out_dim            output width of this layer
    +8      f32[in_dim*out_dim]
                      weights            ROW-MAJOR, shape (out_dim, in_dim);
                                         row i contains the weights for output neuron i.
                                         i.e. w[i,j] with i in [0,out_dim), j in [0,in_dim).
    +       f32[out_dim]
                      biases             bias per output neuron.

Activation is fixed by convention: ReLU between hidden layers, identity on the
final layer. This matches the ``HedgePolicy`` MLP architecture (Linear → ReLU
→ Linear → ReLU → Linear), dropping the terminal Tanh so the analytical-path
side of the integration test can compare raw positions. The OCaml
``weights_loader`` follows the same convention.

Examples
--------
    # Train on GMK (Radeon 780M, ~45-90 min for 500 epochs @ batch 4096).
    uv run python scripts/train_deep_hedger.py train \\
        --underlying SPX --epochs 500 --batch 4096 \\
        --output models/deep_hedger/v1/weights.pt

    # Quick eval vs analytical baseline.
    uv run python scripts/train_deep_hedger.py evaluate \\
        --weights models/deep_hedger/v1/weights.pt --n-paths 10000

    # Export to OCaml binary consumable by ocaml/lib/deep_hedger/.
    uv run python scripts/train_deep_hedger.py export-ocaml \\
        --weights models/deep_hedger/v1/weights.pt \\
        --output ocaml/data/deep_hedger_weights.bin
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from sibyl.trading.hedging.eval_report import (
    atomic_write_json,
    safe_improvement_pct,
    validate_eval_report,
)

logger = logging.getLogger(__name__)

# ── Binary format constants ──────────────────────────────────────────────
MAGIC: bytes = b"SBDH"
VERSION: int = 1
# ``<`` = little-endian, ``4s`` = 4 raw bytes (magic), ``H`` = u16, ``H`` = u16.
HEADER_STRUCT = struct.Struct("<4sHH")
LAYER_HEADER_STRUCT = struct.Struct("<II")  # u32 in_dim, u32 out_dim


# ── Default underlying presets ───────────────────────────────────────────
# Kept intentionally small — operator can override via CLI flags.
_UNDERLYING_PRESETS: dict[str, dict[str, float]] = {
    "SPX": {
        "spot": 5000.0,
        "strike": 5050.0,
        "v0": 0.04,
        "kappa": 2.0,
        "theta": 0.04,
        "sigma": 0.3,
        "rho": -0.7,
        "rate": 0.05,
    },
    "SPY": {
        "spot": 500.0,
        "strike": 505.0,
        "v0": 0.04,
        "kappa": 2.0,
        "theta": 0.04,
        "sigma": 0.3,
        "rho": -0.7,
        "rate": 0.05,
    },
    "ES": {
        # CME E-mini S&P 500 front month — same Heston regime as SPX/SPY.
        "spot": 5000.0,
        "strike": 5050.0,
        "v0": 0.04,
        "kappa": 2.0,
        "theta": 0.04,
        "sigma": 0.3,
        "rho": -0.7,
        "rate": 0.05,
    },
    "BTC": {
        "spot": 95000.0,
        "strike": 100000.0,
        "v0": 0.36,
        "kappa": 2.0,
        "theta": 0.36,
        "sigma": 0.9,
        "rho": -0.6,
        "rate": 0.05,
    },
    "ETH": {
        "spot": 3500.0,
        "strike": 3700.0,
        "v0": 0.49,
        "kappa": 2.0,
        "theta": 0.49,
        "sigma": 1.0,
        "rho": -0.55,
        "rate": 0.05,
    },
}


@dataclass(frozen=True)
class ExportedLayer:
    """A single dense layer extracted from a PyTorch state_dict.

    ``weights`` has shape ``(out_dim, in_dim)`` (row-major PyTorch convention).
    """

    weights: np.ndarray  # (out_dim, in_dim) float32
    biases: np.ndarray  # (out_dim,) float32

    @property
    def in_dim(self) -> int:
        return int(self.weights.shape[1])

    @property
    def out_dim(self) -> int:
        return int(self.weights.shape[0])


# ── Binary writer/reader (importable so tests + integration harness reuse) ─


def _extract_layers_from_state_dict(state_dict: dict[str, Any]) -> list[ExportedLayer]:
    """Walk an ``nn.Sequential``-style state_dict and extract (W, b) pairs.

    Recognizes the keys produced by ``HedgePolicy`` (``net.0.weight``,
    ``net.0.bias``, ``net.2.weight``, …). Falls back to any ``*.weight`` /
    ``*.bias`` sibling pair, ordered by the sequential index when present.
    """
    # Collect (prefix, weight_tensor, bias_tensor)
    pairs: dict[str, dict[str, Any]] = {}
    for key, tensor in state_dict.items():
        if key.endswith(".weight"):
            prefix = key[: -len(".weight")]
            pairs.setdefault(prefix, {})["weight"] = tensor
        elif key.endswith(".bias"):
            prefix = key[: -len(".bias")]
            pairs.setdefault(prefix, {})["bias"] = tensor

    def _sort_key(prefix: str) -> tuple[int, str]:
        # Try to sort by any trailing integer (e.g. 'net.0' -> 0).
        for piece in reversed(prefix.split(".")):
            if piece.isdigit():
                return (int(piece), prefix)
        return (1 << 30, prefix)

    layers: list[ExportedLayer] = []
    for prefix in sorted(pairs.keys(), key=_sort_key):
        entry = pairs[prefix]
        if "weight" not in entry or "bias" not in entry:
            continue
        w_raw = entry["weight"]
        b_raw = entry["bias"]
        w = np.asarray(_to_numpy(w_raw), dtype=np.float32)
        b = np.asarray(_to_numpy(b_raw), dtype=np.float32)
        if w.ndim != 2 or b.ndim != 1 or w.shape[0] != b.shape[0]:
            # Skip non-dense layers (e.g. batchnorm).
            continue
        layers.append(ExportedLayer(weights=w, biases=b))

    if not layers:
        raise ValueError(
            "no dense (weight, bias) layer pairs found in state_dict — "
            f"keys were: {sorted(state_dict.keys())}"
        )
    return layers


def _to_numpy(tensor: Any) -> np.ndarray:
    """Convert a torch tensor (or numpy array) to numpy without importing torch lazily."""
    if hasattr(tensor, "detach"):
        tensor = tensor.detach()
    if hasattr(tensor, "cpu"):
        tensor = tensor.cpu()
    if hasattr(tensor, "numpy"):
        return tensor.numpy()  # type: ignore[no-any-return]
    return np.asarray(tensor)


def write_ocaml_binary(layers: Iterable[ExportedLayer], out_path: str | Path) -> Path:
    """Write layers to the OCaml binary format described in the module docstring."""
    layer_list = list(layers)
    if not layer_list:
        raise ValueError("cannot export empty layer list")
    # Validate the dim chain so downstream readers don't have to.
    for a, b in zip(layer_list, layer_list[1:]):
        if a.out_dim != b.in_dim:
            raise ValueError(
                f"dim mismatch between layers: {a.out_dim} -> {b.in_dim}"
            )

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with out.open("wb") as f:
        f.write(HEADER_STRUCT.pack(MAGIC, VERSION, len(layer_list)))
        for layer in layer_list:
            f.write(LAYER_HEADER_STRUCT.pack(layer.in_dim, layer.out_dim))
            # Row-major float32; weights already (out_dim, in_dim).
            f.write(np.ascontiguousarray(layer.weights, dtype=np.float32).tobytes())
            f.write(np.ascontiguousarray(layer.biases, dtype=np.float32).tobytes())
    return out


def read_ocaml_binary(path: str | Path) -> list[ExportedLayer]:
    """Read the OCaml binary format. Used by tests and the Python integration harness.

    Raises ``ValueError`` on bad magic, unsupported version, or truncation.
    """
    raw = Path(path).read_bytes()
    buf = io.BytesIO(raw)

    header = buf.read(HEADER_STRUCT.size)
    if len(header) != HEADER_STRUCT.size:
        raise ValueError(f"weights file too short (got {len(header)} bytes)")
    magic, version, n_layers = HEADER_STRUCT.unpack(header)
    if magic != MAGIC:
        raise ValueError(f"invalid magic bytes: {magic!r} (expected {MAGIC!r})")
    if version != VERSION:
        raise ValueError(f"unsupported version: {version} (expected {VERSION})")
    if n_layers <= 0:
        raise ValueError(f"n_layers must be > 0, got {n_layers}")

    layers: list[ExportedLayer] = []
    for layer_idx in range(n_layers):
        lh = buf.read(LAYER_HEADER_STRUCT.size)
        if len(lh) != LAYER_HEADER_STRUCT.size:
            raise ValueError(f"truncated layer header at layer {layer_idx}")
        in_dim, out_dim = LAYER_HEADER_STRUCT.unpack(lh)
        if in_dim <= 0 or out_dim <= 0:
            raise ValueError(
                f"invalid dims at layer {layer_idx}: in={in_dim}, out={out_dim}"
            )
        w_size = in_dim * out_dim * 4
        b_size = out_dim * 4
        w_bytes = buf.read(w_size)
        b_bytes = buf.read(b_size)
        if len(w_bytes) != w_size or len(b_bytes) != b_size:
            raise ValueError(f"truncated layer {layer_idx}")
        weights = np.frombuffer(w_bytes, dtype="<f4").reshape(out_dim, in_dim).copy()
        biases = np.frombuffer(b_bytes, dtype="<f4").copy()
        layers.append(ExportedLayer(weights=weights, biases=biases))
    return layers


# ── Numpy forward pass (matches OCaml loader's forward semantics) ────────


def nn_forward(layers: list[ExportedLayer], x: np.ndarray) -> np.ndarray:
    """MLP forward: ReLU between hidden layers, identity on the final layer.

    ``x`` can be a single input ``(in_dim,)`` or a batch ``(batch, in_dim)``.
    """
    single = x.ndim == 1
    batch = x if not single else x.reshape(1, -1)
    out = batch.astype(np.float32, copy=False)
    n = len(layers)
    for idx, layer in enumerate(layers):
        out = out @ layer.weights.T + layer.biases
        if idx < n - 1:
            out = np.maximum(out, 0.0)
    return out[0] if single else out


# ── Subcommand handlers ─────────────────────────────────────────────────


def _require_torch() -> Any:
    try:
        import torch  # noqa: WPS433

        return torch
    except ImportError as err:  # pragma: no cover — operator-time failure
        raise SystemExit(
            "torch is required; install via `pip install 'sibyl[deep]'`"
        ) from err


def _underlying_config(name: str) -> dict[str, float]:
    preset = _UNDERLYING_PRESETS.get(name.upper())
    if preset is None:
        raise SystemExit(
            f"unknown --underlying {name!r}; supported: "
            f"{sorted(_UNDERLYING_PRESETS)}"
        )
    return dict(preset)


def cmd_train(args: argparse.Namespace) -> int:
    """Delegate to ``DeepHedgeTrainer.train`` and persist the state_dict as .pt."""
    torch = _require_torch()
    from sibyl.domains.crypto.deep_hedge_trainer import DeepHedgeTrainer, HedgePolicy

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    cfg = _underlying_config(args.underlying)

    # Optionally re-seed the Heston regime from live observables so the policy
    # trains under production-like vol instead of the static preset (ADR-012).
    if getattr(args, "calibrate_from_ipc", False):
        from sibyl.trading.hedging.heston_calibrator import calibrate_heston_seed

        seed = calibrate_heston_seed(
            args.underlying,
            preset=cfg,
            realized_vol=getattr(args, "realized_vol", None),
        )
        cfg.update(seed.as_train_kwargs())
        logger.info(
            "Calibrated Heston seed (%s): v0=%.4f theta=%.4f sigma=%.3f rho=%.3f",
            seed.source,
            seed.v0,
            seed.theta,
            seed.sigma,
            seed.rho,
        )

    trainer = DeepHedgeTrainer()

    logger.info(
        "Starting train: underlying=%s epochs=%d batch=%d output=%s",
        args.underlying,
        args.epochs,
        args.batch,
        output,
    )
    result = trainer.train(
        n_paths=args.batch,
        n_steps=args.n_steps,
        spot=cfg["spot"],
        strike=cfg["strike"],
        tte=args.tte,
        v0=cfg["v0"],
        kappa=cfg["kappa"],
        theta=cfg["theta"],
        sigma=cfg["sigma"],
        rho=cfg["rho"],
        rate=cfg["rate"],
        cost_bps=args.cost_bps,
        max_lots=args.max_lots,
        window_size=args.window_size,
        n_epochs=args.epochs,
        alpha=args.alpha,
        output_dir=str(output.parent),
    )

    # Rebuild policy with the same architecture and reload trained weights from
    # the JSON export written by DeepHedgeTrainer. We don't have the live
    # ``policy`` object, but we *do* have its serialized form, so we rehydrate
    # an ``nn.Sequential`` and save its state_dict to ``--output``.
    weights_json = Path(result["weights_path"]).read_text()
    layers_json = json.loads(weights_json)["layers"]
    input_dim = len(layers_json[0]["weights"][0])
    hidden1 = len(layers_json[0]["weights"])
    hidden2 = len(layers_json[1]["weights"]) if len(layers_json) > 1 else hidden1

    policy = HedgePolicy(input_dim=input_dim, hidden1=hidden1, hidden2=hidden2)
    # Overwrite Linear params from the JSON. ``HedgePolicy.net`` is indexed
    # 0=Linear, 1=ReLU, 2=Linear, 3=ReLU, 4=Linear, 5=Tanh.
    linear_indices = [i for i, m in enumerate(policy.net) if isinstance(m, torch.nn.Linear)]
    assert len(linear_indices) == len(layers_json), (
        f"linear count mismatch: policy has {len(linear_indices)}, "
        f"trainer exported {len(layers_json)}"
    )
    with torch.no_grad():
        for net_idx, layer in zip(linear_indices, layers_json):
            policy.net[net_idx].weight.copy_(torch.tensor(layer["weights"], dtype=torch.float32))
            policy.net[net_idx].bias.copy_(torch.tensor(layer["biases"], dtype=torch.float32))

    torch.save(policy.state_dict(), output)
    logger.info(
        "Saved state_dict to %s (final CVaR=%.4f, device=%s)",
        output,
        result["final_cvar"],
        result["device"],
    )
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    """Load weights and report NN vs analytical-delta CVaR on fresh paths."""
    torch = _require_torch()
    from sibyl.domains.crypto.deep_hedge_trainer import DeepHedgeTrainer, HedgePolicy

    weights_path = Path(args.weights)
    if not weights_path.exists():
        print(f"error: weights file not found: {weights_path}", file=sys.stderr)
        return 2

    cfg = _underlying_config(args.underlying)
    trainer = DeepHedgeTrainer()

    # Simulate fresh Heston paths for evaluation.
    n_paths = args.n_paths
    n_steps = args.n_steps
    tte = args.tte
    dt = tte / n_steps
    rng = np.random.default_rng(args.seed)
    # Use the trainer's simulator but with a local RNG for reproducibility.
    old_state = np.random.get_state()
    np.random.seed(args.seed)
    try:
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
    finally:
        np.random.set_state(old_state)

    # ── NN-path ----------------------------------------------------------
    state_dict = torch.load(weights_path, map_location="cpu")
    # Infer architecture from the state_dict.
    linear_keys = sorted(k for k in state_dict if k.endswith(".weight"))
    first_w = state_dict[linear_keys[0]]
    input_dim = int(first_w.shape[1])
    hidden1 = int(first_w.shape[0])
    second_w = state_dict[linear_keys[1]] if len(linear_keys) > 1 else first_w
    hidden2 = int(second_w.shape[0])

    policy = HedgePolicy(input_dim=input_dim, hidden1=hidden1, hidden2=hidden2)
    policy.load_state_dict(state_dict)
    policy.eval()

    max_lots = args.max_lots
    window_size = args.window_size
    positions_nn = np.zeros((n_paths, n_steps), dtype=np.float32)
    with torch.no_grad():
        # Build features once using an iterative warm-up: the network's
        # hedge-ratio feature depends on prior positions.
        features = trainer.build_features(
            spots, vols, positions_nn, cfg["strike"], tte, max_lots, window_size, dt
        )
        feat_t = torch.tensor(features, dtype=torch.float32)
        for t in range(n_steps):
            pos_scaled = policy(feat_t[:, t, :]).squeeze(-1).numpy() * max_lots
            positions_nn[:, t] = pos_scaled

    nn_pnl = trainer.compute_hedge_pnl(spots, positions_nn, cfg["strike"], args.cost_bps)

    # ── Analytical Black-Scholes delta ---------------------------------
    positions_bs = _analytical_delta_positions(
        spots=spots,
        strike=cfg["strike"],
        rate=cfg["rate"],
        tte=tte,
        iv=float(np.sqrt(cfg["v0"])),
        max_lots=max_lots,
        rng=rng,
    )
    bs_pnl = trainer.compute_hedge_pnl(spots, positions_bs, cfg["strike"], args.cost_bps)

    nn_cvar = _cvar95(nn_pnl)
    bs_cvar = _cvar95(bs_pnl)

    report = {
        "underlying": args.underlying,
        "n_paths": n_paths,
        "n_steps": n_steps,
        "tte_years": tte,
        "cost_bps": args.cost_bps,
        "max_lots": max_lots,
        "nn_cvar_95": nn_cvar,
        "analytical_cvar_95": bs_cvar,
        # None when degenerate (non-finite / analytical CVaR<=0) → gate holds. Shares
        # the producer integrity helpers with run_deep_hedger_cycle.py so this
        # operator-invokable path writes the same fail-closed, validated artifact.
        "improvement_pct": safe_improvement_pct(nn_cvar, bs_cvar),
        "nn_mean_pnl": float(np.mean(nn_pnl)),
        "analytical_mean_pnl": float(np.mean(bs_pnl)),
    }
    ok, err = validate_eval_report(report)
    if not ok:
        logger.error("eval report invalid (%s) — forcing gate hold", err)
        report["improvement_pct"] = None
        report["error"] = err
    eval_path = weights_path.parent / "eval.json"
    atomic_write_json(eval_path, report)
    print(json.dumps(report, indent=2))
    return 0


def cmd_export_ocaml(args: argparse.Namespace) -> int:
    """Convert a .pt state_dict to the OCaml binary format."""
    weights_path = Path(args.weights)
    if not weights_path.exists():
        print(f"error: weights file not found: {weights_path}", file=sys.stderr)
        return 2

    torch = _require_torch()
    state_dict = torch.load(weights_path, map_location="cpu")
    layers = _extract_layers_from_state_dict(state_dict)
    out_path = Path(args.output)
    write_ocaml_binary(layers, out_path)
    print(
        f"wrote {out_path} ({len(layers)} layers, "
        f"{out_path.stat().st_size} bytes)"
    )
    return 0


# ── Helpers for evaluate ────────────────────────────────────────────────


def _cvar95(pnl: np.ndarray) -> float:
    """CVaR at 95% = negative mean of worst 5% of P&L outcomes."""
    n = pnl.shape[0]
    k = max(1, int(np.ceil(n * 0.05)))
    worst = np.sort(pnl)[:k]
    return float(-np.mean(worst))


def _norm_cdf(x: np.ndarray) -> np.ndarray:
    from math import erf, sqrt

    # Vectorized via numpy where possible; keep a numpy-friendly fallback.
    try:
        from scipy.stats import norm  # type: ignore[import-not-found]

        return norm.cdf(x)  # type: ignore[no-any-return]
    except ImportError:  # pragma: no cover — scipy is usually installed.
        vec = np.vectorize(lambda v: 0.5 * (1.0 + erf(v / sqrt(2.0))))
        return vec(x)


def _analytical_delta_positions(
    spots: np.ndarray,
    strike: float,
    rate: float,
    tte: float,
    iv: float,
    max_lots: int,
    rng: np.random.Generator,  # noqa: ARG001 — kept for future stochastic deltas
) -> np.ndarray:
    """Black-Scholes delta-hedge positions clipped to ``+/- max_lots``.

    Computes ``Delta = N(d1)`` for a short call at each time step against the
    observed spot path, then scales into ``[-max_lots, max_lots]``.
    """
    n_paths, n_steps_plus_1 = spots.shape
    n_steps = n_steps_plus_1 - 1
    positions = np.zeros((n_paths, n_steps), dtype=np.float32)
    dt = tte / n_steps

    for t in range(n_steps):
        remaining = max(tte - t * dt, 1e-8)
        s = spots[:, t]
        # d1 under flat-vol BS.
        with np.errstate(divide="ignore", invalid="ignore"):
            d1 = (np.log(s / strike) + (rate + 0.5 * iv * iv) * remaining) / (
                iv * np.sqrt(remaining)
            )
        delta = _norm_cdf(d1)
        # Short-call hedge: long ``delta`` units of underlying.
        positions[:, t] = np.clip(delta * max_lots, -max_lots, max_lots)
    return positions


# ── CLI plumbing ────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="train_deep_hedger",
        description="Deep hedger training CLI + OCaml weights exporter (T1.3).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # ── train ──
    p_train = sub.add_parser("train", help="train the policy and save .pt")
    p_train.add_argument(
        "--underlying",
        required=True,
        choices=sorted(_UNDERLYING_PRESETS),
        help="underlying preset (chooses spot/strike/Heston params)",
    )
    p_train.add_argument("--epochs", type=int, default=500)
    p_train.add_argument("--batch", type=int, default=4096, help="number of MC paths per epoch")
    p_train.add_argument("--n-steps", type=int, default=60)
    p_train.add_argument("--tte", type=float, default=30.0 / 365.0, help="time to expiry (years)")
    p_train.add_argument("--cost-bps", type=float, default=5.0)
    p_train.add_argument("--max-lots", type=int, default=10)
    p_train.add_argument("--window-size", type=int, default=10)
    p_train.add_argument("--alpha", type=float, default=0.95, help="CVaR confidence level")
    p_train.add_argument(
        "--calibrate-from-ipc",
        action="store_true",
        help="re-seed Heston params from live vol_term.json + --realized-vol (ADR-012)",
    )
    p_train.add_argument(
        "--realized-vol",
        type=float,
        default=None,
        help="annualized realized vol (e.g. 0.45) used as the v0 level when calibrating",
    )
    p_train.add_argument("--output", required=True, help="path to .pt weights file")
    p_train.set_defaults(func=cmd_train)

    # ── evaluate ──
    p_eval = sub.add_parser("evaluate", help="eval NN vs analytical CVaR on fresh paths")
    p_eval.add_argument("--weights", required=True, help="path to .pt weights file")
    p_eval.add_argument(
        "--underlying",
        default="SPX",
        choices=sorted(_UNDERLYING_PRESETS),
    )
    p_eval.add_argument("--n-paths", type=int, default=10000)
    p_eval.add_argument("--n-steps", type=int, default=60)
    p_eval.add_argument("--tte", type=float, default=30.0 / 365.0)
    p_eval.add_argument("--cost-bps", type=float, default=5.0)
    p_eval.add_argument("--max-lots", type=int, default=10)
    p_eval.add_argument("--window-size", type=int, default=10)
    p_eval.add_argument("--seed", type=int, default=42)
    p_eval.set_defaults(func=cmd_evaluate)

    # ── export-ocaml ──
    p_exp = sub.add_parser("export-ocaml", help="convert .pt to OCaml binary format")
    p_exp.add_argument("--weights", required=True, help="path to .pt state_dict")
    p_exp.add_argument("--output", required=True, help="output .bin path (OCaml side)")
    p_exp.set_defaults(func=cmd_export_ocaml)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
