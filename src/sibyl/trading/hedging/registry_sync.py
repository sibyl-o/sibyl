"""Register deep-hedger policies in the model registry (ADR-005 §4 lifecycle).

A promoted hedge policy is a production model like any other, so it should be
visible in ``models/registry.json`` and flow through the same dashboards /
shadow-soak tracking rather than living only in a JSONL cycle log. This module
writes one ``ModelEntry`` per underlying after each training cycle:

* ``status = shadow_production`` when the deploy gate promoted the weights,
* ``status = experimental`` when the gate held (staged but not live).

Best-effort: a registry failure never poisons the training cycle.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


def register_hedger_policy(
    underlying: str,
    *,
    eval_report: dict[str, Any],
    promoted: bool,
    prod_weights_path: str,
    calibration_source: str,
    window_size: int = 10,
    registry: Any = None,
) -> bool:
    """Upsert a registry entry for the underlying's hedge policy.

    Returns True on success, False if the registry write failed (logged, not
    raised — the cycle continues).
    """
    try:
        from sibyl.models.registry import ModelEntry, ModelRegistry

        reg = registry or ModelRegistry()
        now = datetime.now(UTC).isoformat()
        entry = ModelEntry(
            model_id=f"deep_hedger_{underlying.lower()}",
            domain="hedging",
            version=1,
            path=prod_weights_path,
            status="shadow_production" if promoted else "experimental",
            trained_at=now,
            registered_at=now,
            n_features=8 * window_size,
            assets=[underlying.upper()],
            metrics={
                "nn_cvar_95": eval_report.get("nn_cvar_95"),
                "analytical_cvar_95": eval_report.get("analytical_cvar_95"),
                "improvement_pct": eval_report.get("improvement_pct"),
                "calibration_source": calibration_source,
                "promoted": promoted,
                # ModelEntry has no top-level ``tags`` field (asdict-serialized),
                # so discoverability tags live under metrics.
                "tags": ["hedge_policy", underlying.lower()],
            },
            description=(
                f"Deep-hedger CVaR policy for {underlying.upper()} (ADR-006). "
                f"{'Promoted by deploy gate.' if promoted else 'Staged; gate held.'}"
            ),
        )
        reg.register(entry)
        logger.info("registered hedge policy %s (status=%s)", entry.model_id, entry.status)
        return True
    except Exception as exc:  # noqa: BLE001 — registry write is best-effort
        logger.warning("hedge policy registry write failed for %s: %s", underlying, exc)
        return False


__all__ = ["register_hedger_policy"]
