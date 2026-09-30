#!/usr/bin/env python3
"""Run ONE doctor probe and page a human when it finds something (the generic doctor pager).

WHY THIS EXISTS. The daily doctor digest (``scripts/doctor_digest.py``) prints to the
journal and pages nobody. Its exit code is worst-of across every probe, so one broken
probe masks another's CRITICAL: on gmk the parity probe has errored every day since
2026-09-28 on a 5 s statement timeout. A probe whose finding must reach a human therefore
runs alone, on its own timer, under this pager. The first is the venue-rules check
(weather v4 R4, ADR-031): a venue that moves a series' settlement station or source is a
silent wrong-event fault that no code-vs-code gate can see.

GENERIC. No domain logic lives here; ``--probe`` names any registered doctor probe.

EXIT CONTRACT (``sibyl.monitoring.exit_contract``):
- **0**: clean. The probe reported, and every finding is OK or NOTE.
- **42**: detected. A WARN or CRITICAL finding, and the page was DELIVERED.
- **1**: broken. The probe crashed, was skipped, reported nothing, reported an ERROR
  finding, or is unknown; or the page was not delivered.

WHAT PAGES. Every WARN or CRITICAL finding, one page per run naming each finding with its
severity (critical if any finding is CRITICAL, else warning). A check that did not happen
(a crash, a skip, no findings at all, an ERROR finding, an unknown probe) also pages, at
warning, naming why, and exits 1: a check that silently stops happening is the digest's
failure again. A crash after a CRITICAL still pages critical, and still exits 1.

DELIVERED means the notifier SENT it. ``WebhookNotifier.notify_sync`` returns True when it is
disabled, has no destination, filters the event type out, schedules a fire-and-forget task,
or suppresses a repeat. So the pager reads the notifier's own counters: 42 only when
``stats["total_sent"]`` rose, or when ``total_deduped`` rose (a repeat of a page already
sent within the dedup window: delivered earlier).

``--no-alert`` runs the probe and prints it without paging (0 / 42 / 1 by the finding
alone), e.g. to measure a run.
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

from sibyl.doctor.probe import Probe, ProbeResult, Severity
from sibyl.monitoring.exit_contract import BROKEN_EXIT_CODE, DETECTED_EXIT_CODE

logger = logging.getLogger("doctor_probe_alert")

#: The webhook event type every page uses (registered in ``webhooks.ALL_EVENT_TYPES``).
EVENT_TYPE = "doctor_probe"
CLEAN_EXIT_CODE = 0


def _probe_for(name: str) -> Probe:
    """The registered probe named ``name`` (a seam: tests substitute a fake)."""
    from sibyl.doctor import get_probe

    return get_probe(name)


def _notifier() -> Any:
    """The house notifier (a seam: tests substitute a fake)."""
    from sibyl.monitoring.webhooks import WebhookNotifier

    return WebhookNotifier.from_env()


def _run(probe: Probe) -> ProbeResult:
    from sibyl.doctor.probe import run_probes

    (result,) = run_probes([probe])
    return result


def _broken(result: ProbeResult) -> list[str]:
    """Why this run is not a completed check, or [] if it is one."""
    why = []
    if result.error is not None:
        why.append(result.error)
    if result.skipped is not None:
        why.append(f"skipped: {result.skipped}")
    why += [
        f"an ERROR finding: {f.headline}" for f in result.findings if f.severity >= Severity.ERROR
    ]
    if not result.findings and not why:
        why.append("the probe reported nothing: the check did not happen")
    return why


def _page(result: ProbeResult) -> tuple[str, str, dict[str, Any]] | None:
    """``(severity, message, details)`` for the page this result needs, or None."""
    alarming = [f for f in result.findings if Severity.WARN <= f.severity <= Severity.CRITICAL]
    broken = _broken(result)
    if not alarming and not broken:
        return None
    critical = any(f.severity == Severity.CRITICAL for f in alarming)
    lines = [f"doctor probe {result.probe!r}:"]
    lines += [f"[{f.severity.label}] {f.headline}" for f in alarming]
    lines += [f"[BROKEN] the probe could not run to completion: {why}" for why in broken]
    details: dict[str, Any] = {
        "probe": result.probe,
        "findings": [
            {"severity": f.severity.label, "headline": f.headline, "measured": f.measured}
            for f in alarming
        ],
        "broken": broken,
    }
    return ("critical" if critical else "warning"), "\n".join(lines), details


def _deliver(severity: str, message: str, details: dict[str, Any]) -> bool:
    """True only if the notifier SENT the page (or sent it earlier and deduped this one)."""
    try:
        notifier = _notifier()
        before: dict[str, int] = dict(notifier.stats)
        notifier.notify_sync(EVENT_TYPE, message, details, severity=severity)
        after: dict[str, int] = dict(notifier.stats)
    except Exception:  # noqa: BLE001 - an undelivered page is reported as BROKEN, not raised
        logger.exception("doctor-probe-alert: the page could not be delivered")
        return False
    sent = after.get("total_sent", 0) > before.get("total_sent", 0)
    deduped = after.get("total_deduped", 0) > before.get("total_deduped", 0)
    if not (sent or deduped):
        logger.error(
            "doctor-probe-alert: the notifier sent nothing "
            "(disabled, no destination, or the event type is filtered)"
        )
    return sent or deduped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--probe", required=True, help="the doctor probe to run (sibyl doctor list)")
    ap.add_argument("--no-alert", action="store_true", help="print only; never page")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    try:
        probe = _probe_for(args.probe)
    except KeyError:
        message = f"doctor probe {args.probe!r} is not registered: the check did not happen"
        logger.error("doctor-probe-alert: %s", message)
        if not args.no_alert:
            _deliver("warning", message, {"probe": args.probe, "broken": [message]})
        return BROKEN_EXIT_CODE
    result = _run(probe)
    for f in result.findings:
        print(f"{f.severity.label:8s} {result.probe}: {f.headline}  measured={f.measured}")
    if result.error is not None:
        print(f"ERROR    {result.probe}: {result.error}")
    if result.skipped is not None:
        print(f"SKIPPED  {result.probe}: {result.skipped}")

    page = _page(result)
    if _broken(result):
        if page is not None and not args.no_alert:
            _deliver(*page)
        return BROKEN_EXIT_CODE
    if page is None:
        return CLEAN_EXIT_CODE
    if args.no_alert:
        return DETECTED_EXIT_CODE
    return DETECTED_EXIT_CODE if _deliver(*page) else BROKEN_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
