"""Trade approval gate — Telegram-mediated check for LIVE orders over threshold.

Cumulative-per-session semantics (locked decision 2026-04-25):
    Session = one trader run. Within the session, sum the notional of every
    LIVE order that has been confirmed (or already consumed) so far. Once
    the cumulative crosses the threshold, every subsequent LIVE order
    requires Telegram confirmation until the session ends.

Producer/Consumer pattern matches halt + promote: this module is the
*producer* — it writes a pending TRADE chat-action and blocks until
confirmed, denied, or timed out. It does NOT need a separate consumer
because the side effect (submit-or-skip the order) happens in-process
right after the gate returns.

Fail-closed: deny or timeout → ApprovalDenied raised → caller skips
the trade.

Three modes (set via the ``mode`` ctor arg or env
``SIBYL_TRADE_APPROVAL_MODE`` = ``live|observe|off``):

- ``off`` — default for paper traders. ``check()`` returns approved
  immediately with no DB writes. Pre-2026-05 behavior.
- ``observe`` — exercises the TRADE chat_actions substrate without
  blocking the trader. Each over-threshold order writes a
  ``status='consumed'`` chat-action via
  ``ChatActions.record_auto_executed`` so the Recent table populates
  with real cumulative-notional data; the gate returns approved
  instantly. Lets operators learn the substrate and the dashboard
  populate before any live capital is at risk. Recommended for
  paper-crypto and other autonomous paper producers.
- ``live`` — full Telegram block as documented above. The historical
  default for live trader runs.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from typing import Any

from sibyl.chat_ops.actions import ChatActions

logger = logging.getLogger(__name__)


class ApprovalDenied(Exception):
    """Raised when the operator denies (or fails to confirm) a trade."""


def _env_float(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("invalid float in env %s=%r; using default %.2f", key, raw, default)
        return default


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid int in env %s=%r; using default %d", key, raw, default)
        return default


VALID_MODES = frozenset({"off", "observe", "live"})


def _env_mode(default: str = "off") -> str:
    raw = (os.environ.get("SIBYL_TRADE_APPROVAL_MODE") or "").strip().lower()
    if not raw:
        return default
    if raw not in VALID_MODES:
        logger.warning(
            "invalid SIBYL_TRADE_APPROVAL_MODE=%r; falling back to %r (valid: %s)",
            raw,
            default,
            sorted(VALID_MODES),
        )
        return default
    return raw


class TradeApprovalGate:
    """Gate orders through Telegram once the session-cumulative
    threshold is crossed.

    Construct one per trader run with a stable ``session_id`` (e.g., the
    festina_runs.run_id or a uuid generated at trader startup). Call
    :meth:`check` before each order submission.

    Modes (see module docstring for full discussion):
        ``off``     no-op (default for paper)
        ``observe`` record TRADE chat_action with auto_executed=True;
                    return approved immediately. Recommended for
                    autonomous paper traders.
        ``live``    block on Telegram (the historical LIVE behavior)

    Env-tunable defaults:
        SIBYL_TRADE_APPROVAL_MODE               default off
        SIBYL_TRADE_APPROVAL_THRESHOLD_USD      default 1000.0
        SIBYL_TRADE_APPROVAL_TIMEOUT_SECONDS    default 300 (5 min)
        SIBYL_TRADE_APPROVAL_POLL_SECONDS       default 5
    """

    def __init__(
        self,
        session_id: str,
        *,
        mode: str | None = None,
        threshold_usd: float | None = None,
        timeout_seconds: int | None = None,
        poll_interval_seconds: int | None = None,
        chat_actions: ChatActions | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        if not session_id:
            raise ValueError("session_id is required (e.g., festina_runs.run_id)")
        self.session_id = session_id
        if mode is None:
            self.mode = _env_mode("off")
        else:
            if mode not in VALID_MODES:
                raise ValueError(f"invalid mode {mode!r}; valid: {sorted(VALID_MODES)}")
            self.mode = mode
        self.threshold_usd = (
            threshold_usd
            if threshold_usd is not None
            else _env_float("SIBYL_TRADE_APPROVAL_THRESHOLD_USD", 1000.0)
        )
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else _env_int("SIBYL_TRADE_APPROVAL_TIMEOUT_SECONDS", 300)
        )
        self.poll_interval_seconds = (
            poll_interval_seconds
            if poll_interval_seconds is not None
            else _env_int("SIBYL_TRADE_APPROVAL_POLL_SECONDS", 5)
        )
        self._chat_actions = chat_actions or ChatActions()
        self._sleep = sleep_fn
        self._now = time_fn

    def check(
        self,
        *,
        notional_usd: float,
        ticker: str,
        side: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Approve or deny a LIVE order.

        Returns a dict like ``{"approved": True, "action_id": 123, ...}``
        on confirm. Raises :class:`ApprovalDenied` on deny or timeout.
        Returns ``{"approved": True, "below_threshold": True}`` (no
        chat-action created) when the projected cumulative is still
        below the threshold.

        Caller is responsible for calling this BEFORE submitting the
        order, NOT in parallel — the threshold check uses confirmed
        notional, so a parallel call could double-count.
        """
        if notional_usd < 0:
            raise ValueError(f"notional_usd must be >= 0, got {notional_usd}")
        # Mode dispatch — `off` is the fast path that paper traders used
        # to take by simply not constructing the gate; now we accept the
        # construction (so wiring is unconditional) and short-circuit
        # here.
        if self.mode == "off":
            return {
                "approved": True,
                "below_threshold": True,
                "mode": "off",
                "session_cumulative_usd": 0.0,
                "projected_cumulative_usd": notional_usd,
            }
        cumulative = self._chat_actions.session_cumulative_notional(self.session_id, kind="TRADE")
        projected = cumulative + notional_usd
        if projected <= self.threshold_usd:
            logger.info(
                "trade-approval: ticker=%s notional=$%.2f session_total=$%.2f "
                "threshold=$%.2f → BELOW threshold, no gate",
                ticker,
                notional_usd,
                projected,
                self.threshold_usd,
            )
            return {
                "approved": True,
                "below_threshold": True,
                "session_cumulative_usd": cumulative,
                "projected_cumulative_usd": projected,
            }

        # Above threshold — request approval.
        payload: dict[str, Any] = {
            "kind_subtype": "trade_approval",
            "ticker": ticker,
            "side": side,
            "notional_usd": notional_usd,
            "session_cumulative_usd": cumulative,
            "projected_cumulative_usd": projected,
            "threshold_usd": self.threshold_usd,
            "mode": self.mode,
        }
        if extra:
            payload["extra"] = extra

        # `observe` mode — record post-hoc (status=consumed, marked
        # auto_executed) and return approved immediately. The paper
        # trader is not blocked, but the operator gets full dashboard +
        # Telegram-Recent visibility into the cumulative notional.
        if self.mode == "observe":
            try:
                action_id = self._chat_actions.record_auto_executed(
                    kind="TRADE",
                    payload=payload,
                    actor="auto:paper",
                    outcome={
                        "below_threshold": False,
                        "session_id": self.session_id,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "trade-approval observe: chat_action record failed (%s); "
                    "approving anyway since observe is best-effort",
                    exc,
                )
                action_id = -1
            logger.info(
                "trade-approval OBSERVE ticker=%s notional=$%.2f projected=$%.2f "
                "threshold=$%.2f action_id=%d → auto-confirmed",
                ticker,
                notional_usd,
                projected,
                self.threshold_usd,
                action_id,
            )
            return {
                "approved": True,
                "below_threshold": False,
                "mode": "observe",
                "action_id": action_id,
                "session_cumulative_usd": cumulative,
                "projected_cumulative_usd": projected,
            }

        # `live` mode — pending row + Telegram block, the original path.
        action_id = self._chat_actions.request(
            "TRADE",
            payload,
            expires_in_seconds=self.timeout_seconds,
            session_id=self.session_id,
        )
        logger.warning(
            "trade-approval: GATE FIRED ticker=%s notional=$%.2f projected=$%.2f "
            "threshold=$%.2f action_id=%d → waiting for Telegram",
            ticker,
            notional_usd,
            projected,
            self.threshold_usd,
            action_id,
        )

        # Block-poll until resolved or timeout.
        deadline = self._now() + self.timeout_seconds
        while True:
            if self._now() >= deadline:
                # Mark expired in DB if still pending — gives clean audit trail.
                try:
                    self._chat_actions.expire_pending()
                except Exception:
                    pass
                raise ApprovalDenied(
                    f"trade approval TIMEOUT after {self.timeout_seconds}s "
                    f"(action {action_id}, {ticker} ${notional_usd:.2f}) — "
                    "trade rejected fail-closed"
                )
            action = self._chat_actions.get(action_id)
            if action is None:
                raise ApprovalDenied(
                    f"trade approval action {action_id} vanished mid-wait — "
                    "trade rejected fail-closed"
                )
            if action.status == "confirmed":
                logger.info(
                    "trade-approval CONFIRMED action=%d by=%s",
                    action_id,
                    action.resolved_by or "unknown",
                )
                return {
                    "approved": True,
                    "below_threshold": False,
                    "action_id": action_id,
                    "session_cumulative_usd": cumulative,
                    "projected_cumulative_usd": projected,
                    "resolved_by": action.resolved_by,
                }
            if action.status == "denied":
                raise ApprovalDenied(
                    f"trade approval DENIED action={action_id} by={action.resolved_by} — "
                    f"{ticker} ${notional_usd:.2f}"
                )
            if action.status in {"expired", "consumed"}:
                # Race: the consumer might have marked it consumed already, but
                # we should never observe that here. Defensive coding: treat any
                # non-pending+non-confirmed+non-denied as deny.
                raise ApprovalDenied(
                    f"trade approval action {action_id} terminal in unexpected state "
                    f"{action.status!r} — fail-closed"
                )
            # status == "pending" — keep polling
            self._sleep(self.poll_interval_seconds)
