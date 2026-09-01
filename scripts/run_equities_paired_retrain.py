#!/usr/bin/env python3
"""Run the VS-10 pre-registered paired-lever retrain: v7 recipe vs +use_meta_features.

Pre-registration (read it first, it is LOCKED at merge):
    docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md

WHAT THIS RUNS (one invocation, one immutable manifest, mechanical gates)
    1. Freezes the trial: `manifest.json` is created EXCLUSIVELY (never overwritten)
       with the git SHA (+ dirty flag), library versions, env pins, the byte-level hash
       of every price file in the frozen --data-dir, the derived --data-end-date (the
       latest date on which >= COVERAGE_FRAC of price files carry a bar — computed
       from the store, and a supplied value must MATCH), and every arm-seed's full
       config. A later invocation must match the manifest or it refuses to run.
    2. Trains the BASELINE arms (K seeds) — the ADR-028 gate-bar recipe: dataclass
       defaults + mode=cross_sectional, target_horizon_days=252, model_type=lambdarank,
       use_boruta=True, plus the trial's execution pins (data_end_date, frozen data_dir,
       random_state=seed, lgbm_deterministic=True). Every train is appended to
       `attempts.jsonl`; the FIRST completed attempt per arm-seed binds — a re-train
       requires --amendment <id>, which is recorded, never silent.
    3. Applies the FEASIBILITY gate: the null sd of D implied by the baseline seeds'
       scatter (sd_AA * sqrt(2/K)) must be <= noise_floor_max, or the trial stops as
       INVALID (exit 2) before any treatment compute — the rails cannot screen a pipeline
       noisier than that; the remedy is an amendment, not a re-roll.
    4. Trains the TREATMENT arms (same config + use_meta_features=True), scores the
       trial with `paired_lever_trial.decide`, writes `verdict.json`.
    5. Optionally (--arms sensitivity, reporting-only, pre-registered §3.5): retrains
       each seed-pair with early stopping OFF and n_estimators fixed to the larger of
       the pair's best_iteration, writes `sensitivity_report.json`. Never a verdict.

WHAT IT DELIBERATELY DOES NOT DO
    * Never calls `_auto_register_model` (arms are measurements, not registry rows —
      PG rows would be archived by cleanup_models within ~24 h).
    * Never builds from `v8_alpha_preset` / `--preset v8` (halflife 365, compute_pbo
      True — the 2026-05-31 defect). The FULL config is asserted against
      FROZEN_BASELINE_CONFIG before any train: a dataclass-default drift refuses to run.
    * Never trains a treatment seed before every baseline seed exists and the
      feasibility gate has passed.
    * Never uses /tmp (gmk wipes it on reboot; journald keeps ~5 days).

EXIT CODES
    0  verdict written (KILL / HOLD / PROCEED), or sensitivity report written
    1  refusal or error (manifest mismatch, stale artifact, live store, a train raised)
    2  verdict INVALID (feasibility gate, leak tripwire, identity/cohort precondition)
    3  incomplete by request (--arms baseline only, or --score-only with missing arms)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("run_equities_paired_retrain")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: The FOUR fields on which the weekly / gate-bar recipe departs from
#: EquitiesTrainerConfig's dataclass defaults — exactly what
#: `sibyl train equities --ranker lambdarank --horizon 252 --boruta` sets.
GATE_BAR_RECIPE: dict[str, Any] = {
    "mode": "cross_sectional",
    "target_horizon_days": 252,
    "model_type": "lambdarank",
    "use_boruta": True,
}

#: Execution pins that are NOT part of the production recipe but are applied to every
#: arm of the trial (disclosed in the pre-registration §3.1).
TRIAL_EXECUTION_PINS: dict[str, Any] = {"lgbm_deterministic": True}

#: EVERY EquitiesTrainerConfig field the BASELINE arm must carry, as a literal — so a
#: silent dataclass-default change (the 0.158 shadow was exactly that: halflife 365 and
#: compute_pbo True arriving through a preset) refuses to run instead of drifting the
#: locked trial. Per-run fields (output_dir, data_dir, data_end_date, random_state) are
#: excluded; per-arm fields (use_meta_features, use_early_stopping, n_estimators) are
#: overridden by `expected_config`.
FROZEN_BASELINE_CONFIG: dict[str, Any] = {
    "universe_file": None,
    "feature_allowlist_file": None,
    "mode": "cross_sectional",
    "target_horizon_days": 252,
    "sample_frequency_days": 5,
    "purge_embargo_days": None,
    "use_sample_uniqueness": False,
    "target_winsor_pct": 0.01,
    "sector_neutral": True,
    "vol_adjust": True,
    "nan_threshold": 0.50,
    "model_type": "lambdarank",
    "train_years": 2,
    "val_years": 1,
    "test_months": 12,
    "sample_weight_halflife_days": 90,
    "regime_weight_alpha": 0.0,
    "min_samples": 1000,
    "use_boruta": True,
    "use_causal": False,
    "expanding_window": False,
    "multi_horizon": False,
    "multi_horizon_set": None,
    "quality_gate_pct": 0.0,
    "residualize_target": False,
    "rank_normalize": False,
    "use_meta_features": False,
    "meta_feature_top_n": 30,
    "options_nan_threshold": 0.70,
    "derived_formulas": None,
    "compute_pbo": False,
    "use_retrieval_features": False,
    "retrieval_index_path": "models/raft_v1",
    "retrieval_k": 50,
    "use_tft": False,
    "use_autoencoder": False,
    "use_factor_timing": False,
    "use_altdata_features": False,
    "n_estimators": 500,
    "early_stopping_rounds": 50,
    "use_early_stopping": True,
    "lgbm_deterministic": True,
    "xgb_params": {
        "max_depth": 6,
        "learning_rate": 0.05,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "reg_alpha": 0.1,
        "reg_lambda": 1.5,
    },
}
PER_RUN_FIELDS: tuple[str, ...] = ("output_dir", "data_dir", "data_end_date", "random_state")

ARMS: tuple[str, ...] = ("baseline", "treatment")
PHASES: tuple[str, ...] = ("baseline", "treatment", "sensitivity")
DEFAULT_SEEDS: tuple[int, ...] = (42, 7, 101)
#: The data_end_date rule: latest date on which this fraction of price files carry a bar.
COVERAGE_FRAC = 0.90
ENV_PINS: tuple[str, ...] = ("SIBYL_EQUITY_PRICE_FEED", "SIBYL_REGISTRY_BACKEND")

EXIT_OK, EXIT_REFUSED, EXIT_INVALID, EXIT_INCOMPLETE = 0, 1, 2, 3


def arm_output_dir(out_root: str | Path, arm: str, seed: int, *, fixed: bool = False) -> Path:
    return Path(out_root) / f"{arm}{'_fixed' if fixed else ''}_seed{int(seed)}"


def build_arm_config(
    arm: str,
    seed: int,
    *,
    out_root: str | Path,
    data_end_date: str,
    data_dir: str,
    fixed_n_estimators: int | None = None,
) -> Any:
    """The exact EquitiesTrainerConfig for one arm-seed.

    baseline  = defaults + GATE_BAR_RECIPE + TRIAL_EXECUTION_PINS + the per-run pins
    treatment = baseline + use_meta_features=True (meta_feature_top_n stays 30)
    fixed_n_estimators (sensitivity phase only) = early stopping OFF, that many trees.
    """
    if arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}, got {arm!r}")
    from sibyl.domains.equities.trainer import EquitiesTrainerConfig

    extra: dict[str, Any] = {}
    if fixed_n_estimators is not None:
        extra = {"use_early_stopping": False, "n_estimators": int(fixed_n_estimators)}
    cfg = EquitiesTrainerConfig(
        output_dir=str(arm_output_dir(out_root, arm, seed, fixed=fixed_n_estimators is not None)),
        data_dir=str(data_dir),
        data_end_date=str(data_end_date),
        random_state=int(seed),
        use_meta_features=(arm == "treatment"),
        **GATE_BAR_RECIPE,
        **TRIAL_EXECUTION_PINS,
        **extra,
    )
    drift = recipe_drift(cfg, arm, fixed_n_estimators=fixed_n_estimators)
    if drift:
        raise RuntimeError(
            "EquitiesTrainerConfig no longer matches FROZEN_BASELINE_CONFIG — refusing to "
            f"train a locked trial on a drifted recipe: {drift}"
        )
    return cfg


def expected_config(arm: str, *, fixed_n_estimators: int | None = None) -> dict[str, Any]:
    exp = dict(FROZEN_BASELINE_CONFIG)
    exp["use_meta_features"] = arm == "treatment"
    if fixed_n_estimators is not None:
        exp["use_early_stopping"] = False
        exp["n_estimators"] = int(fixed_n_estimators)
    return exp


def recipe_drift(cfg: Any, arm: str, *, fixed_n_estimators: int | None = None) -> list[str]:
    """Fields on which ``cfg`` departs from the frozen recipe (empty = frozen)."""
    actual = asdict(cfg)
    exp = expected_config(arm, fixed_n_estimators=fixed_n_estimators)
    out: list[str] = []
    for key, value in actual.items():
        if key in PER_RUN_FIELDS:
            continue
        if key not in exp:
            out.append(f"{key}: not in FROZEN_BASELINE_CONFIG (dataclass grew — pin it)")
        elif value != exp[key]:
            out.append(f"{key}: {value!r} != frozen {exp[key]!r}")
    for key in exp:
        if key not in actual:
            out.append(f"{key}: frozen field missing from the dataclass")
    return out


def config_hash(cfg: Any) -> str:
    payload = {k: v for k, v in asdict(cfg).items() if k != "output_dir"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_store(data_dir: str | Path, *, coverage_frac: float = COVERAGE_FRAC) -> dict[str, Any]:
    """Byte-level identity of the price store + the derived data_end_date.

    Hashes every parquet's BYTES (a same-shape/different-prices store must not pass),
    tallies per-date bar coverage across files, and derives the end date by the
    pre-registered rule. An unreadable file is FATAL — a snapshot that cannot read the
    store cannot vouch for it.
    """
    import pandas as pd

    prices = Path(data_dir) / "prices"
    if not prices.is_dir():
        raise FileNotFoundError(f"{prices} is not a directory")
    files = sorted(prices.glob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"{prices}: no parquet files")
    per_file: dict[str, str] = {}
    coverage: Counter[str] = Counter()
    max_hist: Counter[str] = Counter()
    for f in files:
        per_file[f.name] = sha256_file(f)
        df = pd.read_parquet(f, columns=["date"])
        dates = pd.to_datetime(df["date"]).dt.date.astype(str)
        coverage.update(set(dates.tolist()))
        max_hist[str(dates.max()) if len(dates) else "NaT"] += 1
    combined = hashlib.sha256("\n".join(f"{k}:{v}" for k, v in sorted(per_file.items())).encode())
    end = derive_data_end_date(coverage, len(files), coverage_frac)
    return {
        "data_dir": str(Path(data_dir).resolve()),
        "n_price_files": len(files),
        "content_sha256": combined.hexdigest(),
        "per_file_sha256": per_file,
        "max_date_histogram": dict(sorted(max_hist.items())),
        "coverage_frac": coverage_frac,
        "derived_data_end_date": end,
        "coverage_at_end_date": (coverage[end] / len(files)) if end else None,
        "snapshot_at": datetime.now(UTC).isoformat(),
    }


def derive_data_end_date(coverage: Counter[str], n_files: int, frac: float) -> str | None:
    """Latest ISO date on which at least ``frac`` of the ``n_files`` carry a bar."""
    ok = [d for d, c in coverage.items() if n_files and c / n_files >= frac]
    return max(ok) if ok else None


def environment_manifest() -> dict[str, Any]:
    """Code identity + library versions + env pins — what /tmp and journald lose."""
    out: dict[str, Any] = {"python": platform.python_version()}

    def _git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True, timeout=10
        ).stdout.strip()

    try:
        out["git_sha"] = _git("rev-parse", "HEAD")
        dirty = _git("status", "--porcelain", "--untracked-files=no")
        out["git_dirty"] = bool(dirty)
        out["git_diff_sha256"] = (
            hashlib.sha256(_git("diff", "HEAD").encode()).hexdigest() if dirty else None
        )
    except Exception as exc:  # noqa: BLE001 — provenance is best-effort, never fatal
        out["git_sha"] = f"unavailable: {type(exc).__name__}"
    for mod in ("lightgbm", "xgboost", "pandas", "numpy", "scipy", "shap"):
        try:
            out[mod] = __import__(mod).__version__
        except Exception:  # noqa: BLE001 — a missing optional dep is itself the fact
            out[mod] = None
    out["env"] = {k: os.environ.get(k) for k in ENV_PINS}
    try:
        from sibyl.build import build_provenance

        out["sibyl_build"] = build_provenance()
    except Exception:  # noqa: BLE001
        out["sibyl_build"] = None
    return out


def _write_json(path: Path, payload: Any, *, exclusive: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, default=str)
    if exclusive:
        with open(path, "x") as f:  # refuses to overwrite: the manifest is immutable
            f.write(text)
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _append_attempt(out_root: Path, record: dict[str, Any]) -> None:
    with open(out_root / "attempts.jsonl", "a") as f:
        f.write(json.dumps(record, default=str) + "\n")


def run_arm(config: Any) -> dict[str, Any]:
    """Train one arm-seed. Returns the trainer's metrics plus timing."""
    from sibyl.domains.equities.trainer import EquitiesModelTrainer

    started = time.time()
    metrics = EquitiesModelTrainer(config).train()
    return {"metrics": metrics, "seconds": round(time.time() - started, 1)}


