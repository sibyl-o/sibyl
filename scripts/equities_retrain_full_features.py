"""Clean retrain runner for Equities with the full Finnhub + earnings pipeline.

Wraps the existing ``sibyl train equities`` command (see
``src/sibyl/cli/training.py::_train_equities``) with a single, opinionated
call that enables:

  * 252-day horizon (configurable)
  * LightGBM LambdaRank cross-sectional ranker
  * Full feature pool (Finnhub news sentiment, earnings-drift, insider,
    fundamentals, macro, LLM signals, etc. — the v8 alpha preset is
    the authoritative carrier of these switches)
  * Expanding-window walk-forward
  * CPCV probability-of-backtest-overfit gate

After training completes, the resulting model is automatically
registered as ``experimental`` by ``training.py::_auto_register_model``;
we additionally print the diff of the top-20 feature importance against
the current v7 production model so reviewers can see what moved.

``--dry-run`` prints the full command + intended registry behaviour and
exits without touching anything.  (Training can take 1–4 hours so
dry-run is the default test path.)
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger("equities_retrain_full_features")

app = typer.Typer(help="Full-feature equities retrainer (wraps sibyl train equities).")


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODELS_DIR = REPO_ROOT / "models"
V7_MODEL_ID = "equities_v7"

FEATURE_SET_CHOICES = ("full", "lite")


# ---------------------------------------------------------------- command build


def build_train_command(
    *,
    output_dir: Path,
    horizon: int,
    feature_set: str,
) -> list[str]:
    """Return the ``sibyl train equities`` argv for a full retrain.

    We lean on the ``--preset v8`` path (see
    ``EquitiesTrainerConfig.v8_alpha_preset``) because that's the
    authoritative place where the full Finnhub/earnings/LLM feature
    stack is wired up, along with residualization + rank normalization
    + meta-features + PBO compute + monotone constraints.
    """
    if feature_set not in FEATURE_SET_CHOICES:
        msg = f"feature_set={feature_set!r} not in {FEATURE_SET_CHOICES}"
        raise ValueError(msg)

    cmd: list[str] = [
        "uv",
        "run",
        "sibyl",
        "train",
        "equities",
        "--output",
        str(output_dir),
        "--horizon",
        str(horizon),
        "--ranker",
        "lambdarank",
        "--expanding",
        "--pbo",
    ]

    if feature_set == "full":
        # v8 preset: enables residualize_target + rank_normalize +
        # meta_features + PBO + full-stack feature extractor.
        cmd += ["--preset", "v8"]
    else:
        # lite variant: drop the v8 preset but keep the core lambda
        # rank + horizon + expanding-window discipline.
        cmd += ["--boruta"]

    return cmd


# ---------------------------------------------------- feature-importance diff


def _load_feature_importance(model_dir: Path) -> dict[str, float]:
    """Best-effort load of feature importance for a trained model."""
    candidates = [
        model_dir / "feature_importance.json",
        model_dir / "metrics.json",
    ]
    for p in candidates:
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        fi = data.get("feature_importance") if isinstance(data, dict) else None
        if isinstance(fi, dict):
            return {k: float(v) for k, v in fi.items()}
        if p.name == "feature_importance.json" and isinstance(data, dict):
            return {k: float(v) for k, v in data.items()}
    return {}


def _top_n(fi: dict[str, float], n: int) -> list[tuple[str, float]]:
    return sorted(fi.items(), key=lambda kv: -kv[1])[:n]


def diff_feature_importance(
    v7_dir: Path,
    candidate_dir: Path,
    *,
    top_n: int = 20,
) -> list[str]:
    """Human-readable diff of top-N feature importance rankings."""
    v7_fi = _load_feature_importance(v7_dir)
    cand_fi = _load_feature_importance(candidate_dir)
    if not v7_fi and not cand_fi:
        return ["(no feature-importance data found on either side)"]

    v7_top = _top_n(v7_fi, top_n) if v7_fi else []
    cand_top = _top_n(cand_fi, top_n) if cand_fi else []

    v7_set = {k for k, _ in v7_top}
    cand_set = {k for k, _ in cand_top}
    added = cand_set - v7_set
    dropped = v7_set - cand_set
    shared = cand_set & v7_set

    lines = [f"Feature-importance diff (top {top_n}):"]
    lines.append(f"  shared: {len(shared)}  added: {len(added)}  dropped: {len(dropped)}")
    if added:
        lines.append("  added features:")
        for k, v in cand_top:
            if k in added:
                lines.append(f"    + {k:<40s}  {v:.4f}")
    if dropped:
        lines.append("  dropped features:")
        for k, v in v7_top:
            if k in dropped:
                lines.append(f"    - {k:<40s}  {v:.4f}")
    return lines


# ------------------------------------------------------------ registry marking


def ensure_experimental(model_id: str) -> str:
    """Force-register the new model as ``experimental`` (idempotent).

    The trainer auto-registers by default; we call ``registry.register``
    again to be defensive about status in case the model was previously
    registered under a different lifecycle state.
    """
    try:
        from sibyl.models.registry import ModelRegistry
    except Exception as exc:  # noqa: BLE001
        return f"registry import failed: {exc}"

    registry = ModelRegistry()
    entry = registry.get(model_id)
    if entry is None:
        return f"model_id={model_id!r} not found in registry (trainer may not have registered)"
    if entry.status not in ("experimental", "shadow_production", "production"):
        entry.status = "experimental"
        try:
            registry.register(entry)
        except Exception as exc:  # noqa: BLE001
            return f"register failed: {exc}"
    return f"status={entry.status}"


# ------------------------------------------------------------------ main


def run(
    *,
    horizon: int = 252,
    feature_set: str = "full",
    dry_run: bool = False,
    output_dir: Path | None = None,
    v7_dir: Path | None = None,
    subprocess_runner: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Kick off a full-feature equities retrain.

    Returns a summary dict with ``command``, ``returncode``,
    ``output_dir``, and ``importance_diff``.
    """
    now = now or datetime.now(UTC)
    stamp = now.strftime("%Y%m%d_%H%M%S")

    output_dir = output_dir or DEFAULT_MODELS_DIR / f"equities_retrain_{stamp}"
    v7_dir = v7_dir or DEFAULT_MODELS_DIR / V7_MODEL_ID

    cmd = build_train_command(
        output_dir=output_dir,
        horizon=horizon,
        feature_set=feature_set,
    )

    summary: dict[str, Any] = {
        "command": cmd,
        "output_dir": str(output_dir),
        "horizon": horizon,
        "feature_set": feature_set,
        "dry_run": dry_run,
        "timestamp": now.isoformat(),
    }

    if dry_run:
        summary["dry_run_notes"] = [
            "Would invoke the command above.",
            "Would auto-register the resulting model as 'experimental'.",
            f"Would diff feature importance vs {v7_dir}.",
            "Exiting without touching disk.",
        ]
        return summary

    runner = subprocess_runner or subprocess.run
    try:
        proc = runner(cmd, capture_output=False, check=False, cwd=str(REPO_ROOT))
    except OSError as exc:
        summary["error"] = f"subprocess launch failed: {exc}"
        summary["returncode"] = 127
        return summary

    rc = getattr(proc, "returncode", 0)
    summary["returncode"] = rc
    if rc != 0:
        summary["error"] = f"trainer exited with rc={rc}"
        return summary

    # Register as experimental (safety net; trainer usually does this too).
    model_id = output_dir.name
    summary["register_status"] = ensure_experimental(model_id)

    # Feature-importance diff
    diff_lines = diff_feature_importance(v7_dir, output_dir, top_n=20)
    summary["importance_diff"] = diff_lines
    return summary


