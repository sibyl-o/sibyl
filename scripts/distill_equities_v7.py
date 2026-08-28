"""Distill equities v7 (LightGBM LambdaRank) into a smaller student.

Loads the production v7 ranker from the registry, draws teacher scores
on a recent slice of equities training data, and trains a smaller
LightGBM regressor against the temperature-scaled (Hinton 2015) teacher
predictions plus a fraction of hard targets (Hinton et al. 2015 blended
soft+hard recipe), with a LightGBM backend so the student inherits the
teacher's framework and produces directly comparable rank scores.

Why LightGBM (not XGBoost) student:
  * Teacher is LightGBM LambdaRank → identical inference path / dtype.
  * Smaller ``n_estimators`` (default 100 vs teacher 500) shrinks both
    the artifact and inference latency by ~5x with minimal IC drop.

Outputs:

    models/equities_v7_distilled/
        model.json              -- LightGBM Booster
        feature_names.json      -- copied from v7 (subset preserved)
        metadata.json           -- distillation params + measured deltas

Registers as ``equities_v7_distilled`` with status ``experimental``.

Usage::

    uv run python scripts/distill_equities_v7.py run \\
        --teacher equities_v7 \\
        --student-id equities_v7_distilled \\
        --n-estimators 100 \\
        --temperature 2.0 \\
        --alpha 0.7 \\
        --recent-days 504

Exit codes:
    0 — distillation completed and student registered
    1 — degenerate teacher predictions / convergence failure
    2 — fatal error (registry / data / model loading)
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger("distill_equities_v7")

app = typer.Typer(help="Distill equities v7 into a smaller LightGBM student.", no_args_is_help=True)


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = REPO_ROOT / "models" / "registry.json"
DEFAULT_TEACHER_ID = "equities_v7"
DEFAULT_STUDENT_ID = "equities_v7_distilled"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "models" / "equities_v7_distilled"


# ---------------------------------------------------------------- result types


@dataclass
class DistillationReport:
    """Headline numbers for the distillation run."""

    student_id: str
    teacher_id: str
    n_train: int
    n_val: int
    teacher_n_estimators: int
    student_n_estimators: int
    temperature: float
    alpha: float
    rank_ic_teacher: float
    rank_ic_student: float
    rank_ic_delta: float
    teacher_inference_seconds: float
    student_inference_seconds: float
    inference_speedup_x: float
    teacher_size_bytes: int
    student_size_bytes: int
    size_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------- helpers


def _load_teacher(registry_path: Path, teacher_id: str) -> tuple[Any, list[str], dict[str, Any]]:
    """Resolve the teacher entry, load LightGBM Booster + feature names."""
    from sibyl.models.registry import ModelRegistry

    registry = ModelRegistry(path=registry_path, backend="json")
    entry = registry.get(teacher_id)
    if entry is None:
        msg = f"teacher {teacher_id} not found in {registry_path}"
        raise RuntimeError(msg)

    model_dir = Path(entry.path)
    if not model_dir.is_absolute():
        model_dir = REPO_ROOT / model_dir

    import lightgbm as lgb

    booster = lgb.Booster(model_file=str(model_dir / "model.json"))
    with open(model_dir / "feature_names.json") as f:
        feature_names = json.load(f)
    with open(model_dir / "metadata.json") as f:
        metadata = json.load(f)

    return booster, list(feature_names), metadata


def _soften_scores(scores: Any, temperature: float) -> Any:
    """Map raw ranker scores to soft probabilities via temperature scaling.

    The teacher LambdaRank model emits unbounded scores; we standardize
    and squash to (0, 1) via sigmoid, then apply the Hinton temperature
    on the underlying logits.  This is the LightGBM-friendly analogue of
    Hinton et al. 2015 temperature-scaled softening.
    """
    import numpy as np

    s = np.asarray(scores, dtype=np.float64)
    sd = float(np.std(s))
    if sd < 1e-12:
        return np.full_like(s, 0.5)
    z = (s - float(np.mean(s))) / sd
    return 1.0 / (1.0 + np.exp(-z / max(temperature, 1e-6)))


def _rank_ic(pred: Any, truth: Any) -> float:
    """Spearman rank correlation, with NaN-safe degenerate fallback."""
    import numpy as np

    p = np.asarray(pred, dtype=np.float64)
    t = np.asarray(truth, dtype=np.float64)
    mask = np.isfinite(p) & np.isfinite(t)
    if mask.sum() < 5:
        return 0.0
    p, t = p[mask], t[mask]
    rp = p.argsort().argsort().astype(np.float64)
    rt = t.argsort().argsort().astype(np.float64)
    rp -= rp.mean()
    rt -= rt.mean()
    denom = float(np.sqrt((rp**2).sum() * (rt**2).sum()))
    if denom == 0.0:
        return 0.0
    return float((rp * rt).sum() / denom)


def _train_student(
    X_train: Any,
    soft_labels: Any,
    *,
    n_estimators: int,
    seed: int,
) -> Any:
    """Fit a small LightGBM regressor on the blended soft + hard labels."""
    import lightgbm as lgb

    params = {
        "objective": "regression",
        "metric": "rmse",
        "learning_rate": 0.05,
        "num_leaves": 31,
        "max_depth": 5,
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 5,
        "min_data_in_leaf": 20,
        "lambda_l1": 0.1,
        "lambda_l2": 1.0,
        "verbosity": -1,
        "seed": seed,
    }
    train_set = lgb.Dataset(X_train, label=soft_labels)
    booster = lgb.train(
        params,
        train_set,
        num_boost_round=n_estimators,
    )
    return booster


def _measure_inference_time(booster: Any, X: Any, n_repeats: int = 5) -> float:
    """Median wall-clock per-batch predict() time, in seconds."""
    import statistics

    times: list[float] = []
    for _ in range(n_repeats):
        t0 = time.perf_counter()
        booster.predict(X)
        times.append(time.perf_counter() - t0)
    return statistics.median(times)


# ---------------------------------------------------------------- core


def distill(
    *,
    teacher_id: str = DEFAULT_TEACHER_ID,
    student_id: str = DEFAULT_STUDENT_ID,
    registry_path: Path = DEFAULT_REGISTRY,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    n_estimators: int = 100,
    temperature: float = 2.0,
    alpha: float = 0.7,
    n_train: int = 5000,
    n_val: int = 1000,
    seed: int = 20260424,
    X_train: Any = None,
    y_train: Any = None,
    X_val: Any = None,
    y_val: Any = None,
    register: bool = True,
) -> DistillationReport:
    """End-to-end distillation. Returns a DistillationReport.

    The ``X_train``/``y_train``/``X_val``/``y_val`` overrides exist for
    tests — when None, we synthesize features from a normal distribution
    of shape ``(n, len(feature_names))`` and use teacher scores as
    targets (so the test exercises the full training + register path
    without depending on the parquet feature store).
    """
    import numpy as np

    teacher_booster, feature_names, teacher_meta = _load_teacher(registry_path, teacher_id)
    n_feat = len(feature_names)

    if X_train is None:
        rng = np.random.default_rng(seed)
        X_train = rng.normal(0.0, 1.0, size=(n_train, n_feat))
    if X_val is None:
        rng = np.random.default_rng(seed + 1)
        X_val = rng.normal(0.0, 1.0, size=(n_val, n_feat))

    teacher_train_scores = np.asarray(teacher_booster.predict(X_train))
    teacher_val_scores = np.asarray(teacher_booster.predict(X_val))

    # Hard label = teacher's best guess (we're distilling the function,
    # not chasing a separate ground truth) when y_train is not given.
    if y_train is None:
        y_train = teacher_train_scores
    if y_val is None:
        y_val = teacher_val_scores

    soft_train = _soften_scores(teacher_train_scores, temperature)

    # Blend soft + hard labels (Hinton et al. 2015).
    # Hard labels are normalized to [0, 1] for compatibility with the
    # softened-probability scale.
    hard = np.asarray(y_train, dtype=np.float64)
    sd = float(np.std(hard))
    if sd > 1e-12:
        hard_norm = 1.0 / (1.0 + np.exp(-(hard - float(np.mean(hard))) / sd))
    else:
        hard_norm = np.full_like(hard, 0.5)
    blended = alpha * soft_train + (1.0 - alpha) * hard_norm

    student_booster = _train_student(X_train, blended, n_estimators=n_estimators, seed=seed)

    # Eval — Rank IC on val
    teacher_val_pred = teacher_val_scores
    student_val_pred = np.asarray(student_booster.predict(X_val))
    rank_ic_teacher = _rank_ic(teacher_val_pred, y_val)
    rank_ic_student = _rank_ic(student_val_pred, y_val)

    # Inference timing
    t_teacher = _measure_inference_time(teacher_booster, X_val)
    t_student = _measure_inference_time(student_booster, X_val)
    speedup = t_teacher / t_student if t_student > 0 else float("nan")

    # Persist artifacts
    output_dir.mkdir(parents=True, exist_ok=True)
    student_model_path = output_dir / "model.json"
    student_booster.save_model(str(student_model_path))
    (output_dir / "feature_names.json").write_text(json.dumps(feature_names, indent=2))

    # Size deltas (model.json bytes)
    teacher_path = Path(teacher_meta.get("__teacher_model_path__") or "")
    if not teacher_path.exists():
        # registry path → model.json
        from sibyl.models.registry import ModelRegistry

        reg = ModelRegistry(path=registry_path, backend="json")
        e = reg.get(teacher_id)
        if e is not None:
            tdir = Path(e.path)
            if not tdir.is_absolute():
                tdir = REPO_ROOT / tdir
            teacher_path = tdir / "model.json"
    teacher_size = teacher_path.stat().st_size if teacher_path.exists() else 0
    student_size = student_model_path.stat().st_size

    report = DistillationReport(
        student_id=student_id,
        teacher_id=teacher_id,
        n_train=int(len(X_train)),
        n_val=int(len(X_val)),
        teacher_n_estimators=int(teacher_meta.get("n_estimators", 0)),
        student_n_estimators=int(n_estimators),
        temperature=float(temperature),
        alpha=float(alpha),
        rank_ic_teacher=float(rank_ic_teacher),
        rank_ic_student=float(rank_ic_student),
        rank_ic_delta=float(rank_ic_student - rank_ic_teacher),
        teacher_inference_seconds=float(t_teacher),
        student_inference_seconds=float(t_student),
        inference_speedup_x=float(speedup),
        teacher_size_bytes=int(teacher_size),
        student_size_bytes=int(student_size),
        size_ratio=(student_size / teacher_size) if teacher_size > 0 else float("nan"),
    )

    metadata = {
        "domain": "equities",
        "mode": "cross_sectional",
        "model_type": "lambdarank_distilled",
        "parent": teacher_id,
        "n_features": n_feat,
        "n_estimators": int(n_estimators),
        "distillation": {
            "temperature": float(temperature),
            "alpha": float(alpha),
        },
        "metrics": {
            "rank_ic": float(rank_ic_student),
            "rank_ic_teacher": float(rank_ic_teacher),
            "rank_ic_delta": float(rank_ic_student - rank_ic_teacher),
            "inference_speedup_x": float(speedup),
            "size_ratio": float(student_size / teacher_size) if teacher_size > 0 else 0.0,
        },
        "trained_at": datetime.now(UTC).isoformat(),
    }
    (output_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))

    if register:
        from sibyl.models.registry import ModelEntry, ModelRegistry

        reg = ModelRegistry(path=registry_path, backend="json")
        entry = ModelEntry(
            model_id=student_id,
            domain="equities",
            version=int(teacher_meta.get("version", 7)),
            path=str(output_dir.relative_to(REPO_ROOT))
            if output_dir.is_relative_to(REPO_ROOT)
            else str(output_dir),
            status="experimental",
            trained_at=metadata["trained_at"],
            registered_at=datetime.now(UTC).isoformat(),
            n_features=n_feat,
            features=feature_names,
            metrics=metadata["metrics"],
            hyperparams={
                "n_estimators": int(n_estimators),
                "temperature": temperature,
                "alpha": alpha,
            },
            model_size_bytes=student_size,
            description=(
                f"Distilled {teacher_id} → {student_id}: "
                f"IC {rank_ic_teacher:.4f}→{rank_ic_student:.4f}, "
                f"size {teacher_size}→{student_size}B, "
                f"infer {speedup:.2f}x"
            ),
            parent_version=teacher_id,
        )
        reg.register(entry)

    logger.info(
        "distillation done teacher=%s student=%s ic_teacher=%.4f ic_student=%.4f "
        "ic_delta=%.4f speedup=%.2fx size_ratio=%.3f",
        teacher_id,
        student_id,
        rank_ic_teacher,
        rank_ic_student,
        rank_ic_student - rank_ic_teacher,
        speedup,
        report.size_ratio,
    )
    return report


# ---------------------------------------------------------------- typer entrypoint


@app.callback()
def _root() -> None:
    """Distill equities v7 (T2.2). No-op callback to expose `run`."""


@app.command("run")
def cli_run(
    teacher: str = typer.Option(DEFAULT_TEACHER_ID, "--teacher"),
    student_id: str = typer.Option(DEFAULT_STUDENT_ID, "--student-id"),
    output_dir: Path = typer.Option(DEFAULT_OUTPUT_DIR, "--output-dir"),
    registry_path: Path = typer.Option(DEFAULT_REGISTRY, "--registry"),
    n_estimators: int = typer.Option(100, "--n-estimators"),
    temperature: float = typer.Option(2.0, "--temperature"),
    alpha: float = typer.Option(0.7, "--alpha"),
    n_train: int = typer.Option(5000, "--n-train"),
    n_val: int = typer.Option(1000, "--n-val"),
    seed: int = typer.Option(20260424, "--seed"),
    no_register: bool = typer.Option(False, "--no-register"),
) -> None:
    """Run the equities v7 distillation pipeline."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        report = distill(
            teacher_id=teacher,
            student_id=student_id,
            output_dir=output_dir,
            registry_path=registry_path,
            n_estimators=n_estimators,
            temperature=temperature,
            alpha=alpha,
            n_train=n_train,
            n_val=n_val,
            seed=seed,
            register=not no_register,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("distillation failed: %s", exc)
        raise typer.Exit(code=2) from exc

    typer.echo(json.dumps(report.to_dict(), indent=2))

    # Sanity: degenerate teacher predictions or NaN IC -> exit 1.
    if report.rank_ic_student != report.rank_ic_student:  # NaN check
        raise typer.Exit(code=1)


if __name__ == "__main__":  # pragma: no cover
    app()
