#!/usr/bin/env python3
"""Page before a weather round that would score an event in two rounds (#2436).

Runs the ``weather_straddle`` doctor probe (``sibyl.doctor.probes.weather_straddle``),
prints every finding, and pages through ``WebhookNotifier``:

* CRITICAL (avoidable: the round would score an event on part of its legs, and the rest
  are still open): severity ``critical``, led by the hours left before the round's
  earliest as_of, so a Sunday-night page says how long the operator has;
* WARN (locked or lost: two rounds hold the event; inferred, while the state file cannot
  be read; or the round timer's last trigger is unknown, so the answer is the
  calendar's): severity ``warning``;
* ERROR (the recorded rounds cannot be read: the locked/lost half is blind): a
  ``warning`` page naming why, and exit 1 whatever else it found;
* NOTE (pending: the round would not score the event in this window; an earlier loss;
  a round timer with no next elapse): printed, never paged.

Each of the three weekly runs (Sun 20:00, Mon 01:30, Mon 04:00) pages what it finds, so
an unresolved event is paged again by design: the Monday runs are the last word before,
and the first after, the round.

Exit codes, the house contract (``monitoring.exit_contract``): 0 clean, 42 detected and
every page delivered (or ``--no-alert``), 1 broken. Broken includes a probe that SKIPS:
it could not read (this runs on gmk, where the ledger and the round's timer live, so
that is never an all-clear), or it refused by design (inside Monday's firing window,
while the round runs, when this week's round has not fired, or with the timer's last
trigger unknown outside the pre-round hours). It includes an ERROR finding. And a page
that was not delivered: the notifier has no destination, answered False, raised, or
answered True while its own send counter did not move (a failed Slack channel send with
no webhook URL reads True). A detection nobody was told about must fail the unit, not
bless it.

    .venv/bin/python scripts/weather_straddle_check.py [--no-alert]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from sibyl.monitoring.exit_contract import BROKEN_EXIT_CODE, DETECTED_EXIT_CODE

logger = logging.getLogger("weather_straddle_check")


def _make_probe() -> Any:
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

    return WeatherStraddleProbe()


def _notifier() -> Any:
    from sibyl.monitoring.webhooks import WebhookNotifier

    return WebhookNotifier.from_env()


def _has_destination(notifier: Any, severity: str) -> bool:
    """Whether the notifier can deliver a page of ``severity`` at all. notify_sync
    answers True, having sent nothing, when it is disabled or has no webhook URL and no
    Slack channel and token for the severity (its own short-circuit, mirrored here), so a
    page to nowhere would otherwise exit 42 as "delivered"."""
    import os

    config = getattr(notifier, "config", None)
    if config is None:
        return True  # a notifier that exposes no config answers for itself
    if not getattr(config, "enabled", True):
        logger.error(
            "weather straddle: notifications are disabled: the %s page is NOT sent", severity
        )
        return False
    if getattr(config, "urls", None):
        return True
    from sibyl.monitoring.webhooks import channel_for_severity

    if channel_for_severity(severity) and os.environ.get("SLACK_BOT_TOKEN", "").strip():
        return True
    logger.error(
        "weather straddle: no %s page destination (no webhook URL, and no Slack channel "
        "and token for the severity): NOT delivered",
        severity,
    )
    return False


def _named(events: list[dict[str, Any]], total: int) -> str:
    """The events a finding names, with their open legs, and how many it does not."""
    text = "; ".join(
        f"{e['event']} (open: {', '.join(e['open_legs'])})" if e.get("open_legs") else e["event"]
        for e in events
    )
    more = total - len(events)
    return text + (f" and {more} more" if more > 0 else "")


def _page(finding: Any, severity: str) -> tuple[str, dict[str, Any]]:
    """The page's message and details. The message carries no event names (counts, the
    hours left, the as_of, the basis: the incident signature is taken from it, and
    membership in it would split one episode into several incidents); the names are in
    the details, which the channel renders under it."""
    m = finding.measured
    details: dict[str, Any] = {"probe": finding.probe, "headline": finding.headline}
    kind = m.get("kind")
    if kind in ("clock", "state"):
        # No event names in either headline: the reason, the as_of and the basis.
        lead = "BROKEN, " if kind == "state" else ""
        message = f"weather straddle ({lead}{kind}): {finding.headline}. {finding.remedy}"
    elif "avoidable_events" in m:
        details["avoidable"] = _named(m["avoidable_events"], m["events_avoidable"])
        message = (
            f"weather round in {m['hours_to_as_of']:.1f} h (earliest as_of "
            f"{m['as_of_earliest']}): {m['events_avoidable']} event(s) the round would score "
            f"on part of their legs; unless their open legs settle first, a later round "
            f"scores them again. {finding.remedy}"
        )
    else:
        counts = []
        for key, count, what in (
            ("locked_events", "events_locked", "held by a recorded round"),
            ("lost_events", "events_lost", "in two recorded rounds of one challenger"),
            ("inferred_split_events", "events_inferred_split", "split across the last trigger"),
        ):
            if m.get(count):
                counts.append(f"{m[count]} {what}")
                details[key.removesuffix("_events")] = _named(m[key], m[count])
        message = (
            "weather round: events held by two rounds; F1 skips the older round if both "
            f"pass: {'; '.join(counts)} (basis: {m['rounds_basis']}). {finding.remedy}"
        )
    return message, {**details, **m}


def _send(finding: Any, severity: str) -> bool:
    """True only if a destination exists and the notifier says the page went out."""
    try:
        notifier = _notifier()
        if not _has_destination(notifier, severity):
            return False
        message, details = _page(finding, severity)
        before = _sent_count(notifier)
        sent = notifier.notify_sync("system", message, details, severity=severity)
        after = _sent_count(notifier)
    except Exception:  # noqa: BLE001 - reported below as an undelivered page
        logger.error("weather straddle: page raised; NOT delivered", exc_info=True)
        return False
    if sent and before is not None and after is not None and after <= before:
        # notify() answers True after a failed Slack channel send when no webhook URL is
        # configured (its legacy no-op success); only its own counter says a page went out.
        logger.error(
            "weather straddle: the notifier answered True but sent nothing: the %s page "
            "is NOT delivered",
            severity,
        )
        return False
    if not sent:
        logger.error("weather straddle: the notifier did not deliver the %s page", severity)
    return bool(sent)


def _sent_count(notifier: Any) -> int | None:
    """The notifier's own count of pages that reached a channel or webhook, or None when
    it exposes none (it then answers for itself)."""
    stats = getattr(notifier, "stats", None)
    value = stats.get("total_sent") if isinstance(stats, dict) else None
    return value if isinstance(value, int) else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-alert", action="store_true", help="report only; page nobody")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    from sibyl.doctor.probe import Severity, run_probes

    (result,) = run_probes([_make_probe()])
    if result.error or result.skipped:
        logger.error("weather straddle probe could not read: %s", result.error or result.skipped)
        return BROKEN_EXIT_CODE

    detected = False
    broken = False
    undelivered = False
    for finding in result.findings:
        print(f"{finding.severity.label}: {finding.headline}")
        print(json.dumps(finding.measured, indent=2, default=str))
        if finding.inferred:
            print(f"  inferred: {finding.inferred}")
        if finding.remedy:
            print(f"  remedy: {finding.remedy}")
        if finding.severity >= Severity.WARN:
            if finding.severity is Severity.ERROR:
                broken = True  # the instrument failed: never blessed, even when paged
            else:
                detected = True
            if finding.severity >= Severity.CRITICAL:
                logger.error("%s", finding.headline)
            else:
                logger.warning("%s", finding.headline)
            if not args.no_alert:
                severity = "critical" if finding.severity is Severity.CRITICAL else "warning"
                undelivered |= not _send(finding, severity)
    if undelivered or broken:
        return BROKEN_EXIT_CODE
    return DETECTED_EXIT_CODE if detected else 0


if __name__ == "__main__":
    sys.exit(main())
