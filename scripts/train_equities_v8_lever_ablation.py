#!/usr/bin/env python3
"""Equities v8 alpha-lever ablation runner (E3 substrate, PR-1).

The 2026-05-02 forensic (docs/audits/equities_v8_levers_forensic.md) trained
all three v8 alpha levers stacked and saw rank_ic degrade 21% vs v7. CLAUDE.md
mandates "ablate one-at-a-time, not stacked" — this script is the substrate
that lets the operator do exactly that, one invocation per lever.

Each invocation builds a v7-equivalent training config (via v8_alpha_preset)
with all three levers EXPLICITLY set: the named lever True, the other two
False. This sidesteps the `--preset v8 --rank-normalize` silently-stacks-two
bug (the v8 preset defaults residualize_target=True, so the CLI flag-merge
path can produce a 2-lever-stacked config when the operator wanted isolation).

Usage:
    python scripts/train_equities_v8_lever_ablation.py --lever residualize_target [--dry-run]
    python scripts/train_equities_v8_lever_ablation.py --lever rank_normalize
    python scripts/train_equities_v8_lever_ablation.py --lever use_meta_features

Outputs (per invocation):
- models/equities_v8_<lever>_<date>/         (trainer-written artifacts)
- data/equities_v8_lever_ablation_<lever>.json   (comparison vs v7)
- models/registry.json entry, status=experimental, notes label the lever

Exit codes:
- 0: success (or dry-run printed clean)
- 1: training raised; the JSON output captures the exception in `error`
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
MODELS_DIR = PROJECT_ROOT / "models"

# v7 baseline constants, source of truth: docs/audits/equities_v8_levers_forensic.md.
# Frozen here so the runner doesn't silently drift if the forensic doc is edited.
V7_BASELINE: dict[str, float] = {
    "rank_ic": 0.1391,
    "rank_ic_ir": 1.0559,
    "hit_rate": 0.8986,
}

LEVERS = ("residualize_target", "rank_normalize", "use_meta_features")


def build_config(lever: str, date: str) -> Any:
    """Construct the trainer config with exactly one lever True.

    Returns an EquitiesTrainerConfig. Imports happen here (not at module
    top) so `--dry-run` doesn't pay the import cost on environments
    without the equities deps installed.
    """
    from sibyl.domains.equities.trainer import EquitiesTrainerConfig

    output_dir = str(MODELS_DIR / f"equities_v8_{lever}_{date}")
    return EquitiesTrainerConfig.v8_alpha_preset(
        output_dir=output_dir,
        residualize_target=(lever == "residualize_target"),
        rank_normalize=(lever == "rank_normalize"),
        use_meta_features=(lever == "use_meta_features"),
    )


def compute_deltas(model_metrics: dict[str, float]) -> dict[str, dict[str, float]]:
    """Compare the trained model's metrics to v7 baseline.

    Returns {metric: {baseline, candidate, delta, pct}} for each canary
    metric. Missing metrics show up as null candidate/delta — caller can
    treat that as a training failure even if exit-status was 0.
    """
    out: dict[str, dict[str, float]] = {}
    for k, baseline in V7_BASELINE.items():
        candidate = model_metrics.get(k)
        if candidate is None:
            out[k] = {"baseline": baseline, "candidate": None, "delta": None, "pct": None}  # type: ignore[dict-item]
            continue
        delta = candidate - baseline
        pct = delta / baseline if baseline else 0.0
        out[k] = {
            "baseline": round(baseline, 6),
            "candidate": round(candidate, 6),
            "delta": round(delta, 6),
            "pct": round(pct, 4),
        }
    return out


def read_trained_metrics(output_dir: Path) -> dict[str, float]:
    """Pull metrics block out of the trainer's metadata.json.

    Empty dict if metadata.json missing — caller falls through to a
    "no metrics" comparison rather than crashing.
    """
    meta_path = output_dir / "metadata.json"
    if not meta_path.exists():
        logger.warning("metadata.json missing at %s", meta_path)
        return {}
    with meta_path.open() as f:
        meta = json.load(f)
    return meta.get("metrics", {}) or {}


def register_model(
    lever: str,
    output_dir: Path,
    metrics: dict[str, Any],
    feature_names: list[str],
) -> None:
    """Append the trained candidate to models/registry.json.

    status=experimental — substrate doesn't auto-promote. Operator
    inspects the comparison JSON, decides per the gates documented
    in the scoping doc (NEUTRAL / ADDITIVE / DEGRADES).
    """
    from sibyl.models.registry import ModelEntry, ModelRegistry

    now_iso = datetime.now(UTC).isoformat()
    rel_path = (
        str(output_dir.relative_to(PROJECT_ROOT)) if output_dir.is_absolute() else str(output_dir)
    )
    entry = ModelEntry(
        model_id=output_dir.name,
        domain="equities",
        version=8,
        path=rel_path,
        status="experimental",
        trained_at=now_iso,
        registered_at=now_iso,
        n_features=len(feature_names),
        features=feature_names,
        metrics=metrics,
        description=f"v8 lever ablation: only {lever}=True",
        parent_version="equities_v7",
    )
    registry = ModelRegistry()
    registry.register(entry)
    logger.info("registered %s in models/registry.json", entry.model_id)


def write_comparison(lever: str, payload: dict[str, Any]) -> Path:
    """Atomically write the lever-comparison JSON to data/."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DATA_DIR / f"equities_v8_lever_ablation_{lever}.json"
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    tmp.replace(out_path)
    return out_path


