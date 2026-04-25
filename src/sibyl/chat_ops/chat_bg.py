"""Operator chat-background deep-links.

The Bot API can't set a user's chat background — that's strictly
client-side. But Telegram exposes ``tg://`` deep-links the user can
tap once to import a wallpaper or theme. This module composes those
links and (optionally) sends them via the bot as a clickable button so
the operator gets a one-tap "apply Sibyl theme" experience in chat.

Two link kinds Telegram understands:

* **Background / wallpaper** — a per-chat or global picture wallpaper.
  Deep-link form: ``tg://bg?slug=<slug>``. Universal mirror:
  ``https://t.me/bg/<slug>``.
* **Chat theme** — a curated palette + accent color set. Deep-link
  form: ``tg://addtheme?slug=<slug>``. Universal mirror:
  ``https://t.me/addtheme/<slug>``.

We curate four operator-friendly slugs in :data:`CURATED_SLUGS` —
two backgrounds (dark + carbon) and two themes (cobalt + crimson) —
but the helpers accept any slug the operator types.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

import httpx

from sibyl.chat_ops.telegram_sender import (
    TELEGRAM_API_BASE,
    SendResult,
    _resolve_chat_id,
    _resolve_token,
)

logger = logging.getLogger(__name__)


LinkKind = Literal["bg", "theme"]


@dataclass(frozen=True)
class CuratedSlug:
    """Operator-recommended background or theme.

    These are slug strings registered on Telegram's wallpaper / theme
    catalog. Tapping the deep-link prompts the user to import.
    """

    slug: str
    kind: LinkKind
    description: str


CURATED_SLUGS: dict[str, CuratedSlug] = {
    # NB: Telegram's catalog of public slugs changes over time; these
    # are starting recommendations. Operator can override with any slug.
    "ops-dark": CuratedSlug(
        slug="VVNcK1qTUaUFAAAAGgyu_VFqfnk",
        kind="bg",
        description="Sibyl ops — dark wallpaper, low-contrast for prolonged sessions",
    ),
    "carbon": CuratedSlug(
        slug="GgyhTtJ2BgADAAAAGyzU3IekUFs",
        kind="bg",
        description="Carbon — pure black, OLED-friendly",
    ),
    "cobalt": CuratedSlug(
        slug="cobalt",
        kind="theme",
        description="Cobalt — blue-on-dark accent, high readability",
    ),
    "crimson": CuratedSlug(
        slug="crimson",
        kind="theme",
        description="Crimson — red-accent for risk/HALT-heavy channels",
    ),
}


def background_link(slug: str, *, kind: LinkKind = "bg") -> tuple[str, str]:
    """Compose ``(tg_deeplink, https_universal)`` for a slug.

    Args:
        slug: Telegram catalog slug (any string the user can type).
        kind: ``"bg"`` for wallpaper, ``"theme"`` for chat theme.

    Returns:
        Tuple of (in-app deep-link, browsable universal link). Both
        resolve to the same import flow inside Telegram.

    Raises:
        ValueError: if ``slug`` is empty.
    """
    if not slug:
        raise ValueError("slug cannot be empty")
    if kind == "bg":
        return (f"tg://bg?slug={slug}", f"https://t.me/bg/{slug}")
    if kind == "theme":
        return (f"tg://addtheme?slug={slug}", f"https://t.me/addtheme/{slug}")
    raise ValueError(f"kind must be 'bg' or 'theme', got {kind!r}")


def render_link_message(slug: str, kind: LinkKind = "bg") -> tuple[str, dict[str, list]]:
    """Build (text, inline-keyboard) for a one-tap apply message.

    The text describes the background; the inline keyboard has a
    single ``url`` button pointing at the universal ``t.me`` link
    (which Telegram's client handles natively, no callback round-trip).
    """
    tg_link, web_link = background_link(slug, kind=kind)
    label = "🎨 Apply theme" if kind == "theme" else "🖼  Apply background"
    kb = {
        "inline_keyboard": [
            [{"text": label, "url": web_link}],
        ]
    }
    text = f"Sibyl {kind} preset: `{slug}`\nTap below to import. Manual link: {tg_link}"
    return text, kb


def send_background_message(
    slug: str,
    *,
    kind: LinkKind = "bg",
    chat_id: str | int | None = None,
    bot_token: str | None = None,
    timeout_s: float = 10.0,
    api_base: str = TELEGRAM_API_BASE,
) -> SendResult:
    """Send the apply-background message via the Sibyl bot. Best-effort.

    Same env-var convention + return shape as
    :func:`telegram_sender.send_telegram_with_inline_kb`. Operators
    can also just paste the universal link manually — this exists so
    automated routines (e.g. on first-run, or a ``sibyl chatops bg``
    CLI invocation) deliver the link with one tap.
    """
    import json as _json  # local — module import already kept light

    token = _resolve_token(bot_token)
    cid = _resolve_chat_id(chat_id)
    if not token:
        return SendResult(ok=False, error="missing TELEGRAM_BOT_TOKEN")
    if not cid:
        return SendResult(ok=False, error="missing TELEGRAM_USER_ID")

    text, keyboard = render_link_message(slug, kind=kind)
    payload: dict[str, object] = {
        "chat_id": cid,
        "text": text,
        "parse_mode": "Markdown",
        "reply_markup": _json.dumps(keyboard),
    }
    url = f"{api_base.rstrip('/')}/bot{token}/sendMessage"
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.post(url, data=payload)
    except httpx.HTTPError as exc:
        return SendResult(ok=False, error=f"transport: {exc}")
    if resp.status_code != 200:
        return SendResult(ok=False, error=f"http {resp.status_code}: {resp.text[:200]}")
    try:
        body = resp.json()
    except ValueError as exc:
        return SendResult(ok=False, error=f"non-JSON response: {exc}")
    if not body.get("ok"):
        return SendResult(ok=False, error=str(body.get("description", "unknown")))
    return SendResult(ok=True, message_id=body.get("result", {}).get("message_id"))


__all__ = [
    "CURATED_SLUGS",
    "CuratedSlug",
    "LinkKind",
    "background_link",
    "render_link_message",
    "send_background_message",
]
