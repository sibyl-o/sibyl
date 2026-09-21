"""The ``state`` probe: the five gmk-resident fact classes that have no repo home.

WHICH INCIDENT THIS WOULD HAVE CAUGHT. The 2026-09-08/09 transcript forensics
(``.claude/handoff/2026-09-09/transcript_forensics_12_claims.md``) traced twelve
wrong claims made in one session. Three of them were asserted about facts whose
ground truth lives only on gmk or on a calendar, with no repo artifact a session
could have loaded:

  * "env var set nowhere"  — it was set in ``/etc/sibyl/env`` (``root:sibyl 0640``,
                             invisible to a sudo-less ``rg``) and present in three
                             daemons' ``/proc/<pid>/environ``.
  * "the gate is fail-open on zero settled rows" — a six-leg panel majority on
                             the author's framing; nobody had the live settle count.
  * "NFL has never settled" — read as a broken settle path, two days before the
                             season's first kickoff.

Each was answered later by a shell command that took under a second. This probe
runs those commands once and renders the answers in a form small enough to be
injected at session start, after compaction, and into the expert panel's prompt.

SCOPED, NOT A DUMP. The panel that reviewed this design was unanimous that an
unbounded state dump is worse than nothing ("another 75 KB CLAUDE.md" — a new,
cheaper proxy to re-derive from). So the probe answers EXACTLY five fact classes
and nothing else: flags (presence only, never values), units, registry, ledger,
calendar. :mod:`sibyl.doctor.state_brief` caps the rendered form at 8 KB and
stamps it with a content hash so staleness is visible.

NOT A HEALTH CHECK. Every other probe in this package renders a verdict (WARN,
CRITICAL) about the fleet. This one renders FACTS, and its only non-OK severity
is ``ERROR`` — the instrument could not read a section. That is why it is not
registered in ``all_probes()``: on a laptop with no systemd it would put every
``sibyl doctor run`` at exit 3, and on gmk it would push a fact table into the
daily digest. Its surface is ``sibyl doctor state``.

Per the :mod:`sibyl.doctor.probe` contract, ``measured`` holds the raw tables and
``inferred`` is one line. A section that cannot be measured is an ``ERROR``
finding that says why — never an empty table that reads as "all clear".
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sibyl.doctor.probe import Finding, Severity
from sibyl.doctor.probes.units import (
    CommandResult,
    Runner,
    ShowAnomalies,
    _default_runner,
    _reconcile,
    split_show_records,
)

#: The five sections, in output order. Fixed: the brief is diffed between runs.
SECTIONS: tuple[str, ...] = ("flags", "units", "registry", "ledger", "calendar")

#: Every domain the registry and ledger sections report on, whether or not the
#: database or registry has ever heard of it. A ``GROUP BY`` cannot see a domain
#: with zero rows, and a domain with zero rows was invisible to every count-based
#: check the day before this probe was written.
DOMAINS: tuple[str, ...] = (
    "crypto",
    "economics",
    "equities",
    "futures",
    "mlb",
    "nfl",
    "nhl",
    "weather",
)

#: A flag whose NAME carries one of these is omitted from the ``--brief`` (the
#: form that LEAVES the machine, into an external provider's prompt) and only
#: counted; ``--json`` is local and keeps it. Presence of
#: ``SIBYL_DASHBOARD_TOKEN`` is itself a security-posture fact worth not
#: broadcasting.
#:
#: Substring markers. ``PASS`` was one of these and hid every ``*_BYPASS_*``
#: flag — a gate bypass is exactly the kind of flag a reader must see — so the
#: password family is spelled out instead.
SECRET_NAME_MARKERS: tuple[str, ...] = (
    "PASSWORD",
    "PASSWD",
    "PWD",
    "SECRET",
    "TOKEN",
    "DSN",
    "AUTH",
    "CREDENTIAL",
    "PRIVATE",
    "SIGNING",
    "BEARER",
    "CERT",
    "COOKIE",
    "URL",
)

#: ``KEY`` cannot be a substring marker (it would hide ``SIBYL_KEYWORDS``), so it
#: matches only as an underscore-delimited token — ``_KEY``, ``KEY_``, or a name
#: that ends in ``KEY``.
_SECRET_KEY_TOKEN = "KEY"

#: The two weekly-retrain timers the calendar section always names, so that
#: "when does the next retrain fire?" survives the units section's truncation.
RETRAIN_TIMERS: tuple[str, ...] = (
    "sibyl-retrain-equities.timer",
    "sibyl-retrain-dl-experts.timer",
)

DEFAULT_ENV_FILE = "/etc/sibyl/env"
_UNIT_PREFIX = "sibyl-"
_UNIT_SUFFIXES = (".service", ".timer")
_SCOPES: tuple[str, ...] = ("system", "user")
_FLAG_PREFIX = "SIBYL_"

# The hard rule from the probe contract, made mechanical: this probe must be
# incapable of issuing a systemctl verb that changes state. `sudo -n cat` is the
# only other subprocess it ever runs, and only against two read-only paths.
_READ_ONLY_VERBS = frozenset({"show", "list-units", "list-unit-files"})

_SHOW_PROPERTIES = (
    "Id",
    "LoadState",
    "UnitFileState",
    "ActiveState",
    "SubState",
    "MainPID",
    "ExecMainStartTimestamp",
    "NextElapseUSecRealtime",
    "LastTriggerUSec",
)

_LEDGER_TABLE = "public.alpha_event_ledger"
_LEDGER_POPULATION = "COALESCE(is_backtest, FALSE) = FALSE"
# A quarantined row (migration 052) is excluded from EVERY scoreboard read, so
# counting it as `open` makes a domain look permanently mid-settlement — the
# reconciler's `reconciler:api_lost_pre_capture` rows would age open forever.
_NOT_QUARANTINED = "NOT COALESCE(quarantined, FALSE)"
# A settlement the live sweep made and one the daily reconciler back-filled are
# different facts about the settle path: the reconciler stamps
# `settle_reason='reconciler_cache'|'reconciler_api'` (settlement_reconciler.py),
# the live sweep does not. Mixed into one MAX, a dead live path looks alive.
_RECONCILED = "settle_reason LIKE 'reconciler%%'"
# Bounds only the UNEXPECTED domains: the expected ones are aggregated in full,
# so a domain past the limit can never be synthesised as a zero row.
_MAX_LEDGER_DOMAIN_ROWS = 50

_TABLE_PRESENT_SQL = "SELECT to_regclass(%s) IS NOT NULL AS table_present"
_COLUMN_PRESENT_SQL = """
SELECT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = %s AND table_name = %s AND column_name = %s
) AS column_present
"""

# Schema-QUALIFIED, like the writers: the presence check above resolves
# `public.alpha_event_ledger`, so an unqualified FROM here could read a different
# table on a search_path that puts another schema first — an empty table under a
# green section is the worst answer this probe could give.
_LEDGER_COLUMNS = f"""
    now() AS db_now,
    COUNT(*) AS rows,
    COUNT(*) FILTER (WHERE COALESCE(quarantined, FALSE)) AS quarantined,
    COUNT(*) FILTER (WHERE settled_at IS NOT NULL AND {_NOT_QUARANTINED}) AS settled,
    COUNT(*) FILTER (WHERE settled_at IS NULL AND {_NOT_QUARANTINED}) AS active_open,
    MIN(predicted_at) FILTER (WHERE settled_at IS NULL AND {_NOT_QUARANTINED})
        AS oldest_open_predicted_at,
    MAX(predicted_at) AS newest_predicted_at,
    MAX(settled_at) FILTER (WHERE NOT ({_RECONCILED}) OR settle_reason IS NULL)
        AS newest_settled_live,
    MAX(settled_at) FILTER (WHERE {_RECONCILED}) AS newest_settled_reconciler