def artifact_state(out_dir: Path, *, expected_config_hash: str, manifest_id: str) -> str:
    """'absent' | 'bound' (complete, matching this trial) | 'stale' (complete, foreign)."""
    from sibyl.domains.equities.paired_lever_trial import REQUIRED_ARTIFACTS

    present = all((out_dir / n).exists() for n in REQUIRED_ARTIFACTS)
    am = out_dir / "arm_manifest.json"
    if not present and not am.exists():
        return "absent"
    if not present:
        return "stale"
    try:
        info = json.loads(am.read_text())
    except (OSError, ValueError):
        return "stale"
    ok = (
        info.get("status") == "completed"
        and info.get("config_hash") == expected_config_hash
        and info.get("manifest_id") == manifest_id
    )
    return "bound" if ok else "stale"


def _train_phase(
    *,
    out_root: Path,
    manifest_id: str,
    configs: dict[int, Any],
    arm: str,
    amendment: str | None,
) -> int:
    """Train every seed of one arm whose artifacts are not already bound. Returns exit code."""
    from sibyl.domains.equities.paired_lever_trial import REQUIRED_ARTIFACTS, sha256_of

    for seed, cfg in configs.items():
        d = Path(cfg.output_dir)
        chash = config_hash(cfg)
        state = artifact_state(d, expected_config_hash=chash, manifest_id=manifest_id)
        if state == "bound" and not amendment:
            logger.info("bound %s seed=%s (first completed attempt binds)", arm, seed)
            continue
        if state == "stale" and not amendment:
            logger.error(
                "%s exists but does not belong to this trial (config/manifest mismatch or "
                "incomplete) — pass --amendment <id> to retrain under a recorded amendment",
                d,
            )
            return EXIT_REFUSED
        if state == "bound" and amendment:
            logger.warning("retraining BOUND %s seed=%s under amendment %s", arm, seed, amendment)
        started_at = datetime.now(UTC).isoformat()
        record = {
            "arm": arm,
            "seed": seed,
            "fixed": cfg.use_early_stopping is False,
            "started_at": started_at,
            "config_hash": chash,
            "manifest_id": manifest_id,
            "amendment": amendment,
        }
        logger.info("train %s seed=%s -> %s", arm, seed, d)
        try:
            result = run_arm(cfg)
        except Exception as exc:  # noqa: BLE001 — record, then stop the run
            record.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            _append_attempt(out_root, record)
            _write_json(d / "arm_manifest.json", record)
            logger.exception("training failed for %s seed=%s", arm, seed)
            return EXIT_REFUSED
        missing = [n for n in REQUIRED_ARTIFACTS if not (d / n).exists()]
        hashes = {n: sha256_of(d / n) for n in REQUIRED_ARTIFACTS if (d / n).exists()}
        record.update(
            {
                "status": "completed" if not missing else "incomplete",
                "finished_at": datetime.now(UTC).isoformat(),
                "seconds": result["seconds"],
                "missing_artifacts": missing,
                "artifact_sha256": hashes,
            }
        )
        _append_attempt(out_root, record)
        _write_json(
            d / "arm_manifest.json", {**record, "config": asdict(cfg), "metrics": result["metrics"]}
        )
        if missing:
            logger.error("%s seed=%s finished without %s", arm, seed, missing)
            return EXIT_REFUSED
    return EXIT_OK


