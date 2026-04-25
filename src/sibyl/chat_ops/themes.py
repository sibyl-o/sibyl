"""Telegram message themes — visual presets for the Sibyl bot.

Telegram doesn't expose user-side theming (chat colors / backgrounds) to
the Bot API, but it does honor Markdown / MarkdownV2 / HTML formatting and
emoji. This module defines a small set of named themes — each a frozen
dataclass holding emoji palette, parse mode, header/bullet decorators —
that any output path can dispatch through.

Usage from a sender::

    from sibyl.chat_ops.themes import THEMES, render_section

    theme = THEMES["bloomberg"]
    body = "\n".join([
        theme.header("Equity status"),
        theme.bullet(f"prod={theme.code('equities_v7')} {theme.pill('ok', 'ARMED')}"),
        theme.bullet(f"shadow={theme.code('equities_v8c')} {theme.pill('idle', 'SOAK')}"),
    ])
    bot.send_message(chat_id, body, parse_mode=theme.parse_mode)

Themes are deliberately data — no IO, no Telegram client coupling. The
:func:`render_status_pill`, :func:`render_header`, and :func:`render_bullet`
helpers exist for callers that already have a Markdown string and just
want to re-decorate it.

Available themes
----------------

``bloomberg``
    Operator-facing terminal density. ▸ headers, code-spanned tickers,
    🟢/🟡/🔴 status pills. Default for the ops portal status commands.

``alert``
    Page-level (HALT, kill switch). 🚨 prefix, MarkdownV2 escapes, bold
    header, exclamation cadence. For ``#sibyl-pages``.

``digest``
    Daily summary, calm. 📊 header prefix, • bullets, ✅/⚪ status.
    For ``#sibyl-digest``.

``compact``
    Ultra-terse, no emoji. - bullets. For SMS-bridge clients or
    plain-text fallback when Markdown rendering is unreliable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

# Telegram parse-mode values the Bot API accepts on ``sendMessage``.
ParseMode = Literal["MarkdownV2", "Markdown", "HTML", ""]

# Status kinds we render as inline pills. Names match the operator
# vocabulary (ARMED / WARN / HALT / IDLE) — themes pick the visual.
StatusKind = Literal["ok", "warn", "crit", "idle"]


def _md_escape(text: str) -> str:
    """Escape text for Telegram MarkdownV2 — preserves code spans.

    MarkdownV2 has 18 reserved characters that must be backslash-escaped
    outside of code spans / pre blocks. List from the Bot API docs:
    ``_*[]()~`>#+-=|{}.!``. Inside `` ` `` ... `` ` `` only ``\\`` and
    `` ` `` need escape, so we skip over backtick spans entirely — that
    way callers can pre-format with :meth:`Theme.code` and pipe the
    output through :meth:`Theme.bullet` without double-escaping.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "`":
            # Find closing backtick; copy span verbatim.
            close = text.find("`", i + 1)
            if close == -1:
                # Unmatched — escape as literal backtick.
                out.append("\\`")
                i += 1
                continue
            out.append(text[i : close + 1])
            i = close + 1
            continue
        if ch in r"_*[]()~`>#+-=|{}.!\\":
            out.append("\\")
        out.append(ch)
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class Theme:
    """Visual preset for a Telegram message.

    The renderer methods (header / subheader / bullet / pill / code) emit
    decorated strings in the theme's ``parse_mode``. They never touch the
    network — composing the final body is the caller's responsibility.
    """

    name: str
    parse_mode: ParseMode

    # Decorations.
    header_prefix: str = ""
    subheader_prefix: str = ""
    bullet_prefix: str = "• "
    rule: str = ""  # Section divider (e.g. an em-dash run, or empty).

    # Status pill emoji + label wrapper.  ``status_pill[kind]`` maps to
    # ``(emoji, optional_uppercase_flag)``.
    status_pill: dict[StatusKind, tuple[str, bool]] = field(
        default_factory=lambda: {
            "ok": ("🟢", True),
            "warn": ("🟡", True),
            "crit": ("🔴", True),
            "idle": ("⚪", True),
        }
    )

    # Whether the theme escapes input for MarkdownV2.  Set on themes
    # whose ``parse_mode == "MarkdownV2"`` — Markdown (v1) is permissive
    # enough to skip escaping for the typical operator strings.
    escape_inputs: bool = False

    def _maybe_escape(self, text: str) -> str:
        return _md_escape(text) if self.escape_inputs else text

    # ------------------------------------------------------------------
    # Decorator helpers — take a plain string, return a decorated string
    # in the theme's parse_mode.
    # ------------------------------------------------------------------

    def header(self, text: str) -> str:
        """Top-level section header (e.g. 'Risk status')."""
        prefix = f"{self.header_prefix}" if self.header_prefix else ""
        body = self._maybe_escape(text)
        if self.parse_mode in ("Markdown", "MarkdownV2"):
            return f"{prefix}*{body}*" if prefix else f"*{body}*"
        if self.parse_mode == "HTML":
            return f"{prefix}<b>{body}</b>" if prefix else f"<b>{body}</b>"
        return f"{prefix}{body}" if prefix else body

    def subheader(self, text: str) -> str:
        """Second-tier label (e.g. 'Top-5 by conviction')."""
        prefix = self.subheader_prefix or self.header_prefix
        body = self._maybe_escape(text)
        if self.parse_mode == "HTML":
            return f"{prefix}<b>{body}</b>" if prefix else f"<b>{body}</b>"
        if self.parse_mode in ("Markdown", "MarkdownV2"):
            return f"{prefix}*{body}*" if prefix else f"*{body}*"
        return f"{prefix}{body}" if prefix else body

    def bullet(self, text: str) -> str:
        """List bullet — theme-chosen prefix + caller-supplied content.

        The text is appended verbatim so callers can compose pre-formatted
        sub-strings (e.g. ``f"{theme.code(t)} {theme.pill(...)}"``) without
        double-escaping. Raw dynamic strings in MarkdownV2 mode should be
        passed through :meth:`escape_input` first.
        """
        return f"{self.bullet_prefix}{text}"

    def escape_input(self, text: str) -> str:
        """Apply MarkdownV2 escaping to caller-supplied raw text.

        Inert for themes whose ``parse_mode`` doesn't require escaping.
        Use this to sanitize user-supplied content (commit messages,
        error strings, file paths) before composing into a bullet or
        free-text body.
        """
        return self._maybe_escape(text)

    def pill(self, kind: StatusKind, label: str) -> str:
        """Inline status pill (e.g. '🟢 ARMED')."""
        emoji, upper = self.status_pill.get(kind, ("", False))
        shown = label.upper() if upper else label
        if self.parse_mode == "HTML":
            shown_escaped = shown.replace("<", "&lt;").replace(">", "&gt;")
            return f"{emoji} <b>{shown_escaped}</b>".strip()
        body = self._maybe_escape(shown)
        if self.parse_mode in ("Markdown", "MarkdownV2"):
            return f"{emoji} *{body}*".strip()
        return f"{emoji} {body}".strip()

    def code(self, text: str) -> str:
        """Inline code span — for tickers, IDs, paths. Never escaped."""
        if self.parse_mode == "HTML":
            return f"<code>{text}</code>"
        return f"`{text}`"

    def divider(self) -> str:
        """Section divider — empty string for themes without a rule."""
        return self.rule


