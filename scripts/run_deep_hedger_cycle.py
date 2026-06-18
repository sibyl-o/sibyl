#!/usr/bin/env python3
"""Deep-hedger training cycle: calibrate → train(staging) → evaluate → gate → promote.

One underlying per invocation. Mirrors the festina-writer cadence pattern: the
``sibyl-deep-hedger-train.timer`` runs this weekly per underlying. Every step is
logged as one JSONL line so an operator can reconstruct why a policy was (not)
promoted.

The promotion is gated by ADR-005 §5 (see ``sibyl.trading.hedging.hedger_gate``):
with 0 DL experts trained in production today, the gate holds and **no production
weights are written** — the OCaml ``Deep_hedger`` strategy and the Python futures
host stay on their analytical baselines. Set ``SIBYL_DEEP_HEDGER_BYPASS_GATE=1``
for offline experiments.

Layout written::

    models/deep_hedge/<U>/staging/{hedge_weights,hedge_normalizer,eval}.json
    models/deep_hedge/<U>/        {hedge_weights,hedge_normalizer}.json   (on promote)

Examples
--------
    # Gated default — trains to staging, gate holds, nothing promoted.
    uv run python scripts/run_deep_hedger_cycle.py --underlying BTC --epochs 100

    # Offline: force promotion to exercise the NN inference path.
    SIBYL_DEEP_HEDGER_BYPASS_GATE=1 uv run python scripts/run_deep_hedger_cycle.py \\
        --underlying SPY --epochs 100
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

# Same dir → importable when run as ``python scripts/run_deep_hedger_cycle.py``.
import train_deep_hedger as tdh  # noqa: E402

from sibyl.trading.hedging.eval_report import (  # noqa: E402
    atomic_write_json,
    safe_improvement_pct,
    validate_eval_report,
)
from sibyl.trading.hedging.hedger_gate import evaluate_hedger_deploy_gate  # noqa: E402
from sibyl.trading.hedging.heston_calibrator import calibrate_heston_seed  # noqa: E402
from sibyl.trading.hedging.policy_inference import (  # noqa: E402
    load_normalizer,
    load_policy,
)
from sibyl.trading.hedging.promote import promote_if_gated  # noqa: E402
from sibyl.trading.hedging.registry_sync import register_hedger_policy  # noqa: E402

logger = logging.getLogger("deep_hedger_cycle")


def _evaluate_staged_policy(
    *,
    trainer: Any,
    staging_dir: Path,
    cfg: dict[str, float],
    n_paths: int,
    n_steps: int,
    tte: float,
    cost_bps: float,
    max_lots: int,
    window_size: int,
    seed: int,
) -> dict[str, Any]:
    """Out-of-sample CVaR₉₅: staged NN policy vs analytical BS delta.

    Pure NumPy (no torch) — loads the JSON the trainer just wrote via
    ``policy_inference`` so it exercises the exact production inference path.
    """
    dt = tte / n_steps
    rng = np.random.default_rng(seed)
    old_state = np.random.get_state()
    np.random.seed(seed)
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

    policy = load_policy(staging_dir / "hedge_weights.json")
    normalizer = load_normalizer(staging_dir / "hedge_normalizer.json")

    # Single feature build with zero positions (matches train_deep_hedger's
    # evaluate semantics), then a per-step batched forward.
    positions_nn = np.zeros((n_paths, n_steps), dtype=np.float64)
    features = trainer.build_features(
        spots, vols, positions_nn, cfg["strike"], tte, max_lots, window_size, dt
    )
    for t in range(n_steps):
        x = normalizer.normalize(features[:, t, :])
        frac = policy.forward_batch(x)[:, 0]  # tanh ∈ [-1, 1]
        positions_nn[:, t] = frac * max_lots

    nn_pnl = trainer.compute_hedge_pnl(spots, positions_nn, cfg["strike"], cost_bps)
    positions_bs = tdh._analytical_delta_positions(
        spots=spots,
        strike=cfg["strike"],
        rate=cfg["rate"],
        tte=tte,
        iv=float(np.sqrt(cfg["v0"])),
        max_lots=max_lots,
        rng=rng,
    )
    bs_pnl = trainer.compute_hedge_pnl(spots, positions_bs, cfg["strike"], cost_bps)

    nn_cvar = tdh._cvar95(nn_pnl)
    bs_cvar = tdh._cvar95(bs_pnl)
    return {
        "n_paths": n_paths,
        "n_steps": n_steps,
        "tte_years": tte,
        "cost_bps": cost_bps,
        "max_lots": max_lots,
        "nn_cvar_95": nn_cvar,
        "analytical_cvar_95": bs_cvar,
        # None when degenerate (non-finite, or analytical CVaR<=0 from an empty
        # chain / zero-vol paths) → the gate holds on it. Note bs_cvar!=0 would NOT
        # catch NaN (NaN!=0 is True), so the inline ratio could emit NaN.
        "improvement_pct": safe_improvement_pct(nn_cvar, bs_cvar),
        "nn_mean_pnl": float(np.mean(nn_pnl)),
        "analytical_mean_pnl": float(np.mean(bs_pnl)),
    }


def run_cycle(args: argparse.Namespace) -> dict[str, Any]:
    from sibyl.domains.crypto.deep_hedge_trainer import DeepHedgeTrainer

    underlying = args.underlying.upper()
    models_root = Path(args.models_root)
    staging_dir = models_root / underlying / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)

    cfg = tdh._underlying_config(underlying)
    seed = calibrate_heston_seed(underlying, preset=cfg, realized_vol=args.realized_vol)
    cfg.update(seed.as_train_kwargs())

    trainer = DeepHedgeTrainer()
    train_result = trainer.train(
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
        output_dir=str(staging_dir),
    )

    eval_report = _evaluate_staged_policy(
        trainer=trainer,
        staging_dir=staging_dir,
        cfg=cfg,
        n_paths=args.eval_paths,
        n_steps=args.n_steps,
        tte=args.tte,
        cost_bps=args.cost_bps,
        max_lots=args.max_lots,
        window_size=args.window_size,
        seed=args.seed,
    )
    # Validate before trusting the report; a broken trainer run must force a gate
    # hold, not write a plausible-looking file. Atomic write so a crash mid-write
    # can't leave a truncated eval.json the gate later reads.
    ok, err = validate_eval_report(eval_report)
    if not ok:
        logger.error("eval report invalid (%s) — forcing gate hold", err)
        eval_report["improvement_pct"] = None  # gate holds on a non-finite/None improvement
        eval_report["error"] = err
    atomic_write_json(staging_dir / "eval.json", eval_report)

    decision = evaluate_hedger_deploy_gate(eval_report=eval_report)
    promote = promote_if_gated(underlying, models_root=models_root, decision=decision)

    registered = register_hedger_policy(
        underlying,
        eval_report=eval_report,
        promoted=promote.promoted,
        prod_weights_path=str(promote.prod_weights_path),
        calibration_source=seed.source,
        window_size=args.window_size,
    )

    record = {
        "ts": datetime.now(UTC).isoformat(),
        "underlying": underlying,
        "calibration": {"source": seed.source, "calibrated": seed.calibrated},
        "final_cvar_train": train_result.get("final_cvar"),
        "eval": eval_report,
        "gate": {"passed": decision.passed, "reason": decision.reason},
        "promoted": promote.promoted,
        "registered": registered,
        "prod_weights_path": str(promote.prod_weights_path),
    }
    if args.log_path:
        log_path = Path(args.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as f:
            f.write(json.dumps(record) + "\n")
    print(json.dumps(record, indent=2))
    return record


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="run_deep_hedger_cycle", description=__doc__)
    p.add_argument("--underlying", required=True, choices=sorted(tdh._UNDERLYING_PRESETS))
    p.add_argument("--epochs", type=int, default=200)
    p.add_argument("--batch", type=int, default=4096, help="MC paths per epoch")
    p.add_argument("--n-steps", type=int, default=60)
    p.add_argument("--tte", type=float, default=30.0 / 365.0)
    p.add_argument("--cost-bps", type=float, default=5.0)
    p.add_argument("--max-lots", type=int, default=10)
    p.add_argument("--window-size", type=int, default=10)
    p.add_argument("--alpha", type=float, default=0.95)
    p.add_argument("--realized-vol", type=float, default=None)
    p.add_argument("--eval-paths", type=int, default=10000)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--models-root", default="models/deep_hedge")
    p.add_argument("--log-path", default="data/deep_hedger_cycle.jsonl")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    t0 = time.time()
    run_cycle(args)
    logger.info("cycle complete in %.1fs", time.time() - t0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