"""

# EVERY expected domain, no LIMIT: a `LIMIT 50` past which an expected domain
# fell would have had it synthesised as a zero row — a fabricated fact.
_LEDGER_EXPECTED_SQL = f"""
SELECT domain,{_LEDGER_COLUMNS}
FROM {_LEDGER_TABLE}
WHERE {_LEDGER_POPULATION} AND domain = ANY(%s)
GROUP BY domain
ORDER BY domain
"""

# Anything else the domain column holds. N+1 so "exactly N" can be told from
# "N and more" instead of being labelled truncated on the nose.
_LEDGER_UNEXPECTED_SQL = f"""
SELECT domain,{_LEDGER_COLUMNS}
FROM {_LEDGER_TABLE}
WHERE {_LEDGER_POPULATION} AND NOT (domain = ANY(%s))
GROUP BY domain
ORDER BY domain
LIMIT {_MAX_LEDGER_DOMAIN_ROWS + 1}
"""

_DB_NOW_SQL = "SELECT now() AS db_now"

_GAMES_TABLE = "public.games"
# `games.kickoff` is the column nflfastR ingestion writes (gameday+gametime in
# America/New_York — see ingest_current_season.R); `updated_at` is that load's
# own stamp. `max_kickoff` and the stamp travel WITH the future count because a
# schedule table nobody has ingested since June is indistinguishable from an
# offseason if all you have is "future_games=0".
_NFL_FUTURE_SQL = """
SELECT now() AS db_now,
       COUNT(*) FILTER (WHERE kickoff > now()) AS future_games,
       MIN(kickoff) FILTER (WHERE kickoff > now()) AS next_kickoff,
       MAX(kickoff) AS max_kickoff,
       MAX(updated_at) AS schedule_ingested_at
FROM {table}{where}
"""
_NFL_NEXT_SQL = """
SELECT game_id, season, week, kickoff
FROM {table}
WHERE kickoff > now(){league}
ORDER BY kickoff
LIMIT 1
"""

#: What a domain the ledger has never heard of looks like. Explicit, so a zero
#: is visibly a MEASURED zero and not a missing key rendered as one.
_EMPTY_LEDGER_ROW: Mapping[str, Any] = {
    "rows": 0,
    "settled": 0,
    "active_open": 0,
    "quarantined": 0,
    "oldest_open_predicted_at": None,
    "newest_predicted_at": None,
    "newest_settled_live": None,
    "newest_settled_reconciler": None,
}

_CIVIL_ZONES: tuple[tuple[str, str], ...] = (
    ("utc", "UTC"),
    ("america_new_york", "America/New_York"),
    ("america_chicago", "America/Chicago"),
)

_ENV_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

ReadText = Callable[[str], str]


# ---------------------------------------------------------------------------
# Pure helpers (tested without a host)
# ---------------------------------------------------------------------------


def is_secret_named(name: str) -> bool:
    upper = name.upper()
    if any(marker in upper for marker in SECRET_NAME_MARKERS):
        return True
    return _SECRET_KEY_TOKEN in upper.split("_") or upper.endswith(_SECRET_KEY_TOKEN)


#: Classified, non-leaking reasons. An exception string carries the DB host,
#: port and user; the brief goes to external providers, so only the token below
#: is rendered there and the full text stays in ``--json`` (which is local).
#:
#: One token per RUNBOOK, which is what the round-2 panel measured this list
#: against and where it failed: ``no_table`` answered for a missing database and
#: a missing role (three objects, three remediations, one token that names a
#: table); ``auth_failed`` answered for both a wrong password and a missing
#: GRANT; and ``other`` — the token that means "unclassified" — answered for a
#: server crash, a DNS failure, an exhausted connection pool and a full disk.
REASON_TOKENS: tuple[str, ...] = (
    "timeout",
    "connection_refused",
    "connection_dropped",
    "connection_error",
    "dns_failure",
    "too_many_clients",
    "disk_full",
    "auth_failed",
    "permission_denied",
    "no_database",
    "no_role",
    "no_table",
    "not_found",
    "other",
)

#: token -> alternatives, in order; the FIRST token whose alternatives match
#: wins. An alternative is a needle, or a tuple of needles that must ALL be
#: present — postgres reports a missing database, role, table and view with one
#: shared ``does not exist``, so the object's own word has to be part of the
#: match or the four collapse into whichever pattern is listed first.
_Needle = str | tuple[str, ...]
_REASON_PATTERNS: tuple[tuple[str, tuple[_Needle, ...]], ...] = (
    ("timeout", ("timed out", "timeout")),
    ("disk_full", ("no space left on device", "disk full")),
    ("too_many_clients", ("too many clients", "too many connections")),
    (
        "dns_failure",
        (
            "could not translate host name",
            "name or service not known",
            "nodename nor servname",
            "temporary failure in name resolution",
            "name does not resolve",
        ),
    ),
    (
        "connection_dropped",
        (
            "server closed the connection unexpectedly",
            "connection reset",
            "connection aborted",
            "broken pipe",
            "terminating connection due to administrator command",
        ),
    ),
    # Before auth_failed: a missing GRANT and a wrong password are the same
    # section and the same key, so one token for both is a runbook coin-flip.
    (
        "permission_denied",
        ("permission denied for", "must be owner of", "not permitted", "unauthor"),
    ),
    (
        "auth_failed",
        (
            "password authentication failed",
            "authentication failed",
            "no password supplied",
            "pg_hba.conf",
            "password",
            "authentication",
        ),
    ),
    ("no_database", (('database "', "does not exist"),)),
    ("no_role", (('role "', "does not exist"), ('user "', "does not exist"))),
    (
        "no_table",
        ("no such table", "undefinedtable", "does not exist"),
    ),
    (
        "connection_refused",
        ("connection refused", "could not connect", "failed to connect", "econnrefused"),
    ),
    ("not_found", ("not found", "no such file")),
)


#: An exception whose MESSAGE says nothing (``ConnectionError("")``) still has a
#: type that does. Consulted only after the message patterns, so a specific
#: message always wins over a generic class. Walked over the MRO, so the entries
#: must distinguish the SUBCLASSES: ``ConnectionResetError`` under a
#: ``ConnectionError`` entry alone reads as "nothing is listening" when what
#: happened is "something is listening and dropped you".
_REASON_BY_EXC_TYPE: Mapping[str, str] = {
    "TimeoutError": "timeout",
    "ConnectionRefusedError": "connection_refused",
    "ConnectionResetError": "connection_dropped",
    "ConnectionAbortedError": "connection_dropped",
    "BrokenPipeError": "connection_dropped",
    # The base class itself: a connection fault the type alone cannot narrow.
    # Naming it `connection_refused` would be a claim this object does not make.
    "ConnectionError": "connection_error",
    "PermissionError": "permission_denied",
    "FileNotFoundError": "not_found",
}


def _matches(text: str, needle: _Needle) -> bool:
    if isinstance(needle, tuple):
        return all(part in text for part in needle)
    return needle in text


def classify_reason(detail: Any) -> str:
    """One of :data:`REASON_TOKENS` for a failure detail. Never echoes the detail.

    Pass the EXCEPTION, not a message you formatted around it: the type table
    below is the only thing that can classify a bare ``ConnectionRefusedError``
    (whose ``str()`` is empty), and it is skipped for a string.
    """
    text = str(detail).lower()
    for token, needles in _REASON_PATTERNS:
        if any(_matches(text, needle) for needle in needles):
            return token
    if isinstance(detail, BaseException):
        for cls in type(detail).__mro__:
            by_type = _REASON_BY_EXC_TYPE.get(cls.__name__)
            if by_type is not None:
                return by_type
    return "other"


def flag_names_from_env_file(text: str) -> set[str]:
    """``SIBYL_*`` names assigned in a shell-style env file. Values are never read."""
    names: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_ASSIGNMENT.match(stripped)
        if match and match.group(1).startswith(_FLAG_PREFIX):
            names.add(match.group(1))
    return names


def flag_names_from_environ(raw: str) -> set[str]:
    """``SIBYL_*`` names in a ``/proc/<pid>/environ`` payload (NUL-separated)."""
    names: set[str] = set()
    for entry in raw.split("\0"):
        key, sep, _value = entry.partition("=")
        if sep and key.startswith(_FLAG_PREFIX):
            names.add(key)
    return names


@dataclass(frozen=True)
class UnitState:
    """One unit's properties, verbatim from ``systemctl show``."""

    name: str
    scope: str
    load_state: str
    unit_file_state: str
    active_state: str
    sub_state: str
    main_pid: int | None
    exec_main_start: str  # systemd's own rendering, e.g. "Mon 2026-09-07 15:51:46 EDT"
    next_elapse: str  # timers only; "" otherwise
    last_trigger: str  # timers only; "" otherwise

    @property
    def is_timer(self) -> bool:
        return self.name.endswith(".timer")

    @property
    def is_running(self) -> bool:
        """A service with a live main process.

        Excludes timers on purpose: systemd reports a timer as ``active/running``
        while the service it triggers is executing, which is a fact about the
        service, not a second running daemon.
        """
        return not self.is_timer and self.active_state == "active" and self.sub_state == "running"

    def as_row(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "scope": self.scope,
            "unit_file_state": self.unit_file_state,
            "active_state": self.active_state,
            "sub_state": self.sub_state,
            "main_pid": self.main_pid,
            "exec_main_start": self.exec_main_start,
            "next_elapse": self.next_elapse,
            "last_trigger": self.last_trigger,
        }