# ---------------------------------------------------------------------------
# Concrete presets
# ---------------------------------------------------------------------------


BLOOMBERG = Theme(
    name="bloomberg",
    parse_mode="Markdown",
    header_prefix="▸ ",
    subheader_prefix="  ",
    bullet_prefix="  · ",
    rule="",
)

ALERT = Theme(
    name="alert",
    parse_mode="MarkdownV2",
    header_prefix="🚨 ",
    subheader_prefix="",
    bullet_prefix="❗ ",
    rule="",
    escape_inputs=True,
    status_pill={
        "ok": ("✅", True),
        "warn": ("⚠️", True),
        "crit": ("🔥", True),
        "idle": ("⚪", True),
    },
)

DIGEST = Theme(
    name="digest",
    parse_mode="Markdown",
    header_prefix="📊 ",
    subheader_prefix="— ",
    bullet_prefix="• ",
    rule="",
    status_pill={
        "ok": ("✅", False),
        "warn": ("🟡", False),
        "crit": ("🔴", False),
        "idle": ("⚪", False),
    },
)

COMPACT = Theme(
    name="compact",
    parse_mode="",  # plain text — no parse_mode header sent
    header_prefix="",
    subheader_prefix="",
    bullet_prefix="- ",
    rule="",
    status_pill={
        "ok": ("[OK]", False),
        "warn": ("[WARN]", False),
        "crit": ("[CRIT]", False),
        "idle": ("[IDLE]", False),
    },
)

HTML = Theme(
    name="html",
    parse_mode="HTML",
    header_prefix="▸ ",
    subheader_prefix="  ",
    bullet_prefix="  · ",
    rule="",
    status_pill={
        # HTML clients (e.g. embedded WebViews, the Telegram desktop
        # client when rendering bot messages with parse_mode=HTML) get
        # the same traffic-light palette as bloomberg, but bold via
        # ``<b>`` instead of ``*…*``.
        "ok": ("🟢", True),
        "warn": ("🟡", True),
        "crit": ("🔴", True),
        "idle": ("⚪", True),
    },
)


THEMES: dict[str, Theme] = {
    BLOOMBERG.name: BLOOMBERG,
    ALERT.name: ALERT,
    DIGEST.name: DIGEST,
    COMPACT.name: COMPACT,
    HTML.name: HTML,
}


DEFAULT_THEME_NAME = "bloomberg"


def get_theme(name: str | None) -> Theme:
    """Look up a theme by name; fall back to the default on unknown / None.

    Operator-facing entry points should accept a ``theme`` arg as a string
    (so it can flow through CLI ``--theme`` flags or env vars) and call
    this helper rather than indexing :data:`THEMES` directly.
    """
    if name is None:
        return THEMES[DEFAULT_THEME_NAME]
    if name not in THEMES:
        return THEMES[DEFAULT_THEME_NAME]
    return THEMES[name]


__all__ = [
    "ALERT",
    "BLOOMBERG",
    "COMPACT",
    "DEFAULT_THEME_NAME",
    "DIGEST",
    "HTML",
    "ParseMode",
    "StatusKind",
    "THEMES",
    "Theme",
    "get_theme",
]
