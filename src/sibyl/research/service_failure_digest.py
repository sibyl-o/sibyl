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
therefore consult ``UnitFileState`` and skip ``disabled`` / ``masked`` /
``static`` units — ``static`` means the unit has no ``[Install]`` block, so
it *cannot* be ``systemctl enable``d at all. Three populations sit ``static`` +
``inactive`` on purpose: timer-driven oneshots, whose ``.timer`` carries the
``[Install]`` and whose ``.service`` lies dormant between scheduled fires
(OPS_TICKET #1737: ``sibyl-equities-rebalance.service``, monthly);
operator-triggered (manual) oneshots with no sibling ``.timer`` at all
(OPS_TICKET #1740: ``sibyl-ingest-bulk.service``); and ADR-002-deprecated
daemons left deliberately ``[Install]``-less (OPS_TICKET #1734:
``sibyl-dx-live.service``). A ``failed`` unit is still always reported,
enabled or not — and when its journal has aged out, the hint is synthesized from
the last run's systemd ``Result`` / ``ExecMainStatus`` (which survive rotation)
rather than punting to "inspect systemctl status" (OPS_TICKET #1743:
``sibyl-train.service``, the weekly NFL retrain, failed with an empty journal).

A ``LoadState=not-found`` unit is also skipped (logged, not ticketed): it is a
*phantom*, not a daemon — no unit file exists for the name at system scope. It
appears in the ``--all`` enumeration only because another unit named it in a
(cross-scope or otherwise dangling) directive, or as a lingering orphan stub
systemd has not yet garbage-collected after such a reference was removed (a
``systemctl daemon-reload`` GCs it). Ticketing it was recurring noise with a
misleading "reinstall the unit file" hint (OPS_TICKET #1736 / #1741 / #1755 /
#1786, every one a ``sibyl-dx-paper.service`` cross-scope phantom — that unit is
healthy at *user* scope); the dangling reference is a config bug caught at CI by
``tests/unit/deploy/test_no_cross_scope_phantom_deps.py``, not at runtime here.

Idempotent: a service that's already represented by a queued / claimed
``OPS_TICKET`` (matched by unit name) does NOT get a duplicate. New
failure → new ticket; same failure → existing ticket stays open.

That open-ticket dedup spans *open* tickets only, which left one noise leak: a
``Type=oneshot`` holds ``failed`` until its next scheduled run, so once a worker
*closes* the stale-stuck-state ticket the next scan re-fires a fresh one for the
same physical failure (the OPS #1743…#1954 chain on ``sibyl-train.service``, the
weekly NFL retrain). For the chronically-re-ticketing oneshots in
``_KNOWN_RECURRING_ONESHOTS`` we therefore also dedup against *resolved* tickets,
keyed on the unit's last-run wall-clock timestamp (``last_failure_at``): an
identical stuck-state is suppressed, while a genuinely-new run carries a new
timestamp and still surfaces (``resolved_recurring_instances``).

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

from sibyl.research.queue import TERMINAL_STATUSES, ResearchQueue, Ticket

logger = logging.getLogger(__name__)

# Systemd ActiveState values that indicate the unit is *not* doing what
# it's installed to do. ``activating`` is excluded — that's a transient.
_BROKEN_STATES = frozenset({"failed", "inactive"})

# Fallback only. ``is_failure`` judges an inactive oneshot by its last run's
# ``Result`` (a cleanly-exited oneshot is idle by design, however long ago it
# ran). This time-since-last-exit grace is the degraded path used only when
# systemd doesn't report ``Result`` (older versions / property unavailable).
# Do NOT make it the primary signal: boot-triggered oneshots fire once per boot
# and weekly/monthly timer oneshots sit idle for days, so an age check
# perpetually re-tickets healthy units (OPS_TICKET #1742).
_ONESHOT_GRACE_S = 24 * 3600.0  # within a day of the last firing → fine

# ``UnitFileState`` values that mean the operator never asked this unit to run
# as a standalone unit. A unit synced by ``scripts/sync_system_units.sh`` but
# never ``systemctl enable``d sits at ``disabled`` + ``inactive (dead)`` —
# intentional, not a failure. ``masked`` cannot run at all. ``static`` units
# have no ``[Install]`` block by design, so ``systemctl enable`` is impossible;
# they only run when pulled in as a dependency, started by hand, or fired by a
# sibling ``.timer``. Three populations are ``static`` + ``inactive`` on purpose:
#   1. Timer-driven oneshots — the dominant class (~19 units: ``sibyl-train``,
#      ``sibyl-ingest-*``, ``sibyl-monitor``, ``sibyl-festina-run``,
#      ``sibyl-equities-rebalance``, …). The ``.timer`` carries the ``[Install]``
#      and is what the operator enables; the ``.service`` is ``static`` and sits
#      ``inactive (dead)`` between scheduled fires (OPS_TICKET #1737:
#      ``sibyl-equities-rebalance.service``, monthly).
#   2. Operator-triggered (manual) oneshots with NO sibling ``.timer`` — run only
#      by hand (``systemctl start``) or pulled in as a dependency, so they sit
#      ``inactive (dead)`` until an operator invokes them (OPS_TICKET #1740:
#      ``sibyl-ingest-bulk.service``, NFL bulk R ingest, the lone ``sibyl-ingest-*``
#      member that is timer-less rather than timer-driven).
#   3. ADR-002-deprecated daemons left deliberately ``[Install]``-less
#      (OPS_TICKET #1734: ``sibyl-dx-live``, plus ``sibyl-trader``/
#      ``sibyl-trader-debian`` and the consumer-coupled ``sibyl-edge-scanner``).
# All three are an intended idle state, so we skip ``static`` + ``inactive``. Do NOT
# narrow this to "non-oneshot static" or a hard-coded daemon list — that would
# re-open a perpetual, unactionable OPS_TICKET for every scheduled oneshot in
# (1) between fires. (A broken or disabled *timer* is a scheduling fault this
# scan does not catch — it inspects ``.service`` units, not ``.timer`` liveness.)
# Anything else inactive (``enabled``, ``enabled-runtime``, or an unknown/blank
# state) is still treated as a failure so we never silently swallow a
# genuinely-down daemon. A ``static`` unit that actually crashed while running
# surfaces as ``failed`` (always reported below), not ``inactive``, so no real
# signal is lost.
_NOT_ENABLED_STATES = frozenset({"disabled", "masked", "static"})

# Default systemd unit pattern: anything starting with "sibyl-".
DEFAULT_UNIT_PATTERN = "sibyl-*.service"

# How many journal lines to attach per failing unit. Trade-off: enough
# context for a Claude session to diagnose, not so much that the ticket
# payload bloats the JSONB column.
DEFAULT_JOURNAL_TAIL = 50

# A ``failed`` unit whose journal has aged out (journald is size- and
# time-capped; a oneshot holds ``failed`` until its next run or a
# ``reset-failed``) leaves only its last run's systemd ``Result`` to diagnose
# from — that property survives journal rotation. Map the common results to a
# one-line diagnosis + remediation. ``exit-code`` is handled separately so it can
# fold in ``ExecMainStatus`` (the exit code). OPS_TICKET #1743:
# ``sibyl-train.service`` (weekly NFL retrain) failed with an empty journal, so
# the only honest hint is "the last run hit ``Result=<x>`` — re-run to see why".
_RESULT_HINTS: dict[str, str] = {
    "timeout": (
        "the run exceeded its `TimeoutStartSec=` and systemd killed it (SIGTERM); "
        "raise `TimeoutStartSec=` in the unit or make the job process less / finish faster"
    ),
    "oom-kill": "the OOM killer killed it; raise `MemoryMax=` in the unit or shrink the workload",
    "signal": "it was killed by a signal — an external kill, or a crash",
    "core-dump": "the process dumped core — a native crash",
    "watchdog": "the systemd watchdog fired — the job hung without a `WATCHDOG=1` keep-alive",
    "start-limit-hit": (
        "it hit the start rate-limit after repeated quick failures; fix the underlying "
        "crash, then `systemctl reset-failed`"
    ),
}

# Known chronically-re-ticketing oneshots, keyed by exact unit name. A
# ``Type=oneshot`` holds ``failed`` until its next scheduled run (or a manual
# ``systemctl reset-failed``), and its journal ages out within days — so a unit
# whose known root cause was *just* code-fixed keeps self-ticketing in the gap
# before the next run clears the stuck state, with an empty journal that makes
# every re-ticket look like a fresh exit-code failure. The open-ticket dedup
# (by unit name) spans open tickets only, so once the prior ticket closes a new
# scan re-fires. Two defenses, both keyed off this set:
#   1. ``resolved_recurring_instances`` suppresses the re-fire outright when the
#      unit's last-run timestamp (``last_failure_at``) matches an already-resolved
#      ticket — i.e. the identical stuck-state, not a new run. This is the durable
#      fix for the noise; a genuinely-new run carries a new timestamp and still
#      fires.
#   2. As a fallback (and for the first ticket of each instance, which is *not*
#      suppressed), append the unit's recurrence context to its aged-out
#      exit-code hint so that one ticket arrives pre-triaged (stale-stuck-state
#      vs genuinely-new) instead of re-paying the whole investigation.
# ``sibyl-train.service`` (weekly NFL retrain) has done this across OPS #1743 /
# #1762 / #1791 / #1891 / #1915 / #1954 — every recurrence ``Result=exit-code``,
# never a timeout. Keep the note to the failure classes this unit actually hits
# (all exit-1) so it's only appended in that branch.
_KNOWN_RECURRING_ONESHOTS: dict[str, str] = {
    "sibyl-train.service": (
        "NOTE: this is the weekly NFL retrain (Type=oneshot) — it holds `failed` "
        "between Tuesday-04:00 runs, so a ticket days after the bad run is usually a "
        "*stuck* state from an already-fixed cause, not a live failure. Recent exit-1 "
        "root causes are all code-fixed: empty offseason validation split "
        "(PR #806/#934) and the feature-prune `X_val_cal` mismatch (OPS #1891 / "
        "PR #985). Before treating as new: confirm gmk is past those PRs and that the "
        "next scheduled run cleared the state (or `systemctl reset-failed "
        'sibyl-train.service`); see deploy/SYSTEM_UNITS_TRIAGE.md §"A failed static '
        'oneshot IS a real failure". Only a failure dated *after* gmk pulled those '
        "fixes is genuinely new."
    ),
    "sibyl-weekly-pm-letter.service": (
        "NOTE: this is the Saturday 12:00 UTC PM-letter oneshot — it holds `failed` "
        "between weekly runs, so a ticket mid-week is usually a *stuck* state, not a "
        "live failure. UnitFileState=disabled is EXPECTED: the timer triggers it and "
        "only the timer needs enabling. Exit-1 root causes: (a) Ollama not running "
        "(`systemctl status ollama` on gmk; restart with `systemctl restart ollama`), "
        "or (b) model missing (`ollama pull llama3.1:8b`). Re-run to capture fresh "
        "logs: `sudo systemctl start sibyl-weekly-pm-letter.service`. Clear stuck "
        "state after fixing: `sudo systemctl reset-failed sibyl-weekly-pm-letter.service`."
    ),
    "sibyl-retrain-nfl.service": (
        "NOTE: this is the Sunday 06:30 UTC NFL weekly retrain (Type=oneshot) — it "
        "holds `failed` between Sunday runs, so a ticket days after the bad run is "
        "a *stuck* state from an already-fixed cause, not a live failure. "
        "Known exit-1 root cause (Sep 1-14 gap, OPS #3173/#3215): the bash wrapper "
        "`retrain_sports_weekly.sh` passed val_season=<current_year> before NFL Week 1 "
        "was ingested, producing an empty validation split. Fixed by PR #2132 (step back "
        "when month==Sep && day<15). Before treating as new: confirm gmk pulled PR #2132 "
        "(`git log scripts/retrain_sports_weekly.sh | head -1` in the repo should show "
        "the `fix(nfl-retrain): extend Sep step-back` commit). The failed state "
        "clears on the next successful Sunday run; `sudo systemctl reset-failed "
        "sibyl-retrain-nfl.service` clears it immediately after a fix."
    ),
}

# Heuristic root-cause patterns. First match wins. Tuned for the
# failure modes we've actually seen on this box; expand as needed.
# Each entry: (regex over journal text, one-line hint).
_CAUSE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        # The borg backup scripts (scripts/borg_backup.sh + deploy/scripts/sibyl-backup,
        # units sibyl-borg-backup[-external] + sibyl-backup) log an explicit
        # "<step> failed (exit N)" line before aborting. Surface that precise
        # step instead of letting a stray benign "Permission denied" borg
        # directory-traversal warning match the generic permission hint below
        # (the documented red herring — these units' failures are not a perms
        # problem) or falling through to "Exited with status N". Kept first so
        # it wins over both. Benign borg exit-1 warnings are already non-fatal
        # (run_borg, PR #869), so a trip reaching here is a real error worth the
        # precise hint.
        re.compile(r"(pg_dump failed|borg (?:create|prune|check) failed)"),
        "Sibyl backup step failed: {0} — check the journal; usual real causes "
        "are a stale remote-repo lock (`borg break-lock`), TrueNAS/SSH "
        "connectivity, or pg_dump/sibyl-db-1",
    ),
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
        # A read timeout means Ollama accepted the TCP connection (it is
        # ALIVE) but inference exceeded SIBYL_OLLAMA_READ_TIMEOUT. Common on
        # the iGPU when a 20 000-char log chunk taxes the 8B model under
        # memory pressure. run_batch retries once (OPS_TICKET #2908), so if
        # this line appears in a FAILED run it means both attempts timed out —
        # sustained slowness, not "Ollama is down". Restarting Ollama and
        # pulling the model are both wrong actions here. Placed BEFORE the
        # generic OllamaError pattern so it wins on timeout-specific lines.
        # The hint LEADS with the load/timeout advice because that is the common
        # case, but it must not dead-end an operator: Ollama can also wedge with
        # the socket still accepting connections, which looks identical from
        # here (every item times out, retry included). So the restart stays
        # available as an explicitly CONDITIONAL last step — gated on "every
        # item timed out even after raising the timeout" — rather than being
        # withheld entirely.
        re.compile(r"Ollama read timeout after \d"),
        "Ollama read timeout — inference exceeded SIBYL_OLLAMA_READ_TIMEOUT; "
        "check iGPU/CPU load (`radeontop`, `top`) and memory pressure on gmk; "
        "if recurring, raise SIBYL_OLLAMA_READ_TIMEOUT in the unit env or "
        "reduce --max-chars-per-service; if EVERY item times out even after "
        "raising the timeout, Ollama may be wedged — then "
        "`systemctl restart ollama` IS the right action",
    ),
    (
        # Ollama-backend failures surface in the journal in THREE formats:
        # (1) legacy traceback tail — "sibyl.llm.local_client.OllamaError: ..."
        #     still emitted by call sites outside run_batch;
        # (2) concise per-item logger.error — "LLM backend error for item i/n:
        #     Ollama read timeout ..." — no exception class name, so a pattern
        #     matching only "OllamaError:" would miss it (#1826-era panel,
        #     OPS_TICKET #2829);
        # (3) run_batch pre-flight abort — "run_batch: Ollama pre-flight failed
        #     (backend_down|model_missing) — ..." emitted by the fast-abort
        #     path that returns ALL items as aborted without attempting any call.
        #     This is the cleanest failure (one log line, no 5×timeout grind),
        #     yet it was the only format NOT caught by the pattern — a pre-flight
        #     failure would fall through to the generic "Exited with status N"
        #     hint instead of the actionable Ollama restart/pull advice.
        #     httpx.ReadTimeout does NOT match the generic Error/Exception
        #     pattern below. OPS_TICKET #2876.
        re.compile(
            r"(?:sibyl\.llm\.local_client\.)?OllamaError:"
            r"|LLM backend error for item"
            r"|run_batch: Ollama pre-flight failed"
        ),
        "Ollama backend error — check `systemctl status ollama` on gmk; "
        "if down, restart with `systemctl restart ollama`; "
        "if the model is missing, run `ollama pull llama3.1:8b`",
    ),
    (
        # Sports-domain trainer (nfl/mlb/nhl) raises this when the --val-season
        # argument points to a season with no completed games — i.e. an offseason
        # run. For NFL this is the Jan-Aug window AND the Sep 1-14 pre-Week-1 gap
        # (the bash wrapper `retrain_sports_weekly.sh` now steps back for both;
        # OPS #3173/#3215, fixed PR #2132). For MLB it is the Jan–late-Mar
        # offseason (fail-and-wait by design: self-heals when games exist).
        # Placed before the generic "Unhandled exception" pattern so the season
        # number is surfaced rather than just "ValueError".
        re.compile(r"Validation set is empty — no games found for season >= (\d+)"),
        "Trainer val_season={0} has no completed games — likely offseason window "
        "or wrong val_season passed; check the journal above for the domain. "
        "For NFL Sep 1-14 (pre-Week 1): confirm gmk pulled PR #2132 "
        "(`retrain_sports_weekly.sh` day<15 step-back). "
        "The unit self-heals once games for that season exist.",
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
    # systemd load/enable state. ``unit_file_state`` lets the ticket reader see
    # the unit was *enabled* (genuinely down), not merely synced-but-unenabled;
    # together with ``load_state`` it also lets a never-started unit (empty
    # journal, so ``extract_cause_hint`` finds nothing) carry an actionable
    # cause. "" when systemctl didn't report the property.
    unit_file_state: str = ""
    load_state: str = ""
    # The last run's systemd ``Result`` (e.g. ``timeout`` / ``exit-code`` /
    # ``oom-kill``) and ``ExecMainStatus`` (the exit code). Unlike the journal,
    # these survive log rotation, so they're the one diagnostic left when a
    # ``failed`` unit's journal has aged out (OPS_TICKET #1743). "" when systemctl
    # didn't report the property.
    result: str = ""
    exec_main_status: str = ""
    # Wall-clock time the last run finished (systemd ``ExecMainExitTimestamp``,
    # falling back to ``InactiveEnterTimestamp``). It identifies *which* run
    # produced this failed-state: a oneshot stuck in ``failed`` reports the same
    # value across scans, while a fresh run carries a new one. Recorded in the
    # ticket payload so a stale stuck-state re-ticket can be deduped against the
    # already-resolved ticket for the same instance (OPS #1954, see
    # ``resolved_recurring_instances``). "" when systemctl didn't report it.
    last_failure_at: str = ""
    # Journal-capture provenance (#1843 panel round, Kimi M4): the systemd
    # InvocationID the ``journal_tail`` was scoped to, plus a ``journal_scope``
    # marker so a ticket reader doesn't re-run a bare ``journalctl -u <unit>``
    # and re-enter the stale-lines confusion the scoping fixed (#1564).
    # ``"invocation"`` = the attached tail (even an empty one) covers exactly
    # the failing run; ``"unscoped-legacy"`` = no InvocationID was available,
    # so no invocation-scoped read exists — the tail is deliberately empty (no
    # unscoped fallback) and ``result`` carries the failure class. The default
    # is the conservative legacy marker: a payload built outside the
    # invocation-scoped gather must not claim invocation scoping.
    invocation_id: str = ""
    journal_scope: str = "unscoped-legacy"

    def to_payload(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "active_state": self.active_state,
            "sub_state": self.sub_state,
            "is_oneshot": self.is_oneshot,
            "unit_file_state": self.unit_file_state,
            "load_state": self.load_state,
            "result": self.result,
            "exec_main_status": self.exec_main_status,
            "last_failure_at": self.last_failure_at,
            "invocation_id": self.invocation_id,
            "journal_scope": self.journal_scope,
            "journal_tail": self.journal_tail,
            "cause_hint": self.cause_hint,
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
                "--property=ActiveState,SubState,Type,Result,ExecMainStatus,InactiveExitTimestampMonotonic,ExecMainExitTimestamp,InactiveEnterTimestamp,UnitFileState,LoadState,InvocationID",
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


def _journalctl_tail(
    unit: str, *, n: int = DEFAULT_JOURNAL_TAIL, invocation_id: str = ""
) -> list[str]:
    """Return last ``n`` journal lines for ``unit`` (oldest → newest).

    When ``invocation_id`` is given (the systemd ``InvocationID`` of the unit's
    most recent run, retained in unit state after it deactivates), the read is
    scoped to THAT invocation: ``_SYSTEMD_INVOCATION_ID=`` matches the unit's
    own output, ``+ INVOCATION_ID=`` ORs in PID 1's lifecycle messages about the
    same run. A bare ``-u <unit> -n N`` tail spans invocations, so it can hand
    back the PREVIOUS run's lines — the digest then attaches "backup complete /
    Finished…" evidence to a *failed* unit and certifies the failure as success
    (issue #1564: the borg quota deadlock ran ~10 days behind exactly that stale
    window). An empty invocation-scoped tail is honest — the Result-derived
    hint covers it (OPS #1743) — so there is deliberately NO fallback to the
    unscoped tail when the scoped read comes back empty, and the SAME rule
    applies when no ``invocation_id`` is available at all (#1843 panel round,
    adjudicated STRICT): return an empty tail + a WARNING naming the
    degradation, never the unscoped read.

    Scoping trade, deliberate and documented: kernel OOM-killer lines were
    NEVER in the bare ``-u <unit>`` tail either — kernel-transport records
    carry no ``_SYSTEMD_UNIT`` tag, so ``-u``'s primary match missed them all
    along. The real loss under invocation scoping is ``OBJECT_SYSTEMD_UNIT``-
    tagged records *about* the unit written by other services (systemd-coredump
    / systemd-oomd entries, which ``-u`` does fold in but which carry neither
    invocation match). Accepted: the unit's ``Result`` (``oom-kill`` /
    ``core-dump``) survives in runtime state and carries the failure class into
    the verdict (see ``synthesize_cause_hint``).
    """
    if not _have("journalctl"):
        return []
    if not invocation_id:
        # No InvocationID reported (property blank / systemctl didn't answer).
        # Deliberately NOT falling back to the unscoped ``-u <unit>`` read:
        # that window spans invocations, and attaching a previous run's lines
        # as "evidence" is exactly the #1564 inversion. An empty tail is
        # honest; the Result/ExecMainStatus-derived verdict carries the
        # diagnosis (see ``synthesize_cause_hint``).
        logger.warning(
            "journal tail for %s DEGRADED to empty: systemd reported no "
            "InvocationID, and the unscoped `journalctl -u` read is not used "
            "as a fallback (it spans invocations and can attach a previous "
            "run's lines as evidence, #1564); diagnosis falls to the "
            "Result/ExecMainStatus-derived verdict",
            unit,
        )
        return []
    argv = [
        "journalctl",
        f"_SYSTEMD_INVOCATION_ID={invocation_id}",
        "+",
        f"INVOCATION_ID={invocation_id}",
        "-n",
        str(int(n)),
        "--no-pager",
        "--output=cat",
    ]
    try:
        out = subprocess.run(
            argv,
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


def last_failure_at(props: dict[str, str]) -> str:
    """Wall-clock time the unit's last run finished, or "" if unknown.

    Prefers ``ExecMainExitTimestamp`` (when the ExecStart process exited — the
    precise failure moment for a oneshot), falling back to
    ``InactiveEnterTimestamp`` (when the unit went inactive/failed). systemd
    renders an unset timestamp as ``n/a``; treat that as missing. The value is a
    stable per-run wall-clock string (reboot-safe, unlike the monotonic clock),
    so it equality-keys "the same physical failed-state" across digest scans.
    """
    for key in ("ExecMainExitTimestamp", "InactiveEnterTimestamp"):
        val = (props.get(key) or "").strip()
        if val and val.lower() != "n/a":
            return val
    return ""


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


def synthesize_cause_hint(
    *,
    props: dict[str, str],
    journal_tail: list[str],
    unit: str,
) -> str:
    """Best-effort one-line cause for a broken unit.

    Prefers a concrete hint extracted from the journal. When the journal is
    empty — the common "the unit never actually started" case, where
    ``extract_cause_hint`` has nothing to match — fall back to the unit's
    systemd load/enable state so the ticket is still actionable instead of
    blank. This is what turns an "inactive (dead), empty journal" report into
    "unit is disabled — ``systemctl enable --now <unit>``" (OPS_TICKET #1713:
    ``sibyl-dx-paper-earnings-straddle.service`` was added to the repo but
    never enabled on gmk, so it had zero journal history to diagnose from).

    A ``static`` unit (no ``[Install]`` block) is special-cased so the hint
    explains the idle state rather than advising the *impossible* ``systemctl
    enable`` — a static unit cannot be enabled at all (OPS_TICKET #1738:
    ``sibyl-festina-backfill.service``, a timer-driven oneshot, whose stale-code
    ticket told the operator to "Verify it's enabled"). The hint names all three
    static-idle sub-classes and suggests checking a sibling ``.timer`` only
    *conditionally*, because not every static unit has one: a manually-triggered
    oneshot (OPS_TICKET #1740: ``sibyl-ingest-bulk.service``, NFL bulk R ingest)
    has no timer at all, so an unconditional "check its timer" would send the
    operator chasing a ``.timer`` that does not exist. ``is_failure`` already
    skips ``static`` + ``inactive`` (PR #908) so such a unit is not ticketed in
    the normal flow; this branch is the defensive twin of the ``disabled`` one —
    it keeps the exported hint honest for a direct caller, and for the day
    someone narrows that skip.

    A ``LoadState=not-found`` unit is special-cased away from the naive "reinstall
    the unit file" advice, because in Sibyl that state is almost always a
    *cross-scope phantom* — a unit in the other systemd manager (system vs
    per-user) names it in a dependency/ordering directive, materializing a
    not-found placeholder the digest tickets — not a deleted file (OPS_TICKET
    #1736/#1741/#1755/#1760). Reinstalling such a unit at the ticketing scope
    would double-fire it (the #317 trap), so the hint points at the referrer and
    ``scripts/check_systemd_scope_crossing.py`` first and keeps reinstall only as
    the genuinely-missing fallback. ``error`` / ``bad-setting`` (a present but
    malformed unit file) keep the fix-the-file guidance.

    Returns ``""`` only when the journal *has* content but matched no known
    pattern, the unit is otherwise loaded+enabled, AND its state carries no
    failure class — there the operator should read the attached journal tail
    directly. A ``failed`` unit never gets a blank hint: its non-empty,
    pattern-less tail may be a stale window that reads as a *successful* run
    (issue #1564 — the borg quota deadlock's digest tail carried the previous
    run's "backup complete / Finished…" lines), so the verdict is synthesized
    from the unit's ``Result`` / ``ExecMainStatus`` state, which cannot lie the
    way log text can. The same verdict path covers every OTHER state
    ``is_failure`` classifies as failing when the unit's ``Result`` names a
    failure class (#1843 panel round): an enabled-inactive non-oneshot or an
    inactive oneshot with ``Result=oom-kill``/``exit-code``/… gets the
    Result-derived verdict too — not the "never started" guess (a lie for a
    unit that ran and died) and never a blank.
    """
    journal_hint = extract_cause_hint(journal_tail)
    if journal_hint:
        return journal_hint

    load_state = (props.get("LoadState") or "").strip().lower()
    unit_file_state = (props.get("UnitFileState") or "").strip().lower()
    active_state = (props.get("ActiveState") or "").strip().lower()
    result = (props.get("Result") or "").strip().lower()
    exec_status = (props.get("ExecMainStatus") or "").strip()
    # A non-success Result marks a failure CLASS on states beyond
    # ``ActiveState=failed`` — ``is_failure`` also classifies as failing an
    # enabled-inactive non-oneshot and an inactive oneshot with a non-success
    # Result. Those must reach the same Result-derived verdict below instead
    # of the never-started guess or the blank fall-through.
    result_failed = bool(result) and result != "success"
    result_verdict_due = active_state == "failed" or (active_state == "inactive" and result_failed)

    if load_state == "masked":
        return f"Unit is masked — `sudo systemctl unmask {unit}`, then enable it if it should run"
    if load_state == "not-found":
        # In Sibyl a ``not-found`` unit is almost never a deleted file — it is
        # overwhelmingly a *cross-scope phantom*: a unit in the OTHER systemd
        # manager (system vs per-user) names this one in a dependency or ordering
        # directive. The two managers are separate namespaces, so the reference
        # never resolves, yet systemd still materializes a ``LoadState=not-found``
        # / ``inactive (dead)`` placeholder in the referencing scope that this
        # digest tickets. Every recent not-found OPS_TICKET was exactly this:
        # #1736 (``sibyl-dx-paper`` Wants='d by the system crypto units),
        # #1741/#1760 (``sibyl-ingest-mlb`` After='d by system
        # ``sibyl-retrain-mlb``), #1755 (``sibyl-dx-paper`` Before='d). The
        # remediation is to drop the cross-scope referrer (or, when the repo is
        # already fixed and the ticket is a recurrence, sync the fix to the live
        # manager), NEVER to install this unit at the ticketing scope — a
        # user-scope unit installed at system scope (or vice versa) double-fires
        # (the #317 trap). So lead with that and keep the genuinely-missing
        # reinstall as the fallback. The old hint bare-advised "reinstall the unit
        # file", which the triage doc had to tell operators to ignore — see
        # ``deploy/SYSTEM_UNITS_TRIAGE.md`` §"A not-found unit that exists in the
        # repo is a cross-scope phantom".
        return (
            "Unit won't load (LoadState=not-found). In Sibyl this is almost always a "
            "cross-scope phantom, not a deleted file: a unit in the *other* systemd scope "
            "(system vs --user) names it in a dependency/ordering directive, which never "
            "resolves cross-manager but still materializes this not-found stub. Check "
            f"whether {unit} exists in the repo at the other scope (deploy/systemd/ vs "
            "deploy/systemd-user/); if so, find the referrer with `python "
            "scripts/check_systemd_scope_crossing.py`, drop the cross-scope reference (or, "
            "if the repo is already fixed, sync units to the live manager), then `systemctl "
            "daemon-reload` — do NOT reinstall it at this scope (double-fires it, #317). "
            "Only if it is genuinely absent everywhere: reinstall the unit file + "
            "`systemctl daemon-reload`."
        )
    if load_state in ("error", "bad-setting"):
        return (
            f"systemd can't load the unit (LoadState={load_state}) — the unit file is "
            f"present but malformed; fix the unit file (or reinstall) and `systemctl "
            f"daemon-reload`"
        )
    # Guard: only fire the "disabled" hint when the unit did NOT actually run
    # and fail. A timer-driven oneshot (e.g. sibyl-weekly-pm-letter.service)
    # has UnitFileState=disabled — only the timer needs enabling, not the
    # service — so when the timer fires it and the script exits non-zero, the
    # real cause is the exit code, NOT the disabled state. Without this guard
    # the check fires first and the ticket mis-diagnoses a real failure as
    # "unit never started" (OPS_TICKET #2957).
    if unit_file_state == "disabled" and not result_verdict_due:
        return (
            f"Unit is disabled — it won't start at boot. "
            f"`sudo systemctl enable --now {unit}` if it should be running."
        )
    if unit_file_state == "static" and active_state == "inactive":
        timer = unit.removesuffix(".service") + ".timer"
        return (
            f"Unit is `static` (no [Install] block) so it cannot be `systemctl enable`d. "
            f"A static unit runs only when fired by a sibling .timer, pulled in as a "
            f"dependency, or started by hand — so inactive is its intended idle state: a "
            f"timer-driven oneshot between fires, an operator-triggered (manual) oneshot, "
            f"or an ADR-002-deprecated daemon. If it runs on a schedule, verify the "
            f"sibling timer (`systemctl is-enabled {timer}`), not the service; a "
            f"manual/dependency-pulled oneshot has no timer and inactive is correct."
        )
    if not journal_tail and active_state == "inactive" and not result_failed:
        if unit_file_state.startswith("enabled"):
            # Enabled (the operator opted it in) but never started — the
            # half-completed ``systemctl enable`` *without* ``--now`` state, or
            # enabled-awaiting-a-reboot-that-hasn't-happened. The unit file is
            # fine; it just needs starting. Don't tell the reader to "verify
            # it's enabled" (we already report UnitFileState=enabled) — give the
            # actual remediation so the ticket is resolvable in one command.
            #
            # This is an OPERATOR action on the deploy host, not a repository
            # change: no code edit starts an opted-in-but-stopped unit. The same
            # unit has self-ticketed three times — OPS_TICKET #1713 → #1735 →
            # #1785, all ``sibyl-dx-paper-earnings-straddle.service`` (a
            # legitimately system-scope DX paper book: it ``Wants=`` the
            # system-scope options-chain/data + earnings-calendar producers, so
            # it cannot move to user scope without re-creating the #1736
            # cross-scope phantom). Each prior pass refined this hint but the
            # unit stayed dead because nobody ran the one host command. So the
            # hint now says so outright: a worker that cannot run host commands
            # should HAND OFF, not ship another surfacing-only PR and close the
            # ticket — closing it without starting the unit only re-fires a fresh
            # ticket next digest cycle (the dedup spans open tickets only).
            return (
                f"Unit is enabled but has never started (inactive/dead, empty journal) — "
                f"likely `systemctl enable` without `--now`. Start it on the deploy host: "
                f"`sudo systemctl start {unit}`. This is an operator action on the host, "
                f"not a repository change — no code edit starts an opted-in-but-stopped "
                f"unit, so if you cannot run host commands, hand this off rather than "
                f"closing it with a code PR (closing it while the unit stays dead only "
                f"re-fires the ticket). If it then fails to start, check "
                f"`systemctl status {unit}` and that its ExecStart binary is built/present."
            )
        return (
            f"No journal history and ActiveState=inactive — the unit has never started "
            f"(UnitFileState={unit_file_state or 'unknown'}). Verify it's enabled "
            f"(`systemctl is-enabled {unit}`) and that its ExecStart binary exists."
        )
    if not journal_tail and result_verdict_due:
        # The unit ran and FAILED, but the invocation-scoped tail captured no
        # lines (journald is size- and time-capped, so a oneshot ticketed days
        # after the bad run routinely arrives with the journal aged out —
        # OPS_TICKET #1743: ``sibyl-train.service``, the weekly NFL retrain —
        # or no InvocationID was available so no scoped read was possible at
        # all). The journal text is gone, but the last run's systemd ``Result``
        # / ``ExecMainStatus`` survive in unit runtime state and name the
        # failure class, so build the hint from those instead of punting to the
        # generic "inspect systemctl status" fallback below. Per the #1843
        # panel merge: the verdict is COMBINED with an explicit no-lines note,
        # so the hint is both actionable and honest about the missing tail.
        empty_note = "no journal lines captured in this invocation"
        rerun = f"re-run it to capture fresh logs (`sudo systemctl start {unit}`)"
        if result == "exit-code":
            status = f" (status {exec_status})" if exec_status and exec_status != "0" else ""
            base = (
                f"Unit's ExecStart exited non-zero{status} — {empty_note} "
                f"(the journal may have aged out), so the traceback is gone; {rerun}."
            )
            # A chronically re-ticketing oneshot (holds ``failed`` between runs)
            # gets its known-recurrence context appended so the ticket is
            # pre-triaged instead of re-investigated each cycle. See
            # ``_KNOWN_RECURRING_ONESHOTS``.
            note = _KNOWN_RECURRING_ONESHOTS.get(unit)
            return f"{base} {note}" if note else base
        diagnosis = _RESULT_HINTS.get(result)
        if diagnosis:
            return f"Unit failed (Result={result}) — {diagnosis}; {empty_note}, so {rerun}."
        return (
            f"Unit is in a failed state but {empty_note}. Read the failure class with "
            f"`systemctl show {unit} -p Result -p ExecMainStatus`, then {rerun}."
        )
    if not journal_tail:
        return f"No journal lines captured — inspect `systemctl status {unit}` directly."
    if result_verdict_due:
        # The tail is non-empty (empty handled above) but matched no failure
        # pattern — it may even read as a SUCCESSFUL run, e.g. when a stale
        # window spanning invocations carried the previous run's "backup
        # complete / Finished…" lines (issue #1564, the borg quota deadlock
        # that ran ~10 days behind exactly that inversion). The verdict must
        # come from the unit's result state, never from journal text: a blank
        # hint here would let the lying tail certify the failure as success.
        # Widened past ``ActiveState=failed`` (#1843): an is_failure-positive
        # inactive unit whose Result names a failure class gets the same
        # verdict.
        caveat = (
            "the captured journal tail has no recognizable failure line — do not "
            "read the tail as success; trust the unit state"
        )
        if result == "exit-code":
            status = f" (status {exec_status})" if exec_status and exec_status != "0" else ""
            base = f"Unit's ExecStart exited non-zero{status}; {caveat}."
            # Same known-recurrence pre-triage as the empty-tail branch.
            note = _KNOWN_RECURRING_ONESHOTS.get(unit)
            return f"{base} {note}" if note else base
        diagnosis = _RESULT_HINTS.get(result)
        if diagnosis:
            return f"Unit failed (Result={result}) — {diagnosis}; {caveat}."
        return (
            f"Unit is in a failed state but {caveat}. Read the failure class with "
            f"`systemctl show {unit} -p Result -p ExecMainStatus`."
        )
    # Production-reachable (is_failure-positive) blank: only a unit whose
    # Result is success/unreported gets here with a non-empty pattern-less
    # tail — an enabled-inactive non-oneshot (e.g. a cleanly-stopped daemon)
    # or the degraded old-systemd oneshot path (Result unreported, stale age).
    # No failure class exists to synthesize from, so the tail IS the best
    # evidence — leave the hint blank and let the operator read it. Every
    # Result-classified failure state returns a verdict above (#1843).
    return ""


def is_failure(props: dict[str, str], *, monotonic_now_s: float | None = None) -> bool:
    """Decide whether a unit is currently broken.

    - ``ActiveState=failed`` → always a failure.
    - ``LoadState=not-found`` → not a failure: a phantom, not a daemon (see
      below).
    - ``ActiveState=inactive`` + ``UnitFileState`` disabled/masked/static →
      not a failure (never enabled, or has no ``[Install]`` block at all and
      so can't be enabled; intentional idle state).
    - ``ActiveState=inactive`` for a non-oneshot → failure.
    - ``ActiveState=inactive`` for a oneshot → decided by the last run's
      ``Result``: ``success`` (the clean-exit / never-run case) is intended idle
      — a oneshot's terminal state is ``inactive (dead)`` — while a non-success
      ``Result`` is a failure. When ``Result`` is unreported, fall back to the
      time-since-last-exit grace.
    """
    active = props.get("ActiveState", "")
    if active == "failed":
        return True
    if active != "inactive":
        return False
    # ``LoadState=not-found`` is a *phantom*, not a failing daemon: there is no
    # unit file for this name anywhere in the system manager's search path. It
    # only matches the ``sibyl-*.service`` glob because some *other* unit named
    # it (a cross-scope / dangling dependency directive) or because it is a
    # lingering orphan stub systemd has not yet garbage-collected after such a
    # reference was removed — a ``systemctl daemon-reload`` GCs the stub. Either
    # way there is no Sibyl service here to be "down". Ticketing it is recurring
    # noise (OPS_TICKET #1736 / #1741 / #1755 / #1786 — every one a
    # ``sibyl-dx-paper.service`` cross-scope phantom) and the synthesized
    # "reinstall the unit file" hint is wrong for the cross-scope case (the unit
    # correctly lives at *user* scope). The dangling reference that births the
    # phantom is a config bug already caught at CI by
    # ``tests/unit/deploy/test_no_cross_scope_phantom_deps.py`` +
    # ``scripts/check_systemd_scope_crossing.py`` — not something this runtime
    # digest can fix. ``error`` / ``bad-setting`` are deliberately NOT skipped:
    # those mean the unit file *exists* but is broken, which is a real failure.
    if (props.get("LoadState") or "").strip().lower() == "not-found":
        return False
    # A unit that was synced to /etc/systemd/system but never `systemctl
    # enable`d — or a `static` unit with no `[Install]` block that can't be
    # enabled at all — is idle on purpose, not broken. Only flag inactive units
    # the operator actually expects to be running (enabled / unknown state).
    if (props.get("UnitFileState") or "").strip().lower() in _NOT_ENABLED_STATES:
        return False
    is_oneshot = (props.get("Type") or "").lower() == "oneshot"
    if not is_oneshot:
        return True
    # A oneshot's terminal state is ``inactive (dead)`` — it runs to completion
    # and exits; it does not stay up. Whether that idle is healthy or broken is
    # decided by the LAST RUN's ``Result``, not by how long ago it ran. A clean
    # exit (or one matched by the unit's ``SuccessExitStatus=``) is
    # ``Result=success``; a real failure flips ``ActiveState=failed`` (handled
    # above) or leaves ``Result`` at exit-code/signal/timeout/etc.
    #
    # Key off ``Result``, not a time-since-last-exit grace, because legitimate
    # oneshots fire far less often than the 24h grace assumes:
    #   * boot-triggered oneshots (``WantedBy`` a boot target, no timer — e.g.
    #     ``sibyl-network-postboot``) fire ONCE per boot, so on any box with
    #     >24h uptime the age check perpetually re-tickets them (OPS_TICKET #1742);
    #   * weekly / monthly timer oneshots sit idle for days between fires.
    # The age grace only ever fit a *broken timer*, which this scan explicitly
    # does not police and whose services are ``static`` (skipped above).
    result = (props.get("Result") or "").strip().lower()
    if result == "success":
        return False
    if result and result != "success":
        return True
    # ``Result`` unreported (older systemd / property unavailable): fall back to
    # the time-since-last-exit heuristic so a genuinely-stuck oneshot on a host
    # that can't tell us the run result is still surfaced.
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
        if (props.get("LoadState") or "").strip().lower() == "not-found":
            # A phantom (see ``is_failure``): no unit file at system scope, so
            # not a failing daemon. ``is_failure`` already returns False for it;
            # log here so the drop is visible in the digest's own journal rather
            # than silently swallowed — selectively, only for not-found, to avoid
            # spamming the routine disabled/static idle-unit skips.
            logger.warning(
                "service-failure-digest: skipping not-found phantom unit %s — no "
                "unit file at system scope (a dangling cross-scope reference or a "
                "lingering orphan stub; `systemctl daemon-reload` GCs it)",
                unit,
            )
            continue
        if not is_failure(props):
            continue
        # Scope the tail to the failing run's own invocation so a previous
        # run's success lines can't be attached as "evidence" (#1564). No
        # InvocationID → deliberately NO unscoped fallback (empty tail; see
        # ``_journalctl_tail``), and the payload's ``journal_scope`` marker
        # tells the ticket reader which capture they are looking at.
        invocation_id = (props.get("InvocationID") or "").strip()
        tail = _journalctl_tail(unit, n=journal_tail_n, invocation_id=invocation_id)
        failures.append(
            ServiceFailure(
                unit=unit,
                active_state=props.get("ActiveState", "?"),
                sub_state=props.get("SubState", "?"),
                is_oneshot=(props.get("Type") or "").lower() == "oneshot",
                journal_tail=tail,
                cause_hint=synthesize_cause_hint(props=props, journal_tail=tail, unit=unit),
                unit_file_state=props.get("UnitFileState", ""),
                load_state=props.get("LoadState", ""),
                result=props.get("Result", ""),
                exec_main_status=props.get("ExecMainStatus", ""),
                last_failure_at=last_failure_at(props),
                invocation_id=invocation_id,
                journal_scope="invocation" if invocation_id else "unscoped-legacy",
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


def resolved_recurring_instances(queue: ResearchQueue) -> set[tuple[str, str]]:
    """``(unit, last_failure_at)`` pairs already ticketed-and-resolved for the
    chronically-re-ticketing oneshots in ``_KNOWN_RECURRING_ONESHOTS``.

    Why this exists: a ``Type=oneshot`` holds ``failed`` until its next scheduled
    run (or a manual ``reset-failed``). The open-ticket dedup (by unit name)
    stops re-firing only *while* a ticket is open — once a worker closes the
    stale-stuck-state ticket, the next scan re-opens a fresh one for the **same**
    physical failure, because the unit is still ``failed`` and won't clear until
    its next run. That re-fire chain is the recurring noise behind OPS #1743 /
    #1762 / #1791 / #1891 / #1915 / #1954 (``sibyl-train.service``, the weekly
    NFL retrain), every one a stale stuck-state whose root cause was already
    code-fixed before the re-ticket.

    Keying the resolved instance on the unit's last-run wall-clock timestamp
    (``last_failure_at``) makes the suppression precise and safe: a re-ticket of
    the *identical* stuck-state matches and is dropped, while a genuinely-new run
    carries a new timestamp, matches nothing here, and still surfaces. Scoped to
    ``_KNOWN_RECURRING_ONESHOTS`` so the general daemon path (where a re-failure
    after a close is a real new problem) is untouched. Tickets predating this
    field simply omit ``last_failure_at`` and fail open — they fire once more,
    after which the new ticket carries the field and subsequent re-fires dedup.
    """
    if not _KNOWN_RECURRING_ONESHOTS:
        return set()
    instances: set[tuple[str, str]] = set()
    for status in TERMINAL_STATUSES:
        for t in queue.list_tickets(status=status, kind="OPS_TICKET", limit=200):
            payload = t.payload or {}
            unit = payload.get("unit")
            ts = payload.get("last_failure_at")
            if (
                isinstance(unit, str)
                and unit in _KNOWN_RECURRING_ONESHOTS
                and isinstance(ts, str)
                and ts
            ):
                instances.add((unit, ts))
    return instances


def enqueue_for_failures(
    failures: list[ServiceFailure],
    *,
    queue: ResearchQueue | None = None,
    dry_run: bool = False,
    priority: int = 6,
) -> dict[str, Any]:
    """For each failure not already represented in the queue, enqueue one ticket.

    Returns a summary ``{enqueued: int, skipped_existing: int,
    skipped_stale_recurrence: int, failures: int, ticket_ids: [int, ...],
    skipped: [unit, ...]}``. ``skipped_existing`` counts failures dropped because
    an *open* ticket already covers the unit; ``skipped_stale_recurrence`` counts
    known-recurring oneshots dropped because a *resolved* ticket already covers
    the same stuck-state instance (see ``resolved_recurring_instances``). Both
    populate ``skipped``. ``priority=6`` is one notch above the default 5 so
    OPS_TICKETs sort above ad-hoc research; bump higher for emergencies.
    """
    queue = queue or ResearchQueue()
    summary: dict[str, Any] = {
        "enqueued": 0,
        "skipped_existing": 0,
        "skipped_stale_recurrence": 0,
        "failures": len(failures),
        "ticket_ids": [],
        "skipped": [],
        "dry_run": dry_run,
    }
    if not failures:
        return summary
    open_units = set() if dry_run else open_units_in_queue(queue)
    resolved_instances = set() if dry_run else resolved_recurring_instances(queue)
    for f in failures:
        if f.unit in open_units:
            summary["skipped_existing"] += 1
            summary["skipped"].append(f.unit)
            continue
        if (
            f.unit in _KNOWN_RECURRING_ONESHOTS
            and f.last_failure_at
            and (f.unit, f.last_failure_at) in resolved_instances
        ):
            # Same physical stuck failed-state we already ticketed and a worker
            # resolved; the oneshot has not re-run (identical last_failure_at),
            # so this is stale recurrence, not a new failure. Suppressing it is
            # what stops the OPS #1743…#1954 re-fire chain (sibyl-train.service).
            summary["skipped_stale_recurrence"] += 1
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
    "last_failure_at",
    "open_units_in_queue",
    "resolved_recurring_instances",
    "run_digest",
    "synthesize_cause_hint",
]
