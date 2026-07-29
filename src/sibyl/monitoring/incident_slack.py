"""Slack projection for the incident system (P1c).

``SlackProjector`` is the live drop-in fan-out alongside ``GitHubProjector``
(via ``CompositeProjector``, P1c) behind the same ``.project(action: dict)``
interface as ``DryRunProjector``/``GitHubProjector``. It posts a rich,
actionable incident notice on ``open``/``recurrence``, respecting
``muted_until`` (Acknowledge/Snooze — set by the Slack button handler in
``incident_slack_actions.py``, a different process — this module never
writes ``muted_until``, only reads it).

``SlackClient`` is deliberately SYNCHRONOUS (unlike ``webhooks.py``'s async
``chat.postMessage`` poster) — every projector in this system, including
this one, is called synchronously from ``IncidentIngress``/``GitHubProjector``
(blocking ``subprocess.run`` + psycopg2 throughout), so ``SlackProjector``
must be sync too to share that interface.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any, Protocol

from sibyl.monitoring.incident_redact import redact

logger = logging.getLogger(__name__)

_REPO = "sibyl-o/sibyl"
_TITLE_CAP = 200  # matches ensure_issue's GitHub-title cap; safely under
# a Block Kit `section` block's 3000-char limit (NOT `header`'s 150-char
# limit — using `header` here would silently and permanently stop posting
# for any incident whose title exceeds 150 chars once fail-soft swallows
# the resulting `invalid_blocks` error).


class SlackError(RuntimeError):
    """Raised when a Slack API call fails (non-2xx HTTP or ``ok: false``)."""


def _escape_mrkdwn(text: str) -> str:
    """Escape Slack mrkdwn special chars. Order matters: ``&`` first, or
    the entities inserted by the ``<``/``>`` replacements get double-escaped.

    Without this, an unescaped ``<!channel>``/``<!here>`` substring in
    externally-sourced incident text (``signature_debug``) becomes a live
    broadcast mention fired on every recurrence notice."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _is_muted(muted_until: datetime | None) -> bool:
    """``True`` iff ``muted_until`` is set and still in the future.

    Defensively normalizes a naive ``muted_until`` to UTC-aware before
    comparing (panel-flagged, §10): psycopg2 returns aware datetimes for a
    ``TIMESTAMPTZ`` column by its own documented default, and every write
    path in this system (Task 6's ``handle_incident_action``) always
    writes an aware datetime — so a naive value here should never happen
    in practice. But an aware-vs-naive comparison raises ``TypeError``,
    and because ``SlackProjector.project`` no longer catches internally
    (P1c.1 panel — see ``project``'s docstring), that ``TypeError`` would
    propagate out to ``CompositeProjector``, which reports it as a
    delivery failure: Slack notices for this incident's recurrences would
    silently stop posting on every subsequent check (the naive value never
    heals itself) while the pending_escalation marker sits un-cleared
    forever — the single most severity-inflated, unit-test-invisible
    failure mode the panel found (mocked tests inject Python datetimes
    directly and can't exercise whatever psycopg2 actually returns). This
    guard makes the comparison correct regardless of which assumption
    holds, at zero cost."""
    if muted_until is None:
        return False
    if muted_until.tzinfo is None:
        muted_until = muted_until.replace(tzinfo=UTC)
    return muted_until > datetime.now(UTC)


class SlackClient:
    """Wraps ``chat.postMessage``. Injectable ``poster`` mirrors
    ``GitHubClient``'s injectable ``runner`` — no real network in tests."""

    def __init__(
        self,
        bot_token: str,
        channel: str,
        *,
        poster: Any = None,
    ) -> None:
        self.channel = channel
        self._token = bot_token
        self._poster = poster if poster is not None else self._build_default_poster(bot_token)

    @staticmethod
    def _build_default_poster(token: str):
        def post(payload: dict[str, Any]) -> dict[str, Any]:
            import httpx

            # `with` closes the client's connection pool after each call —
            # constructing an httpx.Client without closing it (panel-flagged)
            # leaks a connection pool per call under incident bursts.
            with httpx.Client(timeout=10) as http_client:
                resp = http_client.post(
                    "https://slack.com/api/chat.postMessage",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json; charset=utf-8",
                    },
                )
            try:
                body = resp.json()
            except ValueError:
                body = {}
            return {"status_code": resp.status_code, "body": body}

        return post

    @classmethod
    def from_env(cls) -> SlackClient | None:
        """``SLACK_BOT_TOKEN`` + ``SLACK_CHANNEL_INCIDENTS`` — no fallback
        to ``SLACK_CHANNEL_PAGES``/``OPS``/``DIGEST`` (incident notices get
        their own channel). Returns ``None`` if either is unset — callers
        fail-soft (no Slack projection, GitHub/PG unaffected)."""
        token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
        channel = os.environ.get("SLACK_CHANNEL_INCIDENTS", "").strip()
        if not token or not channel:
            return None
        return cls(token, channel)

    def post(self, text: str, blocks: list[dict[str, Any]]) -> None:
        result = self._poster({"channel": self.channel, "text": text, "blocks": blocks})
        if result["status_code"] >= 400:
            raise SlackError(f"chat.postMessage HTTP {result['status_code']}")
        if not result["body"].get("ok", False):
            raise SlackError(f"chat.postMessage rejected: {result['body'].get('error', 'unknown')}")


