#!/usr/bin/env python3
"""Page on a repeated infrastructure failure at a flip into shadow (#2427).

Runs daily (``sibyl-flip-write-watch.timer``, 05:00 America/New_York, after Monday's
weather round). For each domain, :func:`sibyl.monitoring.flip_write_watch.flip_streaks`
counts the failed flip ROUNDS since the last successful flip (``REGISTRY_WRITE_FAILED`` /
``PREREGISTRATION_FAILED``, read from the verdict archive's ``write_failure`` evidence).

1. PAGE ON ENTRY AND ON EACH NEW FAILURE, never on a quiet day. A streak of ``PAGE_AT``
   (2) or more fires ``flip_write_failed`` (critical) when it first pages and again only
   when a NEW failure joins it (the failure watermark advances). Critical routes to the
   Slack pages channel (``SLACK_CHANNEL_PAGES``, with the operator mention) and to an
   incident (``IncidentIngress`` → ``IncidentStore`` → a deduped GitHub issue). A day with
   no new attempt sends nothing, so a standing streak is not re-sent daily and an
   operator's close is not re-opened without new evidence. The message is FIXED per
   domain (the codes are in the details), so one domain's pages are one incident.
2. A streak of 1 is logged, not paged: one 42P01 right after a deploy is expected once.
3. RECOVERY NEEDS A FULL CLEAR: the streak is 0 AND the latest attempt is a PASS newer
   than the page's failure watermark. Then ``flip_write_recovered`` (info) fires, and it
   stays PENDING (re-sent each run, with a WARNING) until the INCIDENT side acknowledges
   it: every open ``flip_write_failed`` row of the domain has its close scheduled, read
   back from the incident store. A webhook's ``True`` is not that: it covers Slack, and
   it returns True without calling the incident hook when no channel applies. The fault
   is TTL-excluded, so a lost recovery would orphan the incident forever. With incidents
   disabled there is nothing to acknowledge; unreachable, the recovery stays pending.
4. AN UNRESOLVED DOMAIN (paged, or its recovery pending) is carried forward from the
   artifact whatever the lookback window drops, and resolved only by a qualifying PASS.
   With no artifact (lost), a domain whose window shows failures then a PASS recovers if
   the incident store still holds an unscheduled incident for it.
5. MALFORMED EVIDENCE (``auto_promote`` rows whose ``write_failure`` is not an object, or
   has no known ``kind``) is counted and WARNED about: the watch cannot see such rows.
6. The verdict goes to ``data/flip_write_watch.json`` (atomic tmp+rename) on every run,
   a detector crash included: alerting is best-effort, the finding is not.

Exit codes (``monitoring/exit_contract.py``): 0 no streak pages, ``DETECTED_EXIT_CODE``
(42) a streak pages now (whether or not anything was sent this run: the finding stands),
1 the watch itself broke (the archive unreadable, or the detector raised). The unit
declares ``SuccessExitStatus=0 42``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE
from sibyl.monitoring.flip_write_watch import (
    EVENT_FAILED,
    EVENT_RECOVERED,
    LOOKBACK_DAYS,
    PAGE_AT,
    Streak,
    flip_streaks,
    instant,
    read_attempts,
    read_malformed,
)

logger = logging.getLogger("flip_write_watch")

DEFAULT_ARTIFACT = "data/flip_write_watch.json"

#: ``(event_type, message, details, severity) -> delivered``.
Notify = Callable[[str, str, dict[str, Any], str], bool]
#: ``domain -> True`` (the incident side holds no unscheduled flip_write_failed row for
#: it, or incidents are disabled), ``False`` (it does), ``None`` (cannot be observed).
Ack = Callable[[str], "bool | None"]


def _no_hook(*_: Any, **__: Any) -> None:
    """The webhook stack's incident hook, disabled: the watch drives the ingress itself."""


