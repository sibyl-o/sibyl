"""Constrained hyperparameter sweep for equities alpha (simplicity-first)."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig


@dataclass(frozen=True)
class SweepConfig:
    max_depth: int
    learning_rate: float
    subsample: float
    colsample_bytree: float
    reg_alpha: float
    reg_lambda: float


def _search_space() -> list[SweepConfig]:
    return [
        SweepConfig(*vals)
        for vals in product(
            [4, 6],              # max_depth
            [0.03, 0.05],        # learning_rate
            [0.7, 0.8],          # subsample
            [0.7, 0.8],          # colsample_bytree
            [0.05, 0.10],        # reg_alpha
            [1.0, 1.5],          # reg_lambda
        )
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Equities constrained hyperparameter sweep")
    parser.add_argument("--max-trials", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output-root", default="reports/equities_hparam_sweep")
    parser.add_argument("--universe-file", default="configs/equities_universe_liquid_v1.txt")
    parser.add_argument(
        "--feature-allowlist-file",
        default="configs/equities_feature_allowlist_v1.txt",
    )
    parser.add_argument("--sample-frequency-days", type=int, default=5)
    parser.add_argument("--target-winsor-pct", type=float, default=0.01)
    args = parser.parse_args()

    output_root = Path(args.output_root)
    output_root.mkdir(parents=True, exist_ok=True)

    space = _search_space()[: args.max_trials]
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_dir = output_root / f"run_{timestamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    summary: list[dict] = []

    for i, cfg in enumerate(space, start=1):
        row = {
            "trial": i,
            **asdict(cfg),
        }
        if args.dry_run:
            row["status"] = "dry_run"
            summary.append(row)
            continue

        trial_dir = run_dir / f"trial_{i:02d}"
        trainer_cfg = EquitiesTrainerConfig(
            output_dir=str(trial_dir),
            mode="cross_sectional",
            universe_file=args.universe_file,
            feature_allowlist_file=args.feature_allowlist_file,
            sample_frequency_days=args.sample_frequency_days,
            target_winsor_pct=args.target_winsor_pct,
            use_boruta=False,
            xgb_params={
                "max_depth": cfg.max_depth,
                "learning_rate": cfg.learning_rate,
                "subsample": cfg.subsample,
                "colsample_bytree": cfg.colsample_bytree,
                "reg_alpha": cfg.reg_alpha,
                "reg_lambda": cfg.reg_lambda,
            },
        )
        trainer = EquitiesModelTrainer(trainer_cfg)
        metrics = trainer.train()

        row.update(
            {
                "status": "ok",
                "rank_ic": metrics.get("rank_ic"),
                "rank_ic_ir": metrics.get("rank_ic_ir"),
                "long_short_return": metrics.get("long_short_return"),
                "rmse": metrics.get("rmse"),
                "trial_output": str(trial_dir),
            }
        )
        summary.append(row)

    summary_path = run_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2))

    md_path = run_dir / "README.md"
    lines = [
        "# Equities Hyperparameter Sweep",
        f"- Generated: {datetime.now(UTC).isoformat()}",
        f"- Trials: {len(summary)}",
        f"- Dry run: {args.dry_run}",
        f"- Universe file: `{args.universe_file}`",
        f"- Feature allowlist: `{args.feature_allowlist_file}`",
        f"- sample_frequency_days: `{args.sample_frequency_days}`",
        f"- target_winsor_pct: `{args.target_winsor_pct}`",
        "- Boruta: `disabled`",
        "",
        "## Trials",
        "```",
        json.dumps(summary, indent=2),
        "```",
    ]
    md_path.write_text("\n".join(lines))

    print(f"Saved sweep summary: {summary_path}")
    print(f"Saved sweep report: {md_path}")


if __name__ == "__main__":
    main()