def parse_unit_names(stdout: str) -> list[str]:
    """First column of ``list-units``/``list-unit-files`` output, sibyl services and timers only.

    Bare templates (``sibyl-alert@.service``) are skipped — a template has no
    state of its own; its instances are listed by ``list-units`` and kept.
    """
    names: list[str] = []
    for line in stdout.splitlines():
        token = line.strip().lstrip("*●○ ").split(" ", 1)[0]
        if not token.startswith(_UNIT_PREFIX) or not token.endswith(_UNIT_SUFFIXES):
            continue
        if "@." in token:
            continue
        names.append(token)
    return names


class ShowResult(NamedTuple):
    """One scope's ``systemctl show`` answer, split three ways.

    ``not_found`` is the third way, and it is the point: a record the manager
    answered with ``LoadState=not-found`` used to be dropped with a bare
    ``continue``, so a unit THIS SCOPE HAS NO UNIT LOADED FOR left no trace at
    all and the section reported one fewer unit with no note saying why. That is
    indistinguishable from the unit being idle, which is issue #2178.

    It is real and current, not hypothetical: on gmk, 2026-09-12,
    ``sibyl-tournament-crypto.timer`` is ``LoadState=not-found`` in the USER
    scope while being ``active/waiting`` in the SYSTEM one, and
    ``sibyl-dashboard.service`` is the mirror image. Both answers are rc=0.
    """

    units: list[UnitState]
    anomalies: ShowAnomalies
    #: ``Id`` of every record the manager answered ``LoadState=not-found`` for.
    #: Named, never counted-and-discarded: which unit is a phantom here is the
    #: fact that tells you to go look in the other scope.
    not_found: list[str]


def parse_show(stdout: str, scope: str) -> ShowResult:
    """Per-unit records from ``systemctl show``, as :class:`UnitState`.

    Returns a :class:`ShowResult`. The splitter itself lives in
    :func:`sibyl.doctor.probes.units.split_show_records` — ONE multi-unit
    record splitter for both probes, because this module's copy was fixed for
    gmk's real property order (``Id`` mid-block, after ``MainPID``) while the
    shipped ``units`` probe kept the broken ``Id``-boundary split for a month
    (issue #2172). Two copies of a parser is two chances to fix only one.

    The anomalies are counts, not silence: a block the splitter could not place
    is a unit this section is not reporting on, and the caller has to be able
    to say so instead of serving a shorter table that reads as complete. The
    same rule is why ``not_found`` is returned rather than skipped.
    """
    records, anomalies = split_show_records(stdout)

    units: list[UnitState] = []
    not_found: list[str] = []
    for record in records:
        if record.get("LoadState", "") == "not-found":
            # NOT a unit of this scope — but also not nothing. Carried out so
            # the caller can say "this scope does not have it" instead of
            # serving a table that is silently one row shorter.
            name = record.get("Id", "").strip()
            if name:
                not_found.append(name)
            continue
        pid_raw = record.get("MainPID", "").strip()
        main_pid = int(pid_raw) if pid_raw.isdigit() and int(pid_raw) > 0 else None
        units.append(
            UnitState(
                name=record["Id"],
                scope=scope,
                load_state=record.get("LoadState", ""),
                unit_file_state=record.get("UnitFileState", ""),
                active_state=record.get("ActiveState", ""),
                sub_state=record.get("SubState", ""),
                main_pid=main_pid,
                exec_main_start=record.get("ExecMainStartTimestamp", ""),
                next_elapse=record.get("NextElapseUSecRealtime", ""),
                last_trigger=record.get("LastTriggerUSec", ""),
            )
        )
    return ShowResult(units, anomalies, not_found)


def _unit_key(scope: str, name: str) -> str:
    """``name[scope]`` — the identity a unit actually has.

    ~200 sibyl unit FILES exist in both scopes on gmk, and a drop-in on one is a
    silent no-op on its twin, so a bare name is ambiguous wherever it is used as
    a key.
    """
    return f"{name}[{scope}]"


def _stamp(value: Any) -> Any:
    """Render a timestamp for ``measured`` without changing what it says."""
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else value


def _coerce_int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _default_read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _default_registry() -> Any:
    from sibyl.models.registry import ModelRegistry

    return ModelRegistry()  # honors SIBYL_REGISTRY_BACKEND


def _default_dl_count() -> int:
    from sibyl.learning.adr005_gate import count_dl_experts

    return count_dl_experts()


def _default_db() -> Any:
    from sibyl.db import get_db

    return get_db()


def _default_fomc_dates() -> Sequence[datetime]:
    from sibyl.domains.shared.calendar import FOMC_DATES

    return FOMC_DATES


def _default_hostname() -> str:
    import socket

    return socket.gethostname()


def _anomaly_headline(anomalies: Mapping[str, ShowAnomalies]) -> str:
    """The two anomaly counts, summed across scopes, as an operator phrase."""
    unattributable = sum(a.unattributable for a in anomalies.values())
    split = sum(a.id_split_blocks for a in anomalies.values())
    parts = []
    if unattributable:
        parts.append(f"{unattributable} show block(s) name no unit")
    if split:
        parts.append(f"{split} show block(s) cut at an Id, not a blank line")
    return "; ".join(parts)


def _anomaly_clause(anomalies: Mapping[str, ShowAnomalies]) -> str:
    """Per-scope anomaly detail, or "" when every scope's answer was clean.

    Appended to whichever branch fires so the fact is never shadowed by a
    higher-ranking one: a scope that failed and a scope that answered
    malformed are correlated, not alternatives.
    """
    if not anomalies:
        return ""
    detail = ", ".join(
        f"{scope}: {a.unattributable} unattributable, {a.id_split_blocks} split-on-Id"
        for scope, a in sorted(anomalies.items())
    )
    return (
        f". Separately, part of the `show` answer could not be placed ({detail}) — "
        "an unattributable block is a unit MISSING from the table below, and a block "
        "cut at an Id may have filed one unit's properties under another."
    )


def _unanswered_headline(shortfall: Mapping[str, int]) -> str:
    """``"N unit(s) asked about in <scope> scope produced no record"``, per scope."""
    return "; ".join(
        f"{count} unit(s) asked about in {scope} scope produced no record"
        for scope, count in sorted(shortfall.items())
    )


