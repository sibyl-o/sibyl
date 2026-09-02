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
from sibyl.monitoring.webhooks import EVENT_DOCTOR_FINDING, EVENT_DOCTOR_FINDING_RECOVERED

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


#: Most events one run may raise. A probe bug that emits one finding per market
#: row would otherwise fire hundreds of webhooks and mint hundreds of signatures —
#: the 2026-07 flood at several times the scale. The store has no fuse of its own
#: (that is why `risk_breach` had to be denylisted), so the producer carries one.
_MAX_EVENTS_PER_RUN = 10


def _identity(probe_name: str) -> str:
    """The STABLE half of the event — this becomes the incident signature.

    `incident_ingress` passes the message straight into
    `compute_signature(event_type, domain, entity, message)`, so anything that
    varies between runs mints a NEW issue while the old one is still open. The
    headline is exactly that: it carries a count ("1 domain(s) fresh only on
    SHADOW rows: crypto"), so a second domain joining would open a second issue
    describing a state that no longer exists, and the first would later TTL-close
    looking resolved.

    Identity is therefore (probe, severity) — one standing issue per probe per
    grade, whose body carries the current parameters. A second domain joining is
    an UPDATE to that finding, not a new incident. Severity is part of identity on
    purpose: the doctor ranks ERROR above CRITICAL (a broken instrument means the
    fire cannot be ruled out), and collapsing them would hide the rank that
    matters most in the only field triage sorts by.
    """
    return f"doctor {probe_name}: finding"


