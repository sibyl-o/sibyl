#!/usr/bin/env python3
"""Page on a repeated infrastructure failure at a flip into shadow (#2427).

Runs daily (``sibyl-flip-write-watch.timer``, 05:00 America/New_York, after Monday's
weather round). For each domain, :func:`sibyl.monitoring.flip_write_watch.flip_streaks`
counts the failed flip ROUNDS since the last successful flip (``REGISTRY_WRITE_FAILED`` /
``PREREGISTRATION_FAILED``, read from the verdict archive's ``write_failure`` evidence).

THE INCIDENT STORE IS THE TRUTH (round 3). Each run reads, per domain, the LATEST
``flip_write_failed`` incident in any state (``IncidentStore.latest_incidents``): whether
it is open, whether its close is scheduled, and the failure ``verdict_id`` it was last
paged for (``payload.details.failure_verdict_id``, refreshed by every re-fire). Nothing
local is a decision input: ``data/flip_write_watch.json`` is a write-only cache for the
operator. So a send that fails, or does not land in the store, changes nothing, and the
next run decides the same way again.

1. PAGE when a domain's streak is ``PAGE_AT`` (2) or more AND its latest incident was not
   already paged for the newest failure (no incident, or the newest failure's
   ``verdict_id`` > the recorded one). ``flip_write_failed`` (critical) goes to the Slack
   pages channel (``SLACK_CHANNEL_PAGES``, with the operator mention) and to the incident
   ingress, driven directly. So a streak standing with no new attempt is not re-sent, an
   operator's close with no new failure is not re-opened, and a new failure pages again
   (a bump, or a new incident after a close). One fixed message per domain, the codes in
   the details: one incident per domain.
2. A streak of 1 is logged, not paged.
3. RECOVER when the latest incident is OPEN with its close not yet scheduled AND the full
   clear holds NOW: the streak is 0 AND the last PASS's ``verdict_id`` > the recorded
   failure. ``flip_write_recovered`` (info) schedules the close; it is re-sent every run
   until the store shows the close scheduled (or the row closed). A recovery is never
   sent while the clear is false.
4. An open incident's paged failure bounds the archive scan from below, however old: a
   window expiry never closes anything.
5. Malformed ``write_failure`` evidence is counted and WARNED about.

Exit codes (``monitoring/exit_contract.py``): 0 no streak pages, ``DETECTED_EXIT_CODE``
(42) a streak pages now (whether or not anything was sent this run: the finding stands),
1 the watch broke: the archive or the incident store unreadable, incidents disabled (the
truth is unavailable), or the detector raised. On 1 nothing is sent. The unit declares
``SuccessExitStatus=0 42``.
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
    read_attempts,
    read_malformed,
)

logger = logging.getLogger("flip_write_watch")

DEFAULT_ARTIFACT = "data/flip_write_watch.json"

#: ``(event_type, message, details, severity) -> delivered``.
Notify = Callable[[str, str, dict[str, Any], str], bool]


def _no_hook(*_: Any, **__: Any) -> None:
    """The webhook stack's incident hook, disabled: the watch drives the ingress itself."""


def _webhook_notify(event_type: str, message: str, details: dict[str, Any], severity: str) -> bool:
    """Slack through the webhook stack, and the incident side through the ingress
    DIRECTLY (``notify_sync`` skips its hook when no Slack channel applies, and swallows
    the hook's errors). True only when both took it."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import _extract_entity
    from sibyl.monitoring.webhooks import WebhookNotifier

    slack = WebhookNotifier.from_env(incident_hook=_no_hook).notify_sync(
        event_type, message, details, severity=severity
    )
    ingress = incident_hook.get_ingress()
    if ingress is None:
        logger.warning("flip-write watch: the incident ingress is unreachable")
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


def _incident_store() -> Any:
    """The incident store, or raise: the watch's truth must be readable."""
    from sibyl.monitoring import incident_hook

    if not incident_hook.incidents_enabled():
        raise RuntimeError(
            "SIBYL_INCIDENTS_ENABLED is off: the incident store is this watch's truth"
        )
    ingress = incident_hook.get_ingress()
    if ingress is None:
        raise RuntimeError("incidents are enabled but the ingress is unreachable")
    return ingress.store


def _send(notify: Notify, event_type: str, message: str, details: dict[str, Any],
          severity: str) -> bool:  # fmt: skip
    """True only when delivery succeeded. Never raises: the store decides again next run."""
    try:
        return bool(notify(event_type, message, details, severity))
    except Exception:  # noqa: BLE001 — alerting is best-effort, the finding is not
        logger.warning("flip-write watch: %s dispatch failed", event_type, exc_info=True)
        return False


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


