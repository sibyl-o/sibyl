"""Train all 5 equities DL experts + fit the EquitiesDLStacker.

Slice D orchestrator. Mirrors the crypto pattern at
``domains/crypto/training/dl_experts.py:43-160``: sequential per-expert
training with try/except so one failure doesn't block the rest, then
a one-shot stacker fit on the held-out validation slice.

CLI usage (systemd-friendly)::

    uv run python -m sibyl.domains.equities.dl_experts.train_all \\
        --panel-parquet data/equities/training_panel.parquet \\
        --output-dir models/equities_v8h

Library usage (tests, notebooks)::

    from sibyl.domains.equities.dl_experts.train_all import train_all_experts
    summary = train_all_experts(panel_df, feature_cols, output_dir)

The panel must have columns ``['as_of', 'ticker', 'close', <feature_cols>]``.
This is the same convention the per-expert trainers use (see
``_shared.build_cross_sectional_sequences`` for details). Missing or
malformed panels cause a single up-front error rather than per-expert
failures.

Outputs:

- ``<output_dir>/<expert>/{config.json, model.pt}`` for each successful
  trainer (5 experts on a healthy run).
- ``<output_dir>/dl_stacker.json`` with rank-IC weights fitted on the
  validation slice.
- ``<output_dir>/train_all_summary.json`` with per-expert val MSE +
  rank-IC + duration + skip/error reasons.

The module is import-safe without torch (the trainer modules use
try/except for torch imports). Calling ``train_all_experts`` without
torch raises a clear ImportError with install instructions.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.equities.dl_experts._shared import (
    EquitiesDLExpertConfig,
    build_cross_sectional_sequences,
    compute_forward_return_labels,
    rank_ic,
    temporal_train_val_split,
)
from sibyl.domains.equities.dl_stacker import EquitiesDLStacker

logger = logging.getLogger(__name__)


# Map of expert_id -> (trainer module, trainer class name, model class name).
# Lazy-imported inside the loop so a torch-less environment can still
# import this module (e.g., for CLI --help).
_EXPERT_REGISTRY: tuple[tuple[str, str, str, str], ...] = (
    ("patch_tst", "patch_tst_trainer", "PatchTSTEquitiesTrainer", "PatchTSTEquitiesModel"),
    ("tft", "tft_trainer", "TFTEquitiesTrainer", "TFTEquitiesModel"),
    ("mamba", "mamba_trainer", "MambaEquitiesTrainer", "MambaEquitiesModel"),
    ("kan", "kan_trainer", "KANEquitiesTrainer", "KANEquitiesModel"),
    (
        "chronos_lite",
        "chronos_lite_trainer",
        "ChronosLiteEquitiesTrainer",
        "ChronosLiteEquitiesModel",
    ),
)


@dataclass
class ExpertResult:
    """Per-expert training outcome. Always serializable, never holds the model."""

    expert_id: str
    success: bool
    duration_s: float = 0.0
    val_rank_ic: float = 0.0
    val_predictions: list[float] = field(default_factory=list)
    val_realized: list[float] = field(default_factory=list)
    error: str | None = None


@dataclass
class TrainAllSummary:
    """Aggregate summary written to ``<output_dir>/train_all_summary.json``."""

    started_at: str
    finished_at: str
    output_dir: str
    n_features: int
    n_train_sequences: int
    n_val_sequences: int
    config: dict[str, Any]
    experts: list[ExpertResult]
    stacker_fitted: bool
    stacker_rank_ics: dict[str, float] = field(default_factory=dict)
    stacker_weights: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        # Trim per-expert val-prediction arrays from the persisted summary —
        # they're recomputable, and the JSON would otherwise be huge.
        for exp in out["experts"]:
            exp.pop("val_predictions", None)
            exp.pop("val_realized", None)
        return out


def train_all_experts(
    panel_df: pd.DataFrame,
    feature_cols: list[str],
    output_dir: str | Path,
    *,
    config: EquitiesDLExpertConfig | None = None,
) -> TrainAllSummary:
    """Train all 5 DL experts sequentially + fit the rank-IC stacker.

    Per-expert failures are captured as ``ExpertResult(success=False, error=...)``
    and don't block subsequent experts. The stacker is fitted only on
    successful experts; if zero succeed, the stacker is left unfitted
    (uniform-weight fallback) and ``stacker_fitted=False`` in the summary.

    Args:
        panel_df: cross-sectional panel with ``['as_of', 'ticker', 'close', ...]``.
            Forward-return labels are computed inline via the shared helper.
        feature_cols: feature column names (must all be present in panel_df).
        output_dir: target directory for ``<expert>/`` checkpoints + ``dl_stacker.json``.
        config: shared training hyperparams. Defaults to :class:`EquitiesDLExpertConfig`.

    Returns:
        :class:`TrainAllSummary` with per-expert results and stacker state.
    """
    cfg = config or EquitiesDLExpertConfig()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    started_at = pd.Timestamp.utcnow().isoformat()

    # Build labels + sequences once, share across experts. This keeps the
    # train/val split aligned for the stacker fit and saves per-expert
    # rebuild cost (which can be ~minutes for a real panel).
    label_col = f"_fwd_ret_{cfg.horizon_days}d"
    panel = panel_df.copy()
    panel[label_col] = compute_forward_return_labels(panel, horizon_days=cfg.horizon_days)
    X_seq, y_seq, group_ids = build_cross_sectional_sequences(
        panel,
        feature_cols=feature_cols,
        label_col=label_col,
        lookback=cfg.lookback,
    )
    if len(X_seq) < 10:
        msg = (
            f"Only {len(X_seq)} sequences in panel (need >= 10). "
            "Check lookback/horizon vs panel length and ticker coverage."
        )
        raise ValueError(msg)

    (X_train, y_train, _), (X_val, y_val, val_groups) = temporal_train_val_split(
        X_seq,
        y_seq,
        group_ids,
        val_frac=cfg.val_frac,
    )
    if len(X_val) == 0:
        msg = "Validation slice is empty — panel needs >= 2 distinct as_of dates."
        raise ValueError(msg)

    n_train = len(X_train)
    n_val = len(X_val)
    logger.info(
        "train_all_experts: panel=%d rows, %d sequences (train=%d, val=%d), %d features",
        len(panel),
        len(X_seq),
        n_train,
        n_val,
        len(feature_cols),
    )

    results: list[ExpertResult] = []
    for expert_id, module_name, trainer_cls_name, _model_cls_name in _EXPERT_REGISTRY:
        result = _train_one_expert(
            expert_id=expert_id,
            module_name=module_name,
            trainer_cls_name=trainer_cls_name,
            panel=panel,
            feature_cols=feature_cols,
            label_col=label_col,
            cfg=cfg,
            X_val=X_val,
            y_val=y_val,
            out_dir=out_dir,
        )
        results.append(result)

    # Stacker fit — assemble per-expert predictions on the shared val slice.
    stacker_rank_ics: dict[str, float] = {}
    stacker_weights: dict[str, float] = {}
    stacker_fitted = False

    successful_experts = [r for r in results if r.success and r.val_predictions]
    if successful_experts:
        stacker = EquitiesDLStacker(
            expert_names=[r.expert_id for r in successful_experts],
        )
        stacker.fit(
            expert_predictions={r.expert_id: r.val_predictions for r in successful_experts},
            realized_returns=successful_experts[0].val_realized,
        )
        stacker.save(out_dir / "dl_stacker.json")
        stacker_fitted = True
        stacker_rank_ics = stacker.rank_ics()
        stacker_weights = stacker.weights()
        logger.info(
            "EquitiesDLStacker fitted: %d experts, weights=%s",
            len(successful_experts),
            {k: round(v, 4) for k, v in stacker_weights.items()},
        )
    else:
        logger.warning("All %d experts failed; skipping stacker fit", len(results))

    finished_at = pd.Timestamp.utcnow().isoformat()
    summary = TrainAllSummary(
        started_at=started_at,
        finished_at=finished_at,
        output_dir=str(out_dir),
        n_features=len(feature_cols),
        n_train_sequences=n_train,
        n_val_sequences=n_val,
        config=asdict(cfg),
        experts=results,
        stacker_fitted=stacker_fitted,
        stacker_rank_ics=stacker_rank_ics,
        stacker_weights=stacker_weights,
    )
    (out_dir / "train_all_summary.json").write_text(
        json.dumps(summary.to_dict(), indent=2, default=str),
    )
    return summary


def _train_one_expert(
    *,
    expert_id: str,
    module_name: str,
    trainer_cls_name: str,
    panel: pd.DataFrame,
    feature_cols: list[str],
    label_col: str,
    cfg: EquitiesDLExpertConfig,
    X_val: np.ndarray,
    y_val: np.ndarray,
    out_dir: Path,
) -> ExpertResult:
    """Run one expert. All failures are captured into the result, never raised."""
    start = time.time()
    try:
        # Lazy import the trainer module — defers torch dependency to the
        # actual training step.
        module = __import__(
            f"sibyl.domains.equities.dl_experts.{module_name}",
            fromlist=[trainer_cls_name],
        )
        trainer_cls = getattr(module, trainer_cls_name)
        trainer = trainer_cls()

        model = trainer.train(
            panel,
            feature_cols=feature_cols,
            config=cfg,
            label_col=label_col,
        )
        trainer_cls.persist(model, out_dir / expert_id, training_config=cfg)

        # Score on the shared val slice for stacker fitting.
        val_predictions = model.predict(X_val).tolist()
        ic = rank_ic(np.asarray(val_predictions), y_val)

        duration = time.time() - start
        logger.info(
            "%s training succeeded in %.1fs (val_rank_ic=%.4f)",
            expert_id,
            duration,
            ic,
        )
        return ExpertResult(
            expert_id=expert_id,
            success=True,
            duration_s=duration,
            val_rank_ic=float(ic),
            val_predictions=val_predictions,
            val_realized=y_val.tolist(),
        )
    except Exception as exc:
        duration = time.time() - start
        logger.warning(
            "%s training FAILED in %.1fs: %s",
            expert_id,
            duration,
            exc,
            exc_info=True,
        )
        return ExpertResult(
            expert_id=expert_id,
            success=False,
            duration_s=duration,
            error=f"{type(exc).__name__}: {exc}",
        )


def _load_panel_from_parquet(path: Path) -> tuple[pd.DataFrame, list[str]]:
    """Load a panel parquet + derive feature columns.

    Convention: feature columns are everything *except* the reserved set
    ``{as_of, ticker, close, label}`` and any column starting with ``_``.
    Override by writing a sibling ``feature_names.json`` next to the
    parquet (e.g., the v7 model's ``feature_names.json``).
    """
    panel = pd.read_parquet(path)
    feature_names_path = path.parent / "feature_names.json"
    if feature_names_path.exists():
        feature_cols: list[str] = json.loads(feature_names_path.read_text())
        missing = [c for c in feature_cols if c not in panel.columns]
        if missing:
            msg = (
                f"feature_names.json lists {len(missing)} columns missing from panel: {missing[:5]}"
            )
            raise ValueError(msg)
        return panel, feature_cols

    reserved = {"as_of", "ticker", "close", "label"}
    feature_cols = [c for c in panel.columns if c not in reserved and not str(c).startswith("_")]
    return panel, feature_cols


def _cli(argv: list[str] | None = None) -> int:
    """Systemd entry point. Returns process exit code."""
    parser = argparse.ArgumentParser(
        description="Train 5 equities DL experts + fit the EquitiesDLStacker.",
    )
    parser.add_argument(
        "--panel-parquet",
        type=Path,
        default=Path("data/equities/training_panel.parquet"),
        help="Path to the cross-sectional feature panel parquet.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("models/equities_v8h"),
        help="Target directory for expert checkpoints + dl_stacker.json.",
    )
    parser.add_argument(
        "--lookback",
        type=int,
        default=EquitiesDLExpertConfig.lookback,
        help="Sequence lookback window (trading days).",
    )
    parser.add_argument(
        "--horizon-days",
        type=int,
        default=EquitiesDLExpertConfig.horizon_days,
        help="Forward-return label horizon (trading days).",
    )
    parser.add_argument(
        "--n-epochs",
        type=int,
        default=EquitiesDLExpertConfig.n_epochs,
        help="Max training epochs per expert (early-stopping caps this).",
    )
    args = parser.parse_args(argv)

    if not args.panel_parquet.exists():
        logger.error(
            "Panel parquet not found at %s — generate it first via the v7 trainer "
            "or supply --panel-parquet pointing at an existing file.",
            args.panel_parquet,
        )
        return 2

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    panel, feature_cols = _load_panel_from_parquet(args.panel_parquet)
    cfg = EquitiesDLExpertConfig(
        lookback=args.lookback,
        horizon_days=args.horizon_days,
        n_epochs=args.n_epochs,
    )
    summary = train_all_experts(panel, feature_cols, args.output_dir, config=cfg)

    n_ok = sum(1 for r in summary.experts if r.success)
    logger.info(
        "train_all_experts done: %d/%d experts succeeded, stacker_fitted=%s",
        n_ok,
        len(summary.experts),
        summary.stacker_fitted,
    )
    return 0 if n_ok > 0 else 1


if __name__ == "__main__":
    sys.exit(_cli())
