"""Staging→production promotion of deep-hedger weights, guarded by the gate.

The OCaml ``Deep_hedger`` strategy loads ``hedge_weights.json`` /
``hedge_normalizer.json`` from a configured path; absence → analytical fallback.
This module is the *only* thing that writes those production files. It copies a
staged policy into the production path **iff**
:func:`sibyl.trading.hedging.hedger_gate.evaluate_hedger_deploy_gate` passes.

Layout::

    models/deep_hedge/<UNDERLYING>/staging/{hedge_weights,hedge_normalizer}.json
    models/deep_hedge/<UNDERLYING>/        {hedge_weights,hedge_normalizer}.json  ← prod

Promotion is atomic (write-temp + ``os.replace``) and idempotent.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.trading.hedging.hedger_gate import (
    HedgerGateDecision,
    evaluate_hedger_deploy_gate,
)

logger = logging.getLogger(__name__)

_WEIGHTS = "hedge_weights.json"
_NORMALIZER = "hedge_normalizer.json"
_EVAL = "eval.json"


@dataclass(frozen=True)
class PromoteResult:
    """Outcome of a promotion attempt."""

    promoted: bool
    reason: str  # gate reason token, or "missing_staging_artifacts"
    decision: HedgerGateDecision | None
    prod_weights_path: Path
    detail: dict[str, Any]


def _atomic_copy_pair(pairs: list[tuple[Path, Path]]) -> None:
    """Copy several ``src → dst`` as a unit: stage every temp first (the step that
    can fail on disk/IO), then ``os.replace`` them all.

    Weights and normalizer are a matched pair — the OCaml ``Deep_hedger`` loads both,
    so promoting one without the other leaves the live hedge path normalizing with
    the wrong stats. Two sequential per-file atomic copies don't guarantee that: a
    failure on the second leaves the first already swapped. Staging both temps before
    any rename shrinks the inconsistency window to two adjacent ``os.replace`` calls
    (rename-only, no IO) and rolls back cleanly if staging fails.
    """
    tmps: list[tuple[Path, Path]] = []
    try:
        for src, dst in pairs:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_suffix(dst.suffix + ".tmp")
            # Track the temp BEFORE copying so a copy that dies mid-write (ENOSPC)
            # leaves its partial temp registered for cleanup, not orphaned on disk.
            tmps.append((tmp, dst))
            shutil.copyfile(src, tmp)
        for tmp, dst in tmps:
            os.replace(tmp, dst)
    except Exception:
        for tmp, _ in tmps:
            tmp.unlink(missing_ok=True)
        raise


def promote_if_gated(
    underlying: str,
    *,
    models_root: Path | str = "models/deep_hedge",
    decision: HedgerGateDecision | None = None,
    **gate_kwargs: Any,
) -> PromoteResult:
    """Promote staged weights for ``underlying`` to production if the gate passes.

    Args:
        underlying: e.g. ``"BTC"`` / ``"SPY"`` / ``"ES"``.
        models_root: Base directory holding per-underlying weight folders.
        decision: A pre-computed gate decision. When ``None``, the gate is
            evaluated here using the staged ``eval.json`` plus ``gate_kwargs``
            (forwarded to :func:`evaluate_hedger_deploy_gate`, e.g.
            ``settlement_stats_fn=...``).

    Returns:
        :class:`PromoteResult`. ``promoted`` is True only when the gate passed
        *and* the staging artifacts exist.
    """
    root = Path(models_root) / underlying.upper()
    staging = root / "staging"
    staged_weights = staging / _WEIGHTS
    staged_normalizer = staging / _NORMALIZER
    staged_eval = staging / _EVAL
    prod_weights = root / _WEIGHTS

    if not staged_weights.is_file() or not staged_normalizer.is_file():
        return PromoteResult(
            promoted=False,
            reason="missing_staging_artifacts",
            decision=None,
            prod_weights_path=prod_weights,
            detail={"staging": str(staging)},
        )

    if decision is None:
        eval_arg = staged_eval if staged_eval.is_file() else None
        decision = evaluate_hedger_deploy_gate(eval_report=eval_arg, **gate_kwargs)

    if not decision.passed:
        logger.info(
            "hedger promote held for %s: %s (%s)",
            underlying,
            decision.reason,
            decision.detail,
        )
        return PromoteResult(
            promoted=False,
            reason=decision.reason,
            decision=decision,
            prod_weights_path=prod_weights,
            detail=dict(decision.detail),
        )

    _atomic_copy_pair([(staged_weights, prod_weights), (staged_normalizer, root / _NORMALIZER)])
    logger.info(
        "hedger promote: %s → %s (gate=%s)",
        underlying,
        prod_weights,
        decision.reason,
    )
    return PromoteResult(
        promoted=True,
        reason=decision.reason,
        decision=decision,
        prod_weights_path=prod_weights,
        detail=dict(decision.detail),
    )


__all__ = ["PromoteResult", "promote_if_gated"]