# ---------------------------------------------------------------------- CLI


@app.command("run")
def cli_run(
    horizon: int = typer.Option(252, "--horizon", help="Target horizon in trading days."),
    feature_set: str = typer.Option(
        "full",
        "--feature-set",
        help="'full' enables v8 preset (Finnhub + earnings + LLM); 'lite' = boruta only.",
    ),
    output: Path = typer.Option(
        None,
        "--output",
        help="Output model directory (defaults to models/equities_retrain_<stamp>).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print what would run; skip the 1-4h training job."
    ),
) -> None:
    """Launch a full-feature equities retrain."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if feature_set not in FEATURE_SET_CHOICES:
        typer.echo(
            f"feature_set must be one of {FEATURE_SET_CHOICES}, got {feature_set!r}", err=True
        )
        raise typer.Exit(2)

    summary = run(
        horizon=horizon,
        feature_set=feature_set,
        dry_run=dry_run,
        output_dir=output,
    )
    typer.echo(json.dumps(summary, indent=2, sort_keys=True, default=str))
    if summary.get("returncode", 0) != 0 and not dry_run:
        raise typer.Exit(1)


if __name__ == "__main__":  # pragma: no cover
    # Avoid unused-import warning for os in some lint configurations
    _ = os.getcwd
    app()
