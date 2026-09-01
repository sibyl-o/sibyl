"""B-7: the Telegram transport for research verdicts.

Panel F5 chose Telegram (7/7 legs) and explicitly ruled out the GitHub incident
pipeline: its coalescer keys on the SET of failing units, so every change in that
set mints a fresh issue — one failure produced seven issues in three days. Routing
verdicts through it would inherit that until B-4 lands.

:func:`sibyl.chat_ops.telegram_sender.send_telegram_text` is the primitive —
best-effort, documented never to raise, returning ``SendResult(ok, message_id,
error)``. This adapter turns it into the collector's ``Transport`` protocol and
handles two hazards specific to carrying *verdict text* rather than prose:

**Markdown is off.** Verdict headlines are statistics:
``crit3 per-event KS p=0.0000 > 0.01`` and
``pass_fraction_endpoint_inviable_at_feasible_scale``. Underscores and asterisks
are Markdown syntax, and Telegram REJECTS a message whose entities do not parse.
Sending as Markdown would fail permanently on exactly the verdicts that matter
most, and the outbox would retry them every tick forever.

**Length is capped.** Telegram rejects messages over 4096 characters. An
over-long verdict would fail every tick — silence on the only channel there is —
so it is truncated, visibly.
"""

from __future__ import annotations

import logging

from sibyl.chat_ops.telegram_sender import send_telegram_text

logger = logging.getLogger(__name__)

#: Telegram's hard limit on ``sendMessage`` text.
TELEGRAM_MAX_CHARS = 4096

#: Marker appended when a verdict is cut, so a truncation is never silent.
_TRUNCATION_NOTE = "\n… [truncated — see the artifact for the full verdict]"


class TelegramTransport:
    """Delivers one verdict to the operator. Returns True only on a confirmed send."""

    def __init__(self, *, prefix: str = "🔬 RSI verdict") -> None:
        self.prefix = prefix

    def send(self, headline: str, body: str) -> bool:
        text = f"{self.prefix}: {headline}\n\n{body}"
        if len(text) > TELEGRAM_MAX_CHARS:
            keep = TELEGRAM_MAX_CHARS - len(_TRUNCATION_NOTE)
            text = text[:keep] + _TRUNCATION_NOTE
        try:
            # parse_mode=None deliberately — see the module docstring.
            result = send_telegram_text(text, parse_mode=None)
        except Exception:  # noqa: BLE001
            # The primitive documents "never raises". A transport that trusts
            # that and is wrong takes the whole collector tick down with it.
            logger.exception("telegram transport raised; verdict stays pending")
            return False
        if not result.ok:
            logger.warning("telegram delivery failed (%s); verdict stays pending", result.error)
        return bool(result.ok)