def _queue_findings(results: list[dict]) -> int:
    """Put actionable findings where the operator actually looks.

    Returns the number of actionable findings that could NOT be delivered — the
    caller turns that into a red unit. The digest already renders everything, and
    that is not the same as anyone reading it: this script's own docstring records
    nfl going dark for seven weeks while the detector said so, and the digest
    inherited the same gap one level up. Verified on the live host 2026-09-01:
    "CRITICAL — 4 probe(s) reported" alongside `Result=success`, every day since
    2026-07-15.

    The exit contract for DETECTION is deliberately unchanged — a unit that
    reddens whenever it does its job gets muted. Failing to DELIVER is a different
    fact, and it is the one that must be loud: a swallowed webhook error would
    leave this externally indistinguishable from "no findings", reporting its own
    failure into the channel it exists to bypass.

    An all-clear probe emits a recovery event so the paired incident closes on
    EVIDENCE. Without it the type would rely on TTL close, and silence from
    "fixed" is indistinguishable from silence from "the pipe broke" — which is
    precisely the doctrine `incident_store` cites for recovery-paired types.
    """
    by_probe: dict[str, list[dict]] = {}
    for probe in results:
        name = str(probe.get("probe") or "?")
        by_probe.setdefault(name, [])
        for finding in probe.get("findings") or []:
            if str(finding.get("severity", "")).upper() in _QUEUEABLE:
                by_probe[name].append(finding)

    actionable = [(n, f) for n, fs in by_probe.items() for f in fs]
    clean = sorted(n for n, fs in by_probe.items() if not fs)
    if not actionable and not clean:
        return 0

    try:
        notifier = _notifier()
    except Exception:  # noqa: BLE001 — SAFETY: reporting must never break the digest
        logging.warning("doctor digest: notifier unavailable", exc_info=True)
        return len(actionable)

    if not getattr(getattr(notifier, "config", None), "enabled", False):
        # NOT counted undelivered. `SIBYL_WEBHOOK_URLS` is unset on gmk today, so
        # counting this as a delivery failure would redden the unit on the very
        # first run — and the digest has reported CRITICAL every day since
        # 2026-07-15. A unit that is red every day gets muted, which is the exact
        # outcome this change exists to prevent; it would arrive at that outcome
        # through the exit code instead of through issue volume.
        #
        # Not-configured is a deployment fact. A failed POST is a delivery
        # failure. Only the second may redden the unit.
        logging.warning(
            "incident delivery disabled (SIBYL_WEBHOOK_URLS unset) — %d actionable "
            "doctor finding(s) printed only: %s",
            len(actionable),
            [f"{p}: {f.get('headline')}" for p, f in actionable],
        )
        return 0

    # Collapse to ONE event per probe BEFORE the cap. The signature is
    # `_identity(probe)`, so N findings from one probe were always going to
    # coalesce into a single incident — counting them as N events measured the
    # wrong thing entirely. A probe bug emitting 50 findings is ONE issue, not
    # 50, and must not exhaust a cap sized for distinct incidents.
    #
    # Worst severity wins the event; every headline rides in the body, so
    # nothing is hidden by the collapse.
    _rank = {"ERROR": 2, "CRITICAL": 1}
    per_probe: dict[str, list[dict]] = {}
    for probe_name, finding in actionable:
        per_probe.setdefault(probe_name, []).append(finding)
    events = sorted(per_probe.items())

    # The cap now bounds DISTINCT probes, which is the thing that mints issues.
    # Overflow is a deliberate suppression, NOT a delivery failure: reddening the
    # unit for it would make a noisy probe permanently red, and a permanently red
    # unit gets muted — the outcome this change exists to prevent.
    suppressed = events[_MAX_EVENTS_PER_RUN:]
    if suppressed:
        logging.error(
            "doctor digest: %d probe(s) exceed the per-run cap of %d — raising the "
            "first %d and NAMING the rest rather than dropping them silently: %s",
            len(events),
            _MAX_EVENTS_PER_RUN,
            _MAX_EVENTS_PER_RUN,
            [n for n, _ in suppressed],
        )

    undelivered = 0
    for probe_name, findings in events[:_MAX_EVENTS_PER_RUN]:
        severity = max(
            (str(f.get("severity", "")).upper() for f in findings),
            key=lambda s: _rank.get(s, 0),
        )
        try:
            notifier.notify_sync(
                EVENT_DOCTOR_FINDING,
                _identity(probe_name),
                details={
                    # `entity` scopes the signature; everything below it is
                    # mutable evidence rendered into the issue body. Severity is
                    # deliberately NOT in the identity: a probe oscillating
                    # CRITICAL<->ERROR would otherwise mint a sibling issue on
                    # every flip while the first stayed open, describing a state
                    # that no longer exists.
                    "entity": probe_name,
                    "probe": probe_name,
                    "doctor_severity": severity,
                    "finding_count": len(findings),
                    "headline": " | ".join(str(f.get("headline") or "") for f in findings),
                    "inferred": " | ".join(str(f.get("inferred") or "") for f in findings),
                    "remedy": " | ".join(str(f.get("remedy") or "") for f in findings),
                },
                severity="critical",
            )
        except Exception:  # noqa: BLE001 — SAFETY: one bad probe must not stop the rest
            undelivered += 1
            logging.warning(
                "doctor digest: could not queue finding from %s", probe_name, exc_info=True
            )

    # FULL-CLEAR semantics, and the distinction is load-bearing. The ingress
    # recovery branch schedules a close on EVERY active row of the paired fault,
    # so a recovery event may only mean "this fault type is entirely clear" — a
    # per-probe all-clear would close the still-open ledger incident the moment
    # the units probe came back green. `test_recovery_pairs_are_full_clear_
    # semantics` pins that invariant and caught exactly this.
    #
    # The cost is that one persistent finding holds every doctor incident open.
    # That is the safe direction: an issue lingering is visible and closable by
    # hand, whereas a close that outran the fix is the false all-clear this whole
    # exercise exists to eliminate.
    if not actionable and clean:
        try:
            notifier.notify_sync(
                EVENT_DOCTOR_FINDING_RECOVERED,
                "doctor: all probes clear",
                details={"probes": clean},
                severity="info",
            )
        except Exception:  # noqa: BLE001 — SAFETY: best-effort, never fatal
            logging.warning("doctor digest: could not send all-clear", exc_info=True)
    return undelivered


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
    undelivered = _queue_findings(results)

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
    if undelivered:
        # DETECTION is not failure — that doctrine is unchanged, and it is why
        # CRITICAL still maps to 42. Failing to DELIVER is a different fact: an
        # actionable finding that never reached the incident queue leaves this run
        # externally indistinguishable from "nothing found", reporting its own
        # failure into the journald nobody reads. That is the silence this script
        # exists to break, so it is the one thing that reddens the unit.
        print(
            f"ERROR — {undelivered} actionable finding(s) could not be delivered "
            "to the incident queue",
            file=sys.stderr,
        )
        return BROKEN_EXIT_CODE

    return {
        "OK": 0,
        "NOTE": 0,
        "WARN": DETECTED_EXIT_CODE,
        "CRITICAL": DETECTED_EXIT_CODE,
        "ERROR": BROKEN_EXIT_CODE,
    }[worst]


if __name__ == "__main__":
    raise SystemExit(main())
