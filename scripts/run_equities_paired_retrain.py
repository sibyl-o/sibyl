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
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterable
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
    "window_purge": False,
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
LEDGER = "attempts.jsonl"
DETERMINISM_ARTIFACTS: tuple[str, ...] = (
    "test_predictions.parquet",
    "rank_ic_per_period.json",
    "feature_names.json",
)
_STATE_HELP = {
    "tampered": (
        "the ledger records a COMPLETED attempt for this slot but the directory, its "
        "arm_manifest or the artifact bytes no longer match that record"
    ),
    "foreign": (
        "artifacts this trial's ledger never recorded — another config, another "
        "manifest, or hand-placed files"
    ),
}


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


def untracked_content_lines(
    root: Path, rel_paths: Iterable[str], *, exclude: Iterable[Path] = ()
) -> list[str]:
    """``relpath:sha256(bytes)`` for every untracked REGULAR file, sorted by path.

    ``git status --porcelain`` names untracked files; it does not bind their BYTES, so an
    untracked module could change under a bound artifact without moving the identity.
    Paths under an excluded root (the trial's own out_root / frozen store) are skipped
    so the trial's own outputs cannot churn its code identity.
    """
    ex = [Path(p).resolve() for p in exclude]
    lines: list[str] = []
    for rel in sorted(p for p in rel_paths if p):
        ap = root / rel
        if not ap.is_file():
            continue
        rp = ap.resolve()
        if any(rp == e or e in rp.parents for e in ex):
            continue
        lines.append(f"{rel}:{sha256_file(ap)}")
    return lines


def environment_manifest(*, exclude: Iterable[Path] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {"python": platform.python_version()}

    def _git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True, timeout=10
        ).stdout.strip()

    try:
        out["git_sha"] = _git("rev-parse", "HEAD")
        dirty = _git("status", "--porcelain", "--untracked-files=normal")
        untracked = _git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
        lines = untracked_content_lines(PROJECT_ROOT, untracked, exclude=exclude)
        out["git_dirty"] = bool(dirty)
        out["git_untracked_files"] = len(lines)
        out["git_diff_sha256"] = (
            hashlib.sha256("\n".join([_git("diff", "HEAD"), dirty, *lines]).encode()).hexdigest()
            if (dirty or lines)
            else None
        )
    except Exception as exc:  # noqa: BLE001 — provenance is best-effort, never fatal
        out["git_sha"] = f"unavailable: {type(exc).__name__}"
        out["git_dirty"] = None
        out["git_untracked_files"] = None
        out["git_diff_sha256"] = None
    for mod in ("lightgbm", "xgboost", "pandas", "numpy", "scipy", "shap"):
        try:
            out[mod] = __import__(mod).__version__
        except Exception:  # noqa: BLE001
            out[mod] = None
    runtime = {
        "python": out["python"],
        **{m: out.get(m) for m in ("lightgbm", "xgboost", "pandas", "numpy", "scipy", "shap")},
        **{
            k: os.environ.get(k)
            for k in (
                "PYTHONHASHSEED",
                "OMP_NUM_THREADS",
                "MKL_NUM_THREADS",
                "OPENBLAS_NUM_THREADS",
            )
        },
    }
    out["runtime_sha256"] = hashlib.sha256(
        json.dumps(runtime, sort_keys=True, default=str).encode()
    ).hexdigest()
    out["env"] = {k: os.environ.get(k) for k in ENV_PINS}
    try:
        from sibyl.build import build_provenance

        out["sibyl_build"] = build_provenance()
    except Exception:  # noqa: BLE001
        out["sibyl_build"] = None
    return out


