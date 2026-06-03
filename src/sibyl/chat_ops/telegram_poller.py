"""Telegram poll-and-deliver daemon for the chat-actions queue.

This is the consumer side referenced by ``chat_ops/actions.py``:

    >>> for a in ChatActions().pending(kinds=["HALT", "TRADE", "GATE"]):
    ...     send_telegram_with_inline_kb(a)

Two responsibilities, one event loop:

1. **Deliver** undelivered pending rows
   (:meth:`ChatActions.undelivered_pending`) → send via
   :func:`telegram_sender.send_telegram_with_inline_kb` → stamp the
   ``telegram_message_id`` so we don't double-send on the next tick.

2. **Receive** Telegram ``callback_query`` updates (button presses) via
   the ``getUpdates`` long-poll endpoint → parse ``<action_id>:<verb>``
   from ``callback_data`` → call :meth:`ChatActions.confirm` /
   :meth:`ChatActions.deny` → edit the original message to show the
   outcome → ``answerCallbackQuery`` so the user's button stops
   spinning.

The callback path uses long-poll (timeout=25s) rather than a webhook
because the GMK is Tailscale-only — exposing a webhook would need
either Cloudflare Tunnel routing or Tailscale Funnel; long-poll
sidesteps both. Bot API ``allowed_updates`` is filtered to just
``callback_query`` so we don't get message firehose.

State persistence:

* Last-seen update offset is stored in
  ``data/chat_ops/telegram_offset.txt`` (atomic write). A clean
  restart resumes from the same place; a crash mid-tick may
  re-process at most one update (Telegram's at-least-once semantic
  matches our :meth:`ChatActions.confirm` "only-if-pending" guard).
* Recorded ``telegram_message_id`` is stored on the chat_actions row
  itself — see :meth:`ChatActions.set_telegram_message_id`.

Run:

* ``sibyl chatops poll`` — single tick (sends + 1s callback poll)
* ``sibyl chatops poll --forever`` — long-running daemon
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from sibyl.chat_ops.telegram_sender import (
    TELEGRAM_API_BASE,
    SendResult,
    _resolve_chat_id,
    _resolve_token,
    send_telegram_with_inline_kb,
)

if TYPE_CHECKING:
    from sibyl.chat_ops.actions import ChatAction, ChatActions

logger = logging.getLogger(__name__)


DEFAULT_OFFSET_PATH = Path("data/chat_ops/telegram_offset.txt")
LONG_POLL_TIMEOUT_S = 25  # Telegram's recommended max
DEFAULT_POLL_KINDS = ("HALT", "TRADE", "GATE", "PROMOTE", "DEPRECATE", "PR")


# ---------------------------------------------------------------------------
# Outcome recording — emitted to logs + return values
# ---------------------------------------------------------------------------


@dataclass
class TickOutcome:
    """What a single :meth:`TelegramPoller.run_once` did.

    Useful for tests and for the systemd-journal log line so an
    operator can grep for ``delivered=N`` etc.
    """

    delivered: int = 0
    delivery_failures: int = 0
    callbacks_processed: int = 0
    callback_failures: int = 0
    expired: int = 0
    skipped: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Poller
# ---------------------------------------------------------------------------


class TelegramPoller:
    """Single-process poll-and-deliver daemon. Best-effort, resumable.

    Construction is cheap (no network IO). Call :meth:`run_once` for
    one tick, or :meth:`run_forever` for the systemd-managed
    long-running mode.
    """

    def __init__(
        self,
        actions: ChatActions,
        *,
        bot_token: str | None = None,
        chat_id: str | int | None = None,
        offset_path: Path | str = DEFAULT_OFFSET_PATH,
        api_base: str = TELEGRAM_API_BASE,
        kinds: tuple[str, ...] = DEFAULT_POLL_KINDS,
        deliver_timeout_s: float = 10.0,
        long_poll_timeout_s: int = LONG_POLL_TIMEOUT_S,
    ) -> None:
        self._actions = actions
        self._token = _resolve_token(bot_token)
        self._chat_id = _resolve_chat_id(chat_id)
        self._api_base = api_base.rstrip("/")
        self._offset_path = Path(offset_path)
        self._kinds = tuple(kinds)
        self._deliver_timeout_s = deliver_timeout_s
        self._long_poll_timeout_s = long_poll_timeout_s
        # In-memory mirror of the on-disk offset; loaded lazily.
        self._offset: int | None = None

    # ------------------------------------------------------------------
    # Offset persistence
    # ------------------------------------------------------------------

    def _load_offset(self) -> int:
        if self._offset is not None:
            return self._offset
        if not self._offset_path.is_file():
            self._offset = 0
            return 0
        try:
            raw = self._offset_path.read_text().strip()
            self._offset = int(raw) if raw else 0
        except (OSError, ValueError) as exc:
            logger.warning("failed reading offset %s: %s — resetting to 0", self._offset_path, exc)
            self._offset = 0
        return self._offset

    def _save_offset(self, new_offset: int) -> None:
        self._offset_path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic via tmp + rename.
        tmp = self._offset_path.with_suffix(self._offset_path.suffix + ".tmp")
        tmp.write_text(str(new_offset))
        os.replace(tmp, self._offset_path)
        self._offset = new_offset

    # ------------------------------------------------------------------
    # Delivery side
    # ------------------------------------------------------------------

    def deliver_pending(self) -> tuple[int, int]:
        """Send every undelivered pending action. Returns (sent, failed)."""
        if not self._token or not self._chat_id:
            logger.warning(
                "telegram poller: missing TELEGRAM_BOT_TOKEN / TELEGRAM_USER_ID — skipping delivery"
            )
            return (0, 0)
        sent = 0
        failed = 0
        actions = self._actions.undelivered_pending(kinds=self._kinds)
        for action in actions:
            result = send_telegram_with_inline_kb(
                action,
                chat_id=self._chat_id,
                bot_token=self._token,
                timeout_s=self._deliver_timeout_s,
                api_base=self._api_base,
            )
            if result.ok and result.message_id is not None:
                self._actions.set_telegram_message_id(action.action_id, str(result.message_id))
                sent += 1
            else:
                logger.warning(
                    "telegram delivery failed for action=%d kind=%s: %s",
                    action.action_id,
                    action.kind,
                    result.error,
                )
                failed += 1
        return (sent, failed)

    # ------------------------------------------------------------------
    # Callback side
    # ------------------------------------------------------------------

    def _api_call(self, method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        """One-shot Bot API call. Returns parsed JSON or raises."""
        if not self._token:
            raise RuntimeError("missing TELEGRAM_BOT_TOKEN")
        url = f"{self._api_base}/bot{self._token}/{method}"
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, json=payload)
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        return body

    def fetch_callbacks(self, timeout_s: int | None = None) -> list[dict[str, Any]]:
        """Long-poll Telegram for callback_query updates.

        Returns the list of update dicts (Telegram envelope). If the
        environment is misconfigured (no token), returns ``[]`` rather
        than raising — matches the rest of this module's best-effort
        contract.
        """
        if not self._token:
            return []
        offset = self._load_offset()
        timeout = timeout_s if timeout_s is not None else self._long_poll_timeout_s
        # Tell Telegram what we want: only callback_query updates.
        # The HTTP-level timeout is timeout + a small grace window.
        try:
            body = self._api_call(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": timeout,
                    "allowed_updates": ["callback_query"],
                },
                timeout=timeout + 5,
            )
        except (httpx.HTTPError, RuntimeError) as exc:
            logger.warning("telegram getUpdates error: %s", exc)
            return []
        if not body.get("ok"):
            logger.warning(
                "telegram getUpdates ok=false: %s",
                body.get("description", "unknown"),
            )
            return []
        updates = body.get("result", []) or []
        return list(updates)

    def process_callbacks(self) -> tuple[int, int]:
        """Consume + handle pending callback updates. Returns (handled, failed)."""
        updates = self.fetch_callbacks()
        if not updates:
            return (0, 0)
        handled = 0
        failed = 0
        max_update_id = self._load_offset() - 1  # advance past all consumed
        for upd in updates:
            update_id = upd.get("update_id")
            if isinstance(update_id, int):
                max_update_id = max(max_update_id, update_id)
            cq = upd.get("callback_query")
            if not isinstance(cq, dict):
                continue
            try:
                self._handle_callback(cq)
                handled += 1
            except Exception as exc:  # noqa: BLE001 — daemon never dies on one bad update
                logger.warning("callback handler error: %s", exc, exc_info=True)
                failed += 1
        # Telegram acknowledges by sending offset = last_seen + 1 next time.
        self._save_offset(max_update_id + 1)
        return (handled, failed)

    def _handle_callback(self, cq: dict[str, Any]) -> None:
        """Resolve the action referenced by a single callback_query."""
        cq_id = cq.get("id")
        data = cq.get("data") or ""
        from_user = cq.get("from", {}) or {}
        actor = from_user.get("username") or str(from_user.get("id")) or "unknown"
        action_id, verb = _parse_callback_data(data)
        if action_id is None or verb is None:
            self._answer_callback(cq_id, text="bad callback data")
            return

        # Map verbs → resolution. GATE has 4 outcomes; we record the
        # specific verdict in consumed_outcome so the producer can
        # distinguish HOLD vs WATCH vs TRIM vs EXIT.
        try:
            if verb in ("confirm", "hold", "watch", "trim", "exit"):
                self._actions.confirm(
                    action_id,
                    resolved_by=f"telegram:{actor}",
                    consumed_outcome={"verb": verb},
                )
                outcome_label = verb.upper()
            elif verb in ("deny", "skip"):
                self._actions.deny(
                    action_id,
                    resolved_by=f"telegram:{actor}",
                    consumed_outcome={"verb": verb},
                )
                outcome_label = verb.upper()
            else:
                self._answer_callback(cq_id, text=f"unknown verb {verb!r}")
                return
        except (KeyError, RuntimeError) as exc:
            # Action expired, already resolved, or doesn't exist —
            # surface to the user via the toast.
            self._answer_callback(cq_id, text=f"action {action_id}: {exc}")
            return

        self._answer_callback(cq_id, text=f"✓ {outcome_label}")

        # Try to edit the original message to make the outcome visible
        # in the chat history. Best-effort — if Telegram refuses (>48h
        # old, etc.) we still recorded the resolution above.
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        message_id = msg.get("message_id")
        if chat_id is not None and message_id is not None:
            self._edit_message_outcome(chat_id, message_id, action_id, verb, actor)

    def _answer_callback(self, callback_query_id: str | None, *, text: str = "") -> None:
        """Dismiss the user's button-press loading spinner."""
        if not callback_query_id:
            return
        try:
            self._api_call(
                "answerCallbackQuery",
                {"callback_query_id": callback_query_id, "text": text[:200]},
                timeout=5.0,
            )
        except (httpx.HTTPError, RuntimeError) as exc:
            logger.debug("answerCallbackQuery failed: %s", exc)

    def _edit_message_outcome(
        self,
        chat_id: int | str,
        message_id: int,
        action_id: int,
        verb: str,
        actor: str,
    ) -> None:
        """Annotate the original message with the resolution. Best-effort."""
        # Plain text — no parse_mode so we don't need to escape the
        # actor name (could be a bare ``_`` per Telegram username rules).
        new_text = (
            f"Action #{action_id}: {verb.upper()} by @{actor} "
            f"at {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}"
        )
        try:
            self._api_call(
                "editMessageText",
                {"chat_id": chat_id, "message_id": message_id, "text": new_text},
                timeout=5.0,
            )
        except (httpx.HTTPError, RuntimeError) as exc:
            logger.debug("editMessageText failed for action %d: %s", action_id, exc)

    # ------------------------------------------------------------------
    # Top-level loop
    # ------------------------------------------------------------------

    def run_once(self) -> TickOutcome:
        """One tick: expire stale, deliver pending, drain callbacks once."""
        outcome = TickOutcome()
        if not self._token or not self._chat_id:
            outcome.skipped.append("no telegram credentials")
            return outcome

        try:
            outcome.expired = self._actions.expire_pending()
        except Exception as exc:  # noqa: BLE001 — never let a sweep stop the tick
            logger.warning("expire_pending failed: %s", exc)

        sent, failed = self.deliver_pending()
        outcome.delivered = sent
        outcome.delivery_failures = failed

        h, f = self.process_callbacks()
        outcome.callbacks_processed = h
        outcome.callback_failures = f
        return outcome

    def run_forever(self, *, idle_sleep_s: float = 1.0) -> None:
        """Long-running mode for systemd. Never returns absent SIGTERM.

        ``idle_sleep_s`` only kicks in after a tick that did 0 deliveries
        AND 0 callbacks — the long-poll inside :meth:`process_callbacks`
        already provides natural backpressure (up to ~25s blocking).
        """
        while True:
            outcome = self.run_once()
            if outcome.delivered or outcome.callbacks_processed:
                logger.info(
                    "telegram tick: delivered=%d failed=%d callbacks=%d expired=%d",
                    outcome.delivered,
                    outcome.delivery_failures,
                    outcome.callbacks_processed,
                    outcome.expired,
                )
            else:
                # No work — sleep briefly to avoid hot-spinning when the
                # long-poll returns 0 updates immediately.
                time.sleep(idle_sleep_s)


