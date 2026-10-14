"""Telegram sender for chat-action approval messages.

The chat_ops/telegram_poller.py daemon uses this module to deliver
pending :class:`ChatAction` rows to the operator with an inline
keyboard (Approve / Deny / per-kind variants). User taps a button →
the poller's getUpdates loop picks up the callback_query → parses
``"<action_id>:<verb>"`` → calls ``ChatActions().confirm()`` or
``.deny()`` directly. No OpenClaw, no CLI shellout — getUpdates
long-poll keeps the loop closed in-process.

The sender is deliberately small:

* No persistent client — each call opens an httpx Client. Volume is
  low (operator-facing approvals, not market data).
* Best-effort delivery — returns ``(ok, message_id)``; never raises.
  The caller is expected to log + move on.
* Theme-aware — message body and button labels render through a
  :class:`Theme` so callers can re-skin with one kwarg.
* Token + chat_id default to env vars matching the existing
  ``deploy/claude-routines/11-research-digest.sh`` convention
  (``TELEGRAM_BOT_TOKEN`` + ``TELEGRAM_USER_ID``) so existing
  systemd units don't need re-config.

Wire-protocol notes
-------------------

* Telegram's ``sendMessage`` accepts ``parse_mode`` ∈
  {``Markdown``, ``MarkdownV2``, ``HTML``, omitted}; ``compact`` theme
  has ``parse_mode=""`` and we omit the field rather than sending the
  empty string (Bot API rejects it).
* Inline keyboards are JSON-encoded as
  ``{"inline_keyboard": [[{"text": "...", "callback_data": "..."}]]}``.
  ``callback_data`` is opaque to Telegram (≤ 64 bytes) — we use
  ``"<action_id>:<verb>"`` so the telegram_poller can parse it back.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from sibyl.chat_ops.themes import Theme, get_theme

if TYPE_CHECKING:
    from sibyl.chat_ops.actions import ChatAction

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Per-kind keyboard layouts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Button:
    """One inline-keyboard button. Verb feeds back to the telegram_poller."""

    text: str
    verb: str  # encoded into callback_data as "<action_id>:<verb>"


# Default rows per ChatAction.kind. Each list is a row; nested lists make
# multiple rows (Telegram caps at 8 buttons per row, ~100 total).
# Verbs are stable strings — the telegram_poller maps them to
# ChatActions().confirm() / .deny() / .skip() in-process.
KIND_KEYBOARDS: dict[str, list[list[Button]]] = {
    "HALT": [
        [Button("✅ Confirm halt", "confirm"), Button("❌ Cancel", "deny")],
    ],
    "TRADE": [
        [Button("✅ Approve", "confirm"), Button("❌ Reject", "deny")],
        [Button("⏭ Skip", "skip")],
    ],
    "GATE": [
        [Button("HOLD", "hold"), Button("WATCH", "watch")],
        [Button("TRIM", "trim"), Button("EXIT", "exit")],
    ],
    "PROMOTE": [
        [Button("⬆ Promote", "confirm"), Button("⏸ Hold", "hold")],
        [Button("❌ Reject", "deny")],
    ],
    "DEPRECATE": [
        [Button("⬇ Deprecate", "confirm"), Button("✋ Keep", "deny")],
    ],
    # Autonomous dev loop: a PR that needs a human decision. "Merge" maps
    # to confirm, "Close" to deny — both already routed by telegram_poller.
    "PR": [
        [Button("✅ Merge", "confirm"), Button("❌ Close", "deny")],
    ],
}


def keyboard_for_kind(kind: str) -> list[list[Button]]:
    """Look up the inline-keyboard layout for an action kind.

    Unknown kinds get a generic ``confirm/deny`` pair so the operator can
    always resolve a stuck action — never returns an empty layout.
    """
    return KIND_KEYBOARDS.get(
        kind,
        [[Button("✅ Confirm", "confirm"), Button("❌ Deny", "deny")]],
    )


def build_inline_keyboard(action_id: int, kind: str) -> dict[str, Any]:
    """Build the Telegram inline-keyboard JSON payload.

    callback_data format: ``"<action_id>:<verb>"`` (e.g. ``"42:confirm"``).
    The telegram_poller parses it into a ChatActions().confirm/deny call.
    """
    rows = keyboard_for_kind(kind)
    keyboard: list[list[dict[str, str]]] = [
        [{"text": btn.text, "callback_data": f"{action_id}:{btn.verb}"} for btn in row]
        for row in rows
    ]
    return {"inline_keyboard": keyboard}


# ---------------------------------------------------------------------------
# Message-body composer
# ---------------------------------------------------------------------------


def render_action_body(action: ChatAction, theme: Theme) -> str:
    """Render a :class:`ChatAction` as a themed Telegram message body.

    Layout (Markdown-ish; the theme picks decorators):

        ▸ <KIND> #<id>
          requested at <ts> by <actor>
          expires <expires_at>
          ── (HALT only: what CONFIRM does) ──
          ── (raw payload as bullets) ──
    """
    lines: list[str] = []
    title = f"{action.kind} #{action.action_id}"
    lines.append(theme.header(title))
    lines.append(theme.bullet(f"requested by {theme.code(action.requested_by)}"))
    lines.append(theme.bullet(f"expires at {action.expires_at.isoformat(timespec='seconds')}"))
    if action.kind == "HALT":
        # Say what CONFIRM does before the operator taps it: one GLOBAL IPC
        # halt, whatever strategy the payload names (the payload never scopes it).
        from sibyl.chat_ops.actions import HALT_EFFECT_NOTE

        lines.append("")
        lines.append(theme.subheader("Effect if confirmed"))
        lines.append(theme.bullet(theme.escape_input(HALT_EFFECT_NOTE)))
    if action.payload:
        lines.append("")
        lines.append(theme.subheader("Payload"))
        for k in sorted(action.payload):
            v = action.payload[k]
            v_str = json.dumps(v, default=str) if not isinstance(v, str) else v
            # Truncate so total body stays well under Telegram's 4096-char limit.
            if len(v_str) > 200:
                v_str = v_str[:200] + "…"
            lines.append(theme.bullet(f"{theme.code(k)}: {theme.escape_input(v_str)}"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Telegram API — sendMessage
# ---------------------------------------------------------------------------


TELEGRAM_API_BASE = "https://api.telegram.org"


@dataclass(frozen=True)
class SendResult:
    """Outcome of a sendMessage call. ``ok=False`` → see ``error``."""

    ok: bool
    message_id: int | None = None
    error: str | None = None


# OpenClaw stores the bot token (and the operator's allow-listed chat id)
# in its config; scripts/lib/telegram_notify.sh already falls back to it.
# We do the same so the chatops poller authenticates from the SAME source
# of truth — no secret duplicated into /etc/sibyl/env, no id hardcoded.
_OPENCLAW_CONFIG = os.environ.get(
    "SIBYL_OPENCLAW_CONFIG", os.path.expanduser("~/.openclaw/openclaw.json")
)


def _openclaw_telegram() -> dict[str, Any]:
    """The ``channels.telegram`` block from OpenClaw's config, or ``{}``.
    Fail-soft — a missing/unreadable config just means no fallback."""
    try:
        with open(_OPENCLAW_CONFIG) as fh:
            cfg = json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    tg = (cfg.get("channels") or {}).get("telegram") if isinstance(cfg, dict) else None
    return tg if isinstance(tg, dict) else {}


def _resolve_token(explicit: str | None) -> str | None:
    """Token precedence: explicit arg → ``TELEGRAM_BOT_TOKEN`` env →
    OpenClaw config ``channels.telegram.botToken``."""
    if explicit:
        return explicit
    env = os.environ.get("TELEGRAM_BOT_TOKEN")
    if env:
        return env
    return _openclaw_telegram().get("botToken") or None


def _resolve_chat_id(explicit: str | int | None) -> str | None:
    """Chat-id precedence: explicit arg → ``TELEGRAM_USER_ID`` /
    ``SIBYL_TELEGRAM_USER_ID`` env → OpenClaw ``allowFrom[0]``."""
    if explicit is not None:
        return str(explicit)
    for var in ("TELEGRAM_USER_ID", "SIBYL_TELEGRAM_USER_ID"):
        val = os.environ.get(var)
        if val:
            return val
    allow = _openclaw_telegram().get("allowFrom")
    if isinstance(allow, list) and allow:
        return str(allow[0])
    return None


def send_telegram_with_inline_kb(
    action: ChatAction,
    *,
    theme: str | None = None,
    chat_id: str | int | None = None,
    bot_token: str | None = None,
    timeout_s: float = 10.0,
    api_base: str = TELEGRAM_API_BASE,
) -> SendResult:
    """Send a chat-action approval message with theme-styled inline keyboard.

    Args:
        action: a pending :class:`ChatAction` row (from
            ``ChatActions().pending()``).
        theme: theme name. Defaults to ``"alert"`` for HALT actions
            (loud) and ``"bloomberg"`` for everything else.
        chat_id: Telegram chat id. Falls back to ``TELEGRAM_USER_ID``.
        bot_token: Bot token. Falls back to ``TELEGRAM_BOT_TOKEN``.
        timeout_s: per-call HTTP timeout.
        api_base: base URL — overridable for tests.

    Returns:
        :class:`SendResult` — ``ok`` is False on missing token / chat-id
        or any HTTP / network failure. The function never raises.

    Best-effort. Telegram rate limits at ~30 messages/sec; for the
    operator-approval workflow that's well above demand. If you need
    high-volume sends, batch upstream and call this once per action.
    """
    token = _resolve_token(bot_token)
    cid = _resolve_chat_id(chat_id)
    if not token:
        return SendResult(ok=False, error="missing TELEGRAM_BOT_TOKEN")
    if not cid:
        return SendResult(ok=False, error="missing TELEGRAM_USER_ID")

    # Theme default depends on severity. HALT is paged → alert.
    default_theme = "alert" if action.kind == "HALT" else None
    th = get_theme(theme or default_theme)
    body = render_action_body(action, th)
    keyboard = build_inline_keyboard(action.action_id, action.kind)

    payload: dict[str, Any] = {
        "chat_id": cid,
        "text": body,
        "reply_markup": json.dumps(keyboard),
    }
    if th.parse_mode:
        # Telegram rejects empty parse_mode; only set when the theme
        # specifies one.
        payload["parse_mode"] = th.parse_mode

    url = f"{api_base.rstrip('/')}/bot{token}/sendMessage"
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.post(url, data=payload)
    except httpx.HTTPError as exc:
        logger.warning(
            "telegram sendMessage transport error for action=%s: %s",
            action.action_id,
            exc,
        )
        return SendResult(ok=False, error=f"transport: {exc}")

    if resp.status_code != 200:
        body_preview = resp.text[:200]
        logger.warning(
            "telegram sendMessage HTTP %d for action=%s: %s",
            resp.status_code,
            action.action_id,
            body_preview,
        )
        return SendResult(ok=False, error=f"http {resp.status_code}: {body_preview}")

    try:
        body_json = resp.json()
    except ValueError as exc:
        return SendResult(ok=False, error=f"non-JSON response: {exc}")
    if not body_json.get("ok"):
        return SendResult(ok=False, error=str(body_json.get("description", "unknown")))

    message_id = body_json.get("result", {}).get("message_id")
    return SendResult(ok=True, message_id=message_id)


def send_telegram_text(
    text: str,
    *,
    parse_mode: str | None = "Markdown",
    chat_id: str | int | None = None,
    bot_token: str | None = None,
    timeout_s: float = 10.0,
    api_base: str = TELEGRAM_API_BASE,
) -> SendResult:
    """Fire-and-forget plain-text Telegram message.

    Used by automated routines (auto-promote announcements, daily
    digests, etc.) where there's no chat-action approval flow — just
    delivering an informational message to the operator.

    Same env-var convention + return shape as
    :func:`send_telegram_with_inline_kb`. Best-effort; never raises.
    """
    token = _resolve_token(bot_token)
    cid = _resolve_chat_id(chat_id)
    if not token:
        return SendResult(ok=False, error="missing TELEGRAM_BOT_TOKEN")
    if not cid:
        return SendResult(ok=False, error="missing TELEGRAM_USER_ID")

    payload: dict[str, Any] = {"chat_id": cid, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode

    url = f"{api_base.rstrip('/')}/bot{token}/sendMessage"
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.post(url, data=payload)
    except httpx.HTTPError as exc:
        logger.warning("telegram text send transport error: %s", exc)
        return SendResult(ok=False, error=f"transport: {exc}")
    if resp.status_code != 200:
        return SendResult(ok=False, error=f"http {resp.status_code}: {resp.text[:200]}")
    try:
        body_json = resp.json()
    except ValueError as exc:
        return SendResult(ok=False, error=f"non-JSON response: {exc}")
    if not body_json.get("ok"):
        return SendResult(ok=False, error=str(body_json.get("description", "unknown")))
    return SendResult(ok=True, message_id=body_json.get("result", {}).get("message_id"))


__all__ = [
    "Button",
    "KIND_KEYBOARDS",
    "SendResult",
    "TELEGRAM_API_BASE",
    "build_inline_keyboard",
    "keyboard_for_kind",
    "render_action_body",
    "send_telegram_text",
    "send_telegram_with_inline_kb",
]