def _not_found_clause(not_found: Mapping[str, list[str]]) -> str:
    """Names each scope answered ``LoadState=not-found`` for, or "" when none.

    Appended to EVERY branch, like :func:`_anomaly_clause`: a name the manager
    has no unit for is a completeness fact about the table regardless of what
    else went wrong, and the OK branch in particular would otherwise present a
    short table as a complete one — nobody re-reads a green line.
    """
    if not not_found:
        return ""
    detail = "; ".join(
        f"{scope}: {', '.join(names[:5])}"
        + (f" (+{len(names) - 5} more)" if len(names) > 5 else "")
        for scope, names in sorted(not_found.items())
    )
    return (
        f". {sum(len(n) for n in not_found.values())} name(s) were asked about but the "
        f"manager answered LoadState=not-found — that scope does NOT have them, which is "
        f"not the same as their being idle in it ({detail}); they are in neither count "
        "above, and the twin scope is where to look for them"
    )


def _disagreement_clause(disagreements: Mapping[str, Mapping[str, str]]) -> str:
    """Units whose two scopes gave different answers, named with both answers.

    Never reconciled to one state: both managers answered rc=0 and neither is
    "the host's". Folding them would invent a reading no manager gave.
    """
    if not disagreements:
        return ""
    shown = list(disagreements.items())[:5]
    detail = "; ".join(
        f"{name} ("
        + ", ".join(f"{scope}={state}" for scope, state in sorted(by_scope.items()))
        + ")"
        for name, by_scope in shown
    )
    more = f" (+{len(disagreements) - 5} more)" if len(disagreements) > 5 else ""
    return (
        f". {len(disagreements)} unit name(s) were read in BOTH scopes and the two managers "
        f"DISAGREE — each scope's answer is reported as its own row, never merged or "
        f"preferred: {detail}{more}"
    )


@dataclass
class _UnitsSnapshot:
    """Both scopes' units plus the reasons any scope could not be read."""

    units: list[UnitState] = field(default_factory=list)
    problems: dict[str, str] = field(default_factory=dict)  # scope -> reason
    file_names: dict[str, set[str]] = field(default_factory=dict)  # scope -> names
    # scope -> what that scope's `systemctl show` answer could not yield. Kept
    # apart from `problems`: the scope ANSWERED, so the units listed from it are
    # real — what is unreliable is the completeness (unattributable blocks) or
    # the per-unit attribution (blocks split at an Id) of that answer.
    anomalies: dict[str, ShowAnomalies] = field(default_factory=dict)
    # scope -> how many unit names that scope's `show` was asked about. The
    # denominator `system_units`/`user_units` are implicitly a fraction of.
    # Reconciled against RECORD COUNT, not against the names: `requested ==
    # records accounted for + shortfall`. It is NOT a per-name identity — see
    # `_reconcile` on aliases.
    requested: dict[str, int] = field(default_factory=dict)
    # scope -> names the manager answered `LoadState=not-found` for. This scope
    # has no unit loaded for them; they are not idle units of it.
    not_found: dict[str, list[str]] = field(default_factory=dict)
    # scope -> how many requested units that scope produced NO record for, from
    # a `show` that exited 0. Neither a command failure (that is `problems`) nor
    # a parse failure (that is `anomalies`): an answer with holes. See #2178.
    # This COUNT is the fact; `unanswered` below is the best-effort name list.
    shortfall: dict[str, int] = field(default_factory=dict)
    # scope -> requested names no record echoed. Best effort, and NOT necessarily
    # `shortfall` long: a unit answered under a canonical `Id` different from the
    # name asked for appears here even though its record arrived.
    unanswered: dict[str, list[str]] = field(default_factory=dict)

    @property
    def measurable(self) -> bool:
        return len(self.problems) < len(_SCOPES)

    @property
    def both_scopes(self) -> list[str]:
        if len(self.file_names) < 2:
            return []
        common = set.intersection(*self.file_names.values())
        return sorted(common)

    @property
    def scope_disagreements(self) -> dict[str, dict[str, str]]:
        """``name -> {scope: state}`` for every name whose scopes DISAGREE.

        The state token is ``"not-found"`` where the scope has no such unit,
        else ``"<ActiveState>/<SubState>"``. Only names this probe actually read
        in more than one scope are considered, and only those whose tokens
        differ — so a unit dead in both scopes says nothing here.

        Why it must be reported rather than resolved: the two managers are
        equally real and neither is the host's answer. "Never prefers one" is a
        statement ABOUT THE TWO SCOPES; within a single scope a name is expected
        to appear once, and if it somehow appears twice the first reading is
        kept rather than the last. On gmk, 2026-09-12,
        ``sibyl-paper-mlb.service`` is ``active/running`` under ``--user`` and
        ``inactive/dead`` under system scope; ``sibyl-tournament-crypto.timer``
        is the other way round. Preferring either one, or folding them into a
        single row, invents a reading no manager gave.
        """
        seen: dict[str, dict[str, str]] = {}
        for unit in self.units:
            seen.setdefault(unit.name, {})[unit.scope] = f"{unit.active_state}/{unit.sub_state}"
        for scope, names in self.not_found.items():
            for name in names:
                # setdefault on the SCOPE key: a parsed state already recorded
                # for this (name, scope) wins. Overwriting it would be this
                # method silently preferring one of two answers from ONE manager
                # — which is what the docstring promises never to do.
                seen.setdefault(name, {}).setdefault(scope, "not-found")
        return {
            name: dict(sorted(by_scope.items()))
            for name, by_scope in sorted(seen.items())
            if len(by_scope) > 1 and len(set(by_scope.values())) > 1
        }


