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
- **0**: clean. Every finding is OK or NOTE.
- **42**: detected. A WARN or CRITICAL finding, and the page was delivered.
- **1**: broken. The probe crashed, was skipped or is unknown, or the page was not
  delivered (the notifier returned False or raised).

WHAT PAGES. Every WARN or CRITICAL finding, one page per run naming each finding with
its severity (critical if any finding is CRITICAL, else warning). A probe that could not
run (a crash or a skip) also pages, at warning, naming why. It still exits 1, because a
check that silently stops happening is the digest's failure again. A crash after a
finding pages the finding (critical if it was CRITICAL) and exits 1.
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


def _page(result: ProbeResult) -> tuple[str, str, dict[str, Any]] | None:
    """``(severity, message, details)`` for the page this result needs, or None."""
    alarming = [f for f in result.findings if f.severity >= Severity.WARN]
    broken = result.error or (f"skipped: {result.skipped}" if result.skipped else None)
    if not alarming and not broken:
        return None
    critical = any(f.severity >= Severity.CRITICAL for f in alarming)
    lines = [f"doctor probe {result.probe!r}:"]
    lines += [f"[{f.severity.label}] {f.headline}" for f in alarming]
    if broken:
        lines.append(f"[BROKEN] the probe could not run to completion: {broken}")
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
    try:
        return bool(_notifier().notify_sync(EVENT_TYPE, message, details, severity=severity))
    except Exception:  # noqa: BLE001 - an undelivered page is reported as BROKEN, not raised
        logger.exception("doctor-probe-alert: the page could not be delivered")
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--probe", required=True, help="the doctor probe to run (sibyl doctor list)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    try:
        probe = _probe_for(args.probe)
    except KeyError as exc:
        logger.error("doctor-probe-alert: %s", exc)
        return BROKEN_EXIT_CODE
    result = _run(probe)
    for f in result.findings:
        print(f"{f.severity.label:8s} {result.probe}: {f.headline}  measured={f.measured}")
    if result.error:
        print(f"ERROR    {result.probe}: {result.error}")
    if result.skipped:
        print(f"SKIPPED  {result.probe}: {result.skipped}")

    page = _page(result)
    delivered = _deliver(*page) if page is not None else True
    if result.error or result.skipped:
        return BROKEN_EXIT_CODE
    if page is None:
        return CLEAN_EXIT_CODE
    if not delivered:
        return BROKEN_EXIT_CODE
    return DETECTED_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
