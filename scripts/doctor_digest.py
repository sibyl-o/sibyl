#!/usr/bin/env python3
"""Daily doctor digest — run the probes, render them where a human will look.

Built because nfl stopped producing predictions on 2026-07-08 and nobody noticed
for seven weeks. The detector already existed and already said so: LedgerProbe
reports "3 of 7 domains have 0 settled rows". It had never been scheduled and
nothing rendered it. The gap was consumption, not detection.

EXIT CODES — the HOUSE CONTRACT, not the doctor CLI's own.

``monitoring/exit_contract.py``: 0 = ran clean, 42 = ran to completion AND
DETECTED something, 1 = the script itself broke. The doctor CLI uses its own
scale (WARN=1, CRITICAL=2, ERROR=3), which collides: its WARN exits 1, the very
status the house contract reserves for "this tool is broken".

A first draft of this script kept the CLI's scale and had the unit bless exit 1.
``test_alert_script_exit_codes.py`` refused it — correctly. Blessing 1 makes a
crashed script indistinguishable from a successful detection, which is the exact
confusion the contract exists to prevent, and it is the confusion this digest
was built to break.

So the mapping is:

    OK / NOTE          -> 0    nothing found
    WARN / CRITICAL    -> 42   ran fine, FOUND something (the unit blesses this)
    ERROR              -> 1    a probe could not run; the instrument is broken

CRITICAL maps to 42, not to a failure, deliberately: detection is not failure.
A unit that goes red every time it does its job gets muted, and a muted digest
is the silence this exists to break. The severity travels in the REPORT; the
exit code only says whether the tool worked.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from sibyl.doctor.digest import render_digest, worst_severity
from sibyl.monitoring.exit_contract import BROKEN_EXIT_CODE, DETECTED_EXIT_CODE
from sibyl.monitoring.webhooks import EVENT_DOCTOR_FINDING

#: every probe expected to report. A probe absent from a run is NAMED in the
#: digest rather than omitted — an unrun check and a passing check must never
#: render the same way.
EXPECTED_PROBES = ("units", "capacity", "ledger", "parity")

ARTIFACT_DIR = Path("data/doctor")

#: Findings at or above this rank are queued as incidents. WARN and NOTE stay in
#: the printed report on purpose: the incident channel is only useful while it is
#: clearable, and filling it with routine output recreates the muting this exists
#: to break (the 2026-07 incident-tracker flood is the precedent). It also matches
#: the doctor CLI's own default, which fails only on CRITICAL/ERROR.
_QUEUEABLE = frozenset({"CRITICAL", "ERROR"})


def _notifier():
    """Seam so tests can drive the queueing without a live notifier."""
    from sibyl.monitoring.webhooks import WebhookNotifier

    return WebhookNotifier.from_env()


def _queue_findings(results: list[dict]) -> None:
    """Put actionable findings where the operator actually looks.

    The digest already renders everything, and that is not the same as anyone
    reading it. This script's own docstring records the lesson — nfl went dark for
    seven weeks while the detector said so — and the digest inherited the same gap
    one level up: it exits 42 by design, so the unit stays green and journald is
    the only surface. Verified on the live host 2026-09-01: "CRITICAL — 4 probe(s)
    reported" alongside `Result=success`, every day since 2026-07-15.

    So findings are routed into the incident store, which mints GitHub issues —
    the surface this operator demonstrably reads and acts on. The exit contract is
    deliberately NOT changed: a unit that reddens whenever it does its job gets
    muted, and that reasoning still holds.

    The payload is built only from the probe name, the finding's headline and its
    severity — deliberately nothing that varies run to run. The incident store
    coalesces on a signature derived from it, so a finding that persists updates
    ONE issue instead of minting one per day. A timestamp or a row count in here
    would defeat that and rebuild the flood.

    Fail-soft throughout: a digest that crashes while trying to report is worse
    than one that only prints.
    """
    actionable = [
        (str(probe.get("probe") or "?"), finding)
        for probe in results
        for finding in (probe.get("findings") or [])
        if str(finding.get("severity")) in _QUEUEABLE
    ]
    if not actionable:
        return

    try:
        notifier = _notifier()
    except Exception:  # noqa: BLE001 — SAFETY: reporting must never break the digest
        logging.warning("doctor digest: notifier unavailable", exc_info=True)
        return

    if not getattr(getattr(notifier, "config", None), "enabled", False):
        # Say it loudly. A digest that "queued" into a disabled notifier is the
        # exact silence it exists to break — the paper watchdog learned this too.
        logging.error(
            "SIBYL_WEBHOOK_URLS not configured — %d actionable doctor finding(s) "
            "but no incident can be raised: %s",
            len(actionable),
            [f"{p}: {f.get('headline')}" for p, f in actionable],
        )
        return

    for probe_name, finding in actionable:
        try:
            notifier.notify_sync(
                EVENT_DOCTOR_FINDING,
                f"doctor {probe_name}: {finding.get('headline')}",
                details={
                    "probe": probe_name,
                    "severity": str(finding.get("severity")),
                    "headline": str(finding.get("headline")),
                    "inferred": str(finding.get("inferred") or ""),
                    "remedy": str(finding.get("remedy") or ""),
                },
                severity="critical",
            )
        except Exception:  # noqa: BLE001 — SAFETY: one bad finding must not stop the rest
            logging.warning(
                "doctor digest: could not queue finding from %s", probe_name, exc_info=True
            )


def main() -> int:
    # invoke the CLI app in-process-adjacent rather than by console-script name:
    # the script must work when run by absolute path from a systemd unit, where
    # the venv's bin/ is not necessarily on PATH.
    proc = subprocess.run(
        [sys.executable, "-c", "from sibyl.cli import app; app()", "doctor", "run", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        results = json.loads(proc.stdout)
    except json.JSONDecodeError:
        # The probes could not even be read. That is an ERROR, not a pass: an
        # unreadable instrument cannot rule anything out.
        print("ERROR — doctor produced no parseable JSON", file=sys.stderr)
        print(proc.stdout[-2000:], file=sys.stderr)
        print(proc.stderr[-2000:], file=sys.stderr)
        return BROKEN_EXIT_CODE

    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = render_digest(results, expected_probes=EXPECTED_PROBES, header=f"  as of {stamp}")
    print(digest)

    # Render AND route: printing is necessary, not sufficient.
    _queue_findings(results)

    try:
        ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
        (ARTIFACT_DIR / "latest.json").write_text(json.dumps(results, indent=1))
        (ARTIFACT_DIR / "latest.txt").write_text(digest + "\n")
    except OSError as exc:  # artifact is a convenience; the digest already printed
        print(f"(could not write artifact: {exc})", file=sys.stderr)

    worst = worst_severity(
        [str(p.get("severity")) for p in results]
        + (
            ["ERROR"]
            if any(n not in {str(p.get("probe")) for p in results} for n in EXPECTED_PROBES)
            else []
        )
    )
    return {
        "OK": 0,
        "NOTE": 0,
        "WARN": DETECTED_EXIT_CODE,
        "CRITICAL": DETECTED_EXIT_CODE,
        "ERROR": BROKEN_EXIT_CODE,
    }[worst]


if __name__ == "__main__":
    raise SystemExit(main())