class _IncidentStoreLike(Protocol):
    def get(self, incident_id: int) -> dict[str, Any] | None: ...


def _incident_buttons(incident_id: int) -> dict[str, Any]:
    value = str(incident_id)
    return {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Acknowledge"},
                "action_id": "incident_ack",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Snooze 4h"},
                "action_id": "incident_snooze_4h",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Snooze 24h"},
                "action_id": "incident_snooze_24h",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Snooze until 9am ET"},
                "action_id": "incident_snooze_tomorrow",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Resolved"},
                "action_id": "incident_resolve",
                "value": value,
                "style": "primary",
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": ":pushpin: Pin for follow-up"},
                "action_id": "incident_pin",
                "value": value,
            },
        ],
    }


class SlackProjector:
    """Live fan-out projector, wired alongside ``GitHubProjector`` via
    ``CompositeProjector`` (P1c). Never edits a previously posted notice —
    every ``open``/unmuted-``recurrence`` posts a NEW message (no durable
    channel+ts ref is kept — see spec §2 non-goals)."""

    def __init__(self, client: SlackClient, store: _IncidentStoreLike) -> None:
        self._client = client
        self._store = store

    def project(self, action: dict[str, Any]) -> None:
        """Raises on delivery failure BY DESIGN (P1c.1 panel): the
        composite/ingress layer catches, logs, and keeps the
        pending_escalation marker; an internal catch here would silently
        report success."""
        kind = action.get("action")
        if kind == "open":
            self._post_notice(
                action["incident_id"], action.get("occurrence_count", 1), recurrence=False
            )
        elif kind == "recurrence":
            inc = self._store.get(action["incident_id"])
            if inc is None:
                return
            if _is_muted(inc.get("muted_until")):
                return  # muted — PG/GitHub recording is unaffected, only the notice is skipped
            self._post_notice(
                action["incident_id"],
                action.get("occurrence_count", 1),
                recurrence=True,
                inc=inc,
                transition=action.get("transition"),
                severity=action.get("severity"),
            )
        else:
            logger.debug("SlackProjector.project: no-op for action %r", kind)

    def _post_notice(
        self,
        incident_id: int,
        occurrence_count: int,
        *,
        recurrence: bool,
        inc: dict[str, Any] | None = None,
        transition: str | None = None,
        severity: str | None = None,
    ) -> None:
        if inc is None:
            inc = self._store.get(incident_id)
        if inc is None:
            return

        sev = inc["severity"]
        domain = inc.get("domain")
        emoji = ":rotating_light:" if sev == "critical" else ":warning:"
        title = _escape_mrkdwn(redact(inc["signature_debug"])[:_TITLE_CAP])

        if inc.get("gh_issue_number") is not None:
            number = inc["gh_issue_number"]
            ticket_line = f"GitHub: <https://github.com/{_REPO}/issues/{number}|#{number}>"
        else:
            ticket_line = "GitHub ticket: pending (created within ~10 min)"
        # domain is an internal controlled vocabulary (crypto/nfl/...) today,
        # but escape anyway — belt-and-suspenders consistency with the title
        # (whole-branch review note): every interpolated field gets escaped.
        domain_line = f"Domain: {_escape_mrkdwn(domain)}" if domain else "Domain: (none)"
        prefix = f"Recurred (occurrence #{occurrence_count})\n" if recurrence else ""
        if transition == "severity_escalated":
            # Ahead of the existing content — escaped via the same mrkdwn
            # helper the title/domain lines use, since `severity` (like
            # `domain`) is interpolated raw from the action dict.
            escalated_sev = _escape_mrkdwn(str(severity or "critical"))
            prefix = f"\U0001f534 Escalated to {escalated_sev} — {prefix}"

        text = f"{prefix}{emoji} [{sev}] {title}\n{domain_line}\n{ticket_line}"
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            _incident_buttons(incident_id),
        ]
        self._client.post(text, blocks)
