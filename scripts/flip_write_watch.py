#!/usr/bin/env python3
"""Page on a repeated infrastructure failure at a flip into shadow (#2427).

Runs daily (``sibyl-flip-write-watch.timer``, 05:00 America/New_York, after Monday's
weather round). For each domain, :func:`sibyl.monitoring.flip_write_watch.flip_streaks`
counts the failed flip ROUNDS since the last successful flip (``REGISTRY_WRITE_FAILED`` /
``PREREGISTRATION_FAILED``, read from the verdict archive's ``write_failure`` evidence).

THE INCIDENT STORE IS THE TRUTH (round 3). Each run reads, per domain, the LATEST
``flip_write_failed`` incident in any state (``IncidentStore.latest_incidents``): whether
it is ACTIVE (open, investigating or draft_pending_review), whether its close is
scheduled, and the failure ``verdict_id`` it was last paged for
(``payload.details.failure_verdict_id``, refreshed by every re-fire). Nothing local is a
decision input: ``data/flip_write_watch.json`` is a write-only cache for the operator. So
a send that fails, or does not land in the store, changes nothing, and the next run
decides the same way again.

A run is TWO-PHASE and SERIALISED. It takes a transaction-scoped advisory lock (another
run holding it → exit 1, nothing sent); reads the store and the archive and decides EVERY
domain first (any error → exit 1, nothing sent); only then dispatches.

1. PAGE when a domain's streak is ``PAGE_AT`` (2) or more AND its latest incident was not
   already paged for the newest failure (no incident, an unreadable watermark, or the
   newest failure's ``verdict_id`` > the recorded one). ``flip_write_failed`` (critical)
   goes to the Slack pages channel (``SLACK_CHANNEL_PAGES``, with the operator mention)
   and to the incident ingress, driven directly. So a streak standing with no new attempt
   is not re-sent, an operator's close with no new failure is not re-opened, and a new
   failure pages again (a bump, or a new incident after a close). One fixed message per
   domain, the codes in the details: one incident per domain.
2. A streak of 1 is logged, not paged.
3. RECOVER when the latest incident is ACTIVE with its close not yet scheduled, its
   watermark is readable (an unreadable one REFUSES the recovery, with a WARNING), AND the
   full clear holds NOW: the streak is 0 AND the last PASS's ``verdict_id`` > the recorded
   failure. ``flip_write_recovered`` (info) schedules the close; it is re-sent every run
   until the store shows the close scheduled (or the row closed). A recovery is never sent
   while the clear is false. The incident's LIFECYCLE after that: a scheduled close
   proceeds (the store's hysteresis sweep closes it) unless a page-worthy streak returns,
   whose page re-fires the incident and cancels the scheduled close; a single failure after
   a clear is a streak of 1, below the threshold, and the close proceeds.
4. An ACTIVE incident's paged failure bounds ITS domain's archive scan from below, however
   old: a window expiry never closes anything, and one domain's aged incident never pulls
   another domain's aged rows in. An active incident with an UNREADABLE watermark reads its
   domain's whole history (and WARNs every run, naming it): a broken truth for that domain.
5. Malformed ``write_failure`` evidence is counted and WARNED about.

The cost of a run: the store read, one archive SELECT (the window, plus each active
incident's domain back to its paged failure), the malformed-evidence count, and one store
re-read after any dispatch.

Exit codes (``monitoring/exit_contract.py``): 0 no streak pages, ``DETECTED_EXIT_CODE``
(42) a streak pages now (whether or not anything was sent this run: the finding stands),
1 the watch broke. Before dispatch (another run holds the lock, the archive or the
incident store unreadable, incidents disabled, the detector raised) nothing is sent. After
dispatch (the store's re-read failed, or the lock's transaction failed at its end) sends
may have happened, and the log says so. The unit declares ``SuccessExitStatus=0 42`` and
``OnFailure=sibyl-alert@%N.service``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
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

#: The run lock (``pg_try_advisory_xact_lock(hashtext(RUN_LOCK_KEY))``): one run at a time.
RUN_LOCK_KEY = "sibyl.flip_write_watch"


@dataclass(frozen=True)
class Delivery:
    """What one send reached: Slack, and the incident ingress (recorded in the cache; the
    store, re-read after dispatch, is what decides whether a send landed)."""

    slack: bool
    incident: bool


@dataclass
class _Progress:
    """Set before the first send: from then on, no failure may say that nothing was sent."""

    dispatched: bool = False


#: ``(event_type, message, details, severity) -> Delivery`` (a plain bool counts as both).
Notify = Callable[[str, str, dict[str, Any], str], Any]


def _no_hook(*_: Any, **__: Any) -> None:
    """The webhook stack's incident hook, disabled: the watch drives the ingress itself."""


