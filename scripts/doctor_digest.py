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
    """The STABLE half of a finding event — this becomes the incident signature.

    `incident_ingress` passes the message straight into
    `compute_signature(event_type, domain, entity, message)`, so anything that
    varies between runs mints a NEW issue while the old one is still open. The
    headline is exactly that: it carries a count ("1 domain(s) fresh only on
    SHADOW rows: crypto"), so a second domain joining would open a second issue
    describing a state that no longer exists, and the first would later TTL-close
    looking resolved.

    Identity is therefore the PROBE ALONE — one standing issue per probe, whose
    body carries the current parameters. A second domain joining is an UPDATE to
    that finding, not a new incident.

    Severity is deliberately NOT part of it. An earlier draft put it in to
    preserve the doctor's ERROR-above-CRITICAL rank, and that was reversed under
    panel review: a probe sitting on a threshold oscillates CRITICAL -> ERROR ->
    CRITICAL, and each flip would mint a sibling issue while the first stayed
    open describing a state that no longer exists — the 2026-07 flood by a
    slower road. The rank survives where it is actually read: in the body, at
    worst-severity (`doctor_severity`), pinned by
    `test_the_severity_still_travels_in_the_body`.
    """
    return f"doctor {probe_name}: finding"


def _broken_identity(probe_name: str) -> str:
    """Identity for a probe that did not RUN — separate from what it reports.

    `run_probes` isolates a crashing probe into `ProbeResult.error` with an EMPTY
    findings list, and a `SkipProbe` into `.skipped` the same way. So reading
    only `findings` sees nothing from either — and worse, the probe then looked
    CLEAN and fed the full-clear recovery, which closes every active doctor
    incident. A crashed instrument was therefore able to close the very issues it
    could no longer confirm.

    Which is exactly backwards: `Severity.ERROR` ranks ABOVE `CRITICAL` in this
    codebase precisely because a broken instrument means the fire cannot be ruled
    out. And "skipped is NOT a pass" is `SkipProbe`'s own docstring.

    It gets its own identity so it coalesces separately from that probe's
    findings: "ledger crashed" and "ledger says crypto is dead" are different
    facts, separately repairable and separately closable.
    """
    return f"doctor {probe_name}: probe did not run"


#: Rank among the grades this producer can raise. Used only to pick the worst
#: grade for a probe's collapsed event body, never for identity.
_RANK = {"ERROR": 2, "CRITICAL": 1}


def _triage(results: list[dict]) -> tuple[dict[str, list[dict]], dict[str, str], list[str]]:
    """Split a run into (actionable findings, probes that did not run, clean probes).

    The third bucket is the one that used to be wrong. Reading only
    `probe["findings"]` put a CRASHED probe — `error` set, findings empty — into
    "clean", where it both queued nothing and voted for the full-clear recovery.
    A probe that could not answer was closing the incidents it could no longer
    confirm. `skipped` had the same shape and the same effect, against
    `SkipProbe`'s own docstring ("Skipped is NOT a pass").

    The first two buckets OVERLAP, and that is the point. `run_probes` accumulates
    findings as they arrive rather than materialising `list(probe.run())`, for a
    reason its own comment states: "if it raises on its fourth question, the three
    answers it already yielded are real and must survive". So `error` and
    `findings` are BOTH populated on a supported, intended shape — and reading
    `error` first and skipping past `findings` discarded exactly what the runner
    went out of its way to preserve. That is the same defect as the one above,
    inverted: a probe that crashed after seeing a fire was reported only as "probe
    did not run", and during an incident the probe most likely to crash is the one
    nearest the problem.

    A probe may therefore appear in BOTH `actionable` and `broken`. It cannot
    double-count: `_build_events` mints one event per (probe, bucket) under
    DISTINCT identities (`_identity` vs `_broken_identity`), so the two coalesce
    into two separately-repairable, separately-closable incidents rather than one
    counted twice. `clean` stays exclusive of both — a probe is clean only when it
    ran to completion AND found nothing queueable.
    """
    actionable: dict[str, list[dict]] = {}
    broken: dict[str, str] = {}
    clean: list[str] = []

    for probe in results:
        name = str(probe.get("probe") or "?")
        error = probe.get("error")
        skipped = probe.get("skipped")
        # `findings` is read FIRST and unconditionally — see the docstring. It is
        # the half a crash used to swallow.
        hits = [
            f
            for f in probe.get("findings") or []
            if str(f.get("severity", "")).upper() in _QUEUEABLE
        ]
        if hits:
            actionable[name] = hits
        # `is not None`, not truthiness: `ProbeResult` documents None as "it ran",
        # and `run_probes` sets `skipped = str(exc)`, so a bare `raise SkipProbe`
        # yields "" — falsy. A probe that skipped without giving a reason would
        # otherwise fall through to `clean` and vote for the full-clear, closing
        # every active doctor incident on the strength of an empty string.
        if error is not None:
            # error before skipped: `run_probes` cannot set both, but if a future
            # shape ever did, a crash is the louder fact.
            broken[name] = f"error: {error}"
        elif skipped is not None:
            broken[name] = f"skipped: {skipped}"
        elif not hits:
            clean.append(name)
    return actionable, broken, sorted(clean)