def code_identity(env: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
    """Git identity (sha, dirty, diff incl. untracked bytes) + the runtime hash.

    The runtime hash (interpreter + library versions + thread env vars) is part of the
    identity because LightGBM's determinism guarantee is conditioned on the stack, not
    only on the source tree — a pip upgrade between the determinism check and the trial
    must retire the check (panel F15).
    """
    return (
        env.get("git_sha"),
        env.get("git_dirty"),
        env.get("git_diff_sha256"),
        env.get("runtime_sha256"),
    )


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


class LedgerError(RuntimeError):
    """The trial ledger is missing, unparsable, or its hash chain is broken."""


def _append_attempt(out_root: Path, record: dict[str, Any]) -> str:
    """Append one hash-chained record; returns the new head hash."""
    path = out_root / LEDGER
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


def read_ledger(out_root: Path) -> list[dict[str, Any]]:
    """Every record, chain-verified; each carries its own line hash under ``_sha256``.

    The ledger — not the per-arm directory — is the authority for what this trial has
    done: a directory can be deleted, a record cannot be un-appended without breaking
    the chain that every later record hashes.
    """
    path = out_root / LEDGER
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    prev: str | None = None
    for i, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError as exc:
            raise LedgerError(f"{path}: line {i} unparsable ({exc})") from exc
        if rec.get("prev_sha256") != prev:
            raise LedgerError(f"{path}: hash chain broken at line {i}")
        prev = hashlib.sha256(line.encode()).hexdigest()
        records.append({**rec, "_sha256": prev})
    return records


def latest_slot_record(ledger: Iterable[dict[str, Any]], slot: str) -> dict[str, Any] | None:
    """The most recent attempt record for a slot (an arm-seed output directory name)."""
    found = None
    for rec in ledger:
        if rec.get("kind") == "attempt" and rec.get("slot") == slot:
            found = rec
    return found


def bound_identities(out_root: Path, configs: Iterable[Any]) -> set[tuple[Any, Any, Any, Any]]:
    """The distinct code identities the latest ledger records of these slots were trained under."""
    ledger = read_ledger(out_root)
    idents: set[tuple[Any, Any, Any, Any]] = set()
    for cfg in configs:
        rec = latest_slot_record(ledger, Path(cfg.output_dir).name)
        if rec is not None:
            idents.add(
                (
                    rec.get("git_sha"),
                    rec.get("git_dirty"),
                    rec.get("git_diff_sha256"),
                    rec.get("runtime_sha256"),
                )
            )
    return idents


def _one_code_identity(out_root: Path, configs: Iterable[Any], what: str) -> int:
    idents = bound_identities(out_root, configs)
    if len(idents) > 1:
        logger.error(
            "%s were trained under %d different code identities %s — one decision, one "
            "code; supersede the odd runs under --amendment",
            what,
            len(idents),
            sorted(str(i) for i in idents),
        )
        return EXIT_REFUSED
    return EXIT_OK


def run_arm(config: Any) -> dict[str, Any]:
    from sibyl.domains.equities.trainer import EquitiesModelTrainer

    started = time.time()
    metrics = EquitiesModelTrainer(config).train()
    return {"metrics": metrics, "seconds": round(time.time() - started, 1)}


def artifact_state(
    out_dir: Path,
    *,
    expected_config_hash: str,
    manifest_id: str,
    ledger: Iterable[dict[str, Any]],
) -> str:
    """'absent' | 'incomplete' | 'bound' | 'tampered' | 'foreign' — judged from the LEDGER.

    absent    = the ledger has no attempt for this slot and nothing is on disk.
    foreign   = artifacts the ledger never recorded (another config/manifest, or files
                placed by hand), or a completed record for a different config/manifest.
    incomplete= the latest record is started/failed/incomplete — retrainable; whatever is
                on disk is ARCHIVED first, never overwritten.
    bound     = the latest record is completed for THIS config + manifest, the arm_manifest
                points at that record, and every artifact's bytes hash to what the record
                says. Never retrained without an amendment.
    tampered  = a completed record whose directory, arm_manifest or bytes no longer match
                — including a directory or manifest that has simply been deleted, which
                is what a re-roll looks like. Never retrained in place; archived under an
                amendment that names it.
    """
    from sibyl.domains.equities.paired_lever_trial import REQUIRED_ARTIFACTS

    rec = latest_slot_record(ledger, out_dir.name)
    am = out_dir / "arm_manifest.json"
    present = [n for n in REQUIRED_ARTIFACTS if (out_dir / n).exists()]
    if rec is None:
        return "absent" if not present and not am.exists() else "foreign"
    if rec.get("status") != "completed":
        return "incomplete"
    if rec.get("config_hash") != expected_config_hash or rec.get("manifest_id") != manifest_id:
        return "foreign"
    try:
        info = json.loads(am.read_text())
    except (OSError, ValueError):
        return "tampered"
    if info.get("attempts_head") != rec.get("_sha256") or info.get("status") != "completed":
        return "tampered"
    recorded = rec.get("artifact_sha256") or {}
    if set(recorded) != set(REQUIRED_ARTIFACTS) or len(present) != len(REQUIRED_ARTIFACTS):
        return "tampered"
    for name in REQUIRED_ARTIFACTS:
        if sha256_file(out_dir / name) != recorded.get(name):
            return "tampered"
    return "bound"


def _superseded_name(d: Path, tag: str) -> Path:
    """A destination that never exists yet: slug-safe tag, timestamp, counter on collision."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(tag)) or "archived"
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = d.with_name(f"{d.name}.superseded.{safe}.{ts}")
    n = 0
    while dest.exists():
        n += 1
        dest = d.with_name(f"{d.name}.superseded.{safe}.{ts}.{n}")
    return dest


def _archive_dir(d: Path, tag: str) -> Path:
    dest = _superseded_name(d, tag)
    d.rename(dest)
    return dest


def _train_phase(
    *,
    out_root: Path,
    manifest_id: str,
    configs: dict[int, Any],
    arm: str,
    amendment: str | None,
    env: dict[str, Any],
    supersede: tuple[str, ...] = (),
) -> int:
    from sibyl.domains.equities.paired_lever_trial import REQUIRED_ARTIFACTS, sha256_of

    for seed, cfg in configs.items():
        d = Path(cfg.output_dir)
        chash = config_hash(cfg)
        state = artifact_state(
            d, expected_config_hash=chash, manifest_id=manifest_id, ledger=read_ledger(out_root)
        )
        if state == "bound" and not (amendment and d.name in supersede):
            logger.info("bound %s seed=%s (first completed attempt binds)", arm, seed)
            continue
        if state in ("tampered", "foreign") and not amendment:
            logger.error(
                "%s is %s: %s — pass --amendment <id> --amendment-note to supersede it "
                "(the directory is archived, never retrained in place)",
                d,
                state.upper(),
                _STATE_HELP[state],
            )
            return EXIT_REFUSED
        if d.exists() and any(d.iterdir()):
            archived = _archive_dir(d, amendment or state)
            logger.warning("%s seed=%s was %s → archived to %s", arm, seed, state, archived)
        record: dict[str, Any] = {
            "kind": "attempt",
            "slot": d.name,
            "arm": arm,
            "seed": seed,
            "fixed": cfg.use_early_stopping is False,
            "started_at": datetime.now(UTC).isoformat(),
            "config_hash": chash,
            "manifest_id": manifest_id,
            "git_sha": env.get("git_sha"),
            "git_dirty": env.get("git_dirty"),
            "git_diff_sha256": env.get("git_diff_sha256"),
            "runtime_sha256": env.get("runtime_sha256"),
            "amendment": amendment,
            "prior_state": state,
            "status": "started",
        }
        head = _append_attempt(out_root, record)
        _write_json(d / "arm_manifest.json", {**record, "attempts_head": head})
        logger.info("train %s seed=%s -> %s", arm, seed, d)
        try:
            result = run_arm(cfg)
        except Exception as exc:  # noqa: BLE001 — record, then stop the run
            record.update(
                {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "finished_at": datetime.now(UTC).isoformat(),
                }
            )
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

    ledger = read_ledger(out_root)
    runs = []
    for seed, cfg in configs.items():
        d = Path(cfg.output_dir)
        state = artifact_state(
            d, expected_config_hash=config_hash(cfg), manifest_id=manifest_id, ledger=ledger
        )
        if state != "bound":
            continue
        run = load_arm_run(d, arm=arm, seed=seed)
        if run.configured_n_estimators != cfg.n_estimators:
            raise LedgerError(
                f"{d}: metadata n_estimators={run.configured_n_estimators} != the bound "
                f"config's {cfg.n_estimators}"
            )
        runs.append(run)
    return runs


def _determinism_check(
    out_root: Path,
    *,
    make_cfg: Any,
    seed: int,
    manifest_id: str,
    env: dict[str, Any],
    store_sha256: str,
) -> int:
    """Train BOTH arms of one seed twice and compare the decision-bearing bytes.

    Every state in :func:`artifact_state` assumes a retrain of a pinned slot reproduces
    the same bytes — otherwise an 'incomplete' retry is a hidden re-roll. That is a
    property of the host + data + config + library stack, not of this script, so it is
    MEASURED here, bound to the frozen store, the checked config hashes, the code AND
    runtime identity, anchored as a record in the trial ledger, and the result gates
    every training and scoring phase (:func:`determinism_gate`). It is a smoke test
    under frozen conditions, not a proof — §5-g of the pre-registration owns the
    residual (per-process hash randomisation, intermittent instability).
    """
    from sibyl.domains.equities.paired_lever_trial import sha256_of

    hashes: dict[str, dict[str, dict[str, str]]] = {}
    cfg_hashes: dict[str, str] = {}
    for arm in ARMS:
        hashes[arm] = {}
        for tag in ("a", "b"):
            cfg = make_cfg(arm, out_root / "_determinism" / arm / tag)
            cfg_hashes[arm] = config_hash(cfg)
            d = Path(cfg.output_dir)
            if d.exists() and any(d.iterdir()):
                _archive_dir(d, "rerun")
            logger.info("determinism check %s/%s: training seed=%s -> %s", arm, tag, seed, d)
            try:
                run_arm(cfg)
            except Exception:  # noqa: BLE001 — a clean refusal, not a traceback
                logger.exception("determinism check %s/%s raised", arm, tag)
                return EXIT_REFUSED
            missing = [n for n in DETERMINISM_ARTIFACTS if not (d / n).exists()]
            if missing:
                logger.error("determinism check %s/%s finished without %s", arm, tag, missing)
                return EXIT_REFUSED
            hashes[arm][tag] = {n: sha256_of(d / n) for n in DETERMINISM_ARTIFACTS}
    identical = all(hashes[a]["a"] == hashes[a]["b"] for a in ARMS)
    rec_head = _append_attempt(
        out_root,
        {
            "kind": "determinism",
            "manifest_id": manifest_id,
            "identical": identical,
            "at": datetime.now(UTC).isoformat(),
        },
    )
    payload = {
        "identical": identical,
        "seed": seed,
        "manifest_id": manifest_id,
        "code_identity": list(code_identity(env)),
        "store_sha256": store_sha256,
        "config_hashes": cfg_hashes,
        "compared": list(DETERMINISM_ARTIFACTS),
        "hashes": hashes,
        "ledger_sha256": rec_head,
        "checked_at": datetime.now(UTC).isoformat(),
    }
    _write_json(out_root / "determinism_check.json", payload)
    print(json.dumps(payload, indent=2, default=str))
    if not identical:
        logger.error(
            "training is NOT byte-deterministic on this host — a retry cannot be told from "
            "a re-roll, so the trial must not launch here"
        )
        return EXIT_REFUSED
    return EXIT_OK


def determinism_gate(
    out_root: Path,
    *,
    manifest_id: str,
    env: dict[str, Any],
    store_sha256: str,
    expected_config_hashes: dict[str, str],
    ledger: list[dict[str, Any]],
) -> str | None:
    """None when a passing, CURRENT determinism check licenses this exact trial; else why not.

    Current means: this manifest, this code + runtime identity, this frozen store's
    bytes, these arm configs — and the check's own record still present in the ledger
    (a cut ledger loses the license with everything else — panel F15).
    """
    p = out_root / "determinism_check.json"
    if not p.exists():
        return "no determinism_check.json — run --determinism-check first"
    try:
        info = json.loads(p.read_text())
    except (OSError, ValueError):
        return "determinism_check.json unreadable"
    if info.get("identical") is not True:
        return "the determinism check FAILED on this host"
    if info.get("manifest_id") != manifest_id:
        return "determinism_check.json belongs to another manifest"
    if list(info.get("code_identity") or []) != list(code_identity(env)):
        return "determinism_check.json predates a code/runtime change — re-run --determinism-check"
    if info.get("store_sha256") != store_sha256:
        return (
            "determinism_check.json was measured against a different frozen store — "
            "re-run --determinism-check"
        )
    if info.get("config_hashes") != expected_config_hashes:
        return "determinism_check.json covers different arm configs — re-run --determinism-check"
    if info.get("ledger_sha256") not in {rec.get("_sha256") for rec in ledger}:
        return "the determinism check's ledger record is gone — the ledger was cut; refusing"
    return None


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except LedgerError as exc:
        logger.error("trial ledger: %s — refusing", exc)
        return EXIT_REFUSED


def _main(argv: list[str] | None = None) -> int:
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
    parser.add_argument(
        "--supersede",
        action="append",
        default=[],
        metavar="SLOT",
        help="with --amendment: archive+retrain ONLY this bound slot (e.g. baseline_seed7); "
        "repeatable. Without it an amendment never touches a bound slot",
    )
    parser.add_argument(
        "--determinism-check",
        action="store_true",
        help="train baseline seed[0] twice into scratch dirs; identical bytes gate every phase",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.amendment and not args.amendment_note:
        parser.error("--amendment requires --amendment-note")
    if args.supersede and not args.amendment:
        parser.error("--supersede requires --amendment")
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
    env = environment_manifest(exclude=(out_root, data_dir))
    if env.get("git_dirty") is None:
        logger.error(
            "code identity unavailable (%s) — a pre-registered trial cannot run without a "
            "verifiable code identity",
            env.get("git_sha"),
        )
        return EXIT_REFUSED
    created_manifest = not manifest_path.exists()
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

    # ---- the ledger: the authority for every artifact state ------------------------
    ledger = read_ledger(out_root)
    if created_manifest:
        if ledger:
            logger.error(
                "%s already holds %d record(s) but no manifest existed — a deleted manifest "
                "is not a fresh trial; refusing",
                out_root / LEDGER,
                len(ledger),
            )
            return EXIT_REFUSED
        _append_attempt(
            out_root,
            {"kind": "genesis", "manifest_id": manifest_id, "at": datetime.now(UTC).isoformat()},
        )
    elif (
        not ledger
        or ledger[0].get("kind") != "genesis"
        or ledger[0].get("manifest_id") != manifest_id
    ):
        logger.error(
            "%s is missing or does not open with this manifest's genesis record — without "
            "the ledger no artifact state can be judged; refusing",
            out_root / LEDGER,
        )
        return EXIT_REFUSED

    # ---- determinism: measured on this host, gating everything after -----------------
    if args.determinism_check:
        return _determinism_check(
            out_root,
            make_cfg=lambda arm, sub: build_arm_config(
                arm, pinned.seeds[0], out_root=sub, data_end_date=end, data_dir=str(data_dir)
            ),
            seed=pinned.seeds[0],
            manifest_id=manifest_id,
            env=env,
            store_sha256=snapshot["content_sha256"],
        )
    why = determinism_gate(
        out_root,
        manifest_id=manifest_id,
        env=env,
        store_sha256=snapshot["content_sha256"],
        expected_config_hashes={a: config_hashes[a][str(pinned.seeds[0])] for a in ARMS},
        ledger=read_ledger(out_root),
    )
    if why:
        logger.error("determinism gate: %s", why)
        return EXIT_REFUSED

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
            env=env,
            supersede=tuple(args.supersede),
        )
        if rc != EXIT_OK:
            return rc
    baseline = load_bound_runs(out_root, "baseline", _cfgs("baseline", pinned.seeds), manifest_id)
    if len(baseline) != len(pinned.seeds):
        logger.warning("baseline incomplete (%d/%d bound)", len(baseline), len(pinned.seeds))
        return EXIT_INCOMPLETE

    rc = _one_code_identity(out_root, _cfgs("baseline", pinned.seeds).values(), "baseline runs")
    if rc != EXIT_OK:
        return rc

    # ---- feasibility gate, with the ONE pre-registered extension -----------------
    feas = feasibility_report(baseline, pinned)
    ext_path = out_root / "extension.json"
    if feas["decision"] == "extend":
        logger.warning(
            "feasibility in the extension band (floor %s) — training %s",
            feas["noise_floor"],
            pinned.extension_seeds,
        )
        ext_record = {
            "manifest_id": manifest_id,
            "k3_noise_floor": feas["noise_floor"],
            "seeds": list(ext.seeds),
        }
        if ext_path.exists():
            prior = json.loads(ext_path.read_text())
            if {k: prior.get(k) for k in ext_record} != ext_record:
                if not args.amendment:
                    logger.error(
                        "%s does not match the current K=3 read %s — an amendment must "
                        "record what changed before the extension re-fires",
                        ext_path,
                        ext_record,
                    )
                    return EXIT_REFUSED
                archived_ext = _superseded_name(ext_path, args.amendment)
                ext_path.rename(archived_ext)
                logger.warning("stale extension record archived to %s", archived_ext)
        if not ext_path.exists():
            _write_json(
                ext_path,
                {"triggered_at": datetime.now(UTC).isoformat(), "k3_report": feas, **ext_record},
                exclusive=True,
            )
        if "baseline" in phases and not args.score_only:
            rc = _train_phase(
                out_root=out_root,
                manifest_id=manifest_id,
                configs=_cfgs("baseline", pinned.extension_seeds),
                arm="baseline",
                amendment=args.amendment,
                env=env,
                supersede=tuple(args.supersede),
            )
            if rc != EXIT_OK:
                return rc
        baseline = load_bound_runs(out_root, "baseline", _cfgs("baseline", ext.seeds), manifest_id)
        if len(baseline) != len(ext.seeds):
            return EXIT_INCOMPLETE
        rc = _one_code_identity(out_root, _cfgs("baseline", ext.seeds).values(), "baseline runs")
        if rc != EXIT_OK:
            return rc
        active = ext
        feas = {"k3_report": feas, **feasibility_report(baseline, ext)}
    elif ext_path.exists():
        if not args.amendment:
            logger.error(
                "%s exists but the K=3 read is %r — an extension record without an extend "
                "read is an inconsistent trial; an amendment must record what changed",
                ext_path,
                feas["decision"],
            )
            return EXIT_REFUSED
        archived_ext = _superseded_name(ext_path, args.amendment)
        ext_path.rename(archived_ext)
        logger.warning("orphan extension record archived to %s", archived_ext)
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
            env=env,
            supersede=tuple(args.supersede),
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
        rc = _one_code_identity(
            out_root,
            [*_cfgs("baseline", seeds).values(), *_cfgs("treatment", seeds).values()],
            "the runs of this decision",
        )
        if rc != EXIT_OK:
            return rc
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
        trees = [b_by[s].effective_trees, t_by[s].effective_trees]
        if any(x is None for x in trees):
            logger.error(
                "seed %s: an arm has no tree count (best_iteration or n_estimators) — the "
                "sensitivity pair cannot be sized",
                s,
            )
            return EXIT_REFUSED
        n_fixed = max(1, max(int(x) for x in trees if x is not None))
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
                env=env,
                supersede=tuple(args.supersede),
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
    digest_now, _ = store_content_hash(data_dir)
    if digest_now != snapshot["content_sha256"]:
        logger.error("the store changed during the sensitivity phase — refusing to score")
        return EXIT_REFUSED
    rc = _one_code_identity(
        out_root,
        [*fixed_cfgs["baseline"].values(), *fixed_cfgs["treatment"].values()],
        "the sensitivity runs",
    )
    if rc != EXIT_OK:
        return rc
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