def run(lever: str, date: str, *, dry_run: bool) -> int:
    """Execute one ablation. Returns exit code (0 success, 1 training failure)."""
    if lever not in LEVERS:
        logger.error("unknown lever %r — choose one of %s", lever, LEVERS)
        return 2

    config = build_config(lever, date)
    output_dir = Path(config.output_dir)
    logger.info("lever=%s output_dir=%s dry_run=%s", lever, output_dir, dry_run)
    logger.info(
        "lever flags: residualize_target=%s rank_normalize=%s use_meta_features=%s",
        config.residualize_target,
        config.rank_normalize,
        config.use_meta_features,
    )

    if dry_run:
        # Substrate-only dry-run: print resolved config, skip training, skip
        # registry write. Exits 0 to keep the substrate test green on Mac.
        print(
            json.dumps(
                {
                    "lever": lever,
                    "output_dir": str(output_dir),
                    "residualize_target": config.residualize_target,
                    "rank_normalize": config.rank_normalize,
                    "use_meta_features": config.use_meta_features,
                    "target_horizon_days": config.target_horizon_days,
                    "n_estimators": config.n_estimators,
                },
                indent=2,
            )
        )
        return 0

    from sibyl.domains.equities.trainer import EquitiesModelTrainer

    payload: dict[str, Any] = {
        "lever": lever,
        "date": date,
        "output_dir": str(output_dir),
        "v7_baseline": V7_BASELINE,
        "started_at": datetime.now(UTC).isoformat(),
    }

    try:
        trainer = EquitiesModelTrainer(config)
        trainer.train()
    except Exception as exc:  # noqa: BLE001 — preserve the audit trail
        payload["error"] = f"{type(exc).__name__}: {exc}"
        payload["traceback"] = traceback.format_exc()
        payload["finished_at"] = datetime.now(UTC).isoformat()
        write_comparison(lever, payload)
        logger.exception("training failed for lever=%s", lever)
        return 1

    metrics = read_trained_metrics(output_dir)
    feature_names: list[str] = []
    fn_path = output_dir / "feature_names.json"
    if fn_path.exists():
        with fn_path.open() as f:
            feature_names = json.load(f)

    payload["finished_at"] = datetime.now(UTC).isoformat()
    payload["metrics"] = metrics
    payload["deltas_vs_v7"] = compute_deltas(metrics)
    payload["n_features"] = len(feature_names)
    write_comparison(lever, payload)

    register_model(lever, output_dir, metrics, feature_names)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--lever",
        required=True,
        choices=LEVERS,
        help="Which lever to flip ON for this run; the other two stay OFF.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved config and exit; do not train, register, or write JSON.",
    )
    parser.add_argument(
        "--date",
        default=datetime.now(UTC).date().isoformat(),
        help="Date tag for the output_dir / model_id (default: today UTC).",
    )
    args = parser.parse_args(argv)
    return run(args.lever, args.date, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