# ---------------------------------------------------------------------------
# callback_data parsing
# ---------------------------------------------------------------------------


def _parse_callback_data(raw: str) -> tuple[int | None, str | None]:
    """Pull ``(action_id, verb)`` out of ``"<action_id>:<verb>"``.

    Returns ``(None, None)`` if the format is unrecognized — never
    raises; callers respond to the user with a "bad callback data"
    toast and move on.
    """
    if not isinstance(raw, str) or ":" not in raw:
        return (None, None)
    head, _, tail = raw.partition(":")
    if not head or not tail:
        return (None, None)
    try:
        action_id = int(head)
    except ValueError:
        return (None, None)
    return (action_id, tail)


# ---------------------------------------------------------------------------
# Module-level convenience for tests / CLI
# ---------------------------------------------------------------------------


def deliver_one(
    action: ChatAction,
    *,
    chat_id: str | int | None = None,
    bot_token: str | None = None,
) -> SendResult:
    """One-shot deliver helper — small wrapper around the sender.

    Useful for ad-hoc CLI testing (``sibyl chatops resend <action_id>``)
    without spinning up the full poller.
    """
    return send_telegram_with_inline_kb(action, chat_id=chat_id, bot_token=bot_token)


__all__ = [
    "DEFAULT_OFFSET_PATH",
    "DEFAULT_POLL_KINDS",
    "LONG_POLL_TIMEOUT_S",
    "TelegramPoller",
    "TickOutcome",
    "_parse_callback_data",
    "deliver_one",
]
