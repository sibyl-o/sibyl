#!/usr/bin/env python3
"""Page before a weather round that would score an event in two rounds (#2436).

Runs the ``weather_straddle`` doctor probe (``sibyl.doctor.probes.weather_straddle``),
prints every finding, and pages through ``WebhookNotifier``:

* CRITICAL (avoidable: the round would score an event on part of its legs, and the rest
  are still open): severity ``critical``, led by the hours left before the round's
  earliest as_of, so a Sunday-night page says how long the operator has;
* WARN (locked or lost: two rounds hold the event; or inferred, while the state file
  cannot be read): severity ``warning``;
* NOTE (pending: the round would exclude the event now): printed, never paged.

Each of the three weekly runs (Sun 20:00, Mon 01:30, Mon 04:00) pages what it finds, so
an unresolved event is paged again by design: the Monday runs are the last word before,
and the first after, the round.

Exit codes, the house contract (``monitoring.exit_contract``): 0 clean, 42 detected and
every page delivered (or ``--no-alert``), 1 broken. Broken includes a probe that SKIPS
(this runs on gmk, where the ledger and the round's timer live, so "could not read" is
never an all-clear) and a page that was not delivered (the notifier answered False or
raised): a detection nobody was told about must fail the unit, not bless it.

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

#: The measured list each finding kind names its events under.
_EVENT_LISTS = ("avoidable_events", "locked_events", "lost_events", "inferred_split_events")


def _make_probe() -> Any:
    from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

    return WeatherStraddleProbe()


def _notifier() -> Any:
    from sibyl.monitoring.webhooks import WebhookNotifier

    return WebhookNotifier.from_env()


def _event_text(e: dict[str, Any]) -> str:
    open_legs = e.get("open_legs") or []
    return f"{e['event']} (open: {', '.join(open_legs)})" if open_legs else e["event"]


def _page_text(finding: Any) -> str:
    m = finding.measured
    if "avoidable_events" in m:
        events = "; ".join(_event_text(e) for e in m["avoidable_events"])
        more = m["events_avoidable"] - len(m["avoidable_events"])
        return (
            f"weather round in {m['hours_to_as_of']:.1f} h (earliest as_of "
            f"{m['as_of_earliest']}): {m['events_avoidable']} event(s) the round would score "
            f"on part of their legs; unless their open legs settle first, the next round "
            f"scores them again: {events}"
            + (f" and {more} more" if more > 0 else "")
            + f". {finding.remedy}"
        )
    parts = []
    for key, count, what in (
        ("locked_events", "events_locked", "already in a recorded round"),
        ("lost_events", "events_lost", "in the newest recorded round and an earlier one"),
        ("inferred_split_events", "events_inferred_split", "split across the last trigger"),
    ):
        if m.get(count):
            named = ", ".join(e["event"] for e in m[key])
            more = m[count] - len(m[key])
            parts.append(f"{m[count]} {what}: {named}" + (f" and {more} more" if more > 0 else ""))
    return (
        "weather round: events held by two rounds; F1 skips the older round if both pass. "
        + "; ".join(parts)
        + f" (basis: {m['rounds_basis']}). {finding.remedy}"
    )


def _page(finding: Any, severity: str) -> bool:
    """True only if the notifier says the page went out."""
    try:
        sent = _notifier().notify_sync(
            "system",
            _page_text(finding),
            {"probe": finding.probe, "headline": finding.headline, **finding.measured},
            severity=severity,
        )
    except Exception:  # noqa: BLE001 - reported below as an undelivered page
        logger.error("weather straddle: page raised; NOT delivered", exc_info=True)
        return False
    if not sent:
        logger.error("weather straddle: the notifier did not deliver the %s page", severity)
    return bool(sent)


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
    undelivered = False
    for finding in result.findings:
        print(f"{finding.severity.label}: {finding.headline}")
        print(json.dumps(finding.measured, indent=2, default=str))
        if finding.inferred:
            print(f"  inferred: {finding.inferred}")
        if finding.remedy:
            print(f"  remedy: {finding.remedy}")
        if finding.severity >= Severity.WARN:
            detected = True
            if finding.severity >= Severity.CRITICAL:
                logger.error("%s", finding.headline)
            else:
                logger.warning("%s", finding.headline)
            if not args.no_alert:
                severity = "critical" if finding.severity >= Severity.CRITICAL else "warning"
                undelivered |= not _page(finding, severity)
    if undelivered:
        return BROKEN_EXIT_CODE
    return DETECTED_EXIT_CODE if detected else 0


if __name__ == "__main__":
    sys.exit(main())