def _build_events(
    actionable: dict[str, list[dict]], broken: dict[str, str]
) -> list[tuple[str, dict]]:
    """One (message, details) event per PROBE — the unit that mints an issue.

    Findings collapse per probe BEFORE the cap: the signature is `_identity(probe)`,
    so N findings from one probe were always going to coalesce into a single
    incident, and counting them as N events measured something that could never
    have become N issues. Worst grade wins the event; every headline rides in the
    body, so nothing is hidden by the collapse.

    A probe that crashed AFTER yielding a queueable finding appears in both
    buckets and therefore mints TWO events, under two identities. That is not a
    double count: "ledger crashed" and "ledger says crypto is dead" are different
    facts, and they become two incidents that are separately repairable and
    separately closable. Collapsing them would make repairing one close the other.

    Broken probes come FIRST. `Severity.ERROR` outranks `CRITICAL` in this
    codebase — a broken instrument means the fire cannot be ruled out — so a
    finding is always sacrificed to the per-run cap before an instrument failure
    is. Stated as the guarantee that actually holds: no finding is ever kept while
    an instrument failure is dropped. It is NOT "an instrument failure is never
    dropped" — when broken probes alone exceed the cap the overflow is named in
    the log (never silently dropped), which is the best available under a hard
    cap that exists to stop a producer flooding the channel.
    """
    events: list[tuple[str, dict]] = [
        (
            _broken_identity(name),
            {
                "entity": name,
                "probe": name,
                "doctor_severity": "ERROR" if reason.startswith("error:") else "SKIPPED",
                "reason": reason,
            },
        )
        for name, reason in sorted(broken.items())
    ]
    events += [
        (
            _identity(name),
            {
                # `entity` scopes the signature and `message` (the first element
                # of the tuple) IS the signature's templated half — both are
                # stable. Everything from `doctor_severity` down is mutable
                # evidence, rendered into the issue body only.
                "entity": name,
                "probe": name,
                "doctor_severity": max(
                    (str(f.get("severity", "")).upper() for f in findings),
                    key=lambda s: _RANK.get(s, 0),
                ),
                "finding_count": len(findings),
                "headline": " | ".join(str(f.get("headline") or "") for f in findings),
                "inferred": " | ".join(str(f.get("inferred") or "") for f in findings),
                "remedy": " | ".join(str(f.get("remedy") or "") for f in findings),
            },
        )
        for name, findings in sorted(actionable.items())
    ]
    return events