def _webhook_notify(event_type: str, message: str, details: dict[str, Any], severity: str) -> bool:
    """Slack through the webhook stack, and the incident side through the ingress
    DIRECTLY (``notify_sync`` skips its hook when no Slack channel applies, and swallows
    the hook's errors). True only when both were delivered."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import _extract_entity
    from sibyl.monitoring.webhooks import WebhookNotifier

    slack = WebhookNotifier.from_env(incident_hook=_no_hook).notify_sync(
        event_type, message, details, severity=severity
    )
    if incident_hook.incidents_enabled():
        ingress = incident_hook.get_ingress()
        if ingress is None:
            logger.warning("flip-write watch: incidents are enabled but unreachable")
            return False
        ingress.handle(
            event_type=event_type,
            message=message,
            severity=severity,
            domain=details.get("domain"),
            entity=_extract_entity(details),
            details=details,
        )
    return bool(slack)


def _incident_ack(domain: str) -> bool | None:
    from sibyl.monitoring import incident_hook

    if not incident_hook.incidents_enabled():
        return True
    ingress = incident_hook.get_ingress()
    if ingress is None:
        return None
    return not ingress.store.unacknowledged_incidents(EVENT_FAILED, domain)


def _send(notify: Notify, event_type: str, message: str, details: dict[str, Any],
          severity: str) -> bool:  # fmt: skip
    """True only when delivery succeeded. Never raises: a dead Slack or PG must not make
    a failing write path look healthy."""
    try:
        return bool(notify(event_type, message, details, severity))
    except Exception:  # noqa: BLE001 — alerting is best-effort, the finding is not
        logger.warning("flip-write watch: %s dispatch failed", event_type, exc_info=True)
        return False


def _acknowledged(ack: Ack, domain: str) -> bool | None:
    try:
        return ack(domain)
    except Exception:  # noqa: BLE001 — an unreadable store acknowledges nothing
        logger.warning("flip-write watch: the incident store could not be read", exc_info=True)
        return None


def _load_state(path: Path) -> dict[str, Any] | None:
    """The previous run's per-domain state, or None when there is none or it does not
    have the expected shape (a WARNING): an unreadable state is an unknown past."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("flip-write watch: %s is unreadable; no previous state", path)
        return None
    domains = data.get("domains") if isinstance(data, dict) else None
    if not isinstance(domains, dict):
        logger.warning("flip-write watch: %s has no domain map; no previous state", path)
        return None
    for domain, st in domains.items():
        ok = (
            isinstance(st, dict)
            and isinstance(st.get("paged", False), bool)
            and isinstance(st.get("recovery_pending", False), bool)
            and (st.get("watermark") is None or isinstance(st.get("watermark"), str))
        )
        if ok and st.get("watermark") is not None:
            try:
                instant(st["watermark"])
            except (TypeError, ValueError):
                ok = False
        if not ok:
            logger.warning(
                "flip-write watch: %s's state for %r is malformed; no previous state", path, domain
            )
            return None
    return dict(domains)


def _write_artifact(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str) + "\n")
    tmp.rename(path)


def _failed_message(domain: str) -> str:
    return (
        f"{domain}: flip attempts into shadow keep failing to WRITE (an infrastructure "
        "fault, not a judgement); nothing moved, and each was recorded INSUFFICIENT. A "
        "permanent cause repeats every round until it is fixed. See the details."
    )


def _recovered_message(domain: str) -> str:
    return f"{domain}: a flip into shadow succeeded again; the flip write path is healthy."


