#!/usr/bin/env python3
"""Run the VS-10 pre-registered paired-lever retrain: v7 recipe vs +use_meta_features.

Pre-registration (read it first, it is LOCKED at merge):
    docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md

WHAT THIS RUNS
    Two arms, K seeds each, paired BY SEED on ONE pinned panel:
      baseline   = the ADR-028 gate-bar recipe exactly as the weekly retrain builds it
                   (EquitiesTrainerConfig defaults + mode=cross_sectional,
                   target_horizon_days=252, model_type=lambdarank, use_boruta=True)
      treatment  = identical + use_meta_features=True
    The panel is pinned with --data-end-date on BOTH arms (no CLI flag exists for it on
    `sibyl train`, which is why this is a driver and not a shell loop) and, optionally,
    a frozen --data-dir copy of data/equities so the store cannot move between arms.

WHAT IT DELIBERATELY DOES NOT DO
    * It never calls `_auto_register_model`: the arms are measurements, not registry
      candidates. Under /etc/sibyl/env (SIBYL_REGISTRY_BACKEND=pg) a `sibyl train` run
      would register both arms as PG `experimental` rows and `cleanup_models` would
      archive them ~24h later — the fate the 08-02 gate-bar run escaped only because
      it ran from a side directory on the JSON backend.
    * It never builds from `v8_alpha_preset` or scripts/train_equities_v8_lever_ablation.py:
      both silently carry sample_weight_halflife_days=365 and compute_pbo=True, which is
      how the voided 2026-05-31 shadow was never a one-variable change from v7.
    * It refuses to run the treatment arm before every baseline seed exists, so the A/A
      null (within-baseline spread) is on disk BEFORE any treatment number is produced.

OUTPUT (all under --out-root, never /tmp — gmk wipes /tmp on reboot and journald
retains ~5 days):
    manifest.json                 git SHA, library versions, args, both configs,
                                  price-store snapshot (file count, max-date histogram,
                                  content hash)
    <arm>_seed<k>/                the trainer's artifacts incl. the VS-10 sidecars
                                  (rank_ic_per_period.json, test_predictions.parquet)
    <arm>_seed<k>/arm_manifest.json
    aa_report.json                baseline-only descriptives + within-baseline pairs
    verdict.json                  the pre-registered branch (INVALID/KILL/HOLD/PROCEED)

EXIT CODES
    0  verdict written (KILL / HOLD / PROCEED), or baseline-only A/A report written
    1  a training run raised, or the treatment was requested before the baseline exists
    2  verdict INVALID (a validity precondition failed — diagnose, do not re-run blindly)

Usage (gmk, see the pre-registration §6 for the systemd-run wrapper):
    python scripts/run_equities_paired_retrain.py --out-root /home/sibyl/ab_meta_<date> \\
        --data-end-date 2026-08-28 --arms baseline
    # read aa_report.json, THEN:
    python scripts/run_equities_paired_retrain.py --out-root /home/sibyl/ab_meta_<date> \\
        --data-end-date 2026-08-28 --arms treatment
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import platform
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("run_equities_paired_retrain")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: The FOUR fields on which the weekly / gate-bar recipe departs from
#: EquitiesTrainerConfig's dataclass defaults — exactly what
#: `sibyl train equities --ranker lambdarank --horizon 252 --boruta` sets
#: (src/sibyl/cli/training.py, the no-preset branch). Everything else is a default.
GATE_BAR_RECIPE: dict[str, Any] = {
    "mode": "cross_sectional",
    "target_horizon_days": 252,
    "model_type": "lambdarank",
    "use_boruta": True,
}

ARMS: tuple[str, ...] = ("baseline", "treatment")
DEFAULT_SEEDS: tuple[int, ...] = (42, 7, 101)

#: Files an arm must have produced to count as trained (the sidecar is REQUIRED —
#: without it the run cannot be paired and the resumable skip must not accept it).
REQUIRED_ARTIFACTS: tuple[str, ...] = (
    "metadata.json",
    "feature_names.json",
    "rank_ic_per_period.json",
)


def arm_output_dir(out_root: str | Path, arm: str, seed: int) -> Path:
    return Path(out_root) / f"{arm}_seed{int(seed)}"


def build_arm_config(
    arm: str,
    seed: int,
    *,
    out_root: str | Path,
    data_end_date: str,
    data_dir: str = "data/equities",
) -> Any:
    """The exact EquitiesTrainerConfig for one arm-seed.

    baseline  = defaults + GATE_BAR_RECIPE + the three pins (data_dir, data_end_date,
                random_state)
    treatment = baseline + use_meta_features=True (meta_feature_top_n stays at the
                dataclass default, 30)
    """
    if arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}, got {arm!r}")
    from sibyl.domains.equities.trainer import EquitiesTrainerConfig

    return EquitiesTrainerConfig(
        output_dir=str(arm_output_dir(out_root, arm, seed)),
        data_dir=str(data_dir),
        data_end_date=str(data_end_date),
        random_state=int(seed),
        use_meta_features=(arm == "treatment"),
        **GATE_BAR_RECIPE,
    )


def snapshot_store(data_dir: str | Path) -> dict[str, Any]:
    """What the price store looked like when the arms trained.

    Per-file (name, max date, row count) folded into a content hash plus a max-date
    histogram — enough to prove two arms saw the same store, or that a later re-run
    did not. Read-only; a file that cannot be read is listed, not fatal.
    """
    import pandas as pd

    prices = Path(data_dir) / "prices"
    rows: list[str] = []
    hist: dict[str, int] = {}
    unreadable: list[str] = []
    files = sorted(prices.glob("*.parquet")) if prices.is_dir() else []
    for f in files:
        try:
            df = pd.read_parquet(f, columns=["date"])
            mx = pd.to_datetime(df["date"]).max()
            key = mx.date().isoformat() if pd.notna(mx) else "NaT"
            rows.append(f"{f.name}:{key}:{len(df)}")
            hist[key] = hist.get(key, 0) + 1
        except Exception as exc:  # noqa: BLE001 — a snapshot never fails the run
            unreadable.append(f"{f.name}: {type(exc).__name__}")
    digest = hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()
    return {
        "data_dir": str(data_dir),
        "n_price_files": len(files),
        "max_date_histogram": dict(sorted(hist.items())),
        "content_sha256": digest,
        "unreadable": unreadable,
        "snapshot_at": datetime.now(UTC).isoformat(),
    }


def environment_manifest() -> dict[str, Any]:
    """Code SHA + library versions — the part of provenance /tmp and journald lose."""
    out: dict[str, Any] = {"python": platform.python_version()}
    try:
        out["git_sha"] = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except Exception as exc:  # noqa: BLE001 — provenance is best-effort, never fatal
        out["git_sha"] = f"unavailable: {type(exc).__name__}"
    for mod in ("lightgbm", "xgboost", "pandas", "numpy", "scipy", "shap"):
        try:
            out[mod] = __import__(mod).__version__
        except Exception:  # noqa: BLE001 — a missing optional dep is itself the fact
            out[mod] = None
    try:
        from sibyl.build import build_provenance

        out["sibyl_build"] = build_provenance()
    except Exception:  # noqa: BLE001
        out["sibyl_build"] = None
    return out


def is_trained(out_dir: Path) -> bool:
    return all((out_dir / name).exists() for name in REQUIRED_ARTIFACTS)


def run_arm(config: Any) -> dict[str, Any]:
    """Train one arm-seed. Returns the trainer's metrics plus timing."""
    from sibyl.domains.equities.trainer import EquitiesModelTrainer

    started = time.time()
    metrics = EquitiesModelTrainer(config).train()
    return {"metrics": metrics, "seconds": round(time.time() - started, 1)}


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    tmp.replace(path)