def _recorded(incident: dict[str, Any] | None) -> int | None:
    """The failure ``verdict_id`` the incident was last paged for, or None."""
    if not incident:
        return None
    details = (incident.get("payload") or {}).get("details") or {}
    value = details.get("failure_verdict_id")
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _evaluate(domain: str, streak: Streak | None, incident: dict[str, Any] | None,
              notify: Notify) -> tuple[dict[str, Any], bool, str | None]:  # fmt: skip
    """This domain's cache entry, whether a streak pages now, and what was sent."""
    recorded = _recorded(incident)
    state: dict[str, Any] = {
        "streak": streak.count if streak else 0,
        "last_success_at": streak.last_success_at if streak else None,
        "incident": (
            None
            if incident is None
            else {
                "id": incident.get("id"),
                "state": incident.get("state"),
                "closing": incident.get("closing"),
                "failure_verdict_id": recorded,
            }
        ),
        "failures": [
            {"decided_at": f.decided_at, "verdict_id": f.verdict_id, "subject_id": f.subject_id,
             "round": f.round_id, **dict(f.evidence or {})}
            for f in (streak.failures if streak else ())
        ],
    }  # fmt: skip

    if streak is not None and streak.pages:
        newest = streak.newest_failure_id
        if incident is None or recorded is None or (newest is not None and newest > recorded):
            codes = sorted({str(f.get("pgcode") or f.get("exc_type")) for f in state["failures"]})
            state["page_sent"] = _send(
                notify, EVENT_FAILED, _failed_message(domain),
                {"domain": domain, "streak": streak.count, "codes": codes,
                 "failure_verdict_id": newest, "failures": state["failures"]},
                "critical",
            )  # fmt: skip
            return state, True, EVENT_FAILED
        state["page"] = "standing"
        return state, True, None

    if streak is not None and streak.count == 1:
        logger.warning(
            "flip-write watch: %s has 1 failed flip round (pages at %d)", domain, PAGE_AT
        )
    open_unscheduled = (
        incident is not None and bool(incident.get("active")) and not incident.get("closing")
    )
    clear = (
        streak is not None
        and streak.count == 0
        and streak.last_success_id is not None
        and (recorded is None or streak.last_success_id > recorded)
    )
    if open_unscheduled and clear and streak is not None:
        state["recovery_sent"] = _send(
            notify, EVENT_RECOVERED, _recovered_message(domain),
            {"domain": domain, "last_success_at": streak.last_success_at,
             "last_success_verdict_id": streak.last_success_id,
             "cleared_failure_verdict_id": recorded},
            "info",
        )  # fmt: skip
        return state, False, EVENT_RECOVERED
    if open_unscheduled:
        state["open_incident"] = "waits for a full clear"
    return state, False, None


def _positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {value}")
    return value


def _verify(store: Any, sent: dict[str, str], streaks: dict[str, Streak]) -> None:
    """WARN when a send is not visible in the store: nothing advanced, and the next run
    decides the same way again (the retry)."""
    try:
        after = {r["domain"]: r for r in store.latest_incidents(EVENT_FAILED)}
    except Exception:  # noqa: BLE001 — the next run's read is the check that matters
        logger.warning("flip-write watch: could not re-read the incident store", exc_info=True)
        return
    for domain, event in sorted(sent.items()):
        incident = after.get(domain)
        if event == EVENT_FAILED:
            landed = (
                incident is not None
                and incident.get("active")
                and (_recorded(incident) == streaks[domain].newest_failure_id)
            )
        else:
            landed = incident is None or not incident.get("active") or incident.get("closing")
        if not landed:
            logger.warning(
                "flip-write watch: %s's %s is not visible in the incident store; it is "
                "retried next run",
                domain,
                event,
            )


def main(argv: list[str] | None = None, *, _db: Any = None,
         _notify: Notify | None = None) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--artifact", default=DEFAULT_ARTIFACT)
    ap.add_argument("--lookback-days", type=_positive_int, default=LOOKBACK_DAYS)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    artifact = Path(args.artifact)
    payload: dict[str, Any] = {
        "as_of": datetime.now(UTC).isoformat(),
        "lookback_days": args.lookback_days,
        "page_at": PAGE_AT,
    }

    def broke(what: str, exc: BaseException | None = None) -> int:
        logger.error("flip-write watch: %s; nothing is sent", what, exc_info=exc is not None)
        payload["error"] = what if exc is None else f"{what}: {type(exc).__name__}: {exc}"
        _write_cache(artifact, payload)
        return 1

    try:
        store = _incident_store()
        latest = {r["domain"]: r for r in store.latest_incidents(EVENT_FAILED)}
    except Exception as exc:  # noqa: BLE001 — without the truth, nothing is decided
        return broke("the incident store could not be read", exc)
    reach = [r for i in latest.values() if i.get("active") and (r := _recorded(i)) is not None]
    try:
        db = _db
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        rows = read_attempts(db, args.lookback_days, min(reach) if reach else None)
        malformed = read_malformed(db, args.lookback_days)
    except Exception as exc:  # noqa: BLE001 — an unreadable archive cannot rule a streak out
        return broke("the verdict archive could not be read", exc)

    payload["malformed_write_failures"] = malformed
    for domain, n in sorted(malformed.items()):
        logger.warning(
            "flip-write watch: %s has %d auto_promote verdict(s) whose write_failure the "
            "watch cannot read (not an object, or no known kind)",
            domain,
            n,
        )
    notify = _notify or _webhook_notify
    try:
        streaks = flip_streaks(rows)
        domains: dict[str, Any] = {}
        sent: dict[str, str] = {}
        pages = False
        open_domains = {d for d, i in latest.items() if i.get("active")}
        for domain in sorted(set(streaks) | open_domains):
            domains[domain], paged, event = _evaluate(
                domain, streaks.get(domain), latest.get(domain), notify
            )
            pages = pages or paged
            if event is not None:
                sent[domain] = event
    except Exception as exc:  # noqa: BLE001 — the cache still records the broken run
        return broke("the detector raised", exc)
    if sent:
        _verify(store, sent, streaks)
    payload["domains"] = domains
    _write_cache(artifact, payload)
    print(json.dumps(payload, indent=2, default=str))
    return DETECTED_EXIT_CODE if pages else 0


def _write_cache(path: Path, payload: dict[str, Any]) -> None:
    try:
        _write_artifact(path, payload)
    except OSError:
        logger.error("flip-write watch: the artifact could not be written", exc_info=True)


if __name__ == "__main__":
    sys.exit(main())
