#!/usr/bin/env python3
"""Run the VS-10 pre-registered paired-lever retrain: v7 recipe vs +use_meta_features.

Pre-registration (read it first, it is LOCKED at merge):
    docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md

ONE INVOCATION, ONE IMMUTABLE MANIFEST, MECHANICAL GATES
    1. `manifest.json` is created EXCLUSIVELY (never overwritten) with the git SHA (+
       dirty flag + diff hash), library versions, env pins, a byte-level hash of EVERY
       file under the frozen --data-dir, the derived --data-end-date (latest date on
       which >= COVERAGE_FRAC of price files carry a bar; a supplied value must match),
       and every arm-seed config — base seeds AND the pre-registered extension seeds.
       Every later invocation recomputes the store hash and the code identity and must
       match, or it refuses; `--amendment <id> --amendment-note "..."` RECORDS a
       deviation (manifest_amendments.json) instead of hiding it.
    2. BASELINE arms (K=3) train. Every train appends a hash-chained record to
       `attempts.jsonl`; `arm_manifest.json` carries the sha256 of every artifact.
       An arm-seed is BOUND when its artifacts' bytes match that record: bound dirs
       are never retrained without an amendment (which archives them first); an
       incomplete or failed dir retries freely (crash recovery is not an amendment);
       a completed record whose bytes no longer match is TAMPERED and the driver
       refuses outright — start a new trial root.
    3. FEASIBILITY gate: sd(baseline seeds' rank IC, ddof=1) × sqrt(2/K) must be
       <= noise_floor_max. In the pre-registered band above it, ONE extension trains
       two more baseline seeds and re-gates at K=5; otherwise the trial stops as
       INVALID (exit 2) before any treatment compute.
    4. TREATMENT arms train (same K), the trial is scored with
       `paired_lever_trial.decide`, `verdict.json` is written EXCLUSIVELY.
    5. `--arms sensitivity` (reporting-only, §3.5): each seed-pair retrained with early
       stopping OFF and n_estimators fixed to the larger of the pair's EFFECTIVE trees
       (best_iteration, or the configured cap when early stopping never fired);
       `sensitivity_report.json`. Never a verdict.

NEVER: `_auto_register_model`, `v8_alpha_preset`, the live data/equities without
`--allow-live-store`, /tmp, a treatment seed before the gate has passed.

EXIT CODES
    0  verdict written (KILL / HOLD / PROCEED), or sensitivity report written
    1  refusal or error (manifest/code/store mismatch, tampered or foreign artifact,
       live store, a train raised)
    2  verdict INVALID (feasibility, tripwire, identity/cohort precondition)
    3  incomplete by request (--arms baseline only, or missing arms under --score-only)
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
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("run_equities_paired_retrain")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

GATE_BAR_RECIPE: dict[str, Any] = {
    "mode": "cross_sectional",
    "target_horizon_days": 252,
    "model_type": "lambdarank",
    "use_boruta": True,
}
TRIAL_EXECUTION_PINS: dict[str, Any] = {"lgbm_deterministic": True}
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
COVERAGE_FRAC = 0.90
ENV_PINS: tuple[str, ...] = ("SIBYL_EQUITY_PRICE_FEED", "SIBYL_REGISTRY_BACKEND")
EXIT_OK, EXIT_REFUSED, EXIT_INVALID, EXIT_INCOMPLETE = 0, 1, 2, 3


def _pinned():
    from sibyl.domains.equities.paired_lever_trial import PINNED, extended

    return PINNED, extended(PINNED)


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
    """The exact EquitiesTrainerConfig for one arm-seed (refuses a drifted recipe)."""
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


def store_content_hash(data_dir: str | Path) -> tuple[str, int]:
    """sha256 over the bytes of EVERY regular file under data_dir (relative paths)."""
    root = Path(data_dir)
    lines = []
    for f in sorted(p for p in root.rglob("*") if p.is_file()):
        lines.append(f"{f.relative_to(root).as_posix()}:{sha256_file(f)}")
    return hashlib.sha256("\n".join(lines).encode()).hexdigest(), len(lines)


def snapshot_store(data_dir: str | Path, *, coverage_frac: float = COVERAGE_FRAC) -> dict[str, Any]:
    """Byte-level identity of the whole frozen store + the derived data_end_date."""
    import pandas as pd

    from sibyl.domains.equities.cross_sectional import period_key

    prices = Path(data_dir) / "prices"
    if not prices.is_dir():
        raise FileNotFoundError(f"{prices} is not a directory")
    files = sorted(prices.glob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"{prices}: no parquet files")
    coverage: Counter[str] = Counter()
    max_hist: Counter[str] = Counter()
    rejected: list[str] = []
    for f in files:
        df = pd.read_parquet(f, columns=["date"])
        stamps = pd.to_datetime(df["date"], errors="coerce")
        n_nat = int(stamps.isna().sum())
        if n_nat:
            rejected.append(f"{f.name}: {n_nat} unparseable dates")
        keys = sorted({period_key(d) for d in stamps.dropna().to_numpy()})
        coverage.update(keys)
        max_hist[keys[-1] if keys else "NaT"] += 1
    if rejected:
        raise ValueError(f"unparseable dates in the frozen store: {rejected[:5]}")
    digest, n_files_total = store_content_hash(data_dir)
    end = derive_data_end_date(coverage, len(files), coverage_frac)
    return {
        "data_dir": str(Path(data_dir).resolve()),
        "n_price_files": len(files),
        "n_files_hashed": n_files_total,
        "content_sha256": digest,
        "max_date_histogram": dict(sorted(max_hist.items())),
        "coverage_frac": coverage_frac,
        "derived_data_end_date": end,
        "coverage_at_end_date": (coverage[end] / len(files)) if end else None,
        "snapshot_at": datetime.now(UTC).isoformat(),
    }


def derive_data_end_date(coverage: Counter[str], n_files: int, frac: float) -> str | None:
    ok = [d for d, c in coverage.items() if n_files and c / n_files >= frac]
    return max(ok) if ok else None


def environment_manifest() -> dict[str, Any]:
    out: dict[str, Any] = {"python": platform.python_version()}

    def _git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True, timeout=10
        ).stdout.strip()

    try:
        out["git_sha"] = _git("rev-parse", "HEAD")
        dirty = _git("status", "--porcelain", "--untracked-files=normal")
        out["git_dirty"] = bool(dirty)
        out["git_diff_sha256"] = (
            hashlib.sha256((_git("diff", "HEAD") + "\n" + dirty).encode()).hexdigest()
            if dirty
            else None
        )
    except Exception as exc:  # noqa: BLE001 — provenance is best-effort, never fatal
        out["git_sha"] = f"unavailable: {type(exc).__name__}"
        out["git_dirty"] = None
        out["git_diff_sha256"] = None
    for mod in ("lightgbm", "xgboost", "pandas", "numpy", "scipy", "shap"):
        try:
            out[mod] = __import__(mod).__version__
        except Exception:  # noqa: BLE001
            out[mod] = None
    out["env"] = {k: os.environ.get(k) for k in ENV_PINS}
    try:
        from sibyl.build import build_provenance

        out["sibyl_build"] = build_provenance()
    except Exception:  # noqa: BLE001
        out["sibyl_build"] = None
    return out


def code_identity(env: dict[str, Any]) -> tuple[Any, Any, Any]:
    return env.get("git_sha"), env.get("git_dirty"), env.get("git_diff_sha256")


def _write_json(path: Path, payload: Any, *, exclusive: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, default=str)
    if exclusive:
        with open(path, "x") as f:
            f.write(text)
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _append_attempt(out_root: Path, record: dict[str, Any]) -> str:
    """Append one hash-chained record; returns the new head hash."""
    path = out_root / "attempts.jsonl"
    prev = None
    if path.exists():
        lines = path.read_text().splitlines()
        if lines:
            prev = hashlib.sha256(lines[-1].encode()).hexdigest()
    record = {**record, "prev_sha256": prev}
    line = json.dumps(record, default=str)
    with open(path, "a") as f:
        f.write(line + "\n")
    return hashlib.sha256(line.encode()).hexdigest()


def run_arm(config: Any) -> dict[str, Any]:
    from sibyl.domains.equities.trainer import EquitiesModelTrainer

    started = time.time()
    metrics = EquitiesModelTrainer(config).train()
    return {"metrics": metrics, "seconds": round(time.time() - started, 1)}


def artifact_state(out_dir: Path, *, expected_config_hash: str, manifest_id: str) -> str:
    """'absent' | 'incomplete' | 'bound' | 'tampered' | 'foreign'.

    bound     = every required artifact present AND a completed arm_manifest for THIS
                trial (config hash + manifest id) AND every artifact's bytes hash to
                what that record says.
    tampered  = a completed record for this trial whose bytes no longer match — refused
                outright, never amendable in place.
    foreign   = a completed record for a different config/manifest.
    incomplete= anything else with something on disk (failed / partial) — retrainable.
    """
    from sibyl.domains.equities.paired_lever_trial import REQUIRED_ARTIFACTS

    am = out_dir / "arm_manifest.json"
    present = [n for n in REQUIRED_ARTIFACTS if (out_dir / n).exists()]
    if not present and not am.exists():
        return "absent"
    if not am.exists():
        return "incomplete"
    try:
        info = json.loads(am.read_text())
    except (OSError, ValueError):
        return "incomplete"
    if info.get("status") != "completed":
        return "incomplete"
    if info.get("config_hash") != expected_config_hash or info.get("manifest_id") != manifest_id:
        return "foreign"
    recorded = info.get("artifact_sha256") or {}
    if len(present) != len(REQUIRED_ARTIFACTS) or set(recorded) != set(REQUIRED_ARTIFACTS):
        return "tampered"
    for name in REQUIRED_ARTIFACTS:
        if sha256_file(out_dir / name) != recorded.get(name):
            return "tampered"
    return "bound"


def _archive_dir(d: Path, tag: str) -> Path:
    dest = d.with_name(f"{d.name}.superseded.{tag}.{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}")
    d.rename(dest)
    return dest


def _train_phase(
    *,
    out_root: Path,
    manifest_id: str,
    configs: dict[int, Any],
    arm: str,
    amendment: str | None,
    git_sha: Any,
) -> int:
    from sibyl.domains.equities.paired_lever_trial import REQUIRED_ARTIFACTS, sha256_of

    for seed, cfg in configs.items():
        d = Path(cfg.output_dir)
        chash = config_hash(cfg)
        state = artifact_state(d, expected_config_hash=chash, manifest_id=manifest_id)
        if state == "tampered":
            logger.error(
                "%s: completed artifacts no longer match their record — TAMPERED; "
                "start a new trial root",
                d,
            )
            return EXIT_REFUSED
        if state == "bound" and not amendment:
            logger.info("bound %s seed=%s (first completed attempt binds)", arm, seed)
            continue
        if state == "foreign" and not amendment:
            logger.error(
                "%s: completed artifacts belong to another config/manifest — pass "
                "--amendment to supersede",
                d,
            )
            return EXIT_REFUSED
        if state in ("bound", "foreign") and amendment:
            archived = _archive_dir(d, amendment)
            logger.warning(
                "superseding %s seed=%s under amendment %s → %s", arm, seed, amendment, archived
            )
        started_at = datetime.now(UTC).isoformat()
        record: dict[str, Any] = {
            "arm": arm,
            "seed": seed,
            "fixed": cfg.use_early_stopping is False,
            "started_at": started_at,
            "config_hash": chash,
            "manifest_id": manifest_id,
            "git_sha": git_sha,
            "amendment": amendment,
            "prior_state": state,
        }
        logger.info("train %s seed=%s -> %s", arm, seed, d)
        try:
            result = run_arm(cfg)
        except Exception as exc:  # noqa: BLE001 — record, then stop the run
            record.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            head = _append_attempt(out_root, record)
            _write_json(d / "arm_manifest.json", {**record, "attempts_head": head})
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
        head = _append_attempt(out_root, record)
        _write_json(
            d / "arm_manifest.json",
            {**record, "attempts_head": head, "config": asdict(cfg), "metrics": result["metrics"]},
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
    parser.add_argument("--out-root", required=True)
    parser.add_argument("--data-dir", required=True, help="FROZEN copy of data/equities")
    parser.add_argument(
        "--data-end-date", default=None, help="optional; must equal the derived value"
    )
    parser.add_argument(
        "--arms", default="baseline,treatment", help="from {baseline,treatment,sensitivity}"
    )
    parser.add_argument("--amendment", default=None, help="record a deviation under this id")
    parser.add_argument("--amendment-note", default=None, help="required with --amendment")
    parser.add_argument("--allow-live-store", action="store_true")
    parser.add_argument("--score-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.amendment and not args.amendment_note:
        parser.error("--amendment requires --amendment-note")
    out_root = Path(args.out_root)
    phases = tuple(p.strip() for p in args.arms.split(",") if p.strip())
    for p in phases:
        if p not in PHASES:
            parser.error(f"unknown phase {p!r}; choose from {PHASES}")
    phases = tuple(p for p in PHASES if p in phases)

    data_dir = Path(args.data_dir)
    live = (PROJECT_ROOT / "data" / "equities").resolve()
    if data_dir.resolve() == live and not args.allow_live_store:
        logger.error("%s is the LIVE store; freeze a copy (or pass --allow-live-store)", data_dir)
        return EXIT_REFUSED

    pinned, ext = _pinned()
    all_seeds = ext.seeds
    if args.dry_run:
        end = args.data_end_date or "<derived>"
        for arm in ARMS:
            for seed in all_seeds:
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
            "--data-end-date %s != %s derived by the coverage rule", args.data_end_date, end
        )
        return EXIT_REFUSED
    logger.info("derived data_end_date=%s (coverage %.3f)", end, snapshot["coverage_at_end_date"])
    configs = {
        arm: {
            s: build_arm_config(
                arm, s, out_root=out_root, data_end_date=end, data_dir=str(data_dir)
            )
            for s in all_seeds
        }
        for arm in ARMS
    }
    config_hashes = {
        a: {str(s): config_hash(c) for s, c in cs.items()} for a, cs in configs.items()
    }
    env = environment_manifest()
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        mismatches = []
        if manifest["store_snapshot"]["content_sha256"] != snapshot["content_sha256"]:
            mismatches.append("store content hash")
        if manifest["data_end_date"] != end:
            mismatches.append(f"data_end_date {manifest['data_end_date']} vs {end}")
        if manifest["config_hashes"] != config_hashes:
            mismatches.append("arm config hashes")
        if code_identity(manifest["environment"]) != code_identity(env):
            mismatches.append("code identity (git sha / dirty tree)")
        if mismatches and not args.amendment:
            logger.error(
                "trial manifest mismatch: %s — pass --amendment <id> --amendment-note to record it",
                mismatches,
            )
            return EXIT_REFUSED
        if args.amendment:
            amend = {
                "id": args.amendment,
                "note": args.amendment_note,
                "at": datetime.now(UTC).isoformat(),
                "mismatches": mismatches,
                "environment": env,
            }
            amended = manifest_path.with_name("manifest_amendments.json")
            prior = json.loads(amended.read_text()) if amended.exists() else []
            _write_json(amended, [*prior, amend])
    else:
        manifest = {
            "manifest_id": hashlib.sha256(
                json.dumps(
                    {
                        "store": snapshot["content_sha256"],
                        "end": end,
                        "seeds": list(all_seeds),
                        "configs": config_hashes,
                        "git": env.get("git_sha"),
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()[:16],
            "created_at": datetime.now(UTC).isoformat(),
            "args": vars(args),
            "environment": env,
            "store_snapshot": snapshot,
            "data_end_date": end,
            "seeds": list(pinned.seeds),
            "extension_seeds": list(pinned.extension_seeds),
            "gate_bar_recipe": GATE_BAR_RECIPE,
            "trial_execution_pins": TRIAL_EXECUTION_PINS,
            "configs": {a: {str(s): asdict(c) for s, c in cs.items()} for a, cs in configs.items()},
            "config_hashes": config_hashes,
        }
        _write_json(manifest_path, manifest, exclusive=True)
    manifest_id = manifest["manifest_id"]
    git_sha = env.get("git_sha")

    from sibyl.domains.equities.paired_lever_trial import (
        classify,
        decide,
        feasibility_report,
        pair_runs,
        validity_failures,
    )

    def _cfgs(arm: str, seeds: tuple[int, ...]) -> dict[int, Any]:
        return {s: configs[arm][s] for s in seeds}

    # ---- baseline (K=3) ---------------------------------------------------------
    active = pinned
    if "baseline" in phases and not args.score_only:
        rc = _train_phase(
            out_root=out_root,
            manifest_id=manifest_id,
            configs=_cfgs("baseline", pinned.seeds),
            arm="baseline",
            amendment=args.amendment,
            git_sha=git_sha,
        )
        if rc != EXIT_OK:
            return rc
    baseline = load_bound_runs(out_root, "baseline", _cfgs("baseline", pinned.seeds), manifest_id)
    if len(baseline) != len(pinned.seeds):
        logger.warning("baseline incomplete (%d/%d bound)", len(baseline), len(pinned.seeds))
        return EXIT_INCOMPLETE

    # ---- feasibility gate, with the ONE pre-registered extension -----------------
    feas = feasibility_report(baseline, pinned)
    if feas["decision"] == "extend":
        logger.warning(
            "feasibility in the extension band (floor %s) — training %s",
            feas["noise_floor"],
            pinned.extension_seeds,
        )
        ext_path = out_root / "extension.json"
        if not ext_path.exists():
            _write_json(
                ext_path,
                {
                    "triggered_at": datetime.now(UTC).isoformat(),
                    "k3_report": feas,
                    "seeds": list(ext.seeds),
                },
                exclusive=True,
            )
        if "baseline" in phases and not args.score_only:
            rc = _train_phase(
                out_root=out_root,
                manifest_id=manifest_id,
                configs=_cfgs("baseline", pinned.extension_seeds),
                arm="baseline",
                amendment=args.amendment,
                git_sha=git_sha,
            )
            if rc != EXIT_OK:
                return rc
        baseline = load_bound_runs(out_root, "baseline", _cfgs("baseline", ext.seeds), manifest_id)
        if len(baseline) != len(ext.seeds):
            return EXIT_INCOMPLETE
        active = ext
        feas = {"k3_report": feas, **feasibility_report(baseline, ext)}
    feas["scored_at"] = datetime.now(UTC).isoformat()
    _write_json(out_root / "aa_report.json", feas)
    print(json.dumps(feas, indent=2, default=str))
    if feas["decision"] != "feasible":
        verdict = {
            "branch": "INVALID",
            "reasons": [
                f"feasibility gate: decision {feas['decision']!r}, noise floor "
                f"{feas['noise_floor']} vs {feas['noise_floor_max']} at K={feas['k']} — "
                "amendment required",
                *feas["structural_failures"],
            ],
            "stats": feas,
            "thresholds": asdict(active),
            "manifest_id": manifest_id,
            "git_sha": git_sha,
            "scored_at": feas["scored_at"],
        }
        _write_verdict(out_root, verdict, args.amendment)
        print(json.dumps(verdict, indent=2, default=str))
        return EXIT_INVALID
    if "treatment" not in phases and "sensitivity" not in phases:
        return EXIT_INCOMPLETE

    # ---- treatment ---------------------------------------------------------------
    seeds = active.seeds
    if "treatment" in phases and not args.score_only:
        rc = _train_phase(
            out_root=out_root,
            manifest_id=manifest_id,
            configs=_cfgs("treatment", seeds),
            arm="treatment",
            amendment=args.amendment,
            git_sha=git_sha,
        )
        if rc != EXIT_OK:
            return rc
    treatment = load_bound_runs(out_root, "treatment", _cfgs("treatment", seeds), manifest_id)
    if len(treatment) != len(seeds):
        logger.warning("treatment incomplete (%d/%d bound)", len(treatment), len(seeds))
        return EXIT_INCOMPLETE
    digest_now, _ = store_content_hash(data_dir)
    if digest_now != snapshot["content_sha256"]:
        logger.error(
            "the store changed during the trial (hash at scoring != manifest) — refusing to score"
        )
        return EXIT_REFUSED
    verdict_path = out_root / "verdict.json"
    if verdict_path.exists() and not args.amendment:
        payload = json.loads(verdict_path.read_text())
        print(json.dumps(payload, indent=2, default=str))
    else:
        v = decide(baseline, treatment, active)
        payload = json.loads(v.to_json())
        payload.update(
            {
                "scored_at": datetime.now(UTC).isoformat(),
                "manifest_id": manifest_id,
                "git_sha": git_sha,
                "k": len(seeds),
                "promotion_prerequisites": {
                    "shadow_ic_log_repair_closed": False,
                    "sensitivity_report": "not yet run (--arms sensitivity)",
                    "note": (
                        "a promotion pre-registration may be filed only from a PROCEED "
                        "whose prerequisites are closed"
                    ),
                },
            }
        )
        _write_verdict(out_root, payload, args.amendment)
        print(json.dumps(payload, indent=2, default=str))
    if payload.get("branch") == "INVALID":
        return EXIT_INVALID
    if "sensitivity" not in phases:
        return EXIT_OK

    # ---- sensitivity (reporting-only) -------------------------------------------
    if payload.get("manifest_id") != manifest_id:
        logger.error(
            "verdict.json belongs to manifest %s, not %s", payload.get("manifest_id"), manifest_id
        )
        return EXIT_REFUSED
    b_by, t_by = {r.seed: r for r in baseline}, {r.seed: r for r in treatment}
    fixed_cfgs: dict[str, dict[int, Any]] = {"baseline": {}, "treatment": {}}
    for s in seeds:
        trees = [x for x in (b_by[s].effective_trees, t_by[s].effective_trees) if x is not None]
        if not trees:
            logger.error(
                "seed %s: no tree count recorded on either arm (best_iteration or n_estimators)", s
            )
            return EXIT_REFUSED
        n_fixed = max(1, max(trees))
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
                git_sha=git_sha,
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
    fixed_thr = replace(active, seeds=tuple(seeds))
    checks_fail = validity_failures([fb[s] for s in seeds], [ft[s] for s in seeds], fixed_thr)
    deltas = [pair_runs(ft[s], fb[s]).mean_delta for s in sorted(seeds)]
    s_t = sum(ft[s].rank_ic for s in seeds) / len(seeds)
    would_be, checks = classify(deltas, s_t, active)
    report = {
        "reporting_only": True,
        "manifest_id": manifest_id,
        "primary_branch": payload.get("branch"),
        "n_estimators_fixed_per_seed": {
            str(s): fixed_cfgs["baseline"][s].n_estimators for s in seeds
        },
        "D_fixed": round(sum(deltas) / len(deltas), 4),
        "D_fixed_per_seed": {
            str(s): round(d, 4) for s, d in zip(sorted(seeds), deltas, strict=True)
        },
        "S_T_fixed": round(s_t, 4),
        "would_be_branch_under_primary_rails": would_be if not checks_fail else "INVALID",
        "validity_failures": checks_fail,
        "checks": checks,
        "agrees_with_primary": (would_be == payload.get("branch")) and not checks_fail,
        "scored_at": datetime.now(UTC).isoformat(),
    }
    _write_json(out_root / "sensitivity_report.json", report)
    print(json.dumps(report, indent=2, default=str))
    return EXIT_OK


def _write_verdict(out_root: Path, payload: dict[str, Any], amendment: str | None) -> None:
    """verdict.json is written once; an amended re-score gets its own file."""
    path = out_root / "verdict.json"
    if path.exists() and amendment:
        path = out_root / f"verdict.{amendment}.json"
    _write_json(path, payload, exclusive=not path.exists())


if __name__ == "__main__":
    sys.exit(main())