class StateProbe:
    """Five fact classes about the running system, measured once, values redacted.

    Every external dependency is injectable so the tests never touch a socket,
    a file outside the repo, or a process table; the defaults resolve LAZILY
    inside :meth:`run`, so constructing the probe imports nothing beyond stdlib.
    """

    name = "state"
    summary = "live-state oracle: SIBYL_* flag presence, units, registry, ledger, calendar"

    def __init__(
        self,
        *,
        sections: Sequence[str] | None = None,
        runner: Runner | None = None,
        read_text: ReadText | None = None,
        registry_factory: Callable[[], Any] | None = None,
        dl_count_fn: Callable[[], int] | None = None,
        db: Any | None = None,
        db_factory: Callable[[], Any] | None = None,
        fomc_dates: Sequence[datetime] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        hostname: str | None = None,
        env_file: str = DEFAULT_ENV_FILE,
        proc_root: str = "/proc",
        timeout_seconds: float = 5.0,
    ) -> None:
        wanted = tuple(sections) if sections else SECTIONS
        unknown = sorted(set(wanted) - set(SECTIONS))
        if unknown:
            raise ValueError(f"unknown state section(s) {unknown}; valid: {list(SECTIONS)}")
        self._sections = tuple(s for s in SECTIONS if s in wanted)
        self._runner: Runner = runner if runner is not None else _default_runner
        self._read_text: ReadText = read_text if read_text is not None else _default_read_text
        self._registry_factory = registry_factory or _default_registry
        self._dl_count_fn = dl_count_fn or _default_dl_count
        self._db = db
        self._db_factory = db_factory or _default_db
        self._fomc_dates = fomc_dates
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._hostname = hostname
        self._env_file = env_file
        self._proc_root = proc_root
        self._timeout_seconds = timeout_seconds
        self._units_cache: _UnitsSnapshot | None = None
        self._games_league_cache: bool | None = None

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------

    @property
    def hostname(self) -> str:
        if self._hostname is None:
            try:
                self._hostname = _default_hostname()
            except Exception:  # noqa: BLE001 - a hostname is decoration, never a failure
                self._hostname = "?"
        return self._hostname

    def _now(self) -> datetime:
        now = self._now_fn()
        return now if now.tzinfo is not None else now.replace(tzinfo=UTC)

    def _observed(self) -> str:
        return self._now().astimezone(UTC).isoformat(timespec="seconds")

    def _systemctl(self, scope: str, argv: list[str]) -> CommandResult:
        verbs = [arg for arg in argv if not arg.startswith("-")]
        if not verbs or verbs[0] not in _READ_ONLY_VERBS:
            raise AssertionError(
                f"state probe attempted a non-read-only systemctl verb: {argv!r}. "
                f"Allowed: {sorted(_READ_ONLY_VERBS)}."
            )
        full = ["systemctl", *(["--user"] if scope == "user" else []), *argv]
        return self._runner(full, self._timeout_seconds)

    def _read_file(self, path: str) -> str:
        """Read a root-owned file directly, then via ``sudo -n cat`` if refused.

        ``-n`` (non-interactive) is what keeps this from ever blocking on a
        password prompt: a refusal comes back as an error, which is reported.
        """
        try:
            return self._read_text(path)
        except PermissionError:
            pass
        result = self._runner(["sudo", "-n", "cat", path], self._timeout_seconds)
        if result.returncode != 0:
            detail = result.stderr.strip().splitlines()
            reason = detail[0] if detail else f"exit status {result.returncode}"
            raise PermissionError(
                f"{path}: not readable directly and `sudo -n cat` failed: {reason}"
            )
        return result.stdout

    def _resolve_db(self) -> Any:
        if self._db is None:
            self._db = self._db_factory()
        return self._db

    def _db_fetch(self, query: str, params: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
        """Every DB read the probe makes, under the SAME deadline as its subprocesses.

        ``timeout_seconds`` bounded ``systemctl`` and nothing else: a wedged or
        lock-blocked database could hang the whole probe indefinitely, and the
        injection hook's watchdog would then be the only thing that ended it —
        turning a slow query into "no live state this session". ``SET LOCAL``
        scopes the deadline to this statement's transaction, so it cannot leak
        onto a pooled connection a trading daemon reuses.
        """
        ms = max(1, int(self._timeout_seconds * 1000))
        rows: list[dict[str, Any]] = self._resolve_db().fetch_all_dicts(
            f"SET LOCAL statement_timeout = {ms};\n{query}", params
        )
        return rows

    def _db_identity(self) -> str:
        """``host:port/dbname`` of the handle in use — never the password.

        Carried in every DB-backed section because "which database?" is the
        first question a wrong number raises: the Mac dev box reaches a local
        ``sibyl_test`` on 5433, gmk reaches the docker ``sibyl-db-1`` on 5432,
        and a zero read from the former is not a fact about the latter.
        """
        config = getattr(self._db, "config", None)
        if config is None:
            return "?"
        host = getattr(config, "host", "?")
        port = getattr(config, "port", "?")
        dbname = getattr(config, "dbname", "?")
        return f"{host}:{port}/{dbname}"

    # ------------------------------------------------------------------
    # Units snapshot (shared by the units, flags and calendar sections)
    # ------------------------------------------------------------------

    def _units_snapshot(self) -> _UnitsSnapshot:
        if self._units_cache is not None:
            return self._units_cache
        snap = _UnitsSnapshot()
        for scope in _SCOPES:
            files = self._systemctl(scope, ["list-unit-files", "sibyl-*", "--no-legend", "--plain"])
            if files.timed_out or files.returncode != 0:
                snap.problems[scope] = _command_failure(files, "list-unit-files")
                continue
            loaded = self._systemctl(
                scope, ["list-units", "sibyl-*", "--all", "--no-legend", "--plain"]
            )
            if loaded.timed_out or loaded.returncode != 0:
                snap.problems[scope] = _command_failure(loaded, "list-units")
                continue
            file_names = set(parse_unit_names(files.stdout))
            snap.file_names[scope] = file_names
            names = sorted(file_names | set(parse_unit_names(loaded.stdout)))
            if not names:
                continue
            shown = self._systemctl(
                scope, ["show", *names, *[f"--property={prop}" for prop in _SHOW_PROPERTIES]]
            )
            if shown.timed_out or shown.returncode != 0:
                snap.problems[scope] = _command_failure(shown, "show")
                continue
            result = parse_show(shown.stdout, scope)
            snap.units.extend(result.units)
            snap.requested[scope] = len(names)
            if result.not_found:
                snap.not_found[scope] = sorted(result.not_found)
            if not result.anomalies.is_clean:
                snap.anomalies[scope] = result.anomalies
            # rc=0 is not the same as "answered" — see `_reconcile` for why this
            # counts RECORDS rather than differencing names (an alias answers
            # under its canonical `Id`, so a name diff invents holes on a healthy
            # manager). A `LoadState=not-found` record IS a record the manager
            # produced, so it counts as accounted for: this scope not having the
            # unit is a different fact, reported via `not_found`, not a hole.
            recon = _reconcile(
                names,
                {u.name for u in result.units} | set(result.not_found),
                len(result.units) + len(result.not_found),
                result.anomalies,
            )
            if recon.shortfall:
                snap.shortfall[scope] = recon.shortfall
                snap.unanswered[scope] = recon.unnamed
        snap.units.sort(key=lambda u: (u.name, u.scope))
        self._units_cache = snap
        return snap

    # ------------------------------------------------------------------
    # The probe
    # ------------------------------------------------------------------

    def run(self) -> list[Finding]:
        """One finding per requested section, in :data:`SECTIONS` order.

        Not a generator: a section builder that raises is a probe crash and must
        surface as ``ProbeResult.error`` via :func:`run_probes`, not be swallowed.
        """
        builders: dict[str, Callable[[], Finding]] = {
            "flags": self._flags,
            "units": self._units,
            "registry": self._registry,
            "ledger": self._ledger,
            "calendar": self._calendar,
        }
        return [builders[section]() for section in self._sections]

    # -- flags ----------------------------------------------------------

    def _flags(self) -> Finding:
        observed = self._observed()
        problems: dict[str, str] = {}  # part -> classified token
        detail: dict[str, str] = {}  # part -> full text (--json only)

        env_names: set[str] | None
        try:
            env_names = flag_names_from_env_file(self._read_file(self._env_file))
        except OSError as exc:
            env_names = None
            problems["env_file"] = classify_reason(exc)
            detail["env_file"] = f"{self._env_file}: {exc}"

        snap = self._units_snapshot()
        # A scope that did not answer shrinks the DENOMINATOR silently: the flags
        # it carries look absent and `units_examined` still reads as a clean
        # total. Any unreadable scope makes this section an ERROR, named.
        for scope, why in sorted(snap.problems.items()):
            problems[f"units_{scope}"] = classify_reason(why)
            detail[f"units_{scope}"] = f"{scope} scope: {why}"

        # Keyed by (scope, name): ~200 sibyl unit FILES exist in both scopes on
        # gmk, so a name alone cannot say which twin carried the flag.
        unit_names: dict[tuple[str, str], set[str]] = {}
        unreadable: dict[str, str] = {}
        unreadable_detail: dict[str, str] = {}
        running_with_pid = [u for u in snap.units if u.is_running and u.main_pid is not None]
        for unit in running_with_pid:
            path = f"{self._proc_root}/{unit.main_pid}/environ"
            try:
                unit_names[(unit.scope, unit.name)] = flag_names_from_environ(self._read_file(path))
            except OSError as exc:
                unreadable[_unit_key(unit.scope, unit.name)] = classify_reason(exc)
                unreadable_detail[_unit_key(unit.scope, unit.name)] = str(exc)

        seen: set[str] = set(env_names or set())
        for names in unit_names.values():
            seen |= names
        table: dict[str, dict[str, Any]] = {}
        for flag in sorted(seen):
            in_file = "unknown" if env_names is None else ("set" if flag in env_names else "unset")
            table[flag] = {
                "env_file": in_file,
                # --brief omits these rows and counts them; --json is local and
                # keeps them, so an operator can still see WHICH secret is set.
                "secret_named": is_secret_named(flag),
                "units": sorted(
                    _unit_key(scope, name)
                    for (scope, name), names in unit_names.items()
                    if flag in names
                ),
            }
        secret_count = sum(1 for row in table.values() if row["secret_named"])
        visible = {f: row for f, row in table.items() if not row["secret_named"]}

        severity = Severity.ERROR if problems else Severity.OK
        measured: dict[str, Any] = {
            "section": "flags",
            "observed_at": observed,
            "env_file": self._env_file,
            "env_file_readable": env_names is not None,
            "flags": table,
            "units_running": len(running_with_pid),
            "units_examined": len(unit_names),
            "units_unreadable": unreadable,
            "units_unreadable_detail": unreadable_detail,
            "secret_named_omitted": secret_count,
            "secret_name_markers": list(SECRET_NAME_MARKERS),
            "unmeasurable": problems,
            "unmeasurable_detail": detail,
            "unmeasurable_count": len(problems),
        }
        if problems:
            headline = f"flags: UNMEASURABLE in part ({', '.join(sorted(problems))})"
            inferred = (
                "Presence of a flag cannot be asserted or denied from this run: "
                + ", ".join(f"{part}={token}" for part, token in sorted(problems.items()))
                + ". A scope that did not answer removes its units from the denominator."
            )
        else:
            only_units = sorted(f for f, row in visible.items() if row["env_file"] == "unset")
            headline = (
                f"{len(visible)} SIBYL_* flags visible ({secret_count} secret-named omitted "
                f"from --brief), {len(unit_names)}/{len(running_with_pid)} running units read"
            )
            if only_units:
                inferred = (
                    f"Presence only, values never read. {len(only_units)} flag(s) are carried "
                    "by a running unit but absent from the env file. WHERE they came from is "
                    "not measured here — a unit Environment=/drop-in, a systemd generator and "
                    "an operator's exported shell all look identical from /proc; what IS "
                    "established is that a grep of /etc/sibyl/env alone would call them "
                    "'unset'."
                )
            else:
                inferred = (
                    "Presence only, values never read. Every visible flag is declared in the "
                    "env file."
                )
        return Finding(
            probe=self.name,
            severity=severity,
            headline=headline,
            measured=measured,
            inferred=inferred,
        )

    # -- units ----------------------------------------------------------

    def _units(self) -> Finding:
        observed = self._observed()
        snap = self._units_snapshot()
        by_scope = {scope: [u for u in snap.units if u.scope == scope] for scope in _SCOPES}
        running = [u for u in snap.units if u.is_running]
        failed = [u for u in snap.units if u.active_state == "failed"]
        timers_waiting = [u for u in snap.units if u.is_timer and u.active_state == "active"]
        classified = {scope: classify_reason(why) for scope, why in snap.problems.items()}
        measured: dict[str, Any] = {
            "section": "units",
            "observed_at": observed,
            "system_units": len(by_scope["system"]),
            "user_units": len(by_scope["user"]),
            "running_services": len(running),
            "failed_units": len(failed),
            "timers_active": len(timers_waiting),
            "both_scopes": snap.both_scopes,
            "units": [u.as_row() for u in snap.units],
            "unmeasurable": classified,
            "unmeasurable_detail": dict(snap.problems),
            # `unmeasurable_*` above is ONLY "scopes that did not answer". These
            # two are the other way a section is incomplete: the scope answered,
            # but part of its answer could not be placed. Per scope, because a
            # unit name alone cannot say which manager reported it.
            "show_records_unattributable_by_scope": {
                scope: a.unattributable for scope, a in sorted(snap.anomalies.items())
            },
            "show_blocks_split_on_id_by_scope": {
                scope: a.id_split_blocks for scope, a in sorted(snap.anomalies.items())
            },
            # The DENOMINATOR of system_units/user_units, per scope, and the two
            # ways a scope can answer rc=0 while leaving a hole in it: a unit it
            # has never heard of (`LoadState=not-found`) and a unit it named
            # nothing at all for. Both used to vanish, and a vanished unit
            # renders exactly like an idle one — issue #2178.
            "show_units_requested_by_scope": dict(sorted(snap.requested.items())),
            "load_state_not_found_by_scope": {
                scope: names for scope, names in sorted(snap.not_found.items())
            },
            "show_units_unaccounted_for_by_scope": dict(sorted(snap.shortfall.items())),
            "unanswered_count": sum(snap.shortfall.values()),
            # Best effort, not necessarily `unanswered_count` long: see
            # `_reconcile` — an aliased unit lands here though its record came.
            "unnamed_units_by_scope_best_effort": {
                scope: names for scope, names in sorted(snap.unanswered.items())
            },
            # Names this probe read in BOTH scopes that came back DIFFERENT.
            # Reported per scope, never reconciled: see
            # `_UnitsSnapshot.scope_disagreements`.
            "scope_disagreements": snap.scope_disagreements,
            "unmeasurable_count": len(snap.problems),
        }
        # Units missing from the table below are the same CLASS of fact whichever
        # branch fires, so — like `_anomaly_clause` — this rides on all of them
        # rather than being shadowed by a higher-ranking one. `scope_disagreements`
        # is deliberately NOT in here: it is not a hole in the census (both rows
        # are present and correct), so it goes in `measured` on every branch and
        # in prose only on the branch that would otherwise read as complete.
        missing_clause = _not_found_clause(snap.not_found)
        if not snap.measurable:
            return Finding(
                probe=self.name,
                severity=Severity.ERROR,
                headline="units: UNMEASURABLE (no systemd manager answered in either scope)",
                measured=measured,
                inferred=(
                    "No unit state was read; nothing here means 'all clear' — "
                    + ", ".join(f"{scope}={why}" for scope, why in sorted(classified.items()))
                    + ". Expected on a macOS dev box; on gmk it is a fault."
                ),
            )
        # A scope that did not answer outranks a scope that answered badly, so
        # this branch comes first — but it must not swallow the other fact: a
        # manager under enough stress to fail one scope is exactly when the
        # other scope's answer comes back malformed.
        if snap.problems:
            missing = ", ".join(sorted(snap.problems))
            return Finding(
                probe=self.name,
                severity=Severity.ERROR,
                headline=f"units: UNMEASURABLE in part ({missing} scope unreadable)",
                measured=measured,
                inferred=(
                    f"system_units + user_units = {len(snap.units)} units read from the other "
                    f"scope; the {missing} scope could not be read, so its units are absent "
                    "below, not inactive — "
                    + ", ".join(f"{s}={why}" for s, why in sorted(classified.items()))
                    + _anomaly_clause(snap.anomalies)
                    + missing_clause
                ),
            )
        # An answer with holes outranks an answer that was merely hard to parse:
        # a unit the manager never named is absent from the table, whereas an
        # `Id`-split block is present but possibly misfiled. Both are reported;
        # this one decides the headline.
        if snap.shortfall:
            return Finding(
                probe=self.name,
                severity=Severity.ERROR,
                headline=f"units: INCOMPLETE ({_unanswered_headline(snap.shortfall)})",
                measured=measured,
                inferred=(
                    f"Every scope's `systemctl show` exited 0, so this is not a command "
                    f"failure — it is an answer with holes. system_units + user_units = "
                    f"{len(snap.units)} counts only units the manager produced a record "
                    "for; show_units_unaccounted_for_by_scope units are UNMEASURED, and an "
                    "unmeasured unit renders here exactly like an idle one. Read no count "
                    "below as a census until unanswered_count is 0."
                    + _anomaly_clause(snap.anomalies)
                    + missing_clause
                ),
            )
        if snap.anomalies:
            return Finding(
                probe=self.name,
                severity=Severity.ERROR,
                headline=f"units: INCOMPLETE ({_anomaly_headline(snap.anomalies)})",
                measured=measured,
                inferred=(
                    f"system_units + user_units = {len(snap.units)} units WERE named and are "
                    "listed below — do not discard them; `LoadState=not-found` units are in "
                    "neither count and are named in load_state_not_found_by_scope."
                    + _anomaly_clause(snap.anomalies)
                    + missing_clause
                ),
            )
        collision = (
            f"{len(snap.both_scopes)} unit file(s) exist in BOTH scopes — a drop-in on one is a "
            "silent no-op on the twin"
            if snap.both_scopes
            else "no unit file exists in both scopes"
        )
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=(
                f"{len(by_scope['system'])} system + {len(by_scope['user'])} user sibyl units: "
                f"{len(running)} running, {len(failed)} failed, {len(timers_waiting)} timers active"
            ),
            measured=measured,
            inferred=(
                f"Live manager state, not the repo's unit files; {collision}"
                + missing_clause
                + _disagreement_clause(snap.scope_disagreements)
                + "."
            ),
        )

    # -- registry -------------------------------------------------------

    def _registry(self) -> Finding:
        observed = self._observed()
        process_backend = os.getenv("SIBYL_REGISTRY_BACKEND")
        try:
            registry = self._registry_factory()
            # Never guess 'json': a wrong backend label is exactly the claim this
            # section exists to settle, so an unreadable one says so.
            backend = str(getattr(registry, "_backend", None) or process_backend or "unknown")
            production: dict[str, dict[str, Any] | None] = {}
            for domain in DOMAINS:
                entry = registry.get_production(domain)
                production[domain] = (
                    {"model_id": entry.model_id, "version": entry.version} if entry else None
                )
            tagged = sum(
                1 for e in registry.list_all() if "dl_expert" in (getattr(e, "tags", None) or [])
            )
            gate_count = int(self._dl_count_fn())
        except Exception as exc:  # noqa: BLE001 - the section is unmeasurable, say so
            return Finding(
                probe=self.name,
                severity=Severity.ERROR,
                headline="registry: UNMEASURABLE",
                measured={
                    "section": "registry",
                    "observed_at": observed,
                    # The brief's backend caveat names the host it ran ON. It
                    # cannot say "not <the fleet host>": `backend` falls back to
                    # "unknown" when `_backend` is unreadable, so the caveat is
                    # reachable ON that host, where the claim would be false.
                    "host": self.hostname,
                    "process_registry_backend": process_backend,
                    "domains": list(DOMAINS),
                    "unmeasurable": [classify_reason(exc)],
                    "unmeasurable_detail": [f"{type(exc).__name__}: {exc}"],
                    "unmeasurable_count": 1,
                },
                inferred=(
                    "No production model or dl_expert count could be read; "
                    "'None' below would be a lie, so nothing is listed."
                ),
            )
        measured: dict[str, Any] = {
            "section": "registry",
            "observed_at": observed,
            "host": self.hostname,
            "backend": backend,
            "process_registry_backend": process_backend,
            "production": production,
            "dl_expert_tagged": tagged,
            "dl_expert_gate_count": gate_count,
            "unmeasurable": [],
            "unmeasurable_detail": [],
            "unmeasurable_count": 0,
        }
        with_prod = sorted(d for d, e in production.items() if e is not None)
        caveat = ""
        if backend != "pg":
            caveat = (
                f" Backend is {backend!r} in THIS process on {self.hostname} — the production "
                "daemons run SIBYL_REGISTRY_BACKEND=pg from /etc/sibyl/env, so what is listed "
                "here is this process's own registry, not the pg registry they read. Naming a "
                "machine this is NOT would be the wrong claim: an unreadable `_backend` renders "
                "this same caveat ON the production box."
            )
        elif gate_count != tagged:
            caveat = (
                f" count_dl_experts() returned {gate_count} against {tagged} tagged rows — the "
                "two reads DISAGREE. This run did not establish why; count_dl_experts() fails "
                "closed to 0 on error, but a different tag predicate would look the same."
            )
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=(
                f"registry[{backend}]: production model in {len(with_prod)}/{len(DOMAINS)} "
                f"domains, {gate_count} dl_expert (gate count)"
            ),
            measured=measured,
            inferred=(
                "'production' is the paper @production pointer, not a live-validation claim."
                + caveat
            ),
        )

    # -- ledger ---------------------------------------------------------

    def _ledger(self) -> Finding:
        observed = self._observed()
        unmeasurable = self._ledger_unmeasurable()
        if unmeasurable is not None:
            return unmeasurable
        expected = list(DOMAINS)
        rows = self._db_fetch(_LEDGER_EXPECTED_SQL, (expected,))
        extra = self._db_fetch(_LEDGER_UNEXPECTED_SQL, (expected,))
        truncated = len(extra) > _MAX_LEDGER_DOMAIN_ROWS
        extra = extra[:_MAX_LEDGER_DOMAIN_ROWS]
        db_now = next((r.get("db_now") for r in (*rows, *extra) if r.get("db_now")), None)
        if db_now is None:
            probe_now = self._db_fetch(_DB_NOW_SQL)
            db_now = probe_now[0].get("db_now") if probe_now else None

        by_domain: dict[str, dict[str, Any]] = {}
        for row in (*rows, *extra):
            domain = str(row.get("domain") or "?")
            by_domain[domain] = {
                "rows": _coerce_int(row.get("rows")),
                "settled": _coerce_int(row.get("settled")),
                # `active_open`, not `unsettled`: a quarantined row is excluded
                # from every scoreboard read, so counting it open makes a domain
                # look permanently mid-settlement and can never resolve.
                "active_open": _coerce_int(row.get("active_open")),
                "quarantined": _coerce_int(row.get("quarantined")),
                "oldest_open_predicted_at": _stamp(row.get("oldest_open_predicted_at")),
                "newest_predicted_at": _stamp(row.get("newest_predicted_at")),
                "newest_settled_live": _stamp(row.get("newest_settled_live")),
                "newest_settled_reconciler": _stamp(row.get("newest_settled_reconciler")),
            }
        # The left join, in Python: every expected domain appears, zeros and all.
        domains = sorted(set(expected) | set(by_domain))
        table = {d: by_domain.get(d, dict(_EMPTY_LEDGER_ROW)) for d in domains}
        zero_rows = [d for d in domains if table[d]["rows"] == 0]
        never_settled = [d for d in domains if table[d]["rows"] > 0 and table[d]["settled"] == 0]
        quarantined_only = [d for d in domains if table[d]["quarantined"] and table[d]["rows"] > 0]
        total_rows = sum(t["rows"] for t in table.values())
        total_settled = sum(t["settled"] for t in table.values())
        total_quarantined = sum(t["quarantined"] for t in table.values())
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=(
                f"alpha_event_ledger: {total_rows} non-backtest rows, {total_settled} settled, "
                f"{total_quarantined} quarantined, {len(zero_rows)} domain(s) with zero rows"
            ),
            measured={
                "section": "ledger",
                "observed_at": observed,
                "host": self.hostname,
                "database": self._db_identity(),
                "db_now": _stamp(db_now),
                "population_filter": _LEDGER_POPULATION,
                "expected_domains": expected,
                "domains": table,
                "domains_with_zero_rows": zero_rows,
                "domains_with_rows_but_no_settlement": never_settled,
                "domains_with_quarantined_rows": quarantined_only,
                "unexpected_domains_examined": len(extra),
                "truncated": truncated,
                "unmeasurable": [],
                "unmeasurable_detail": [],
                "unmeasurable_count": 0,
            },
            inferred=(
                "Zero-row domains are listed explicitly because a GROUP BY cannot see them, and "
                "every EXPECTED domain is aggregated without a LIMIT so none is ever synthesised "
                "as a zero. `open` excludes quarantined rows; `live` and `recon` split the last "
                "settlement by settle_reason, because a live sweep that has stopped still looks "
                "alive if the reconciler's back-fills are mixed into one MAX. A zero settled "
                "count is a fact about the ledger, not a verdict on the settle path — check the "
                "calendar section before calling anything 'dead'."
            ),
        )

    def _ledger_unmeasurable(self) -> Finding | None:
        """Prove the database and the table are reachable, or say why not."""
        observed = self._observed()
        reason: str | None = None
        # The EXCEPTION, kept alongside the human string. `classify_reason` was
        # handed the formatted line — which is a str, so the exception-TYPE table
        # never ran and a bare `ConnectionRefusedError` (empty `str()`) landed in
        # `other`. `TimeoutError` survived only because "timeout" is a substring
        # of "timeouterror" in the formatted text.
        cause: Any = None
        try:
            present = self._db_fetch(_TABLE_PRESENT_SQL, (_LEDGER_TABLE,))
            if not present or not present[0].get("table_present"):
                reason = f"{_LEDGER_TABLE} does not exist in this database"
                cause = reason
        except Exception as exc:  # noqa: BLE001 - unreachable is a location
            reason = f"database unreachable ({type(exc).__name__}: {exc})"
            cause = exc
        if reason is None:
            return None
        token = classify_reason(cause)
        return Finding(
            probe=self.name,
            severity=Severity.ERROR,
            headline="ledger: UNMEASURABLE",
            measured={
                "section": "ledger",
                "observed_at": observed,
                "host": self.hostname,
                "database": self._db_identity(),
                "domains": list(DOMAINS),
                "rows_examined": 0,
                # The token, never the detail: an exception string here carries
                # the DB host, port and user into a prompt that leaves the box.
                "unmeasurable": [token],
                "unmeasurable_detail": [reason],
                "unmeasurable_count": 1,
            },
            inferred=(
                "No per-domain counts were read. A reader must not infer zero rows from "
                f"this — the read failed with {token} (full text in --json)."
            ),
        )

    # -- calendar -------------------------------------------------------

    def _calendar(self) -> Finding:
        observed = self._observed()
        now = self._now()
        problems: dict[str, str] = {}  # part -> classified token
        detail: dict[str, str] = {}  # part -> full text (--json only)
        measured: dict[str, Any] = {
            "section": "calendar",
            "observed_at": observed,
            # The brief's DB caveat names the host a loopback handle is local TO.
            "host": self.hostname,
        }

        def fail(part: str, exc: Any) -> None:
            problems[part] = classify_reason(exc)
            detail[part] = (
                f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else (str(exc))
            )

        civil: dict[str, str] = {}
        try:
            from zoneinfo import ZoneInfo

            for key, zone in _CIVIL_ZONES:
                civil[key] = now.astimezone(ZoneInfo(zone)).date().isoformat()
        except Exception as exc:  # noqa: BLE001 - missing tzdata is a host fact
            fail("civil_day", exc)
        measured["now_utc"] = now.astimezone(UTC).isoformat(timespec="seconds")
        measured["civil_day"] = civil

        nfl: dict[str, Any] = {}
        try:
            league = " WHERE league = 'NFL'" if self._games_has_league() else ""
            agg = self._db_fetch(_NFL_FUTURE_SQL.format(table=_GAMES_TABLE, where=league))
            head = agg[0] if agg else {}
            nfl = {
                "database": self._db_identity(),
                "db_now": _stamp(head.get("db_now")),
                "future_games": _coerce_int(head.get("future_games")),
                "next_kickoff": _stamp(head.get("next_kickoff")),
                # A schedule table nobody has re-ingested since June looks
                # exactly like an offseason if all you have is future_games=0.
                "max_kickoff": _stamp(head.get("max_kickoff")),
                "schedule_ingested_at": _stamp(head.get("schedule_ingested_at")),
                "league_filtered": bool(league),
            }
            if nfl["future_games"]:
                rows = self._db_fetch(
                    _NFL_NEXT_SQL.format(
                        table=_GAMES_TABLE,
                        league=" AND league = 'NFL'" if league else "",
                    )
                )
                if rows:
                    nfl["season"] = rows[0].get("season")
                    nfl["week"] = rows[0].get("week")
                    nfl["game_id"] = rows[0].get("game_id")
        except Exception as exc:  # noqa: BLE001 - no DB here is a location
            fail("nfl_kickoff", exc)
        measured["nfl"] = nfl

        fomc: dict[str, Any] = {}
        try:
            dates = self._fomc_dates if self._fomc_dates is not None else _default_fomc_dates()
            future = sorted(d for d in dates if d > now)
            fomc = {
                "next": _stamp(future[0]) if future else None,
                "calendar_last_entry": _stamp(max(dates)) if dates else None,
                "source": "sibyl.domains.shared.calendar.FOMC_DATES",
            }
            if dates and not future:
                # "next FOMC: none" read as OK is a hard-coded table that has run
                # out, not a fact about the Fed. An exhausted calendar is the
                # INSTRUMENT being out of date, which is what ERROR means here.
                problems["fomc"] = "calendar_exhausted"
                detail["fomc"] = (
                    f"every FOMC_DATES entry is in the past (last {_stamp(max(dates))}); "
                    "the table needs extending before any 'next FOMC' claim"
                )
        except Exception as exc:  # noqa: BLE001
            fail("fomc", exc)
        measured["fomc"] = fomc

        snap = self._units_snapshot()
        timers: dict[str, list[dict[str, Any]]] = {}
        if snap.measurable:
            for name in RETRAIN_TIMERS:
                timers[name] = [u.as_row() for u in snap.units if u.name == name]
        else:
            problems["retrain_timers"] = classify_reason("; ".join(snap.problems.values()))
            detail["retrain_timers"] = "units section unmeasurable: " + "; ".join(
                snap.problems.values()
            )
        measured["retrain_timers"] = timers
        # A timer read as "ABSENT in both scopes" when one scope never answered:
        # the renderer needs to know which scopes were actually LOOKED at.
        measured["scopes_read"] = [s for s in _SCOPES if s not in snap.problems]
        measured["scopes_unreadable"] = sorted(snap.problems)
        measured["unmeasurable"] = problems
        measured["unmeasurable_detail"] = detail
        measured["unmeasurable_count"] = len(problems)

        if problems:
            return Finding(
                probe=self.name,
                severity=Severity.ERROR,
                headline=f"calendar: UNMEASURABLE in part ({', '.join(sorted(problems))})",
                measured=measured,
                inferred=(
                    "The parts listed under `unmeasurable` were not read; the others are real. "
                    "Do not date an event from a part that is missing."
                ),
            )
        absent_timers = sorted(n for n, rows in timers.items() if not rows)
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=(
                f"calendar: next NFL kickoff {nfl.get('next_kickoff') or 'none scheduled'}, "
                f"next FOMC {fomc.get('next') or 'beyond calendar'}"
            ),
            measured=measured,
            inferred=(
                "Season and meeting dates are why a zero settled count can be a schedule fact "
                "rather than a dead settle path. `max_kickoff` and `schedule_ingested_at` are "
                "here so a STALE schedule table can be told from an offseason."
                + (
                    f" Retrain timer(s) not present in the scope(s) read: "
                    f"{', '.join(absent_timers)}."
                    if absent_timers
                    else ""
                )
            ),
        )

    def _games_has_league(self) -> bool:
        """Does ``public.games`` carry a ``league`` column?

        It does not in this checkout's schema (``domains/nfl/ingestion/
        schema.sql`` — ``games`` IS the NFL schedule table), but a future
        multi-league table would silently widen the count, so the filter is
        applied when the column is there and never guessed at when it is not.
        """
        if self._games_league_cache is None:
            try:
                rows = self._db_fetch(_COLUMN_PRESENT_SQL, ("public", "games", "league"))
                self._games_league_cache = bool(rows and rows[0].get("column_present"))
            except Exception:  # noqa: BLE001 - unknown means "do not filter"
                self._games_league_cache = False
        return self._games_league_cache


def _command_failure(result: CommandResult, verb: str) -> str:
    if result.timed_out:
        return f"systemctl {verb} timed out"
    detail = result.stderr.strip().splitlines()
    return f"systemctl {verb}: {detail[0] if detail else f'exit status {result.returncode}'}"


def sections_from(findings: Iterable[Finding]) -> dict[str, Finding]:
    """Index findings by their ``measured['section']``. Rendering helpers use this."""
    return {str(f.measured.get("section")): f for f in findings if "section" in f.measured}
