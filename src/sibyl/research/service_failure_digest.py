"""Service-failure → research-queue digest (SSL #5).

Each Sibyl-owned systemd unit that's currently failing or stuck inactive
gets one ``OPS_TICKET`` enqueued with the unit name, last-N journal
lines, and a heuristic "suspected cause" sentence — so a Claude session
or human can pick the ticket up and apply the fix.

A non-oneshot unit only counts as "stuck inactive" if it is *enabled*
(i.e. something asked it to run). ``scripts/sync_system_units.sh`` copies
every ``deploy/systemd/*.service`` into ``/etc/systemd/system`` and
daemon-reloads, but deliberately never enables them — so a
synced-but-unenabled unit is *loaded* (and thus visible here) yet sits at
``UnitFileState=disabled`` / ``inactive (dead)`` with an empty journal.
That is its intended idle state, not a failure (see
``deploy/SYSTEM_UNITS_TRIAGE.md`` for the situational units that stay
off); flagging it would re-open a perpetual OPS_TICKET every run. We
therefore consult ``UnitFileState`` and skip ``disabled`` / ``masked``
units. A ``failed`` unit is still always reported, enabled or not.

Idempotent: a service that's already represented by a queued / claimed
``OPS_TICKET`` (matched by unit name) does NOT get a duplicate. New
failure → new ticket; same failure → existing ticket stays open.

Input is the local ``systemctl`` / ``journalctl`` binaries (already
how the dashboard reads process health) — no extra deps. Designed to
run from a daily timer; safe to run more often.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any

from sibyl.research.queue import ResearchQueue, Ticket

logger = logging.getLogger(__name__)

# Systemd ActiveState values that indicate the unit is *not* doing what
# it's installed to do. ``activating`` is excluded — that's a transient.
_BROKEN_STATES = frozenset({"failed", "inactive"})

# When a oneshot unit is listed inactive but its timer has fired recently,
# that's normal. We treat oneshots specially via Type=oneshot detection.
_ONESHOT_GRACE_S = 24 * 3600.0  # within a day of the last firing → fine

# ``UnitFileState`` values that mean the operator never asked this unit to run.
# A unit synced by ``scripts/sync_system_units.sh`` but never ``systemctl
# enable``d sits at ``disabled`` + ``inactive (dead)`` — intentional, not a
# failure. ``masked`` cannot run at all. Anything else inactive (``enabled``,
# ``enabled-runtime``, or an unknown/blank state) is still treated as a failure
# so we never silently swallow a genuinely-down daemon.
_NOT_ENABLED_STATES = frozenset({"disabled", "masked"})

# Default systemd unit pattern: anything starting with "sibyl-".
DEFAULT_UNIT_PATTERN = "sibyl-*.service"

# How many journal lines to attach per failing unit. Trade-off: enough
# context for a Claude session to diagnose, not so much that the ticket
# payload bloats the JSONB column.
DEFAULT_JOURNAL_TAIL = 50

# Heuristic root-cause patterns. First match wins. Tuned for the
# failure modes we've actually seen on this box; expand as needed.
# Each entry: (regex over journal text, one-line hint).
_CAUSE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"ModuleNotFoundError: No module named ['\"]([^'\"]+)['\"]"),
        "Missing Python module: {0} — check uv sync or extras in service exec",
    ),
    (
        re.compile(r"ImportError:.*from ['\"]([^'\"]+)['\"]"),
        "ImportError from {0} — likely stale install or broken upgrade",
    ),
    (
        re.compile(r"FileNotFoundError:.*['\"]([^'\"]+)['\"]"),
        "Missing path on disk: {0} — restore file or fix config path",
    ),
    (
        re.compile(r"PermissionError:|EACCES|Permission denied"),
        "Permission denied — check ReadWritePaths in unit + file owner",
    ),
    (
        re.compile(r"psycopg.*OperationalError|connection to server.*failed"),
        "Postgres connection failed — verify DB credentials + devdb01 is up",
    ),
    (
        re.compile(r"could not translate host name|nodename nor servname provided"),
        "DNS / hostname resolution failed inside the unit",
    ),
    (
        re.compile(r"address already in use|EADDRINUSE", re.IGNORECASE),
        "Port collision — another process bound the listen address",
    ),
    (
        re.compile(r"OOMKilled|out of memory|MemoryError", re.IGNORECASE),
        "Out of memory — raise MemoryMax= or shrink the workload",
    ),
    (
        re.compile(
            r"Traceback \(most recent call last\):"
            r"[\s\S]*?\n([A-Za-z][A-Za-z0-9_.]+(?:Error|Exception))"
        ),
        "Unhandled exception: {0}",
    ),
    (
        re.compile(r"status=(\d+)/[A-Z_]+"),
        "Exited with status {0} — see journal tail for the failing exec",
    ),
]


@dataclass
class ServiceFailure:
    unit: str
    active_state: str
    sub_state: str
    is_oneshot: bool
    journal_tail: list[str] = field(default_factory=list)
    cause_hint: str = ""
    unit_file_state: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "active_state": self.active_state,
            "sub_state": self.sub_state,
            "is_oneshot": self.is_oneshot,
            "journal_tail": self.journal_tail,
            "cause_hint": self.cause_hint,
            # Surfaced so the ticket reader can see the unit was *enabled* (and
            # so genuinely down), not merely synced-but-unenabled.
            "unit_file_state": self.unit_file_state,
        }


# ─── systemctl / journalctl shell-outs ──────────────────────────────────


def _have(binary: str) -> bool:
    return shutil.which(binary) is not None


def _systemctl_list_units(pattern: str) -> list[str]:
    """Return unit names matching ``pattern`` regardless of state.

    Uses ``--all --no-legend --plain`` to keep output stable and
    machine-readable across systemd versions.
    """
    if not _have("systemctl"):
        return []
    try:
        out = subprocess.run(
            [
                "systemctl",
                "list-units",
                "--type=service",
                "--all",
                "--no-legend",
                "--plain",
                pattern,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("systemctl list-units failed: %s", exc)
        return []
    units: list[str] = []
    for line in out.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].endswith(".service"):
            units.append(parts[0])
    return units


def _systemctl_show(unit: str) -> dict[str, str]:
    """Return ``systemctl show`` properties as a flat dict."""
    if not _have("systemctl"):
        return {}
    try:
        out = subprocess.run(
            [
                "systemctl",
                "show",
                unit,
                "--property=ActiveState,SubState,Type,Result,ExecMainStatus,UnitFileState,InactiveExitTimestampMonotonic",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("systemctl show %s failed: %s", unit, exc)
        return {}
    props: dict[str, str] = {}
    for line in out.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    return props


def _journalctl_tail(unit: str, *, n: int = DEFAULT_JOURNAL_TAIL) -> list[str]:
    """Return last ``n`` journal lines for ``unit`` (oldest → newest)."""
    if not _have("journalctl"):
        return []
    try:
        out = subprocess.run(
            [
                "journalctl",
                "-u",
                unit,
                "-n",
                str(int(n)),
                "--no-pager",
                "--output=cat",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("journalctl -u %s failed: %s", unit, exc)
        return []
    return [line for line in out.stdout.splitlines() if line.strip()]


# ─── Pure logic (testable without systemd) ──────────────────────────────


def extract_cause_hint(journal_lines: list[str]) -> str:
    """Pick the first matching heuristic over the journal tail.

    Concatenates the lines so multi-line tracebacks are visible to the
    regex. Returns ``""`` when nothing matches — caller treats that as
    "Claude/operator should look at the journal directly".
    """
    text = "\n".join(journal_lines)
    if not text.strip():
        return ""
    for pat, template in _CAUSE_PATTERNS:
        m = pat.search(text)
        if m is None:
            continue
        groups = m.groups()
        try:
            return template.format(*groups) if groups else template
        except (IndexError, KeyError):
            return template
    return ""


def is_failure(props: dict[str, str], *, monotonic_now_s: float | None = None) -> bool:
    """Decide whether a unit is currently broken.

    - ``ActiveState=failed`` → always a failure.
    - ``ActiveState=inactive`` + ``UnitFileState`` disabled/masked → not a
      failure (synced but never enabled; intentional idle state).
    - ``ActiveState=inactive`` for a non-oneshot → failure.
    - ``ActiveState=inactive`` for a oneshot → failure ONLY if it last
      exited > ``_ONESHOT_GRACE_S`` ago (or never).
    """
    active = props.get("ActiveState", "")
    if active == "failed":
        return True
    if active != "inactive":
        return False
    # A unit that was synced to /etc/systemd/system but never `systemctl
    # enable`d is idle on purpose, not broken. Only flag inactive units the
    # operator actually expects to be running (enabled / unknown state).
    if (props.get("UnitFileState") or "").strip().lower() in _NOT_ENABLED_STATES:
        return False
    is_oneshot = (props.get("Type") or "").lower() == "oneshot"
    if not is_oneshot:
        return True
    # Oneshot inactive — when did it last exit?
    raw = props.get("InactiveExitTimestampMonotonic", "0")
    try:
        last_exit_us = int(raw)
    except ValueError:
        return True  # can't tell → conservative: treat as failure
    if last_exit_us == 0:
        return True  # never ran since boot
    last_exit_s = last_exit_us / 1_000_000.0
    now_s = monotonic_now_s if monotonic_now_s is not None else _read_uptime_s()
    if now_s is None:
        return True
    age_s = now_s - last_exit_s
    return age_s > _ONESHOT_GRACE_S


def _read_uptime_s() -> float | None:
    """Linux monotonic uptime in seconds, or None if unavailable."""
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return None


# ─── Top-level: gather + enqueue ────────────────────────────────────────


def gather_failures(
    *,
    pattern: str = DEFAULT_UNIT_PATTERN,
    journal_tail_n: int = DEFAULT_JOURNAL_TAIL,
) -> list[ServiceFailure]:
    """Walk every matching systemd unit; return the failing ones."""
    failures: list[ServiceFailure] = []
    for unit in _systemctl_list_units(pattern):
        props = _systemctl_show(unit)
        if not props:
            continue
        if not is_failure(props):
            continue
        tail = _journalctl_tail(unit, n=journal_tail_n)
        failures.append(
            ServiceFailure(
                unit=unit,
                active_state=props.get("ActiveState", "?"),
                sub_state=props.get("SubState", "?"),
                is_oneshot=(props.get("Type") or "").lower() == "oneshot",
                journal_tail=tail,
                cause_hint=extract_cause_hint(tail),
                unit_file_state=props.get("UnitFileState", ""),
            )
        )
    return failures


def open_units_in_queue(queue: ResearchQueue) -> set[str]:
    """Set of unit names with a non-terminal ``OPS_TICKET`` already queued.

    Used for de-duplication: we don't open a second ticket for a service
    that already has an open one. Terminal statuses (completed, failed,
    cancelled) are excluded — a completed ticket means the issue was
    fixed once; if it's failing again, that's a fresh problem.
    """
    open_units: set[str] = set()
    for status in ("queued", "claimed", "in_progress"):
        for t in queue.list_tickets(status=status, kind="OPS_TICKET", limit=500):
            unit = (t.payload or {}).get("unit")
            if isinstance(unit, str) and unit:
                open_units.add(unit)
    return open_units


def enqueue_for_failures(
    failures: list[ServiceFailure],
    *,
    queue: ResearchQueue | None = None,
    dry_run: bool = False,
    priority: int = 6,
) -> dict[str, Any]:
    """For each failure not already represented in the queue, enqueue one ticket.

    Returns a summary ``{enqueued: int, skipped_existing: int,
    failures: int, ticket_ids: [int, ...], skipped: [unit, ...]}``.
    ``priority=6`` is one notch above the default 5 so OPS_TICKETs sort
    above ad-hoc research; bump higher for emergencies.
    """
    queue = queue or ResearchQueue()
    summary: dict[str, Any] = {
        "enqueued": 0,
        "skipped_existing": 0,
        "failures": len(failures),
        "ticket_ids": [],
        "skipped": [],
        "dry_run": dry_run,
    }
    if not failures:
        return summary
    open_units = set() if dry_run else open_units_in_queue(queue)
    for f in failures:
        if f.unit in open_units:
            summary["skipped_existing"] += 1
            summary["skipped"].append(f.unit)
            continue
        if dry_run:
            summary["enqueued"] += 1
            continue
        try:
            tid = queue.enqueue("OPS_TICKET", f.to_payload(), priority=priority)
        except Exception:  # noqa: BLE001 — partial digest is better than none
            logger.exception("failed to enqueue OPS_TICKET for %s", f.unit)
            continue
        summary["ticket_ids"].append(tid)
        summary["enqueued"] += 1
    return summary


def run_digest(
    *,
    pattern: str = DEFAULT_UNIT_PATTERN,
    journal_tail_n: int = DEFAULT_JOURNAL_TAIL,
    queue: ResearchQueue | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """One-shot orchestrator: gather → enqueue. Returns the summary dict."""
    failures = gather_failures(pattern=pattern, journal_tail_n=journal_tail_n)
    summary = enqueue_for_failures(failures, queue=queue, dry_run=dry_run)
    summary["units_failing"] = [f.unit for f in failures]
    return summary


__all__ = [
    "ServiceFailure",
    "Ticket",  # re-export so call-sites don't need to import queue
    "enqueue_for_failures",
    "extract_cause_hint",
    "gather_failures",
    "is_failure",
    "open_units_in_queue",
    "run_digest",
]
