#!/usr/bin/env python3
"""Unit-liveness sweeper — failed units + timer drift + user-manager reachability.

Closes three verified monitoring gaps (2026-07 liveness audit):

1. **Failed units never page.** ~187 timer-fired oneshots that exit nonzero
   land in ``systemctl --failed`` and are only RENDERED (portal Failed Units
   widget via ``monitoring/decision_support.py``); system-scope failures
   never reach any digest. This sweeper checks BOTH scopes and alerts.
2. **System-scope timers have zero stopped-timer detection** — every
   list-timers parser in the repo is ``--user`` (including the weekly
   ``sibyl.auditing.checks.systemd`` audit check, whose cadence-inference
   logic this script reuses rather than re-inventing).
3. **Wholesale user-systemd-manager death kills every user-scope watchdog
   silently** — so this sweeper runs at SYSTEM scope and treats an
   unreachable user manager as a CRITICAL finding of its own, not a crash.

Observe-only: never mutates unit state. Alerting follows
``scripts/paper_daemon_watchdog.py``: transition-based (delta vs the state
file), ~6h re-alert cooldown for persisting findings, one grouped recovery
notice when findings clear (retried via ``pending_recovery`` if the send
fails), and a LOUD log error when findings exist but the webhook notifier
is unconfigured (an alerter that cannot deliver is the exact silence it
exists to prevent).

Only a STATE CHANGE pages. A critical alert (``SLACK_CHANNEL_PAGES``, an
operator @-mention, and no webhook dedup) is sent only when the critical set
GREW (a finding absent from the previous state) or a critical finding's page
was never delivered. A persisting critical set re-alerts in Slack at WARNING
after ``REALERT_SECONDS`` and is otherwise silent there. Until 2026-11-28
every cooldown re-alert re-sent the critical set at critical, so a standing
failed unit paged the operator again on every cooldown.

What the system REMEMBERS is decided apart from what Slack is told. The
incident ingress (the system of record) is driven directly on EVERY sweep, for
every finding class present, at the FINDING severity; the Slack sends go out
with the webhook stack's incident hook disabled
(``incident_delivery.notifier_without_incident_hook``). So a failing unit
keeps ONE open incident, at critical, with ``last_seen_at`` refreshed every
15 minutes: the incident TTL (72 h) can never close it while it fails, and
``REALERT_SECONDS`` only paces Slack reminders, whatever its value. (When
Slack's severity also wrote the incident, a reminder interval above the TTL
let the TTL close a still-failing unit's incident and the next reminder open a
fresh one at WARNING.)

Clearing is SCOPE-AWARE: a stored finding is only cleared (and recovery-
noticed) when the query domain that produced it — ``(scope, kind)`` — was
actually verified this sweep. A finding whose check couldn't run (e.g. any
user-scope finding while the user manager is unreachable) is carried
forward unchanged, keeping its ``first_seen``/cooldown bookkeeping, and
still re-alerts on the normal cooldown.

Severity: failed unit = critical; stale timer = warning; user manager
unreachable = critical. (A finding's severity is its class; the SEND severity
of a re-alert is warning, see above.)

State:  ``data/unit_sweeper_state.json``  (alert bookkeeping, delta source)
Status: ``data/unit_sweeper_status.json`` (timestamp + counts + findings —
        for potential future dashboard use; no portal route reads it yet)

Fail-soft: malformed lines and subprocess errors are logged and skipped.
Exit 0 unless the sweep itself couldn't run at all (no systemctl query
succeeded in either scope — e.g. a non-systemd host). A blind sweep never
touches the state file: wiping it would fire false recoveries and lose
cooldown bookkeeping while monitoring can't actually see anything.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("unit_liveness_sweeper")

STATE_PATH = Path(os.environ.get("SIBYL_UNIT_SWEEPER_STATE", "data/unit_sweeper_state.json"))
STATUS_PATH = Path(os.environ.get("SIBYL_UNIT_SWEEPER_STATUS", "data/unit_sweeper_status.json"))

# Re-alert cooldown for findings that persist across sweeps (default 6h).
REALERT_SECONDS = int(os.environ.get("SIBYL_UNIT_SWEEPER_REALERT_S", "21600"))

# A timer whose last trigger is younger than this can never be stale,
# whatever its cadence — also short-circuits the per-unit ``systemctl show``
# cadence probe in the (normal) all-healthy case.
TIMER_FLOOR_SECONDS = int(os.environ.get("SIBYL_UNIT_SWEEPER_TIMER_FLOOR_S", "7200"))

# Blanket threshold when cadence can't be inferred (mirrors the weekly audit
# check's 2-day rule in sibyl.auditing.checks.systemd).
UNKNOWN_CADENCE_THRESHOLD_S = 2 * 86400

# Non-sibyl-prefixed units we still monitor when present (unit name stem).
MONITORED_EXTRA_STEMS = frozenset({"ibgateway", "openclaw-gateway"})

USER_MANAGER_KEY = "user_manager:unreachable"

# Every (scope, kind) query domain the sweep can verify. Used as the
# "fully verified" default in apply_alert_policy; sweep() returns the
# subset it actually verified this run.
ALL_CHECK_DOMAINS = frozenset(
    {
        ("system", "failed_unit"),
        ("user", "failed_unit"),
        ("system", "stale_timer"),
        ("user", "stale_timer"),
        # The reachability probe always runs, so its verdict is always known.
        ("user", "user_manager_unreachable"),
    }
)


# ---------------------------------------------------------------------------
# Command runner (injectable so tests feed fixture output without systemd)
# ---------------------------------------------------------------------------


@dataclass
class CmdResult:
    """Minimal subprocess result: returncode + stdout (+ stderr)."""

    returncode: int
    stdout: str
    stderr: str = ""


RunCmd = Callable[[list[str]], CmdResult]


def _run_cmd(cmd: list[str]) -> CmdResult:
    """Default command runner. Never raises — errors become returncode != 0.

    Locale + pager are pinned so PASSED phrases stay English and output
    stays plain regardless of the host environment.
    """
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            env={
                **os.environ,
                "LC_ALL": "C",
                "LANG": "C",
                "SYSTEMD_COLORS": "0",
                "SYSTEMD_PAGER": "",
            },
        )
        return CmdResult(proc.returncode, proc.stdout or "", proc.stderr or "")
    except FileNotFoundError:
        return CmdResult(127, "", "systemctl not found")
    except subprocess.TimeoutExpired:
        return CmdResult(124, "", f"timed out: {' '.join(cmd)}")
    except Exception as exc:  # noqa: BLE001 — SAFETY: the sweep must never crash on a probe
        return CmdResult(1, "", f"{type(exc).__name__}: {exc}")


def _systemctl(user: bool, *args: str) -> list[str]:
    return ["systemctl", *(["--user"] if user else []), *args]


# ---------------------------------------------------------------------------
# Parsers (fail-soft: malformed lines are logged and skipped)
# ---------------------------------------------------------------------------


def _is_monitored(unit: str) -> bool:
    """True for sibyl-* units plus the extra monitored stems (ibgateway…)."""
    if unit.startswith("sibyl-"):
        return True
    return unit.split(".", 1)[0] in MONITORED_EXTRA_STEMS


def parse_failed_units(stdout: str) -> list[str]:
    """Parse ``systemctl --failed --no-legend --plain`` output → unit names.

    Some systemd versions still prefix failed rows with a ``●``/``×`` bullet
    even under ``--plain``; strip any leading non-word junk before splitting.
    """
    units: list[str] = []
    for line in stdout.splitlines():
        stripped = re.sub(r"^[^\w/@.\\-]+", "", line.strip())
        if not stripped:
            continue
        unit = stripped.split()[0]
        if "." not in unit:
            logger.warning("unparseable --failed line skipped: %r", line)
            continue
        units.append(unit)
    return units


_TIMER_UNIT_RE = re.compile(r"(\S+\.timer)")
# PASSED column: "10min ago", "1 day 8h ago", "1 weeks 2 days ago", …
# LEFT uses "left", so the only "ago" phrase on a row belongs to PASSED.
_PASSED_RE = re.compile(r"((?:\d+\s*(?:years?|months?|weeks?|days?|h|min|s)\s*)+ago)\b")


def parse_list_timers(stdout: str) -> list[dict[str, Any]]:
    """Parse ``systemctl list-timers --all --no-legend`` output.

    Returns rows with ``unit`` (the ``*.timer`` name) and ``passed`` (the
    raw PASSED phrase, e.g. ``"1 day 8h ago"``, or None when the timer has
    never fired / the column couldn't be located).
    """
    rows: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _TIMER_UNIT_RE.search(stripped)
        if m is None:
            logger.warning("unparseable list-timers line skipped: %r", line)
            continue
        unit = m.group(1)
        passed_match = _PASSED_RE.search(stripped[: m.start()])
        rows.append(
            {
                "unit": unit,
                "passed": passed_match.group(1) if passed_match else None,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Sweep — the three checks
# ---------------------------------------------------------------------------


def _finding(
    *, key: str, kind: str, scope: str, unit: str | None, severity: str, summary: str
) -> dict[str, Any]:
    return {
        "key": key,
        "kind": kind,
        "scope": scope,
        "unit": unit,
        "severity": severity,
        "summary": summary,
    }


def _failed_unit_findings(stdout: str, scope: str) -> dict[str, dict[str, Any]]:
    findings: dict[str, dict[str, Any]] = {}
    for unit in parse_failed_units(stdout):
        if not _is_monitored(unit):
            continue
        key = f"failed:{scope}:{unit}"
        findings[key] = _finding(
            key=key,
            kind="failed_unit",
            scope=scope,
            unit=unit,
            severity="critical",
            summary=f"{scope}-scope unit {unit} is in failed state",
        )
    return findings


def _stale_timer_findings(run_cmd: RunCmd, *, user: bool) -> tuple[dict[str, dict[str, Any]], bool]:
    """Timer-drift check for one scope. Returns (findings, query_ok)."""
    # Cadence inference is LIFTED from the weekly audit check rather than
    # re-implemented — one heuristic, two consumers.
    from sibyl.auditing.checks.systemd import (
        parse_passed_to_seconds,
        timer_activates_running_daemon,
        timer_interval_seconds,
    )

    scope = "user" if user else "system"
    res = run_cmd(_systemctl(user, "list-timers", "--all", "--no-legend", "--no-pager"))
    if res.returncode != 0:
        logger.error(
            "systemctl list-timers (%s scope) failed rc=%s: %s",
            scope,
            res.returncode,
            res.stderr.strip()[:200],
        )
        return {}, False

    findings: dict[str, dict[str, Any]] = {}
    for row in parse_list_timers(res.stdout):
        unit = row["unit"]
        if not _is_monitored(unit):
            continue
        ago_s = parse_passed_to_seconds(row["passed"]) if row["passed"] else None
        if ago_s is None:
            # Never fired (PASSED = "-") or unparseable — can't infer
            # staleness; skip rather than guess.
            logger.debug("timer %s (%s): no parseable last-trigger age", unit, scope)
            continue
        if ago_s < TIMER_FLOOR_SECONDS:
            continue  # fresh whatever the cadence — skip the cadence probe
        cadence_s = timer_interval_seconds(unit, user=user, run_cmd=run_cmd)
        if cadence_s is None or cadence_s <= 0:
            # Unknown (or degenerate zero) cadence — a threshold of 0 must
            # never happen; fall back to the blanket 2-day rule.
            threshold_s = UNKNOWN_CADENCE_THRESHOLD_S
        else:
            threshold_s = max(2 * cadence_s, TIMER_FLOOR_SECONDS)
        if ago_s >= threshold_s:
            # Probed only for a timer that would be flagged: a boot kick for a
            # running Restart=always daemon cannot fire while it runs.
            if timer_activates_running_daemon(unit, user=user, run_cmd=run_cmd):
                logger.info(
                    "timer %s (%s): its Restart=always service is running; not stale",
                    unit,
                    scope,
                )
                continue
            key = f"stale_timer:{scope}:{unit}"
            findings[key] = _finding(
                key=key,
                kind="stale_timer",
                scope=scope,
                unit=unit,
                severity="warning",
                summary=(
                    f"{scope}-scope timer {unit} last fired {ago_s / 3600:.1f}h ago "
                    f"(threshold {threshold_s / 3600:.1f}h)"
                ),
            )
    return findings, True


def sweep(
    run_cmd: RunCmd = _run_cmd,
) -> tuple[dict[str, dict[str, Any]], frozenset[tuple[str, str]], bool]:
    """Run all three checks.

    Returns ``(findings, verified, ran_any)``:

    - ``findings``: current findings keyed by stable key.
    - ``verified``: the ``(scope, kind)`` query domains that actually ran
      this sweep — only findings in a verified domain may be *cleared* by
      the alert policy (absence elsewhere proves nothing). The user-manager
      reachability probe always runs, so its domain is always verified.
    - ``ran_any``: False only when NO systemctl query succeeded in either
      scope (e.g. a non-systemd host) — the "sweep couldn't run at all" case.
    """
    findings: dict[str, dict[str, Any]] = {}
    verified: set[tuple[str, str]] = {("user", "user_manager_unreachable")}
    ran_any = False

    # 1) Failed units — system scope.
    res = run_cmd(_systemctl(False, "--failed", "--no-legend", "--plain", "--no-pager"))
    if res.returncode == 0:
        ran_any = True
        verified.add(("system", "failed_unit"))
        findings.update(_failed_unit_findings(res.stdout, "system"))
    else:
        logger.error(
            "systemctl --failed (system scope) failed rc=%s: %s",
            res.returncode,
            res.stderr.strip()[:200],
        )

    # 2) Failed units — user scope. This call doubles as the user-manager
    #    reachability probe: a dead user manager (no bus / no
    #    XDG_RUNTIME_DIR) is a CRITICAL finding of its own, not a crash.
    ures = run_cmd(_systemctl(True, "--failed", "--no-legend", "--plain", "--no-pager"))
    user_reachable = ures.returncode == 0
    if user_reachable:
        ran_any = True
        verified.add(("user", "failed_unit"))
        findings.update(_failed_unit_findings(ures.stdout, "user"))
    else:
        logger.error(
            "user systemd manager unreachable rc=%s: %s",
            ures.returncode,
            ures.stderr.strip()[:200],
        )
        findings[USER_MANAGER_KEY] = _finding(
            key=USER_MANAGER_KEY,
            kind="user_manager_unreachable",
            scope="user",
            unit=None,
            severity="critical",
            summary=(
                f"user systemd manager unreachable (rc={ures.returncode}): "
                f"{ures.stderr.strip()[:200] or 'no stderr'} — "
                "ALL user-scope watchdogs are dark"
            ),
        )

    # 3) Timer drift — system scope always; user scope only when reachable
    #    (querying a dead manager again would just duplicate the finding).
    sys_timer_findings, sys_timers_ok = _stale_timer_findings(run_cmd, user=False)
    findings.update(sys_timer_findings)
    if sys_timers_ok:
        ran_any = True
        verified.add(("system", "stale_timer"))
    if user_reachable:
        user_timer_findings, user_timers_ok = _stale_timer_findings(run_cmd, user=True)
        findings.update(user_timer_findings)
        if user_timers_ok:
            ran_any = True
            verified.add(("user", "stale_timer"))

    return findings, frozenset(verified), ran_any


# ---------------------------------------------------------------------------
# Alerting — transition-based, mirrors scripts/paper_daemon_watchdog.py
# ---------------------------------------------------------------------------

# notify(message, details, severity) -> bool (True only when delivered): SLACK.
Notify = Callable[[str, dict[str, Any], str], bool]
# record(message, details, severity) -> bool: the INCIDENT ingress, nothing else.
Record = Callable[[str, dict[str, Any], str], bool]

# The event type of every unit-liveness alert, in Slack and in the incident store
# (in ALL_EVENT_TYPES, so the notifier's notify_events filter passes it).
EVENT_TYPE = "system"


def _default_notify(message: str, details: dict[str, Any], severity: str) -> bool:
    """Send to Slack only; return True only when a real alert was dispatched.

    The notifier's own incident hook is disabled: it would record the event at
    the SEND severity, and a reminder is sent at warning for a critical finding.
    ``_default_record`` records the incident, at the finding severity.
    """
    try:
        from sibyl.monitoring.incident_delivery import notifier_without_incident_hook
        from sibyl.monitoring.webhooks import channel_for_severity

        notifier = notifier_without_incident_hook()
        cfg = notifier.config
        has_channel = bool(
            channel_for_severity(severity) and os.environ.get("SLACK_BOT_TOKEN", "").strip()
        )
        if not getattr(cfg, "enabled", False) or not (cfg.urls or has_channel):
            # An alerter that "fires" into an unconfigured notifier is the
            # exact silence this sweeper exists to prevent — say so loudly.
            logger.error(
                "webhook notifier unconfigured (enabled=%s urls=%d channel=%s) — "
                "unit-liveness alert CANNOT be delivered: %s",
                getattr(cfg, "enabled", False),
                len(cfg.urls),
                has_channel,
                message,
            )
            return False
        return bool(notifier.notify_sync(EVENT_TYPE, message, details=details, severity=severity))
    except Exception:  # noqa: BLE001 — SAFETY: alerting is best-effort, never fatal
        logger.warning("unit-sweeper webhook failed", exc_info=True)
        return False


def _default_record(message: str, details: dict[str, Any], severity: str) -> bool:
    """Record (or refresh) the incident for one finding class, at its severity."""
    try:
        from sibyl.monitoring.incident_delivery import record_incident

        return record_incident(EVENT_TYPE, message, details, severity)
    except Exception:  # noqa: BLE001 — SAFETY: the sweep must never crash on a record
        logger.warning("unit-sweeper incident record failed", exc_info=True)
        return False


# Why a finding alerts this sweep (see `_alert_reason`). Only the first two are
# STATE CHANGES the operator has not been told about, so only they may page.
REASON_NEW = "new"
REASON_UNSENT = "unsent"
REASON_REALERT = "realert"
_PAGE_REASONS = frozenset({REASON_NEW, REASON_UNSENT})


def _alert_reason(prev_entry: Any, now: datetime) -> str | None:
    """Why this finding alerts this sweep, or None while it is in cooldown.

    - ``new``: absent from the previous state, so the failing set GREW.
    - ``unsent``: known, but no delivered alert is on record (the previous send
      failed, or its stamp cannot be read), so the operator was never told.
    - ``realert``: known, delivered, and last alerted ``REALERT_SECONDS`` ago.
    """
    if not isinstance(prev_entry, dict):
        return REASON_NEW
    last = prev_entry.get("last_alert_at")
    if not last:
        return REASON_UNSENT  # previous send failed/undeliverable — keep trying
    try:
        age_s = (now - datetime.fromisoformat(last)).total_seconds()
    except (ValueError, TypeError):
        # Corrupt state (garbage string, wrong type, naive/aware mismatch)
        # must never crash the sweep. Delivery is unproven, so it is unsent.
        logger.warning("corrupt last_alert_at in state (%r) — treating alert as unsent", last)
        return REASON_UNSENT
    return REASON_REALERT if age_s >= REALERT_SECONDS else None


_SEVERITY_ORDER = {"critical": 0, "warning": 1}


def apply_alert_policy(
    current: dict[str, dict[str, Any]],
    prev_state: dict[str, Any],
    now: datetime,
    notify: Notify,
    *,
    verified: frozenset[tuple[str, str]] | None = None,
    record: Record | None = None,
) -> dict[str, Any]:
    """Send new/cooldown alerts + recovery notices; return the new state.

    - ``record`` (the incident ingress) is called on EVERY sweep for every
      finding class present, at the FINDING severity, whether or not Slack is
      told anything: it keeps the class's incident open and refreshed for as
      long as the finding persists. ``notify`` (Slack) is called only for due
      findings. ``record=None`` records nothing (pure-policy callers/tests).

    - NEW findings (not in the previous state) alert immediately.
    - PERSISTING findings re-alert only after ``REALERT_SECONDS``.
    - A CRITICAL batch is sent at critical only when one of its triggering
      findings is new or was never delivered (``_PAGE_REASONS``). A batch of
      re-alerts alone is sent at WARNING: the set did not change, so it must
      not page. The message keeps the critical header (`N critical
      finding(s)`), so it lands on the same incident signature as the page.
    - Whichever findings TRIGGER a send, the message REPORTS the complete
      current set for that severity (``details["findings"]``), with the
      triggering subset under ``details["triggering"]``. Only that subset
      has ``last_alert_at`` stamped, so each finding keeps its own cadence.
      This is load-bearing for the incident tracker downstream, whose dedup
      signature is the unit enumeration in this message — see #1712.
    - CLEARED findings get one grouped recovery notice (info severity) —
      but a previous finding may only be cleared when its ``(scope, kind)``
      query domain is in ``verified`` (i.e. the check actually ran this
      sweep). Otherwise it is CARRIED forward unchanged, preserving
      ``first_seen``/``last_alert_at``, and still re-alerts on the normal
      cooldown.
    - Failed recovery sends persist under ``pending_recovery`` in the state
      and are merged into the next sweep's recovery notice.
    - ``last_alert_at`` is stamped only on a successful send, so an
      undeliverable alert is retried (loudly) on the next sweep.

    ``verified=None`` means every check domain was verified (pure-policy
    callers/tests); ``run_once`` passes the set ``sweep()`` reported.
    """
    if verified is None:
        verified = ALL_CHECK_DOMAINS
    prev_findings: dict[str, Any] = prev_state.get("findings") or {}
    if not isinstance(prev_findings, dict):
        prev_findings = {}
    pending_prev = [k for k in (prev_state.get("pending_recovery") or []) if isinstance(k, str)]

    # Split vanished previous findings into CLEARED (their check domain ran,
    # so absence is meaningful) vs CARRIED (check didn't run — e.g. any
    # user-scope finding while the user manager is unreachable — absence
    # proves nothing).
    cleared: list[str] = []
    effective: dict[str, dict[str, Any]] = dict(current)
    for key, entry in prev_findings.items():
        if key in current:
            continue
        if not isinstance(entry, dict):
            # Malformed entry — drop it (carrying it forever would make
            # corrupt state immortal); recovery notice still names the key.
            cleared.append(key)
            continue
        if (entry.get("scope"), entry.get("kind")) in verified:
            cleared.append(key)
        else:
            effective[key] = _finding(
                key=key,
                kind=entry.get("kind") or "unknown",
                scope=entry.get("scope") or "unknown",
                unit=entry.get("unit"),
                severity=entry.get("severity") or "warning",
                summary=entry.get("summary") or key,
            )

    reasons = {k: _alert_reason(prev_findings.get(k), now) for k in sorted(effective)}
    due = [k for k, reason in reasons.items() if reason is not None]

    # One message per severity PRESENT — critical first, then warning, then
    # anything else (a future severity value must never silently skip
    # batching). Every present class is recorded; only a class with due
    # findings is sent to Slack.
    alerted: set[str] = set()
    present_severities = sorted(
        {effective[k]["severity"] for k in effective},
        key=lambda s: (_SEVERITY_ORDER.get(s, len(_SEVERITY_ORDER)), s),
    )
    sorted_effective = sorted(effective)  # hoisted: stable order, sorted once
    for severity in present_severities:
        batch = [k for k in due if effective[k]["severity"] == severity]
        # `due` decides WHETHER to alert; it must NOT decide WHAT the alert
        # says. Report the COMPLETE current set for this severity.
        #
        # The incident layer derives its dedup signature from this message's
        # unit enumeration (incident_signature.py canonicalizes it to a sorted
        # SET). A due-filtered list therefore makes every signature a PARTIAL
        # set: a unit that starts failing while others sit in cooldown alerts
        # ALONE, minting a one-element incident that `run_supersede_sweep` can
        # never collapse — disjoint sets are incomparable, so containment has
        # nothing to work with. That is the #1712 accumulation engine: 16 of
        # the 22 open incidents on 2026-08-06, including `{ownership-sweep}`
        # and `{paper-ledger-soak}` filed as disjoint singletons 14 min apart.
        #
        # Reporting the full set makes a STABLE condition re-emit an IDENTICAL
        # signature (occurrence bump, no new row) and a GROWING one emit a
        # strict superset (supersedable). It also strictly improves the alert:
        # "b just failed, a is still down" beats "b failed".
        #
        # `reported` must ALWAYS be the complete set — never truncate, cap or
        # paginate it. A size cap was proposed in review as a webhook-payload
        # safeguard; it would reintroduce #1712 exactly, because a truncated
        # enumeration is a PARTIAL set and partial sets are what fork signatures
        # into disjoint immortal incidents. Bound the payload some other way.
        reported = [k for k in sorted_effective if effective[k]["severity"] == severity]
        # The header carries BOTH counts so the message itself distinguishes
        # "what is down" from "what triggered this page" — otherwise the added
        # context reads as N brand-new failures. Both are numbers, which the
        # incident canonicalizer collapses to `<n>`, so this is signature-safe.
        #
        # Do NOT "fix" the `finding(s)` pluralization into `finding`/`findings`:
        # the canonicalizer strips NUMBERS, not words, so `<n> finding` and
        # `<n> findings` are DIFFERENT signatures and a set crossing 1 would
        # fork a new incident row — reintroducing the exact instability this
        # change removes.
        message = (
            f"Unit liveness: {len(reported)} {severity} finding(s), {len(batch)} triggering\n"
        ) + "\n".join(effective[k]["summary"] for k in reported)
        # Stamp ONLY the due keys. Stamping every reported key would reset the
        # cooldown of findings that did not trigger this alert, so a steady
        # drip of new failures would keep pushing the old ones' re-alert clock
        # forward and they would go permanently silent.
        #
        # `triggering`, not `new`: `batch` is the DUE set, which is new findings
        # PLUS 6h re-alerts PLUS failed-send retries. Calling it "new" would be
        # factually wrong for two of those three cases.
        #
        # The SEND severity is a separate decision from the finding severity:
        # a critical batch with no new or undelivered finding is a reminder of
        # an unchanged set, sent at warning (no page channel, no @-mention).
        # The header above keeps the FINDING severity on purpose, so the
        # reminder and the page share one incident signature (the incident's
        # severity only ever escalates, so the reminder bumps it, never
        # downgrades it).
        changed = [k for k in batch if reasons[k] in _PAGE_REASONS]
        details = {"findings": reported, "triggering": batch, "changed": changed}
        # System of record first, at the FINDING severity, on every sweep.
        if record is not None:
            record(message, details, severity)
        if not batch:
            continue
        send_severity = severity
        if severity == "critical" and not changed:
            send_severity = "warning"
        if notify(message, details, send_severity):
            alerted.update(batch)

    # Recovery notices are NOT fire-and-forget: keys whose send failed
    # persist under pending_recovery and merge into the next sweep's
    # recovery set. A key that re-appears as a live finding is dropped
    # from the pending set (recovering it would be a lie).
    to_recover = sorted((set(cleared) | set(pending_prev)) - set(effective))
    pending_after: list[str] = []
    if to_recover:
        delivered = notify(
            "Unit liveness recovered: " + ", ".join(to_recover),
            {"cleared": to_recover},
            "info",
        )
        if not delivered:
            pending_after = to_recover

    now_iso = now.isoformat()
    new_findings: dict[str, Any] = {}
    for key, finding in effective.items():
        prev_entry = prev_findings.get(key)
        prev_entry = prev_entry if isinstance(prev_entry, dict) else {}
        new_findings[key] = {
            "kind": finding["kind"],
            "scope": finding["scope"],
            "unit": finding["unit"],
            "severity": finding["severity"],
            "summary": finding["summary"],
            "first_seen": prev_entry.get("first_seen") or now_iso,
            "last_alert_at": now_iso if key in alerted else prev_entry.get("last_alert_at"),
        }
    return {
        "checked_at": now_iso,
        "findings": new_findings,
        "pending_recovery": pending_after,
    }


# ---------------------------------------------------------------------------
# State / status files
# ---------------------------------------------------------------------------


def _load_state(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text())
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001 — SAFETY: missing/corrupt state = fresh start
        return {}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomic write: temp file in the same directory + os.replace."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=1) + "\n")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 — SAFETY: state/status files are advisory only
        logger.warning("could not write %s", path, exc_info=True)


def _build_status(
    findings: dict[str, dict[str, Any]], ran_any: bool, now: datetime
) -> dict[str, Any]:
    kinds = [f["kind"] for f in findings.values()]
    severities = [f["severity"] for f in findings.values()]
    return {
        "checked_at": now.isoformat(),
        "sweep_ok": ran_any,
        "counts": {
            "total": len(findings),
            "critical": severities.count("critical"),
            "warning": severities.count("warning"),
            "failed_units": kinds.count("failed_unit"),
            "stale_timers": kinds.count("stale_timer"),
            "user_manager_unreachable": USER_MANAGER_KEY in findings,
        },
        "findings": [findings[k] for k in sorted(findings)],
    }


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def run_once(
    run_cmd: RunCmd = _run_cmd,
    *,
    state_path: Path | None = None,
    status_path: Path | None = None,
    notify: Notify | None = None,
    record: Record | None = None,
    now: datetime | None = None,
) -> int:
    state_path = state_path or STATE_PATH
    status_path = status_path or STATUS_PATH
    notify = notify or _default_notify
    record = record or _default_record
    now = now or datetime.now(UTC)

    findings, verified, ran_any = sweep(run_cmd)

    if not ran_any:
        # Monitoring is BLIND — do not touch the state file (wiping it would
        # clear every stored finding and fire false "recovered" notices) and
        # do not alert off an unverifiable snapshot. Status still records
        # the blind sweep for the record.
        _write_json(status_path, _build_status(findings, False, now))
        logger.error("sweep could not run: no systemctl query succeeded in either scope")
        return 1

    new_state = apply_alert_policy(
        findings, _load_state(state_path), now, notify, verified=verified, record=record
    )
    _write_json(state_path, new_state)
    _write_json(status_path, _build_status(findings, True, now))

    if findings:
        logger.warning("%d finding(s): %s", len(findings), ", ".join(sorted(findings)))
    else:
        logger.info("no findings — all monitored units/timers healthy")
    return 0


def main() -> int:
    return run_once()


if __name__ == "__main__":
    sys.exit(main())