def load_bound_runs(
    out_root: Path, arm: str, configs: dict[int, Any], manifest_id: str
) -> list[Any]:
    from sibyl.domains.equities.paired_lever_trial import load_arm_run

    runs = []
    for seed, cfg in configs.items():
        d = Path(cfg.output_dir)
        if (
            artifact_state(d, expected_config_hash=config_hash(cfg), manifest_id=manifest_id)
            == "bound"
        ):
            runs.append(load_arm_run(d, arm=arm, seed=seed))
    return runs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out-root", required=True, help="trial directory (not models/, not /tmp)")
    parser.add_argument(
        "--data-dir",
        required=True,
        help="FROZEN copy of data/equities; the live store is refused without --allow-live-store",
    )
    parser.add_argument(
        "--data-end-date",
        default=None,
        help="optional; must equal the value derived from the store by the coverage rule",
    )
    parser.add_argument(
        "--seeds", default=",".join(str(s) for s in DEFAULT_SEEDS), help="comma-separated"
    )
    parser.add_argument(
        "--arms",
        default="baseline,treatment",
        help="phases to run, from {baseline,treatment,sensitivity}; order is always fixed",
    )
    parser.add_argument(
        "--amendment",
        default=None,
        help="retrain bound/stale arm-seeds under this recorded amendment id",
    )
    parser.add_argument("--allow-live-store", action="store_true")
    parser.add_argument(
        "--score-only", action="store_true", help="skip training; score what is bound"
    )
    parser.add_argument("--dry-run", action="store_true", help="print both configs and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    out_root = Path(args.out_root)
    seeds = tuple(int(s) for s in args.seeds.split(",") if s.strip())
    phases = tuple(p.strip() for p in args.arms.split(",") if p.strip())
    for p in phases:
        if p not in PHASES:
            parser.error(f"unknown phase {p!r}; choose from {PHASES}")
    phases = tuple(p for p in PHASES if p in phases)  # fixed order, whatever was typed

    data_dir = Path(args.data_dir)
    live = (PROJECT_ROOT / "data" / "equities").resolve()
    if data_dir.resolve() == live and not args.allow_live_store:
        logger.error("%s is the LIVE store; freeze a copy (or pass --allow-live-store)", data_dir)
        return EXIT_REFUSED

    if args.dry_run:
        end = args.data_end_date or "<derived>"
        for arm in ARMS:
            for seed in seeds:
                cfg = build_arm_config(
                    arm, seed, out_root=out_root, data_end_date=end, data_dir=str(data_dir)
                )
                print(f"--- {arm} seed={seed} ---")
                print(json.dumps(asdict(cfg), indent=2, default=str))
        return EXIT_OK

    # ---- the immutable manifest -------------------------------------------------
    manifest_path = out_root / "manifest.json"
    snapshot = snapshot_store(data_dir)
    end = snapshot["derived_data_end_date"]
    if end is None:
        logger.error("no date reaches %.0f%% coverage in %s", COVERAGE_FRAC * 100, data_dir)
        return EXIT_REFUSED
    if args.data_end_date and args.data_end_date != end:
        logger.error(
            "--data-end-date %s != %s derived by the coverage rule from the frozen store",
            args.data_end_date,
            end,
        )
        return EXIT_REFUSED
    configs = {
        arm: {
            s: build_arm_config(
                arm, s, out_root=out_root, data_end_date=end, data_dir=str(data_dir)
            )
            for s in seeds
        }
        for arm in ARMS
    }
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        mismatches = []
        if manifest["store_snapshot"]["content_sha256"] != snapshot["content_sha256"]:
            mismatches.append("store content hash")
        if manifest["data_end_date"] != end:
            mismatches.append(f"data_end_date {manifest['data_end_date']} vs {end}")
        if tuple(manifest["seeds"]) != seeds:
            mismatches.append(f"seeds {manifest['seeds']} vs {list(seeds)}")
        if manifest["config_hashes"] != {
            a: {str(s): config_hash(c) for s, c in cs.items()} for a, cs in configs.items()
        }:
            mismatches.append("arm config hashes")
        if mismatches and not args.amendment:
            logger.error(
                "trial manifest mismatch: %s — pass --amendment <id> to record a deviation",
                mismatches,
            )
            return EXIT_REFUSED
        if args.amendment:
            amend = {
                "id": args.amendment,
                "at": datetime.now(UTC).isoformat(),
                "mismatches": mismatches,
                "environment": environment_manifest(),
            }
            amended = manifest_path.with_name("manifest_amendments.json")
            prior = json.loads(amended.read_text()) if amended.exists() else []
            _write_json(amended, [*prior, amend])
    else:
        manifest = {
            "manifest_id": hashlib.sha256(
                f"{snapshot['content_sha256']}|{end}|{list(seeds)}".encode()
            ).hexdigest()[:16],
            "created_at": datetime.now(UTC).isoformat(),
            "args": vars(args),
            "environment": environment_manifest(),
            "store_snapshot": snapshot,
            "data_end_date": end,
            "seeds": list(seeds),
            "gate_bar_recipe": GATE_BAR_RECIPE,
            "trial_execution_pins": TRIAL_EXECUTION_PINS,
            "configs": {a: {str(s): asdict(c) for s, c in cs.items()} for a, cs in configs.items()},
            "config_hashes": {
                a: {str(s): config_hash(c) for s, c in cs.items()} for a, cs in configs.items()
            },
        }
        _write_json(manifest_path, manifest, exclusive=True)
    manifest_id = manifest["manifest_id"]

    from sibyl.domains.equities.paired_lever_trial import (
        PINNED,
        classify,
        decide,
        feasibility_report,
        pair_runs,
    )

    # ---- baseline ---------------------------------------------------------------
    if "baseline" in phases and not args.score_only:
        rc = _train_phase(
            out_root=out_root,
            manifest_id=manifest_id,
            configs=configs["baseline"],
            arm="baseline",
            amendment=args.amendment,
        )
        if rc != EXIT_OK:
            return rc
    baseline = load_bound_runs(out_root, "baseline", configs["baseline"], manifest_id)
    if len(baseline) != len(seeds):
        logger.warning(
            "baseline incomplete (%d/%d bound) — nothing to gate yet", len(baseline), len(seeds)
        )
        return EXIT_INCOMPLETE

    # ---- feasibility gate (mechanical; applied before ANY treatment compute) -----
    feas = feasibility_report(baseline, PINNED)
    feas["scored_at"] = datetime.now(UTC).isoformat()
    _write_json(out_root / "aa_report.json", feas)
    print(json.dumps(feas, indent=2, default=str))
    if not feas["feasible"]:
        verdict = {
            "branch": "INVALID",
            "reasons": [
                f"feasibility gate: noise floor {feas['noise_floor']} > {feas['noise_floor_max']} "
                "(sd_AA × sqrt(2/K)); the rails cannot screen this pipeline — amendment required",
                *feas["structural_failures"],
            ],
            "stats": feas,
            "thresholds": asdict(PINNED),
            "scored_at": feas["scored_at"],
        }
        _write_json(out_root / "verdict.json", verdict)
        print(json.dumps(verdict, indent=2, default=str))
        return EXIT_INVALID
    if "treatment" not in phases and "sensitivity" not in phases:
        return EXIT_INCOMPLETE

    # ---- treatment ---------------------------------------------------------------
    if "treatment" in phases and not args.score_only:
        rc = _train_phase(
            out_root=out_root,
            manifest_id=manifest_id,
            configs=configs["treatment"],
            arm="treatment",
            amendment=args.amendment,
        )
        if rc != EXIT_OK:
            return rc
    treatment = load_bound_runs(out_root, "treatment", configs["treatment"], manifest_id)
    verdict_path = out_root / "verdict.json"
    if len(treatment) == len(seeds):
        v = decide(baseline, treatment, PINNED)
        payload = json.loads(v.to_json())
        payload["scored_at"] = datetime.now(UTC).isoformat()
        payload["manifest_id"] = manifest_id
        _write_json(verdict_path, payload)
        print(json.dumps(payload, indent=2, default=str))
        if v.branch == "INVALID":
            return EXIT_INVALID
    elif "sensitivity" not in phases:
        logger.warning("treatment incomplete (%d/%d bound)", len(treatment), len(seeds))
        return EXIT_INCOMPLETE

    # ---- sensitivity (reporting-only) -------------------------------------------
    if "sensitivity" in phases:
        if not verdict_path.exists():
            logger.error("sensitivity phase requires a primary verdict on disk")
            return EXIT_REFUSED
        b_by, t_by = {r.seed: r for r in baseline}, {r.seed: r for r in treatment}
        fixed_cfgs: dict[str, dict[int, Any]] = {"baseline": {}, "treatment": {}}
        for s in seeds:
            its = [x for x in (b_by[s].best_iteration, t_by[s].best_iteration) if x is not None]
            if not its:
                logger.error(
                    "seed %s: no best_iteration recorded on either arm; cannot pin a fixed size", s
                )
                return EXIT_REFUSED
            n_fixed = max(1, max(its))
            for arm in ARMS:
                fixed_cfgs[arm][s] = build_arm_config(
                    arm,
                    s,
                    out_root=out_root,
                    data_end_date=end,
                    data_dir=str(data_dir),
                    fixed_n_estimators=n_fixed,
                )
        if not args.score_only:
            for arm in ARMS:
                rc = _train_phase(
                    out_root=out_root,
                    manifest_id=manifest_id,
                    configs=fixed_cfgs[arm],
                    arm=arm,
                    amendment=args.amendment,
                )
                if rc != EXIT_OK:
                    return rc
        fb = {
            r.seed: r
            for r in load_bound_runs(out_root, "baseline", fixed_cfgs["baseline"], manifest_id)
        }
        ft = {
            r.seed: r
            for r in load_bound_runs(out_root, "treatment", fixed_cfgs["treatment"], manifest_id)
        }
        if set(fb) != set(seeds) or set(ft) != set(seeds):
            return EXIT_INCOMPLETE
        deltas = [pair_runs(ft[s], fb[s]).mean_delta for s in sorted(seeds)]
        s_t = sum(ft[s].rank_ic for s in seeds) / len(seeds)
        would_be, checks = classify(deltas, s_t, PINNED)
        report = {
            "reporting_only": True,
            "n_estimators_fixed_per_seed": {
                str(s): fixed_cfgs["baseline"][s].n_estimators for s in seeds
            },
            "D_fixed": round(sum(deltas) / len(deltas), 4),
            "D_fixed_per_seed": {
                str(s): round(d, 4) for s, d in zip(sorted(seeds), deltas, strict=True)
            },
            "S_T_fixed": round(s_t, 4),
            "would_be_branch_under_primary_rails": would_be,
            "checks": checks,
            "scored_at": datetime.now(UTC).isoformat(),
        }
        _write_json(out_root / "sensitivity_report.json", report)
        print(json.dumps(report, indent=2, default=str))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