def _webhook_notify(
    event_type: str, message: str, details: dict[str, Any], severity: str
) -> Delivery:
    """Slack through the webhook stack, and the incident side through the ingress
    DIRECTLY (``notify_sync`` skips its hook when no Slack channel applies, and swallows
    the hook's errors). Each side reported as it is; an ingress error raises."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import extract_entity
    from sibyl.monitoring.webhooks import WebhookNotifier

    slack = bool(
        WebhookNotifier.from_env(incident_hook=_no_hook).notify_sync(
            event_type, message, details, severity=severity
        )
    )
    ingress = incident_hook.get_ingress()
    if ingress is None:
        logger.warning("flip-write watch: the incident ingress is unreachable")
        return Delivery(slack=slack, incident=False)
    ingress.handle(
        event_type=event_type,
        message=message,
        severity=severity,
        domain=details.get("domain"),
        entity=extract_entity(details),
        details=details,
    )
    return Delivery(slack=slack, incident=True)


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
          severity: str) -> Delivery:  # fmt: skip
    """What the send reached. Never raises: the store decides again next run."""
    try:
        result = notify(event_type, message, details, severity)
    except Exception:  # noqa: BLE001 — alerting is best-effort, the finding is not
        logger.warning("flip-write watch: %s dispatch failed", event_type, exc_info=True)
        return Delivery(slack=False, incident=False)
    if isinstance(result, Delivery):
        return result
    return Delivery(slack=bool(result), incident=bool(result))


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
    """The failure ``verdict_id`` the incident was last paged for (an int, or a string of
    digits), or None when it is absent or unreadable."""
    if not incident:
        return None
    details = (incident.get("payload") or {}).get("details") or {}
    value = details.get("failure_verdict_id")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


@dataclass
class _Decision:
    """One domain's cache entry, whether a streak pages now, and the send it calls for."""

    state: dict[str, Any]
    pages: bool
    send: tuple[str, str, dict[str, Any], str] | None = None
    #: the newest failure a page is for (to verify it landed)
    newest: int | None = None
    notes: list[str] = field(default_factory=list)


def _decide(domain: str, streak: Streak | None, incident: dict[str, Any] | None) -> _Decision:
    """PHASE 1, pure: what this domain calls for. Nothing is sent here."""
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
        # Fail OPEN: no incident, or an unreadable watermark, pages.
        if incident is None or recorded is None or (newest is not None and newest > recorded):
            codes = sorted({str(f.get("pgcode") or f.get("exc_type")) for f in state["failures"]})
            send = (
                EVENT_FAILED, _failed_message(domain),
                {"domain": domain, "streak": streak.count, "codes": codes,
                 "failure_verdict_id": newest, "failures": state["failures"]},
                "critical",
            )  # fmt: skip
            return _Decision(state, True, send, newest=newest)
        state["page"] = "standing"
        return _Decision(state, True)

    if streak is not None and streak.count == 1:
        logger.warning(
            "flip-write watch: %s has 1 failed flip round (pages at %d)", domain, PAGE_AT
        )
    active_unscheduled = (
        incident is not None and bool(incident.get("active")) and not incident.get("closing")
    )
    if not active_unscheduled:
        return _Decision(state, False)
    if recorded is None:
        # Fail CLOSED: a recovery needs to know WHICH failure it clears.
        logger.warning(
            "flip-write watch: %s's active incident %s has no readable failure watermark; "
            "its recovery is REFUSED until a page records one, and its whole history is "
            "read (nothing ages out)",
            domain,
            incident.get("id") if incident else None,
        )
        state["open_incident"] = "watermark unreadable: recovery refused"
        return _Decision(state, False)
    # `>` and `>=` agree below: a PASS and a failure are different verdict rows, so their
    # ids never tie.
    clear = (
        streak is not None
        and streak.count == 0
        and streak.last_success_id is not None
        and streak.last_success_id > recorded
    )
    if clear and streak is not None:
        send = (
            EVENT_RECOVERED, _recovered_message(domain),
            {"domain": domain, "last_success_at": streak.last_success_at,
             "last_success_verdict_id": streak.last_success_id,
             "cleared_failure_verdict_id": recorded},
            "info",
        )  # fmt: skip
        return _Decision(state, False, send)
    state["open_incident"] = "waits for a full clear"
    return _Decision(state, False)


def _positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {value}")
    return value