def _evaluate(
    domain: str,
    streak: Streak | None,
    prev: dict[str, Any] | None,
    notify: Notify,
    ack: Ack,
    *,
    past_known: bool,
) -> tuple[dict[str, Any], bool]:
    """This domain's new state, and whether a streak pages now. ``past_known`` is False
    when there is no previous artifact at all (lost, or a first run)."""
    before = prev or {}
    paged, pending = bool(before.get("paged")), bool(before.get("recovery_pending"))
    mark = before.get("watermark")
    state: dict[str, Any] = {
        "streak": 0,
        "last_success_at": None,
        "failures": [],
        "paged": paged,
        "watermark": mark,
        "recovery_pending": pending,
    }
    if streak is not None:
        state["streak"] = streak.count
        state["last_success_at"] = streak.last_success_at
        state["failures"] = [
            {"decided_at": f.decided_at, "subject_id": f.subject_id, "round": f.round_id,
             **dict(f.evidence or {})}
            for f in streak.failures
        ]  # fmt: skip

    if streak is not None and streak.pages and streak.watermark is not None:
        new = not paged or mark is None or instant(streak.watermark) > instant(mark)
        state.update(paged=True, recovery_pending=False)
        if new:
            codes = sorted({str(f.get("pgcode") or f.get("exc_type")) for f in state["failures"]})
            state["page_sent"] = _send(
                notify, EVENT_FAILED, _failed_message(domain),
                {"domain": domain, "streak": streak.count, "codes": codes,
                 "watermark": streak.watermark, "failures": state["failures"]},
                "critical",
            )  # fmt: skip
            state["watermark"] = streak.watermark
        return state, True

    if streak is not None and streak.count == 1:
        logger.warning(
            "flip-write watch: %s has 1 failed flip round (pages at %d)", domain, PAGE_AT
        )
    clear = (
        streak is not None
        and streak.count == 0
        and streak.last_success_at is not None
        and (mark is None or instant(streak.last_success_at) > instant(mark))
    )
    unknown_past = (
        not past_known
        and clear
        and streak is not None
        and streak.failures_seen > 0
        and _acknowledged(ack, domain) is False
    )
    if (paged and clear) or pending or unknown_past:
        delivered = _send(
            notify, EVENT_RECOVERED, _recovered_message(domain),
            {"domain": domain,
             "last_success_at": streak.last_success_at if streak is not None else None},
            "info",
        )  # fmt: skip
        acked = _acknowledged(ack, domain) if delivered else False
        done = delivered and acked is True
        if not done:
            logger.warning(
                "flip-write watch: %s's recovery is not acknowledged yet (delivered=%s, "
                "incident side=%s); retried next run",
                domain,
                delivered,
                acked,
            )
        state.update(paged=False, recovery_pending=not done, recovery_sent=delivered)
    return state, False


def _positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {value}")
    return value


def main(argv: list[str] | None = None, *, _db: Any = None, _notify: Notify | None = None,
         _ack: Ack | None = None) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--artifact", default=DEFAULT_ARTIFACT)
    ap.add_argument("--lookback-days", type=_positive_int, default=LOOKBACK_DAYS)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    try:
        db = _db
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        rows = read_attempts(db, args.lookback_days)
        malformed = read_malformed(db, args.lookback_days)
    except Exception:  # noqa: BLE001 — an unreadable archive cannot rule a streak out
        logger.error("flip-write watch: the verdict archive could not be read", exc_info=True)
        return 1

    artifact = Path(args.artifact)
    previous = _load_state(artifact)
    notify = _notify or _webhook_notify
    ack = _ack or _incident_ack
    payload: dict[str, Any] = {
        "as_of": datetime.now(UTC).isoformat(),
        "lookback_days": args.lookback_days,
        "page_at": PAGE_AT,
        "malformed_write_failures": malformed,
        "domains": dict(previous or {}),
    }
    for domain, n in sorted(malformed.items()):
        logger.warning(
            "flip-write watch: %s has %d auto_promote verdict(s) whose write_failure the "
            "watch cannot read (not an object, or no known kind)",
            domain,
            n,
        )
    code = 0
    try:
        streaks = flip_streaks(rows)
        domains: dict[str, Any] = {}
        pages = False
        for domain in sorted(set(streaks) | set(previous or {})):
            prev = (previous or {}).get(domain)
            streak = streaks.get(domain)
            if streak is None and not (
                prev and (prev.get("paged") or prev.get("recovery_pending"))
            ):
                continue  # resolved, and nothing of it left in the window
            domains[domain], paged = _evaluate(
                domain, streak, prev, notify, ack, past_known=previous is not None
            )
            pages = pages or paged
        payload["domains"] = domains
        code = DETECTED_EXIT_CODE if pages else 0
    except Exception as exc:  # noqa: BLE001 — the artifact still records the broken run
        logger.error("flip-write watch: the detector raised", exc_info=True)
        payload["error"] = f"{type(exc).__name__}: {exc}"
        code = 1
    try:
        _write_artifact(artifact, payload)
    except OSError:
        logger.error("flip-write watch: the artifact could not be written", exc_info=True)
    print(json.dumps(payload, indent=2, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
