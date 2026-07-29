"""Incident Slack-action mutation logic (P1c).

Independently testable, no Bolt/Slack dependency — ``slack_app.py``'s
button handler is a thin wrapper around ``handle_incident_action`` (mirrors
how ``resolve_recommendation`` is separate from its own Bolt wiring). Runs
in the ``slack_app.py`` process, a DIFFERENT process from the one that
imports ``incident_slack.py``'s ``SlackProjector`` (every alert-emitting
daemon) — kept in a separate module for that reason.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sibyl.monitoring.incident_github import GitHubError

logger = logging.getLogger(__name__)

# gmk's system timezone — confirmed US/Eastern from observed EDT
# timestamps (spec §3 Decision C). Hardcoded (not read from the OS) so
# "snooze until tomorrow" is deterministic and testable regardless of the
# host running the tests.
_LOCAL_TZ = ZoneInfo("America/New_York")


def _next_9am(now: datetime) -> datetime:
    """NEXT 9am America/New_York (P1c.1 — replaces literal-tomorrow: a 4:39am
    snooze previously muted 28h). Strict <: at exactly 09:00:00 ET → tomorrow.
    Wall-clock date arithmetic in the zone; never +timedelta on a UTC value."""
    local_now = now.astimezone(_LOCAL_TZ)
    target = datetime.combine(local_now.date(), time(9, 0), tzinfo=_LOCAL_TZ)
    if local_now >= target:
        target = datetime.combine(
            local_now.date() + timedelta(days=1), time(9, 0), tzinfo=_LOCAL_TZ
        )
    return target


def handle_incident_action(
    action_id: str,
    incident_id: int,
    actor: str,
    *,
    store: Any,
    gh_client: Any,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """Mutate PG/GitHub per ``action_id``; return a result dict for the
    Bolt wrapper to render. Never raises — catches its own errors."""
    try:
        if action_id == "incident_ack":
            store.set_muted_until(incident_id, now() + timedelta(hours=1))
            return {"ok": True, "text": f":zzz: acknowledged by <@{actor}> (muted 1h)"}
        if action_id == "incident_snooze_4h":
            store.set_muted_until(incident_id, now() + timedelta(hours=4))
            return {"ok": True, "text": f":zzz: snoozed 4h by <@{actor}>"}
        if action_id == "incident_snooze_24h":
            store.set_muted_until(incident_id, now() + timedelta(hours=24))
            return {"ok": True, "text": f":zzz: snoozed 24h by <@{actor}>"}
        if action_id == "incident_snooze_tomorrow":
            store.set_muted_until(incident_id, _next_9am(now()))
            return {"ok": True, "text": f":zzz: snoozed until 9am ET by <@{actor}>"}
        if action_id == "incident_resolve":
            return _handle_resolve(incident_id, actor, store=store, gh_client=gh_client)
        if action_id == "incident_pin":
            return _handle_pin(incident_id, store=store, gh_client=gh_client)
        return {"ok": False, "error": f"unknown action_id: {action_id}"}
    except Exception:  # noqa: BLE001 — never raise into the Bolt handler
        logger.warning(
            "handle_incident_action failed for %s/%s", action_id, incident_id, exc_info=True
        )
        return {"ok": False, "error": "internal error — see logs"}


def _handle_resolve(incident_id: int, actor: str, *, store: Any, gh_client: Any) -> dict[str, Any]:
    """If the CAS lost (someone/something else already resolved this
    incident), report the row's TRUE current state instead of a false
    "resolved by you" — a stale-notice click must not lie.

    Whether to still attempt the GitHub close on a lost CAS (panel-flagged
    §10, refined from an earlier unconditional-close draft): attempt it
    when ``changed`` is True (we just resolved it — the normal case) OR
    when the row's ALREADY-recorded close_reason is 'operator_resolved'
    (a PRIOR Slack click's PG-CAS succeeded but its GitHub close failed —
    e.g. a transient rate limit — and THIS click is a legitimate retry of
    the SAME operator action). Do NOT attempt it when close_reason is
    'auto_resolved' — that means the SWEEP closed it, not any Slack click,
    and posting "Resolved via Slack by <@actor>" on an issue a different
    actor (the sweep) already closed is a misattributed, confusing
    audit-trail entry, not a legitimate retry.

    ``gh_client is None`` (GitHub not configured in this process) is
    guarded separately — critically, ``mark_operator_resolved`` has
    ALREADY committed by the time this check runs, so no guard here may
    turn a real PG success into a reported failure; each guard only skips
    the GitHub-side close, same as when there's no ticket to close.
    ``except Exception`` (not the narrower ``except GitHubError``) on the
    close call specifically, because unlike ``_handle_pin`` (which has no
    prior committed success to protect), an exception here must never
    propagate up and mask the PG resolution that already succeeded."""
    changed = store.mark_operator_resolved(incident_id)
    inc = store.get(incident_id)
    should_attempt_close = inc is not None and (
        changed or inc.get("close_reason") == "operator_resolved"
    )
    if should_attempt_close and inc.get("gh_issue_number") is not None and gh_client is not None:
        try:
            gh_client.close(inc["gh_issue_number"], f"Resolved via Slack by <@{actor}>")
        except Exception:  # noqa: BLE001 — never mask the already-committed PG success
            logger.warning("resolve: gh close failed for incident %s", incident_id, exc_info=True)
    if changed:
        return {"ok": True, "text": f":white_check_mark: resolved by <@{actor}>"}
    state = inc.get("state", "unknown") if inc else "unknown"
    reason = inc.get("close_reason") if inc else None
    return {
        "ok": True,
        "text": f":information_source: already {state} ({reason or 'n/a'}) — no action needed",
    }


def _handle_pin(incident_id: int, *, store: Any, gh_client: Any) -> dict[str, Any]:
    inc = store.get(incident_id)
    number = inc.get("gh_issue_number") if inc else None
    if number is None:
        return {"ok": False, "error": "no GitHub ticket yet — try again in a few minutes"}
    if gh_client is None:
        return {"ok": False, "error": "GitHub not configured — cannot pin"}
    try:
        gh_client.add_label(number, "follow-up")
    except GitHubError:
        logger.warning("pin: add_label failed for incident %s", incident_id, exc_info=True)
        return {"ok": False, "error": "GitHub error — try again shortly"}
    return {"ok": True, "text": ":pushpin: pinned for follow-up"}