def _queue_findings(results: list[dict]) -> int:
    """Put actionable findings where the operator actually looks.

    Returns the number of incident EVENTS that could not be delivered — the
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

    An all-clear run emits a recovery event so the paired incident closes on
    EVIDENCE. Without it the type would rely on TTL close, and silence from
    "fixed" is indistinguishable from silence from "the pipe broke" — which is
    precisely the doctrine `incident_store` cites for recovery-paired types.
    """
    actionable, broken, clean = _triage(results)
    if not actionable and not broken and not clean:
        return 0

    events = _build_events(actionable, broken)

    # The cap bounds DISTINCT probes, which is the thing that mints issues.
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
            [d["probe"] for _, d in suppressed],
        )
    raised = events[:_MAX_EVENTS_PER_RUN]

    try:
        notifier = _notifier()
        # `can_deliver` is the notifier's OWN predicate for the branch it takes
        # (see `WebhookNotifier.notify_sync`), which is the only way to ask this
        # honestly. The previous guard read `config.enabled` — a proxy that is
        # simply not about delivery: it comes from `SIBYL_WEBHOOK_ENABLED`
        # (default "1") and is True on a notifier with no URLs, no channel and
        # no hook, whose `notify_sync` returns True having sent nothing. Every
        # CRITICAL finding on such a host was counted as delivered.
        #
        # Asked only when there is something to raise, and the `bool(raised)`
        # short-circuit is load-bearing. This predicate is about the CRITICAL
        # route (`SLACK_CHANNEL_PAGES`); the all-clear below routes at `info`
        # (`SLACK_CHANNEL_DIGEST`). Asking it unconditionally made a host with a
        # digest channel and no pages channel return here on a perfectly clean
        # run — skipping a recovery it could have delivered, so every active
        # doctor incident stayed open — while logging "no delivery surface for 0
        # incident(s)" as an ERROR every single day, which is how a unit gets
        # muted.
        undeliverable = bool(raised) and not notifier.can_deliver(EVENT_DOCTOR_FINDING, "critical")
    except Exception:  # noqa: BLE001 — SAFETY: reporting must never break the digest
        logging.warning("doctor digest: notifier unavailable", exc_info=True)
        return len(raised)

    if undeliverable:
        # COUNTED undelivered, reversing the earlier "not-configured is a
        # deployment fact" carve-out — because the fact that carve-out rested on
        # is not true. It was adopted on the reading that gmk configures no
        # delivery, so counting it would redden the unit daily. Measured on the
        # host 2026-09-08: `SIBYL_WEBHOOK_URLS` is indeed unset in /etc/sibyl/env
        # (the unit's only EnvironmentFile), but `SLACK_WEBHOOK_URL` IS set, and
        # `WebhookNotifier.from_env` falls back to it — so `config.urls` is
        # non-empty and gmk delivers. `SLACK_BOT_TOKEN`, `SLACK_CHANNEL_PAGES`
        # and `SIBYL_INCIDENTS_ENABLED` are set there too.
        #
        # With the daily-red risk gone, the remaining question is what a host
        # that CANNOT deliver should report, and silence is the wrong answer: a
        # CRITICAL finding that reached no surface at all is exactly the state
        # this script exists to make impossible.
        logging.error(
            "doctor digest: no delivery surface for %d incident(s) — no webhook "
            "URL (SIBYL_WEBHOOK_URLS / SLACK_WEBHOOK_URL), no severity channel "
            "(SLACK_CHANNEL_PAGES + SLACK_BOT_TOKEN) and no incident hook. "
            "Printed only: %s",
            len(raised),
            [d["probe"] for _, d in raised],
        )
        return len(raised)

    undelivered = 0
    for message, details in raised:
        try:
            # The return value is the point, and it now reports the surface this
            # script actually cares about. `notify_sync` returns False for a POST
            # that failed, for a Slack channel that rejected the message with no
            # backup URL to fall through to, and — the one that matters here —
            # for an incident hook that RAISED. The hook is the incident queue;
            # its outcome used to be swallowed whole (logged and discarded), so
            # this loop could not count the thing the ERROR line below names, and
            # a successful Slack post masked a failed queue write.
            sent = notifier.notify_sync(
                EVENT_DOCTOR_FINDING, message, details=details, severity="critical"
            )
        except Exception:  # noqa: BLE001 — SAFETY: one bad probe must not stop the rest
            undelivered += 1
            logging.warning(
                "doctor digest: could not queue finding from %s", details["probe"], exc_info=True
            )
            continue
        if not sent:
            undelivered += 1
            logging.error(
                "doctor digest: delivery reported FAILURE for %s — the finding "
                "printed but reached no queue",
                details["probe"],
            )

    # FULL-CLEAR semantics, and the distinction is load-bearing. The ingress
    # recovery branch schedules a close on EVERY active row of the paired fault,
    # so a recovery event may only mean "this fault type is entirely clear" — a
    # per-probe all-clear would close the still-open ledger incident the moment
    # the units probe came back green. `test_recovery_pairs_are_full_clear_
    # semantics` pins that invariant and caught exactly this.
    #
    # `broken` is in the guard for the same reason: a probe that crashed or
    # skipped has not established that anything is clear, and letting it vote
    # for the all-clear let a broken instrument close the incidents it could no
    # longer confirm.
    #
    # The cost is that one persistent finding holds every doctor incident open.
    # That is the safe direction: an issue lingering is visible and closable by
    # hand, whereas a close that outran the fix is the false all-clear this whole
    # exercise exists to eliminate.
    if not actionable and not broken and clean:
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
            f"ERROR — {undelivered} incident(s) could not be delivered to the incident queue",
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
