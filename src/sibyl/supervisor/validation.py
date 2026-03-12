"""Model validation gates for supervisor-driven retraining.

Compares a candidate model's metrics against the current production model
to prevent regressions.  All thresholds are relative to production — if
there's no production model, the candidate passes unconditionally.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ValidationResult:
    """Result of validating a candidate model against production."""

    passed: bool
    candidate_metrics: dict[str, Any]
    production_metrics: dict[str, Any]
    checks: list[dict[str, Any]]  # [{name, passed, detail}]


def validate_candidate(
    candidate_metrics: dict[str, Any],
    production_metrics: dict[str, Any] | None,
    *,
    accuracy_tolerance: float = 0.02,
    auc_tolerance: float = 0.03,
    brier_tolerance: float = 0.02,
    min_features: int = 5,
) -> ValidationResult:
    """Validate a candidate model against production thresholds.

    A candidate passes if:
    - accuracy >= production - accuracy_tolerance
    - AUC >= production - auc_tolerance
    - brier_score <= production + brier_tolerance
    - n_features >= min_features

    If no production model exists, candidate passes unconditionally
    (except the min_features sanity check).

    Parameters
    ----------
    candidate_metrics
        Metrics dict from the candidate model's training output.
    production_metrics
        Metrics dict from the current production model (via ModelRegistry),
        or None if no production model exists.
    accuracy_tolerance
        Max allowed accuracy regression vs production.
    auc_tolerance
        Max allowed AUC regression vs production.
    brier_tolerance
        Max allowed Brier score increase vs production.
    min_features
        Minimum number of features (sanity check).
    """
    checks: list[dict[str, Any]] = []
    prod = production_metrics or {}

    # Feature count sanity
    n_features = candidate_metrics.get("n_features", 0)
    feat_ok = n_features >= min_features
    checks.append(
        {
            "name": "min_features",
            "passed": feat_ok,
            "detail": f"n_features={n_features} (min={min_features})",
        }
    )

    # Accuracy gate
    cand_acc = candidate_metrics.get("accuracy")
    prod_acc = prod.get("accuracy")
    if cand_acc is not None and prod_acc is not None:
        acc_ok = cand_acc >= prod_acc - accuracy_tolerance
        checks.append(
            {
                "name": "accuracy",
                "passed": acc_ok,
                "detail": (
                    f"candidate={cand_acc:.4f} vs "
                    f"production={prod_acc:.4f} "
                    f"(tolerance={accuracy_tolerance})"
                ),
            }
        )
    else:
        checks.append(
            {
                "name": "accuracy",
                "passed": True,
                "detail": "skipped (metric not available)",
            }
        )

    # AUC gate
    cand_auc = candidate_metrics.get("auc") or candidate_metrics.get("roc_auc")
    prod_auc = prod.get("auc") or prod.get("roc_auc")
    if cand_auc is not None and prod_auc is not None:
        auc_ok = cand_auc >= prod_auc - auc_tolerance
        checks.append(
            {
                "name": "auc",
                "passed": auc_ok,
                "detail": (
                    f"candidate={cand_auc:.4f} vs "
                    f"production={prod_auc:.4f} "
                    f"(tolerance={auc_tolerance})"
                ),
            }
        )
    else:
        checks.append(
            {
                "name": "auc",
                "passed": True,
                "detail": "skipped (metric not available)",
            }
        )

    # Brier score gate (lower is better)
    cand_brier = candidate_metrics.get("brier_score")
    prod_brier = prod.get("brier_score")
    if cand_brier is not None and prod_brier is not None:
        brier_ok = cand_brier <= prod_brier + brier_tolerance
        checks.append(
            {
                "name": "brier_score",
                "passed": brier_ok,
                "detail": (
                    f"candidate={cand_brier:.4f} vs "
                    f"production={prod_brier:.4f} "
                    f"(tolerance={brier_tolerance})"
                ),
            }
        )
    else:
        checks.append(
            {
                "name": "brier_score",
                "passed": True,
                "detail": "skipped (metric not available)",
            }
        )

    all_passed = all(c["passed"] for c in checks)

    if all_passed:
        logger.info("Candidate model PASSED all validation gates")
    else:
        failed = [c["name"] for c in checks if not c["passed"]]
        logger.warning("Candidate model FAILED gates: %s", failed)

    return ValidationResult(
        passed=all_passed,
        candidate_metrics=candidate_metrics,
        production_metrics=prod,
        checks=checks,
    )