def load_runs(out_root: Path, arm: str, seeds: tuple[int, ...]) -> list[Any]:
    from sibyl.domains.equities.paired_lever_trial import load_arm_run

    runs = []
    for seed in seeds:
        d = arm_output_dir(out_root, arm, seed)
        if is_trained(d):
            runs.append(load_arm_run(d, arm=arm, seed=seed))
    return runs


def score(out_root: Path, seeds: tuple[int, ...]) -> tuple[str, dict[str, Any]]:
    """Score whatever is on disk.

    Returns ``("verdict", verdict_dict)`` when every seed of BOTH arms exists,
    ``("aa_report", report)`` when only the baseline is complete, and
    ``("incomplete", report)`` otherwise. Files are written alongside.
    """
    from itertools import combinations

    from sibyl.domains.equities.paired_lever_trial import decide, pair_runs

    baseline = load_runs(out_root, "baseline", seeds)
    treatment = load_runs(out_root, "treatment", seeds)
    b_by_seed = {r.seed: r for r in baseline}

    aa_pairs = {
        f"{i}-{j}": round(pair_runs(b_by_seed[i], b_by_seed[j]).mean_delta, 4)
        for i, j in combinations(sorted(b_by_seed), 2)
    }
    report: dict[str, Any] = {
        "seeds": list(seeds),
        "baseline": [
            {
                "seed": r.seed,
                "rank_ic": r.rank_ic,
                "rank_ic_ir": r.rank_ic_ir,
                "n_periods": r.n_periods,
                "basis": r.basis,
                "n_features": len(r.feature_names),
                "n_meta_features": r.n_meta_features,
                "best_iteration": r.best_iteration,
            }
            for r in baseline
        ],
        "baseline_aa_pairs_mean_delta": aa_pairs,
        "baseline_aa_max_abs": (max(abs(v) for v in aa_pairs.values()) if aa_pairs else None),
        "treatment_present": [r.seed for r in treatment],
        "scored_at": datetime.now(UTC).isoformat(),
    }
    _write_json(out_root / "aa_report.json", report)

    if len(baseline) == len(seeds) and len(treatment) == len(seeds):
        verdict = decide(baseline, treatment)
        payload = json.loads(verdict.to_json())
        payload["scored_at"] = report["scored_at"]
        _write_json(out_root / "verdict.json", payload)
        return "verdict", payload
    if len(baseline) == len(seeds):
        return "aa_report", report
    return "incomplete", report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--out-root", required=True, help="side directory for all artifacts (not models/, not /tmp)"
    )
    parser.add_argument(
        "--data-end-date",
        required=True,
        help="ISO date the panel is clipped to on BOTH arms (pins calendar, split, test dates)",
    )
    parser.add_argument(
        "--data-dir", default="data/equities", help="price/feature store (a frozen copy is best)"
    )
    parser.add_argument(
        "--seeds",
        default=",".join(str(s) for s in DEFAULT_SEEDS),
        help="comma-separated seeds; the k-th baseline seed pairs with the k-th treatment seed",
    )
    parser.add_argument(
        "--arms",
        default="baseline,treatment",
        help="which arms to train, in order (treatment requires every baseline seed on disk)",
    )
    parser.add_argument(
        "--force", action="store_true", help="retrain arm-seeds that already have artifacts"
    )
    parser.add_argument(
        "--score-only", action="store_true", help="skip training; score what is on disk"
    )
    parser.add_argument("--dry-run", action="store_true", help="print both configs and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    out_root = Path(args.out_root)
    seeds = tuple(int(s) for s in args.seeds.split(",") if s.strip())
    arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
    for arm in arms:
        if arm not in ARMS:
            parser.error(f"unknown arm {arm!r}; choose from {ARMS}")
    # Baseline ALWAYS precedes treatment regardless of the order typed.
    arms = tuple(a for a in ARMS if a in arms)

    configs = {
        arm: {
            seed: build_arm_config(
                arm,
                seed,
                out_root=out_root,
                data_end_date=args.data_end_date,
                data_dir=args.data_dir,
            )
            for seed in seeds
        }
        for arm in ARMS
    }

    if args.dry_run:
        for arm in ARMS:
            for seed in seeds:
                print(f"--- {arm} seed={seed} ---")
                print(json.dumps(asdict(configs[arm][seed]), indent=2, default=str))
        return 0

    if "treatment" in arms and "baseline" not in arms:
        missing = [s for s in seeds if not is_trained(arm_output_dir(out_root, "baseline", s))]
        if missing:
            logger.error(
                "treatment requested but baseline seeds %s are not on disk under %s — "
                "the A/A null must exist before any treatment number (pre-registration §5)",
                missing,
                out_root,
            )
            return 1

    if not args.score_only:
        out_root.mkdir(parents=True, exist_ok=True)
        manifest_path = out_root / "manifest.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
        manifest.setdefault("created_at", datetime.now(UTC).isoformat())
        manifest["args"] = vars(args)
        manifest["environment"] = environment_manifest()
        manifest["store_snapshot"] = snapshot_store(args.data_dir)
        manifest["configs"] = {
            arm: {str(s): asdict(configs[arm][s]) for s in seeds} for arm in ARMS
        }
        manifest["gate_bar_recipe"] = GATE_BAR_RECIPE
        _write_json(manifest_path, manifest)

        for arm in arms:
            for seed in seeds:
                cfg = configs[arm][seed]
                d = Path(cfg.output_dir)
                if is_trained(d) and not args.force:
                    logger.info(
                        "skip %s seed=%s (artifacts present; --force to retrain)", arm, seed
                    )
                    continue
                logger.info("train %s seed=%s -> %s", arm, seed, d)
                started_at = datetime.now(UTC).isoformat()
                try:
                    result = run_arm(cfg)
                except Exception as exc:  # noqa: BLE001 — record, then stop the run
                    _write_json(
                        d / "arm_manifest.json",
                        {
                            "arm": arm,
                            "seed": seed,
                            "started_at": started_at,
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                    logger.exception("training failed for %s seed=%s", arm, seed)
                    return 1
                _write_json(
                    d / "arm_manifest.json",
                    {
                        "arm": arm,
                        "seed": seed,
                        "started_at": started_at,
                        "finished_at": datetime.now(UTC).isoformat(),
                        "seconds": result["seconds"],
                        "config": asdict(cfg),
                        "metrics": result["metrics"],
                    },
                )

    kind, payload = score(out_root, seeds)
    if kind == "verdict":
        print(json.dumps(payload, indent=2, default=str))
        return 2 if payload.get("branch") == "INVALID" else 0
    print(json.dumps(payload, indent=2, default=str))
    if kind == "incomplete":
        logger.warning("baseline incomplete under %s — nothing to score yet", out_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
