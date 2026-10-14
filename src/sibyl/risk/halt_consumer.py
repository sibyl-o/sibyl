"""Halt consumer — polls confirmed HALT actions and writes halt.json sentinel.

Runs from cron (every 60s). Independent of the trader process — it writes
the GLOBAL IPC sentinel ``/tmp/sibyl-dx/halt.json``, whatever strategy or
domain the action's payload names. Only the OCaml sibyl-dx traders read
that file; no Python trader does, so the ``sibyl run`` books (LiveTrader)
and the copy trader are NOT stopped (``chat_ops.actions.HALT_EFFECT_NOTE``).

Lifecycle:
    Operator chats /halt → ChatActions.request("HALT", ...) → pending row
    OpenClaw delivers Telegram message with CONFIRM/DENY
    User taps CONFIRM → ``sibyl chatops resolve <id> --confirm``
    Cron fires this consumer → finds confirmed row → DXBridge.write_halt
    Each OCaml sibyl-dx trader's next cycle sees halt.json → trips its kill switch
    Consumer marks the action ``consumed`` so it doesn't fire twice.

DENIED actions are also marked consumed (no halt action) — the routine
still acknowledges the denial so the audit trail stays clean.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.chat_ops.actions import HALT_EFFECT, HALT_EFFECT_NOTE, ChatAction, ChatActions

logger = logging.getLogger(__name__)


def consume_pending_halts(
    *,
    chat_actions: ChatActions | None = None,
    ipc_bridge: Any | None = None,
) -> dict[str, int]:
    """Process all consumable HALT actions. Returns counts per outcome.

    Pure function over the dependencies — both ``chat_actions`` and
    ``ipc_bridge`` are injectable for testing. Production callers pass
    ``None`` and accept the defaults (real PG + real /tmp/sibyl-dx).
    """
    chat_actions = chat_actions or ChatActions()
    if ipc_bridge is None:
        from sibyl.ipc.bridge import DXBridge

        ipc_bridge = DXBridge()

    counts = {"halts_written": 0, "denies_acked": 0, "errors": 0}

    for action in chat_actions.consumable(kinds=["HALT"]):
        try:
            outcome = _process_halt(action, ipc_bridge)
            chat_actions.mark_consumed(action.action_id, outcome=outcome)
            if outcome.get("halt_written"):
                counts["halts_written"] += 1
            elif outcome.get("denied"):
                counts["denies_acked"] += 1
        except Exception as e:
            counts["errors"] += 1
            logger.exception("failed to consume HALT action %d: %s", action.action_id, e)
            try:
                chat_actions.mark_consumed(
                    action.action_id,
                    outcome={"error": f"{type(e).__name__}: {e}"},
                )
            except Exception:
                # Last-ditch — log and move on; the next consumer run will retry
                logger.exception("could not mark action %d consumed", action.action_id)

    return counts


def _process_halt(action: ChatAction, ipc_bridge: Any) -> dict[str, Any]:
    """Apply one consumable HALT action. Returns outcome dict for audit."""
    reason = action.payload.get("reason", "operator_halt") if action.payload else "operator_halt"
    suffix = f" (action_id={action.action_id})"

    if action.status == "denied":
        logger.info(
            "HALT action %d DENIED by %s — no side effect",
            action.action_id,
            action.resolved_by or "unknown",
        )
        return {"denied": True, "reason": reason}

    if action.status == "confirmed":
        logger.warning(
            "HALT action %d CONFIRMED by %s (reason: %s) — writing the %s",
            action.action_id,
            action.resolved_by or "unknown",
            reason,
            HALT_EFFECT_NOTE,
        )
        ipc_bridge.write_halt(reason + suffix)
        return {
            "halt_written": True,
            "reason": reason,
            "resolved_by": action.resolved_by,
            "effect": HALT_EFFECT,
            "note": HALT_EFFECT_NOTE,
        }

    raise RuntimeError(
        f"unexpected status {action.status!r} for action {action.action_id} — "
        "consumable() should only return confirmed|denied"
    )