def _verify(store: Any, decisions: dict[str, _Decision], sent: dict[str, Delivery]) -> None:
    """After dispatch: WARN when a send is not visible in the store (nothing advanced; the
    next run decides the same way again), and ONCE per domain when a page landed in the
    store but Slack did not take it. Raises when the store cannot be re-read."""
    after = {r["domain"]: r for r in store.latest_incidents(EVENT_FAILED)}
    for domain, delivery in sorted(sent.items()):
        event = decisions[domain].send[0]  # type: ignore[index]
        incident = after.get(domain)
        if event == EVENT_FAILED:
            landed = (
                incident is not None
                and bool(incident.get("active"))
                and _recorded(incident) == decisions[domain].newest
            )
            if landed and not delivery.slack:
                logger.warning(
                    "flip-write watch: %s's page is in the incident store, but Slack did not "
                    "take it",
                    domain,
                )
        else:
            landed = incident is None or not incident.get("active") or bool(incident.get("closing"))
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

    progress = _Progress()
    try:
        with ExitStack() as held:
            try:
                db = _db
                if db is None:
                    from sibyl.db import get_db

                    db = get_db()
                lock_conn = held.enter_context(db.transaction())
                with lock_conn.cursor() as cur:
                    cur.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", (RUN_LOCK_KEY,))
                    row = cur.fetchone()
            except Exception as exc:  # noqa: BLE001 — no lock, no run
                return broke("the run lock could not be taken", exc)
            if not (row and row[0]):
                return broke("another flip-write watch run holds the run lock")
            # The lock is held until this transaction ends, i.e. for the whole run.
            return _run(args, db, _notify or _webhook_notify, payload, artifact, broke, progress)
    except Exception as exc:  # noqa: BLE001 — e.g. the lock's COMMIT, its connection gone
        if not progress.dispatched:
            return broke("the run failed", exc)
        logger.error(
            "flip-write watch: the run failed after dispatch; sends MAY have happened",
            exc_info=True,
        )
        payload["error"] = (
            f"the run failed after dispatch ({type(exc).__name__}: {exc}); sends may have happened"
        )
        _write_cache(artifact, payload)
        return 1


def _run(args: Any, db: Any, notify: Notify, payload: dict[str, Any], artifact: Path,
         broke: Callable[..., int], progress: _Progress) -> int:  # fmt: skip
    # ── PHASE 1: read and decide EVERY domain; any error → exit 1, nothing sent ──────
    try:
        store = _incident_store()
        latest = {r["domain"]: r for r in store.latest_incidents(EVENT_FAILED)}
    except Exception as exc:  # noqa: BLE001 — without the truth, nothing is decided
        return broke("the incident store could not be read", exc)
    # Each ACTIVE incident's domain reaches back to its paged failure. An active incident
    # whose watermark is unreadable is a broken truth for THAT domain: it reaches back
    # without bound (verdict_id >= 0), so nothing of it ages out while a human looks.
    reach = {
        d: (r if (r := _recorded(i)) is not None else 0)
        for d, i in latest.items()
        if i.get("active")
    }
    try:
        rows = read_attempts(db, args.lookback_days, reach)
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
    try:
        streaks = flip_streaks(rows)
        active = {d for d, i in latest.items() if i.get("active")}
        decisions = {
            domain: _decide(domain, streaks.get(domain), latest.get(domain))
            for domain in sorted(set(streaks) | active)
        }
    except Exception as exc:  # noqa: BLE001 — nothing is sent on a half-decided run
        return broke("the detector raised", exc)

    # ── PHASE 2: dispatch ──────────────────────────────────────────────────────────
    sent: dict[str, Delivery] = {}
    for domain, decision in decisions.items():
        if decision.send is None:
            continue
        progress.dispatched = True
        delivery = _send(notify, *decision.send)
        sent[domain] = delivery
        key = "page_sent" if decision.send[0] == EVENT_FAILED else "recovery_sent"
        decision.state[key] = {"slack": delivery.slack, "incident": delivery.incident}
    payload["domains"] = {d: dec.state for d, dec in decisions.items()}
    if sent:
        try:
            _verify(store, decisions, sent)
        except Exception as exc:  # noqa: BLE001 — sends may already have gone out
            logger.error(
                "flip-write watch: the incident store could not be re-read after dispatch; "
                "sends MAY have happened (%s)",
                ", ".join(f"{d}: {decisions[d].send[0]}" for d in sorted(sent)),  # type: ignore[index]
                exc_info=True,
            )
            payload["error"] = (
                f"the store re-read after dispatch failed ({type(exc).__name__}: {exc}); "
                "sends may have happened"
            )
            _write_cache(artifact, payload)
            return 1
    _write_cache(artifact, payload)
    print(json.dumps(payload, indent=2, default=str))
    pages = any(dec.pages for dec in decisions.values())
    return DETECTED_EXIT_CODE if pages else 0


def _write_cache(path: Path, payload: dict[str, Any]) -> None:
    try:
        _write_artifact(path, payload)
    except OSError:
        logger.error("flip-write watch: the artifact could not be written", exc_info=True)


if __name__ == "__main__":
    sys.exit(main())
