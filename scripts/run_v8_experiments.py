#!/usr/bin/env python3
"""Run v8 ablation experiments — one lever at a time on v8c baseline.

Usage:
    uv run python scripts/run_v8_experiments.py           # Run all 4
    uv run python scripts/run_v8_experiments.py v8d v8e   # Run specific
"""

from __future__ import annotations

import json
import sys
import time

from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig


EXPERIMENTS = {
    "v8d": {
        "desc": "v8c + rank normalization",
        "overrides": {"rank_normalize": True, "use_meta_features": False, "quality_gate_pct": 0.0},
    },
    "v8e": {
        "desc": "v8c + quality gate 20%",
        "overrides": {
            "rank_normalize": False,
            "use_meta_features": False,
            "quality_gate_pct": 0.20,
        },
    },
    "v8f": {
        "desc": "v8c + meta-features (top 30)",
        "overrides": {
            "rank_normalize": False,
            "use_meta_features": True,
            "meta_feature_top_n": 30,
            "quality_gate_pct": 0.0,
        },
    },
    "v8g": {
        "desc": "v8c + relaxed options NaN threshold",
        "overrides": {
            "rank_normalize": False,
            "use_meta_features": False,
            "quality_gate_pct": 0.0,
            "options_nan_threshold": 0.80,
        },
    },
}


def run_experiment(name: str, exp: dict) -> dict:
    """Run a single experiment and return metrics."""
    print(f"\n{'=' * 60}")
    print(f"EXPERIMENT: {name} — {exp['desc']}")
    print(f"{'=' * 60}")

    overrides = {"output_dir": f"models/equities_{name}", **exp["overrides"]}
    config = EquitiesTrainerConfig.v8_alpha_preset(**overrides)

    print(f"  residualize: {config.residualize_target}")
    print(f"  rank_norm:   {config.rank_normalize}")
    print(f"  meta_feats:  {config.use_meta_features}")
    print(f"  quality:     {config.quality_gate_pct}")
    print(f"  opts_nan:    {config.options_nan_threshold}")

    start = time.time()
    trainer = EquitiesModelTrainer(config=config)
    metrics = trainer.train()
    elapsed = time.time() - start

    print(f"\n  RESULTS ({name}):")
    print(f"    IC:          {metrics.get('rank_ic', 'N/A'):.4f}")
    print(f"    IC IR:       {metrics.get('rank_ic_ir', 'N/A'):.3f}")
    print(f"    Hit Rate:    {metrics.get('hit_rate', 'N/A'):.1%}")
    print(f"    Monotonicity:{metrics.get('monotonicity', 'N/A'):.2f}")
    print(f"    NDCG:        {metrics.get('ndcg', 'N/A'):.4f}")
    print(f"    L/S Return:  {metrics.get('long_short_return', 'N/A'):.4f}")
    print(f"    Features:    {metrics.get('n_test', 'N/A')}")
    print(f"    Time:        {elapsed:.0f}s")

    return metrics


def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(EXPERIMENTS.keys())

    results = {}
    for name in targets:
        if name not in EXPERIMENTS:
            print(f"Unknown experiment: {name}. Valid: {list(EXPERIMENTS.keys())}")
            continue
        metrics = run_experiment(name, EXPERIMENTS[name])
        results[name] = metrics

    # Summary table
    print(f"\n\n{'=' * 70}")
    print("ABLATION SUMMARY (all vs v8c baseline)")
    print(f"{'=' * 70}")

    # Load baselines
    try:
        v8c = json.load(open("models/equities_v8c/metadata.json"))["metrics"]
        v8b = json.load(open("models/equities_v8b/metadata.json"))["metrics"]
    except Exception:
        v8c = {}
        v8b = {}

    header = f"{'Run':<6} {'Lever':<25} {'IC':>7} {'IC IR':>7} {'Hit%':>6} {'Mono':>5} {'NDCG':>6}"
    print(header)
    print("-" * len(header))

    if v8b:
        print(
            f"{'v8b':<6} {'(no residualization)':<25} {v8b.get('rank_ic', 0):>7.4f} {v8b.get('rank_ic_ir', 0):>7.3f} {v8b.get('hit_rate', 0):>5.1%} {v8b.get('monotonicity', 0):>5.2f} {v8b.get('ndcg', 0):>6.4f}"
        )
    if v8c:
        print(
            f"{'v8c':<6} {'(residualization only)':<25} {v8c.get('rank_ic', 0):>7.4f} {v8c.get('rank_ic_ir', 0):>7.3f} {v8c.get('hit_rate', 0):>5.1%} {v8c.get('monotonicity', 0):>5.2f} {v8c.get('ndcg', 0):>6.4f}"
        )

    for name, metrics in results.items():
        lever = EXPERIMENTS[name]["desc"].replace("v8c + ", "")
        print(
            f"{name:<6} {lever:<25} {metrics.get('rank_ic', 0):>7.4f} {metrics.get('rank_ic_ir', 0):>7.3f} {metrics.get('hit_rate', 0):>5.1%} {metrics.get('monotonicity', 0):>5.2f} {metrics.get('ndcg', 0):>6.4f}"
        )


if __name__ == "__main__":
    main()
