#!/usr/bin/env python3
"""Paper-daemon watchdog — alert when an expected paper trader is not running.

Born from the 2026-07-07 incident: ``sibyl-paper-mlb`` was stopped (unit
DISABLED, not crashed) mid-season and nothing noticed for 4 days — the only
sports domain with live settled measurement went dark and the gap is
unrecoverable. systemd can't alert on "disabled + inactive" by itself, and
the dashboard's freshness panel only covers data sources.

Checks every unit in ``SIBYL_PAPER_WATCHDOG_UNITS`` (comma-separated,
defaults below) via ``systemctl --user is-active``, writes a status JSON for
the ops dashboard, and fires a webhook (``SIBYL_WEBHOOK_URLS`` routing) when
any expected unit is not active. Deliberately checks a HARDCODED expected
list rather than enabled-units — a wrongly *disabled* unit is exactly the
failure mode that must alert.

Fail-soft: always exits 0 (a broken watchdog must never look like a broken
daemon); webhook failures are logged and swallowed.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("paper_daemon_watchdog")

# Year-round paper daemons: pollers idle harmlessly off-season, so "active"
# is the correct expectation in every month. Cohort/shadow runners are
# deliberately NOT default-listed (they come and go by campaign) — extend
# via the env var when one becomes load-bearing.
DEFAULT_UNITS = (
    "sibyl-paper-mlb",
    "sibyl-paper-nhl",
    "sibyl-paper-nfl",
    "sibyl-paper-crypto",
    "sibyl-paper-economics",
    "sibyl-paper-equities",
    "sibyl-paper-weather",
)

#: Units deliberately RETIRED — removed from the expectation, with the reason
#: recorded. Retirement is a declaration, never a silent deletion from the tuple
#: above: a bare removal is indistinguishable from an accidental one, and this
#: watchdog exists precisely because a book went dark and nobody could tell.
#:
#: NOTE what this is NOT. It does not mean "skip units that are disabled". The
#: whole design (see the module docstring) checks a HARDCODED expectation rather
#: than enabled-units, because a wrongly DISABLED unit is the 2026-07-07 failure
#: this was built for — `sibyl-paper-mlb` stopped mid-season, disabled rather than
#: crashed, unnoticed for four days. A unit still on the expected list and
#: disabled MUST keep alerting. Only an explicit entry here leaves the set.
#:
#: The gap this closes: when the crypto book was retired on 2026-08-29 its entry
#: stayed behind, so the watchdog correctly complained every ten minutes — 66
#: occurrences on a single still-open incident. Alarming forever about an
#: intentional state is how an operator learns to ignore an alarm class, and this
#: is the class that had to be read in July.
RETIRED_UNITS: dict[str, str] = {
    "sibyl-paper-crypto": (
        "retired 2026-08-29: commit d296a135 (PR #1353, 2026-07-15) wrapped every "
        "_record_alpha_prediction call site in a crypto guard and replaced them with "
        "an end-of-cycle writer that hardcodes record_only=True, on the stated "
        "premise that 'crypto paper is observe-only ($0 live), so every row is a "
        "forecast, not a trade'. The book's own journal falsifies that premise "
        "(Approved: 40, Fills: 12), and it wrote zero record_only=false rows for its "
        "final six weeks. Whether the book retained standalone measurement value is "
        "OPEN — settle it in the 07-15 postmortem before deleting unit files or "
        "rows. This entry only stops the alarm."
    ),
    # The MLB and NHL books were retired together (operator decision 2026-11-28), with
    # their weekly and on-completion retrains. Their -cohort shadow runners were never
    # in DEFAULT_UNITS, so there is nothing of theirs to retire here.
    "sibyl-paper-mlb": (
        "retired 2026-11-28 (operator decision): the MLB paper book is retired with its "
        "retrains (sibyl-retrain-mlb, sibyl-mlb-on-completion, removed from deploy/); "
        "monitoring.books lists it under RETIRED_BOOKS. Re-arm by removing this entry."
    ),
    "sibyl-paper-nhl": (
        "retired 2026-11-28 (operator decision): the NHL paper book is retired with its "
        "retrains (sibyl-retrain-nhl, sibyl-nhl-on-completion, removed from deploy/); "
        "monitoring.books lists it under RETIRED_BOOKS. Re-arm by removing this entry."
    ),
}

# data/ (persistent), NOT /tmp: pending_recovery must survive a reboot — a
# recovery-send failure followed by a reboot would otherwise orphan the
# paired incident forever (recovery-paired types are TTL-excluded). Same
# convention as unit_liveness_sweeper's data/unit_sweeper_state.json.
STATUS_PATH = Path(os.environ.get("SIBYL_PAPER_WATCHDOG_STATUS", "data/paper_watchdog_status.json"))


def _expected_units(rearmed: set[str] | None = None) -> list[str]:
    rearmed = rearmed or set()
    raw = os.environ.get("SIBYL_PAPER_WATCHDOG_UNITS", "")
    if raw.strip():
        units = [u.strip() for u in raw.split(",") if u.strip()]
        if units:
            # FULL REPLACEMENT, not an addition — it replaces the defaults AND the
            # retirement filter. Listing one unit here monitors ONLY that unit and
            # silently drops the other six, which is the opposite of what "re-arm
            # crypto without a deploy" sounds like. Say so where it takes effect.
            rearmed = sorted(set(units) & set(RETIRED_UNITS))
            if rearmed:
                logger.warning(
                    "SIBYL_PAPER_WATCHDOG_UNITS re-arms retired unit(s) %s and is a "
                    "FULL override — only %d unit(s) are now watched",
                    rearmed,
                    len(units),
                )
            return units
        # A malformed env var (",", whitespace) must not silently disable
        # ALL monitoring — fall back loudly to the defaults.
        logger.error("SIBYL_PAPER_WATCHDOG_UNITS resolved to an empty list — using defaults")
    # An explicit env list wins over retirement, so an operator can re-arm a
    # retired unit without a deploy — resurrecting a book must not require a code
    # change to become monitored again.
    return [u for u in DEFAULT_UNITS if u not in RETIRED_UNITS or u in rearmed]


def _detect_resurrected(rearmed: set[str]) -> set[str]:
    """Retired units observed RUNNING — they must be watched again.

    Retiring a unit while its files are retained creates the mirror of the
    2026-07-07 blind spot: `systemctl enable --now` produces a book that trades
    while the watchdog no longer expects it, so its next crash is silent. Before
    retirement that crash alarmed.

    This is NOT the rejected `is-enabled` design. systemd state is read as
    positive evidence to ADD a unit, never as grounds to drop one, so it cannot
    silence the disabled-but-expected alarm this file exists for.

    The result LATCHES (persisted in the status JSON) and that is the load-bearing
    part: re-arming from live state alone would evaporate at the exact moment it
    matters — the book dies, is no longer active, is therefore no longer expected,
    and the crash goes unreported.
    """
    found = set(rearmed)
    for unit in RETIRED_UNITS:
        if unit in found:
            continue
        if _unit_state(unit) == "active":
            logger.warning(
                "retired unit %s is RUNNING — re-arming monitoring for it. Either "
                "stop it, or remove it from RETIRED_UNITS to make the return "
                "deliberate.",
                unit,
            )
            found.add(unit)
    return found


def _probe(unit: str, *scope_args: str) -> str:
    """`systemctl [scope_args] is-active <unit>` → state string, never raises."""
    try:
        proc = subprocess.run(
            ["systemctl", *scope_args, "is-active", unit],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return (proc.stdout or "unknown").strip() or "unknown"
    except Exception:  # noqa: BLE001 — SAFETY: watchdog must never crash on a probe
        return "check-failed"


def _unit_state(unit: str) -> str:
    """systemd active-state for a unit, probing BOTH scopes; 'active' wins.

    The repo ships some paper units system-scope while gmk runs user-scope
    twins (and vice versa) — `systemctl --user is-active` reports a plain
    "inactive" for a unit that only exists in the OTHER scope, so a
    single-scope probe is structurally blind on exactly the units whose scope
    ever migrates (the P0-4 reconciliation's coverage-by-drift finding,
    2026-07-30). A unit active in EITHER scope is healthy; otherwise report
    the user-scope answer (primary for diagnostics).
    """
    user_state = _probe(unit, "--user")
    if user_state == "active":
        return user_state
    # Fall back to system scope ONLY when the user scope is blind to the unit
    # ("inactive" is what systemd reports for an UNLOADED unit). A user-scope
    # "failed"/"activating"/"deactivating" means the unit EXISTS there and is
    # unhealthy — a same-named system-scope twin (stale enable, failed
    # cutover) must never mask a real user-scope failure (panel review).
    if user_state == "inactive":
        system_state = _probe(unit)
        if system_state == "active":
            return system_state
    return user_state


def _notify(unhealthy: dict[str, str]) -> bool:
    """Fire the webhook; return True only when a real alert was dispatched."""
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        if not getattr(notifier.config, "enabled", False):
            # A watchdog that "alerts" into a disabled notifier is the exact
            # 2026-07-07 silence it exists to prevent — say so loudly.
            logger.error(
                "SIBYL_WEBHOOK_URLS not configured — paper daemons unhealthy "
                "but NO alert can be delivered: %s",
                unhealthy,
            )
            return False
        names = ", ".join(f"{u}={s}" for u, s in sorted(unhealthy.items()))
        return bool(
            notifier.notify_sync(
                "paper_daemon_down",
                f"Paper daemon(s) not active: {names}",
                details={"units": unhealthy},
                severity="critical",
            )
        )
    except Exception:  # noqa: BLE001 — SAFETY: alerting is best-effort, never fatal
        logger.warning("watchdog webhook failed", exc_info=True)
        return False


REALERT_SECONDS = int(os.environ.get("SIBYL_PAPER_WATCHDOG_REALERT_S", "3600"))


def _previous_status() -> dict:
    try:
        loaded = json.loads(STATUS_PATH.read_text())
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001 — SAFETY: missing/corrupt state = fresh start
        return {}


def _notify_recovery(recovered: list[str]) -> bool:
    """Fire the recovery webhook; True only when delivery succeeded.

    The recovery event is what schedules the incident-close for the paired
    ``paper_daemon_down`` row — and it fires exactly ONCE per
    transition-to-healthy. A silently swallowed send therefore orphans the
    open incident forever (recovery-paired types are TTL-excluded). Failures
    log at WARNING and report False so the caller can retry next tick.
    """
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        if not getattr(notifier.config, "enabled", False):
            # Nothing to deliver AND nothing to close: with the notifier
            # disabled the down-alert never minted an incident either. Report
            # success so pending_recovery doesn't spin a WARNING every tick.
            logger.info("recovery for %s skipped — webhook notifier disabled", recovered)
            return True
        ok = bool(
            notifier.notify_sync(
                "paper_daemon_recovered",
                f"Paper daemon(s) active again: {', '.join(recovered)}",
                details={"units": recovered},
                severity="info",
            )
        )
        if ok:
            logger.info("recovery notified for %s", recovered)
        else:
            logger.warning("recovery webhook reported non-delivery for %s", recovered)
        return ok
    except Exception:  # noqa: BLE001 — SAFETY: best-effort, but never invisible
        logger.warning("recovery webhook failed for %s", recovered, exc_info=True)
        return False


def main() -> int:
    prev = _previous_status()
    rearmed = _detect_resurrected(set(prev.get("rearmed") or []))
    units = _expected_units(rearmed)
    states = {u: _unit_state(u) for u in units}
    unhealthy = {u: s for u, s in states.items() if s != "active"}

    # Flap control: alert on TRANSITION (unhealthy set changed) or hourly
    # re-alert while still down — not every 10-minute tick. Recovery gets one
    # notification. State lives in the status JSON (/tmp = tmpfs on gmk, so a
    # reboot re-alerts once — acceptable).
    prev_unhealthy = {u for u, st in (prev.get("states") or {}).items() if st != "active"}
    last_alert_at = prev.get("last_alert_at")
    now = datetime.now(UTC)
    alerted_at = last_alert_at

    if unhealthy:
        logger.warning("unhealthy paper daemons: %s", unhealthy)
        changed = set(unhealthy) != prev_unhealthy
        stale = True
        if last_alert_at:
            try:
                elapsed = (now - datetime.fromisoformat(last_alert_at)).total_seconds()
                stale = elapsed >= REALERT_SECONDS
            except ValueError:
                stale = True
        if (changed or stale) and _notify(unhealthy):
            alerted_at = now.isoformat()
    else:
        # Recovery retry: a failed send is carried in pending_recovery and
        # retried every healthy tick until delivered — the recovery event is
        # single-shot per transition, and a lost one orphans the paired
        # incident forever (id 3501 class).
        pending = set(prev.get("pending_recovery") or []) | prev_unhealthy
        if pending:
            if _notify_recovery(sorted(pending)):
                pending = set()
        pending_recovery = sorted(pending)
        logger.info("all %d paper daemons active", len(units))
        alerted_at = None

    status = {
        "checked_at": now.isoformat(),
        "expected": units,
        # Latched: a retired unit seen running stays watched even after it dies.
        "rearmed": sorted(rearmed),
        "states": states,
        "healthy": not unhealthy,
        "last_alert_at": alerted_at,
        # Undelivered recovery notifications, retried next healthy tick.
        # Carried THROUGH unhealthy ticks: a pending recovery for units {A,B}
        # stays valid when an unrelated unit faults (different signature row);
        # for a unit that itself re-faulted the retried recovery is still
        # honest — it did recover, and the new down-alert opens/bumps its own
        # incident. (Panel review: clearing here re-created the orphan class
        # for cross-set faults.)
        "pending_recovery": sorted(set(prev.get("pending_recovery") or []))
        if unhealthy
        else pending_recovery,
    }
    try:
        STATUS_PATH.write_text(json.dumps(status, indent=1))
    except Exception:  # noqa: BLE001 — SAFETY: status file is advisory only
        logger.warning("could not write %s", STATUS_PATH, exc_info=True)

    return 0  # fail-soft always


if __name__ == "__main__":
    sys.exit(main())
