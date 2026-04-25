"""Promote consumer — applies confirmed PROMOTE chat-actions to model_registry.

Mirrors the halt_consumer shape: producer (``sibyl research promote``)
writes a pending PROMOTE action with payload={model_id, target_status,
current_status, ...}; chat-ops consumer (cron every 60s) sees the
confirmed action, calls ``registry.promote()``, marks consumed.

DENIED actions are acked but no registry change is made.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.chat_ops.actions import ChatAction, ChatActions

logger = logging.getLogger(__name__)


def consume_pending_promotes(
    *,
    chat_actions: ChatActions | None = None,
    registry: Any | None = None,
) -> dict[str, int]:
    """Process all consumable PROMOTE actions. Returns counts per outcome."""
    chat_actions = chat_actions or ChatActions()
    if registry is None:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry()

    counts = {"promoted": 0, "denied_acked": 0, "errors": 0}

    for action in chat_actions.consumable(kinds=["PROMOTE"]):
        try:
            outcome = _process_promote(action, registry)
            chat_actions.mark_consumed(action.action_id, outcome=outcome)
            if outcome.get("promoted"):
                counts["promoted"] += 1
            elif outcome.get("denied"):
                counts["denied_acked"] += 1
        except Exception as e:
            counts["errors"] += 1
            logger.exception("failed to consume PROMOTE action %d: %s", action.action_id, e)
            try:
                chat_actions.mark_consumed(
                    action.action_id, outcome={"error": f"{type(e).__name__}: {e}"}
                )
            except Exception:
                logger.exception("could not mark action %d consumed", action.action_id)

    return counts


def _process_promote(action: ChatAction, registry: Any) -> dict[str, Any]:
    """Apply one consumable PROMOTE action."""
    payload = action.payload or {}
    model_id = payload.get("model_id")
    target_status = payload.get("target_status")

    if not model_id or not target_status:
        raise ValueError(
            f"PROMOTE action {action.action_id} missing model_id/target_status in payload"
        )

    if action.status == "denied":
        logger.info(
            "PROMOTE action %d DENIED for %s → %s — no side effect",
            action.action_id,
            model_id,
            target_status,
        )
        return {"denied": True, "model_id": model_id, "target_status": target_status}

    if action.status == "confirmed":
        logger.warning(
            "PROMOTE action %d CONFIRMED by %s — promoting %s → %s",
            action.action_id,
            action.resolved_by or "unknown",
            model_id,
            target_status,
        )
        registry.promote(model_id, to_status=target_status)
        return {
            "promoted": True,
            "model_id": model_id,
            "target_status": target_status,
            "resolved_by": action.resolved_by,
        }

    raise RuntimeError(
        f"unexpected status {action.status!r} for action {action.action_id}"
    )
