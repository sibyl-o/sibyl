#!/usr/bin/env python3
"""Page before a weather round that will score an event twice (#2436).

Runs the ``weather_straddle`` doctor probe (``sibyl.doctor.probes.weather_straddle``),
prints every finding, and pages through ``WebhookNotifier``:

* CRITICAL (an event partially settled before the round): severity ``critical``, the
  hours left before the round's as_of first, so a Sunday-night page says how long the
  operator has;
* WARN (an event already split across the last round): severity ``warning``.

Exit codes, the house contract (``sibyl-price-cache-seam-audit.service``): 0 clean,
42 detected (the page has gone; the unit blesses it), 1 broken. A probe that SKIPS is
broken here: this runs on gmk, where the ledger and the round's timer live, so "could
not read" is never an all-clear.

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


def _page_text(finding: Any) -> str:
    m = finding.measured
    if "partial_events" in m:
        events = "; ".join(
            f"{e['event']} (open: {', '.join(e['unsettled_legs'])})" for e in m["partial_events"]
        )
        return (
            f"weather round in {m['hours_to_as_of']:.1f} h (as_of {m['as_of_earliest']}): "
            f"{m['events_partial']} event(s) partially settled will be scored in two rounds "
            f"unless their open legs settle first: {events}. {finding.remedy}"
        )
    events = ", ".join(e["event"] for e in m.get("split_events", []))
    return (
        f"weather round: {m['events_split']} event(s) settled across the last round's as_of "
        f"({m['last_as_of']}), so F1 skips a round: {events}. {finding.remedy}"
    )


def _page(finding: Any, severity: str) -> None:
    try:
        _notifier().notify_sync(
            "system",
            _page_text(finding),
            {"probe": finding.probe, "headline": finding.headline, **finding.measured},
            severity=severity,
        )
    except Exception:  # noqa: BLE001 - the finding stands; the page is best-effort
        logger.error("weather straddle: page not sent", exc_info=True)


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
                _page(finding, "critical" if finding.severity >= Severity.CRITICAL else "warning")
    return DETECTED_EXIT_CODE if detected else 0


if __name__ == "__main__":
    sys.exit(main())
