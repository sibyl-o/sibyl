"""The ``units`` probe: systemd unit memory against the cap the unit declares.

WHICH INCIDENT THIS WOULD HAVE CAUGHT. On 2026-07-31 ``sibyl-paper-crypto``
reached 12,888,528 kB (~12.3 GiB) on a 58 GB box while its unit declared
``MemoryMax=infinity``. Nothing bounded it, so when a DL retrain job asked for
24 GB the kernel OOM killer picked a victim — and the victim was the retrain,
not the leak. 23 of the 25 ``sibyl-paper-*.service`` units shipped in
``deploy/systemd-user/`` declare no ``MemoryMax`` at all, so the same trap was
armed on almost every long-running daemon.

The question this answers is "which long-running daemons can eat the host?",
and it is answerable in one second from two read-only ``systemctl`` calls. The
reason it took hours instead is that nobody had an instrument pointed at the
ratio of *usage* to *declared cap*.

It reads the LIVE manager rather than the unit files in this checkout, because
a drop-in under ``/etc/systemd/user/<unit>.d/`` can add a cap that the repo copy
does not show — and the reverse, a repo cap that was never installed, is the
failure mode that actually bites. Live state is the truth; the file is a claim.

Per the :mod:`sibyl.doctor.probe` contract every derived number (a percentage,
a ratio, a GiB rendering) lives in ``inferred`` and names the ``measured`` keys
it was computed from, so a reader can redo the arithmetic instead of trusting
it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from sibyl.doctor.probe import Finding, Severity, SkipProbe

# systemd's "unset" sentinel for the byte-valued cgroup properties. Older
# releases print the raw integer where newer ones print "infinity", and a probe
# that took it at face value would report an 18-exabyte cap as a real limit.
_UINT64_MAX = 2**64 - 1

# A unit with no cap is only CRITICAL once it is big enough to matter. "Big"
# is expressed as a share of host RAM rather than an absolute, because the
# question is whether this one unit can starve the box — 12 GiB is a rounding
# error on a 512 GB server and a third of the gmk NucBox.
_LARGE_SHARE_OF_HOST = 0.10

# Fallback for the case where /proc/meminfo could not be read. Deliberately
# generous: without MemTotal we cannot say what share of the host this is, so
# we only escalate on a size that is alarming on any plausible box.
_LARGE_ABSOLUTE_BYTES = 4 * 1024**3

# A capped unit this close to its ceiling is about to be OOM-killed by the
# cgroup, which is the *designed* outcome but still an event worth predicting.
_HOT_SHARE_OF_CAP = 0.80

# Below this much free memory the host is one allocation away from an OOM kill,
# which changes how urgently the per-unit findings should be read.
_LOW_HEADROOM_SHARE = 0.10

# The hard rule from the probe contract, made mechanical. `sibyl doctor` runs on
# boxes that are already unhealthy, so the probe must be incapable of issuing a
# systemctl verb that changes state, not merely careful not to.
_READ_ONLY_VERBS = frozenset({"show", "list-units"})

# The two systemd managers. They are SEPARATE instruments with separate unit
# namespaces, and on gmk they disagree: `sibyl-dashboard.service` is
# active/running under `--user` and `LoadState=not-found` under system scope,
# both answered rc=0 (captured 2026-09-12, both fixtures in
# tests/unit/doctor/fixtures/). So every reading has to carry the scope it came
# from — a count without one is not a fact about the host.
_SCOPES = ("system", "user")


@dataclass(frozen=True)
class CommandResult:
    """What the injected command runner hands back.

    Structurally a subset of :class:`subprocess.CompletedProcess`, plus an
    explicit ``timed_out`` flag: a systemctl that hangs is a diagnosis in its
    own right (it is what a wedged manager looks like), so it must be
    distinguishable from a systemctl that answered with an error.
    """

    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


Runner = Callable[[list[str], float], CommandResult]


class ShowAnomalies(NamedTuple):
    """What a ``systemctl show`` answer contained that could not be trusted.

    Two DIFFERENT failures, kept apart because they mislead in opposite ways:
    an unattributable block is a unit missing from the census, while an
    ``Id``-split block is a census whose per-unit ATTRIBUTION is unreliable.
    Both are counts, never silence — the whole of issue #2172 is that a reading
    the parser could not place simply disappeared.
    """

    #: Blocks that produced no record carrying a usable ``Id``: no ``Id`` line,
    #: an empty ``Id=``, or no ``key=value`` line at all. Each is at least one
    #: unit this parser is not reporting on.
    unattributable: int = 0
    #: Blocks that had to be cut at an ``Id`` because the blank-line separator
    #: was absent. The cut lands AFTER the leading properties of the following
    #: unit unless ``Id`` happens to be printed first, so per-unit attribution
    #: from such a block is best-effort — see :func:`split_show_records`.
    id_split_blocks: int = 0

    @property
    def is_clean(self) -> bool:
        return not (self.unattributable or self.id_split_blocks)


class ShowRecords(NamedTuple):
    """Named property maps, plus what the same answer could not yield."""

    records: list[dict[str, str]]
    anomalies: ShowAnomalies


def split_show_records(stdout: str) -> ShowRecords:
    """Split a multi-unit ``systemctl show`` answer into one property map per unit.

    Returns the records that carry a usable ``Id`` and a :class:`ShowAnomalies`
    describing what the same answer could not yield. The anomalies are returned
    rather than dropped because a block the parser cannot place is a unit the
    caller is not measuring, and an unmeasured unit that vanishes reads as a
    healthy one.

    WHY NOT SPLIT ON ``Id``. systemd prints each unit's properties in ITS
    order, not the order they were requested, and omits properties the unit
    type has no value for — so ``Id`` lands mid-block, AFTER a service's
    ``MainPID``/``MemoryCurrent`` or a timer's ``NextElapseUSecRealtime``.
    Verbatim from gmk (systemd 257.13-1~deb13u1), 2026-09-10 — ``Id`` is the
    5th of 7 lines, ``SubState`` is last::

        MainPID=9942
        MemoryCurrent=9812504576
        MemoryHigh=infinity
        MemoryMax=infinity
        Id=sibyl-dashboard.service
        ActiveState=active
        SubState=running

    Closing a record at "the next ``Id``" therefore hands each unit's LEADING
    properties to the unit BEFORE it: on this dump it gave ``sibyl-dashboard``
    the next daemon's pid and RSS and made the 9.8 GB reading disappear
    entirely (issue #2172; the same bug was caught and fixed in the ``state``
    probe during PR #2171). Units are separated by a blank line, which is the
    boundary used here.

    THE ``Id`` BOUNDARY IS STILL IN HERE, and it fires PER BLOCK — whenever one
    blank-line-delimited block carries two ``Id`` lines, not only when the whole
    answer has no blank lines. That is the only way to get anything at all out
    of an answer whose separators are missing, and it is correct when ``Id`` is
    printed first; on gmk's order it is the #2172 misattribution. The parser
    cannot tell which, so it does not guess: every such block is counted in
    ``anomalies.id_split_blocks`` and the callers report it rather than serving
    the result as a measurement.
    """
    blocks = [b for b in re.split(r"\n\s*\n", stdout.strip()) if b.strip()]
    records: list[dict[str, str]] = []
    unattributable = 0
    id_split_blocks = 0
    for block in blocks:
        in_block: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for line in block.splitlines():
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key == "Id" and "Id" in current:
                # This block carries more than one Id, so the blank-line
                # separator is missing here. Cut at the Id and flag it below.
                in_block.append(current)
                current = {}
            current[key] = value
        if current:
            in_block.append(current)
        if len(in_block) > 1:
            id_split_blocks += 1
        named = [record for record in in_block if record.get("Id", "")]
        if in_block:
            unattributable += len(in_block) - len(named)
        else:
            # No `key=value` line at all. It still counts: it is output this
            # parser threw away, and #2172 is what throwing output away costs.
            unattributable += 1
        records.extend(named)
    return ShowRecords(records, ShowAnomalies(unattributable, id_split_blocks))


def _default_runner(argv: list[str], timeout_seconds: float) -> CommandResult:
    """Shell out, read-only, converting every failure mode into a result.

    Imports are local because ``sibyl doctor`` is a CLI and ``subprocess``
    drags in ``signal``/``selectors`` that a probe which skips on this host
    never needs.
    """
    import shutil
    import subprocess

    if shutil.which(argv[0]) is None:
        return CommandResult(127, stderr=f"{argv[0]}: not found on PATH")
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, read-only verbs
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        # PATH changed under us between which() and exec.
        return CommandResult(127, stderr=f"{argv[0]}: not found on PATH")
    except subprocess.TimeoutExpired:
        return CommandResult(-1, stderr=f"timed out after {timeout_seconds}s", timed_out=True)
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


@dataclass(frozen=True)
class _UnitMemory:
    """One unit's raw properties, exactly as the manager reported them."""

    unit: str
    active_state: str
    sub_state: str
    main_pid: int | None
    current_raw: str  # kept verbatim so an absent reading can be quoted, not guessed
    current_bytes: int | None  # None == the manager is not accounting for it
    max_raw: str  # the literal systemd value, e.g. "infinity" or "2147483648"
    max_bytes: int | None  # None == uncapped
    high_raw: str
    high_bytes: int | None
    # The manager's own verdict on whether it HAS this unit. Without it, a name
    # this scope has no unit loaded for is byte-for-byte an idle one — see
    # :attr:`is_phantom`.
    load_state: str = ""

    @property
    def is_running(self) -> bool:
        return self.active_state == "active" and self.sub_state == "running"

    @property
    def is_phantom(self) -> bool:
        """This manager LISTED the name but has no unit loaded for it.

        ``systemctl show`` answers, for a name the scope does not have,
        ``ActiveState=inactive``, ``SubState=dead``, ``MemoryCurrent=[not set]``
        and rc=0 — identical in every OTHER property this probe requests to a
        healthy stopped unit. ``LoadState`` is the only property that separates
        them, which is why it is now requested. Verbatim from gmk, 2026-09-16,
        using this probe's exact ``-p`` list::

            $ systemctl --user show postgresql.service -p Id -p MemoryCurrent \\
                  -p MemoryMax -p MemoryHigh -p ActiveState -p SubState -p MainPID
            MainPID=0
            MemoryCurrent=[not set]
            MemoryHigh=infinity
            MemoryMax=infinity
            Id=postgresql.service
            ActiveState=inactive
            SubState=dead

        That unit is ``LoadState=not-found`` in that manager, and the user
        manager really does list six such services on gmk today. Before
        ``LoadState`` was requested such a name landed in
        ``units_matching_prefix`` as a real unit and the section read
        ``0 of 1 sibyl units are running`` — a green NOTE for a unit the manager
        does not have. That is issue #2178, in the probe #2178 is about.
        """
        return self.load_state == "not-found"


def _parse_bytes(raw: str) -> int | None:
    """Turn a systemd byte-valued property into an int, or None if unset.

    ``infinity``, ``[not set]`` and the UINT64_MAX sentinel all mean "no value
    here". Returning 0 for those would be the exact error this probe exists to
    prevent: an absent measurement rendered as a measured zero.
    """
    value = raw.strip()
    if not value or value in {"infinity", "[not set]", "-"}:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    if parsed >= _UINT64_MAX:
        return None
    return parsed


def _scope_prefix(scope: str) -> str:
    """The systemctl invocation for a scope, for quoting a re-runnable command."""
    return "systemctl --user" if scope == "user" else "systemctl"


class Reconciliation(NamedTuple):
    """How much of a ``show`` answer went missing, and — best effort — which units."""

    #: Requested units minus records accounted for. THE fact; 0 means complete.
    shortfall: int
    #: Requested names no record echoed. Best effort, NOT the shortfall: under
    #: aliasing a name can appear here while its record did arrive (see
    #: :func:`_reconcile`), which is exactly why it does not drive the verdict.
    unnamed: list[str]
    #: The request list, de-duplicated, in the order it was issued.
    requested: list[str]


def _reconcile(
    requested: list[str],
    answered_names: set[str],
    named_records: int,
    anomalies: ShowAnomalies,
) -> Reconciliation:
    """Reconcile units ASKED ABOUT against records the manager ACCOUNTED FOR.

    THE `show` EXITED 0 — WHICH IS NOT THE SAME AS ANSWERING. A manager can
    exit 0 having emitted fewer records than arguments, or none at all: on gmk,
    ``systemctl --user show sibyl-dashboard.service --property=NoSuchProperty``
    exits 0 with zero bytes. Before this check those blocks simply were not
    there — an empty parse walked into ``_assess`` and came back out as
    ``units_matching_prefix=0, units_running=0``, "no running daemon can eat
    the host" from an instrument that saw no daemon at all (issue #2178).
    ``anomalies`` cannot catch it: the splitter counts only what it WAS given,
    and here the bytes never arrived.

    COUNTED ON RECORDS, NOT ON NAMES, and that is the whole subtlety.
    ``systemctl show`` emits exactly one record per argument, but the ``Id`` it
    answers with is the unit's CANONICAL name — ask about an alias and you get
    the target's ``Id`` back. Verbatim from gmk (2026-09-12)::

        $ systemctl show default.target --property=Id --property=Names
        Id=multi-user.target
        Names=multi-user.target runlevel4.target runlevel2.target default.target runlevel3.target

    A name-set difference would therefore call ``default.target`` "unanswered"
    on a manager that answered it perfectly. Since ERROR pages here (``Severity``
    ranks ERROR above CRITICAL and ``_UNATTENDED_FAIL_FROM`` is CRITICAL), that
    is a false page — the #2178 defect pointed the other way. Counting records
    is immune to it: the alias still produced its one record.

    ``anomalies.unattributable`` blocks count as accounted for. They ARE records
    the manager emitted; that they could not be placed is a separate fact, and
    :meth:`UnitsProbe._unreadable_show_finding` already reports it. Without this
    term one lost ``Id`` would be reported twice, as an anomaly AND as a hole.
    """
    unique = list(dict.fromkeys(requested))
    accounted = named_records + anomalies.unattributable
    shortfall = max(0, len(unique) - accounted)
    unnamed = [name for name in unique if name not in answered_names] if shortfall else []
    return Reconciliation(shortfall, unnamed, unique)


def _gib(num_bytes: float) -> str:
    return f"{num_bytes / 1024**3:.2f} GiB"


def _count(n: int, noun: str) -> str:
    """Pluralise a count. Incident output gets read fast; "1 units" snags the eye."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


class UnitsProbe:
    """Compare each sibyl unit's memory, in ONE named scope, with the cap it declares.

    ``scope`` defaults to ``"user"`` — where the long-running sibyl daemons
    live — and every finding carries it. It is a constructor argument rather
    than a constant because the two managers answer differently for the same
    unit name and both answer rc=0, so a reading with no scope on it cannot be
    checked (issue #2178).
    """

    name = "units"
    summary = "systemd unit memory usage versus declared MemoryMax"

    def __init__(
        self,
        *,
        prefixes: tuple[str, ...] = ("sibyl-",),
        timeout_seconds: float = 5.0,
        meminfo_path: str = "/proc/meminfo",
        scope: str = "user",
        runner: Runner | None = None,
    ) -> None:
        # The timeout is short on purpose. An unhealthy box is exactly when
        # systemctl blocks on a busy manager, and a diagnostic that hangs
        # during an incident is worse than one that reports "it hung".
        if scope not in _SCOPES:
            raise ValueError(f"scope must be one of {_SCOPES}, got {scope!r}")
        self._prefixes = prefixes
        self._timeout_seconds = timeout_seconds
        self._meminfo_path = meminfo_path
        self._scope = scope
        self._runner: Runner = runner if runner is not None else _default_runner

    # ------------------------------------------------------------------
    # Command plumbing
    # ------------------------------------------------------------------

    @property
    def _scope_args(self) -> list[str]:
        """``--user`` for the user manager, nothing for the system one."""
        return ["--user"] if self._scope == "user" else []

    def _scope_prefix(self) -> str:
        """How this probe's systemctl invocation reads, for quoting in findings."""
        return _scope_prefix(self._scope)

    def _run(self, argv: list[str]) -> CommandResult:
        verbs = [arg for arg in argv[1:] if not arg.startswith("-")]
        if not verbs or verbs[0] not in _READ_ONLY_VERBS:
            raise AssertionError(
                f"units probe attempted a non-read-only command: {argv!r}. "
                f"Allowed verbs: {sorted(_READ_ONLY_VERBS)}."
            )
        return self._runner(argv, self._timeout_seconds)

    def _list_units(self) -> CommandResult:
        return self._run(
            [
                "systemctl",
                *self._scope_args,
                "list-units",
                "--type=service",
                "--all",
                "--no-legend",
                "--no-pager",
            ]
        )

    def _show_units(self, units: list[str]) -> CommandResult:
        # One call for every unit rather than one call each: fewer chances to
        # hang, and a single timeout budget. `Id` is requested because it is the
        # only property that NAMES the unit a block belongs to — it is not the
        # record boundary (systemd prints it mid-block; see
        # :func:`split_show_records`), and asking for it does not fix its
        # position. This `-p` list is the one recorded in
        # tests/unit/doctor/fixtures/README.md as the fixture's capture command;
        # a test asserts the two still agree.
        return self._run(
            [
                "systemctl",
                *self._scope_args,
                "show",
                *units,
                "-p",
                "Id",
                "-p",
                "LoadState",
                "-p",
                "MemoryCurrent",
                "-p",
                "MemoryMax",
                "-p",
                "MemoryHigh",
                "-p",
                "ActiveState",
                "-p",
                "SubState",
                "-p",
                "MainPID",
            ]
        )

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------

    def _matching_unit_names(self, stdout: str) -> tuple[list[str], int]:
        """Extract ``sibyl-*.service`` names; also return the total lines seen.

        The total is reported even when nothing matches, so "no sibyl units
        here" is distinguishable from "systemctl returned nothing".
        """
        names: list[str] = []
        total = 0
        for line in stdout.splitlines():
            # Some systemd versions prefix failed units with a status bullet
            # even under --no-legend.
            token = line.strip().lstrip("*●○ ").split(" ", 1)[0]
            if not token.endswith(".service"):
                continue
            total += 1
            if token.startswith(self._prefixes):
                names.append(token)
        return names, total

    def _parse_show(self, stdout: str) -> tuple[list[_UnitMemory], ShowAnomalies]:
        """Per-unit readings, plus what the same answer could not be read for."""
        records, anomalies = split_show_records(stdout)

        parsed: list[_UnitMemory] = []
        for record in records:
            current_raw = record.get("MemoryCurrent", "")
            max_raw = record.get("MemoryMax", "")
            high_raw = record.get("MemoryHigh", "")
            main_pid = _parse_bytes(record.get("MainPID", ""))
            parsed.append(
                _UnitMemory(
                    unit=record["Id"],
                    load_state=record.get("LoadState", ""),
                    active_state=record.get("ActiveState", ""),
                    sub_state=record.get("SubState", ""),
                    main_pid=main_pid or None,
                    current_raw=current_raw,
                    current_bytes=_parse_bytes(current_raw),
                    max_raw=max_raw,
                    max_bytes=_parse_bytes(max_raw),
                    high_raw=high_raw,
                    high_bytes=_parse_bytes(high_raw),
                )
            )
        return parsed, anomalies

    def _read_meminfo(self) -> dict[str, int]:
        """Read MemTotal/MemAvailable in the kB the kernel actually prints.

        No unit conversion happens here — the raw kB go into ``measured`` under
        a key that says kB, and any byte-space arithmetic is shown in
        ``inferred``.
        """
        wanted = {"MemTotal", "MemAvailable"}
        found: dict[str, int] = {}
        try:
            with open(self._meminfo_path, encoding="utf-8") as handle:
                for line in handle:
                    key, _, rest = line.partition(":")
                    if key not in wanted:
                        continue
                    parts = rest.split()
                    if parts and parts[0].isdigit():
                        found[key] = int(parts[0])
                    if len(found) == len(wanted):
                        break
        except OSError:
            return {}
        return found

    # ------------------------------------------------------------------
    # The probe itself
    # ------------------------------------------------------------------

    def run(self) -> list[Finding]:
        """Return findings; raise :class:`SkipProbe` if there is no user manager.

        Deliberately not a generator: ``SkipProbe`` must surface when ``run()``
        is called, not later when something happens to iterate the result.
        """
        listing = self._list_units()
        if listing.timed_out:
            # A hang is not "cannot run here" — it is a symptom, and reporting
            # it as SKIPPED would hide the most alarming thing on the box.
            return [
                Finding(
                    probe=self.name,
                    severity=Severity.WARN,
                    headline=f"{self._scope_prefix()} list-units did not answer",
                    measured={
                        "scope": self._scope,
                        "command": f"{self._scope_prefix()} list-units --type=service --all",
                        "timeout_seconds": self._timeout_seconds,
                        "stderr": listing.stderr.strip(),
                    },
                    inferred=(
                        "No unit memory could be read. A manager that does not "
                        "answer within timeout_seconds is itself a symptom — it "
                        "is what a box under memory pressure looks like from here."
                    ),
                    remedy=(
                        "Retry once; if it hangs again, check `systemd-cgtop --user` "
                        "and the journal for OOM kills before trusting any other probe."
                    ),
                )
            ]
        if listing.returncode != 0:
            reason = listing.stderr.strip().splitlines()
            detail = reason[0] if reason else f"exit status {listing.returncode}"
            raise SkipProbe(
                f"no systemd {self._scope} manager reachable here ({detail}) "
                "— expected on macOS dev boxes"
            )

        unit_names, services_listed = self._matching_unit_names(listing.stdout)
        meminfo = self._read_meminfo()
        mem_total_kb = meminfo.get("MemTotal")
        mem_available_kb = meminfo.get("MemAvailable")

        if not unit_names:
            other = next(s for s in _SCOPES if s != self._scope)
            return [
                Finding(
                    probe=self.name,
                    severity=Severity.NOTE,
                    headline=f"no sibyl units in the {self._scope} scope of this host",
                    measured={
                        "scope": self._scope,
                        "scope_not_read": other,
                        "services_listed": services_listed,
                        "units_matching_prefix": 0,
                        "prefixes": list(self._prefixes),
                        "mem_total_kb": mem_total_kb,
                        "mem_available_kb": mem_available_kb,
                    },
                    inferred=(
                        f"The {self._scope} manager answered and listed "
                        f"{services_listed} service(s), none matching {list(self._prefixes)} "
                        f"— a zero IN THE {self._scope.upper()} SCOPE. It is not a fact about the "
                        f"host: the {other} manager was not read, and the two have "
                        "separate unit namespaces — on gmk sibyl-dashboard.service is "
                        "active/running under --user and LoadState=not-found under "
                        "system scope, both rc=0. Run the twin scope before concluding "
                        "the daemons are absent."
                    ),
                    remedy=(
                        f"Read the other manager too: `{_scope_prefix(other)} list-units "
                        "--type=service --all 'sibyl-*'`."
                    ),
                )
            ]

        shown = self._show_units(unit_names)
        if shown.timed_out or shown.returncode != 0:
            return [
                Finding(
                    probe=self.name,
                    severity=Severity.WARN,
                    headline=(
                        "could not read memory properties for "
                        f"{_count(len(unit_names), 'sibyl unit')} "
                        f"in the {self._scope} scope"
                    ),
                    measured={
                        "scope": self._scope,
                        "units_matching_prefix": len(unit_names),
                        "units": unit_names,
                        "returncode": shown.returncode,
                        "timed_out": shown.timed_out,
                        "timeout_seconds": self._timeout_seconds,
                        "stderr": shown.stderr.strip(),
                    },
                    inferred=(
                        "The units exist but their MemoryCurrent/MemoryMax could "
                        "not be read, so nothing here should be read as 'all clear'."
                    ),
                )
            ]

        answered, anomalies = self._parse_show(shown.stdout)
        # A phantom is a record — the manager DID answer for it — so it stays in
        # the reconciliation's `accounted` term and in `answered_names`. What it
        # is not is a UNIT: it must not reach `_assess`, where it would be
        # counted in units_matching_prefix and rendered as an idle daemon. Two
        # different facts, two different reports; folding them is #2178.
        phantoms = [u for u in answered if u.is_phantom]
        units = [u for u in answered if not u.is_phantom]
        findings = self._assess(units, mem_total_kb, mem_available_kb, services_listed, anomalies)
        if phantoms:
            findings.insert(0, self._phantom_finding(phantoms, len(unit_names)))
        recon = _reconcile(unit_names, {u.unit for u in answered}, len(answered), anomalies)
        if recon.shortfall:
            findings.insert(0, self._unanswered_finding(recon))
        return findings

    # ------------------------------------------------------------------
    # Assessment
    # ------------------------------------------------------------------

    def _assess(
        self,
        units: list[_UnitMemory],
        mem_total_kb: int | None,
        mem_available_kb: int | None,
        services_listed: int,
        anomalies: ShowAnomalies,
    ) -> list[Finding]:
        mem_total_bytes = mem_total_kb * 1024 if mem_total_kb else None
        running = [u for u in units if u.is_running]

        findings: list[Finding] = [
            self._host_finding(
                mem_total_kb,
                mem_available_kb,
                services_listed,
                len(units),
                len(running),
                anomalies,
            )
        ]
        if not anomalies.is_clean:
            findings.append(self._unreadable_show_finding(anomalies, len(units)))

        unmeasurable = [u for u in running if u.current_bytes is None]
        measurable = [u for u in running if u.current_bytes is not None]
        # Biggest first: during an incident you read top-down and the unit that
        # can eat the host is the one you want on the first screen.
        measurable.sort(key=lambda u: u.current_bytes or 0, reverse=True)

        uncapped_small: list[_UnitMemory] = []
        capped_ok: list[_UnitMemory] = []

        for unit in measurable:
            effective_cap = self._effective_cap(unit, mem_total_bytes)
            if effective_cap is None:
                if self._is_large(unit.current_bytes or 0, mem_total_bytes):
                    findings.append(self._uncapped_large_finding(unit, mem_total_kb))
                else:
                    uncapped_small.append(unit)
                continue
            if (unit.current_bytes or 0) >= _HOT_SHARE_OF_CAP * effective_cap:
                findings.append(self._near_cap_finding(unit, effective_cap, mem_total_kb))
            else:
                capped_ok.append(unit)

        if uncapped_small:
            findings.append(self._uncapped_small_finding(uncapped_small, mem_total_kb))
        if unmeasurable:
            findings.append(self._unmeasurable_finding(unmeasurable))
        if capped_ok:
            findings.append(self._capped_ok_finding(capped_ok, mem_total_kb))
        return findings

    def _effective_cap(self, unit: _UnitMemory, mem_total_bytes: int | None) -> int | None:
        """The cap that would actually stop this unit, or None if there is none.

        A ``MemoryMax`` at or above host RAM is a declaration, not a limit: the
        host OOM killer reaches the unit first, and it may well pick something
        else. Treating it as protection is how a box ends up believing it is
        capped while behaving exactly as if it were not.
        """
        if unit.max_bytes is None:
            return None
        if mem_total_bytes is None:
            # Host RAM was unreadable, so we CANNOT know whether this cap is
            # below it. Returning the cap here would let a 64 GiB MemoryMax on a
            # 58 GB box be reported as real protection — an OK finding resting on
            # a comparison that never ran. Refusing to call it effective routes
            # the unit to the uncapped buckets instead, which is the honest
            # reading of "unknown".
            return None
        if unit.max_bytes >= mem_total_bytes:
            return None
        return unit.max_bytes

    def _is_large(self, current_bytes: int, mem_total_bytes: int | None) -> bool:
        if mem_total_bytes:
            return current_bytes >= _LARGE_SHARE_OF_HOST * mem_total_bytes
        return current_bytes >= _LARGE_ABSOLUTE_BYTES

    def _base_measurements(self, unit: _UnitMemory, mem_total_kb: int | None) -> dict[str, object]:
        """The raw properties behind any per-unit verdict.

        The thresholds ride along because they are inputs to the classification
        just as much as the byte counts are — a reader who disagrees with a
        CRITICAL should be able to see the number it was compared against
        without reading this file.
        """
        return {
            # Which manager reported this unit. A per-unit finding is the one an
            # operator acts on — writes a drop-in for, restarts — and a drop-in
            # under /etc/systemd/user/ is a silent no-op on the system-scope twin
            # of the same name. Naming the scope is what makes the remedy correct.
            "scope": self._scope,
            "unit": unit.unit,
            "memory_current_bytes": unit.current_bytes,
            "memory_max_bytes": unit.max_bytes,
            "memory_max_raw": unit.max_raw,
            "memory_high_raw": unit.high_raw,
            "active_state": unit.active_state,
            "sub_state": unit.sub_state,
            "main_pid": unit.main_pid,
            "mem_total_kb": mem_total_kb,
            "large_share_of_host_threshold": _LARGE_SHARE_OF_HOST,
            "large_absolute_bytes_threshold": _LARGE_ABSOLUTE_BYTES,
            "hot_share_of_cap_threshold": _HOT_SHARE_OF_CAP,
        }

    def _host_finding(
        self,
        mem_total_kb: int | None,
        mem_available_kb: int | None,
        services_listed: int,
        units_matching: int,
        units_running: int,
        anomalies: ShowAnomalies,
    ) -> Finding:
        measured: dict[str, object] = {
            # Which manager every unit count below came from. The two scopes are
            # separate namespaces that disagree on this fleet, so a count
            # without a scope is not a fact about the host (issue #2178).
            "scope": self._scope,
            "mem_total_kb": mem_total_kb,
            "mem_available_kb": mem_available_kb,
            "meminfo_path": self._meminfo_path,
            "services_listed": services_listed,
            "units_matching_prefix": units_matching,
            "units_running": units_running,
            "low_headroom_share_threshold": _LOW_HEADROOM_SHARE,
            # Ride on the host finding so the two UNIT counts above can be
            # checked for holes. `services_listed` is from `list-units` and
            # `mem_*` are host facts, so those three are NOT affected by them.
            "show_records_unattributable": anomalies.unattributable,
            "show_blocks_split_on_id": anomalies.id_split_blocks,
        }
        if mem_total_kb and mem_available_kb is not None:
            share = mem_available_kb / mem_total_kb
            severity = Severity.WARN if share < _LOW_HEADROOM_SHARE else Severity.NOTE
            inferred = (
                f"mem_available_kb / mem_total_kb = {share:.1%} free "
                f"({_gib(mem_available_kb * 1024)} of {_gib(mem_total_kb * 1024)}); "
                f"{units_running} of {units_matching} sibyl units are running "
                f"in the {self._scope} scope."
            )
            headline = (
                f"host has {_gib(mem_available_kb * 1024)} available of {_gib(mem_total_kb * 1024)}"
            )
        else:
            severity = Severity.NOTE
            inferred = (
                f"{self._meminfo_path} did not yield MemTotal/MemAvailable, so "
                "per-unit usage below is reported without host context — the "
                "share-of-host thresholds fall back to absolute byte counts."
            )
            headline = "host memory totals unavailable"
        return Finding(
            probe=self.name,
            severity=severity,
            headline=headline,
            measured=measured,
            inferred=inferred,
            remedy=(
                "Low headroom makes every uncapped unit below a candidate victim; "
                "read those findings before restarting anything."
                if severity is Severity.WARN
                else None
            ),
        )

    def _uncapped_large_finding(self, unit: _UnitMemory, mem_total_kb: int | None) -> Finding:
        current = unit.current_bytes or 0
        measured = self._base_measurements(unit, mem_total_kb)
        if mem_total_kb:
            share = current / (mem_total_kb * 1024)
            inferred = (
                f"memory_current_bytes / (mem_total_kb * 1024) = {share:.1%} of host RAM "
                f"({_gib(current)} of {_gib(mem_total_kb * 1024)}), and memory_max_raw is "
                f"{unit.max_raw!r}. Nothing bounds this unit below the host OOM killer, "
                "which is free to kill a different process instead."
            )
        else:
            inferred = (
                f"memory_current_bytes = {_gib(current)} with memory_max_raw "
                f"{unit.max_raw!r}. Host RAM is unknown, so this is judged against the "
                f"{_gib(_LARGE_ABSOLUTE_BYTES)} absolute threshold rather than a share."
            )
        if unit.max_bytes is not None:
            inferred += (
                f" The declared memory_max_bytes ({_gib(unit.max_bytes)}) is at or above "
                "host RAM, so it cannot stop this unit before the host does."
            )
        return Finding(
            probe=self.name,
            severity=Severity.CRITICAL,
            headline=f"{unit.unit} holds {_gib(current)} with no effective cap",
            measured=measured,
            inferred=inferred,
            remedy=(
                f"Add a MemoryMax drop-in for {unit.unit} in the {self._scope} scope — the "
                "pattern is in deploy/systemd-user/memorymax-drop-ins/ (write "
                f"/etc/systemd/{self._scope}/{unit.unit}.d/MemoryMax.conf, then "
                f"`{self._scope_prefix()} daemon-reload`). The path and the reload must "
                "match the scope this reading came from: a drop-in written under the "
                "other scope is a silent no-op on this unit. Size it from the observed steady "
                "state, not from this reading, and confirm the growth is real before "
                "treating it as a leak: two MemoryCurrent samples minutes apart, not "
                "RSS divided by uptime."
            ),
        )

    def _near_cap_finding(
        self, unit: _UnitMemory, effective_cap: int, mem_total_kb: int | None
    ) -> Finding:
        current = unit.current_bytes or 0
        share = current / effective_cap
        return Finding(
            probe=self.name,
            severity=Severity.WARN,
            headline=f"{unit.unit} is at {_gib(current)} against a {_gib(effective_cap)} cap",
            measured=self._base_measurements(unit, mem_total_kb),
            inferred=(
                f"memory_current_bytes / memory_max_bytes = {share:.1%} of the declared "
                f"cap (threshold {_HOT_SHARE_OF_CAP:.0%}). The cgroup will OOM-kill this "
                "unit before the host notices, which is the designed behaviour — but it "
                "means a restart loop is imminent, not that the host is safe."
            ),
            remedy=(
                f"Decide whether {unit.unit} legitimately needs more than "
                f"{_gib(effective_cap)} or is leaking: sample MemoryCurrent twice, "
                "minutes apart, and compare. Raise the cap only if the second sample "
                "is flat."
            ),
        )

    def _uncapped_small_finding(
        self, units: list[_UnitMemory], mem_total_kb: int | None
    ) -> Finding:
        by_unit = {u.unit: u.current_bytes for u in units}
        largest = max(units, key=lambda u: u.current_bytes or 0)
        return Finding(
            probe=self.name,
            severity=Severity.WARN,
            headline=(f"{_count(len(units), 'running sibyl unit')} with no effective MemoryMax"),
            measured={
                "scope": self._scope,
                "uncapped_unit_count": len(units),
                "memory_current_bytes_by_unit": by_unit,
                "memory_max_raw_by_unit": {u.unit: u.max_raw for u in units},
                "largest_unit": largest.unit,
                "largest_memory_current_bytes": largest.current_bytes,
                "mem_total_kb": mem_total_kb,
                "large_share_of_host_threshold": _LARGE_SHARE_OF_HOST,
                "large_absolute_bytes_threshold": _LARGE_ABSOLUTE_BYTES,
            },
            inferred=(
                f"The largest, {largest.unit}, holds {_gib(largest.current_bytes or 0)} — "
                "below large_share_of_host_threshold, so none is CRITICAL today. Small is "
                "a fact about now, not a bound: none of these has a ceiling, so any one of "
                "them can become the unit that starves an unrelated job."
            ),
            remedy=(
                "Cap them from deploy/systemd-user/memorymax-drop-ins/. These are WARN "
                "rather than CRITICAL only because of their current size."
            ),
        )

    def _phantom_finding(self, phantoms: list[_UnitMemory], requested: int) -> Finding:
        """Names this manager listed but has no unit loaded for. ERROR, naming the scope.

        WHY ERROR HERE WHILE ``StateProbe`` STAYS OK FOR THE SAME ``LoadState``.
        The two probes ask different questions, so the same answer means
        different things. ``StateProbe`` asks BOTH managers about a name list
        assembled from unit FILES across both scopes, so "this scope has no such
        unit" is the expected answer for every unit that lives in the twin — 87
        such names on gmk — and escalating it would make the section permanently
        red, which is the "permanent yellow line" failure
        :class:`~sibyl.doctor.probe.Severity` exists to avoid. ``UnitsProbe``
        asks ONE manager about names THAT SAME MANAGER just listed. A name it
        listed and then has no unit for is not an expected cross-scope fact: it
        is the census disagreeing with itself, and every memory number below is
        computed over a set that included a unit that does not exist.

        ERROR rather than CRITICAL because this is the instrument, not a fire:
        ``Severity`` ranks ``ERROR = 4`` above ``CRITICAL = 3``, and
        ``cli/doctor_cli.py`` softens the exit code only BELOW
        ``_UNATTENDED_FAIL_FROM = Severity.CRITICAL``, so this pages unattended
        and a WARN would not.
        """
        names = sorted(u.unit for u in phantoms)
        return Finding(
            probe=self.name,
            severity=Severity.ERROR,
            headline=(
                f"{self._scope} scope: {_count(len(names), 'listed sibyl unit')} "
                "answered LoadState=not-found"
            ),
            measured={
                "scope": self._scope,
                "show_units_requested": requested,
                "phantom_unit_count": len(names),
                "phantom_units": names[:20],
                "phantom_units_truncated": max(0, len(names) - 20),
                # The properties that made it look idle, quoted so the reader can
                # see there was nothing else to go on.
                "phantom_states": {
                    u.unit: f"{u.active_state}/{u.sub_state} MemoryCurrent={u.current_raw!r}"
                    for u in sorted(phantoms, key=lambda u: u.unit)[:20]
                },
                "command": f"{self._scope_prefix()} show <units> -p Id -p LoadState ...",
            },
            inferred=(
                f"`{self._scope_prefix()} list-units` named these units and then "
                f"`{self._scope_prefix()} show` answered LoadState=not-found for them, rc=0 "
                "both times — the manager listed a name it has no unit loaded for. Every "
                "other property this probe reads came back identical to a healthy stopped "
                "unit (inactive/dead, MemoryCurrent unset), so WITHOUT LoadState they are "
                "indistinguishable from idle daemons. They are excluded from "
                "units_matching_prefix, units_running and every memory count below; a "
                "count that included them would be a census of units that do not exist."
            ),
            remedy=(
                f"Confirm by hand: `{self._scope_prefix()} show <the unit names> -p Id "
                "-p LoadState -p ActiveState`. A not-found unit that is still LISTED is "
                "usually a dangling reference — some other unit still names it in "
                f"Wants=/Requires= after its file was removed — or a deploy that deleted "
                f"the file without `{self._scope_prefix()} daemon-reload`. Check the twin "
                "scope too: the unit may simply live in the other manager."
            ),
        )

    def _unanswered_finding(self, recon: Reconciliation) -> Finding:
        """Units asked about that the manager produced no record for. ERROR, naming the scope.

        ERROR, and ERROR is the severity that PAGES here. :class:`Severity` ranks
        ``ERROR = 4`` deliberately ABOVE ``CRITICAL = 3`` ("a confirmed fire is
        information; a broken instrument means you have none"), and
        ``cli/doctor_cli.py`` softens the exit code only *below*
        ``_UNATTENDED_FAIL_FROM = Severity.CRITICAL`` — so WARN exits 0
        unattended and ERROR does not. WARN would therefore leave "this many
        daemons are absent from every number on this page" as a yellow line
        nobody is woken for, and an absent unit renders exactly like an idle
        one, which is the whole of issue #2178.

        The scope rides in ``measured`` and in the headline because it is the
        first thing a reader needs: the same unit name answers differently in
        the two managers, so "0 of 3 answered" is meaningless without saying
        which manager was asked.
        """
        total = len(recon.requested)
        answered = total - recon.shortfall
        headline = (
            f"{self._scope} scope: systemctl show returned NO records for "
            f"{_count(total, 'unit')} asked about"
            if answered == 0
            else (
                f"{self._scope} scope: systemctl show accounted for only "
                f"{answered} of {_count(total, 'unit')} asked about"
            )
        )
        return Finding(
            probe=self.name,
            severity=Severity.ERROR,
            headline=headline,
            measured={
                "scope": self._scope,
                "show_units_requested": total,
                "show_units_accounted_for": answered,
                "show_units_unaccounted_for": recon.shortfall,
                # BEST EFFORT, and not necessarily `show_units_unaccounted_for`
                # long: a unit answered under a canonical Id different from the
                # name asked for lands here while its record DID arrive. The
                # count above is the fact; this is the lead to follow.
                # Bounded because an incident page is read fast.
                "unnamed_units_best_effort": sorted(recon.unnamed)[:20],
                "unnamed_units_truncated": max(0, len(recon.unnamed) - 20),
                "command": f"{self._scope_prefix()} show <units> -p Id -p MemoryCurrent ...",
            },
            inferred=(
                f"The {self._scope} manager exited 0, so this is not a command failure "
                "— it is an answer with holes in it. show_units_requested minus the "
                "records it produced leaves show_units_unaccounted_for units UNMEASURED: "
                "absent from units_matching_prefix, from units_running and from every "
                "per-unit finding below, and an absent unit renders exactly like an idle "
                "one. Do not read any count on this page as a census until this is zero."
            ),
            remedy=(
                f"Re-run the same read by hand — `{self._scope_prefix()} show "
                "<the unit names> -p Id -p ActiveState -p SubState` — and count the Id "
                "lines against the names asked for. If the count matches by hand, the "
                "manager was mid-transaction or racing list-units during the probe; if "
                "a name answers LoadState=not-found, this scope has no such unit loaded "
                "and the twin scope is where to look for it."
            ),
        )

    def _unreadable_show_finding(self, anomalies: ShowAnomalies, units_matching: int) -> Finding:
        """Output this parser could not place. ERROR, because the instrument is blind here.

        Deliberately not WARN. ``Severity`` ranks ``ERROR = 4`` above
        ``CRITICAL = 3``, and `cli/doctor_cli.py` softens the exit code only
        BELOW ``_UNATTENDED_FAIL_FROM = Severity.CRITICAL`` — so a WARN exits 0 and
        pages nobody while this ERROR does not — and the condition here is precisely "some daemon is
        missing from, or misfiled in, every memory count on this page". Per
        :class:`~sibyl.doctor.probe.Severity`, that is the thermometer breaking,
        not the system being on fire, which is what ERROR means.
        """
        parts = []
        if anomalies.unattributable:
            parts.append(
                f"{_count(anomalies.unattributable, 'block')} could not be attributed to a unit"
            )
        if anomalies.id_split_blocks:
            parts.append(
                f"{_count(anomalies.id_split_blocks, 'block')} had to be cut at an Id "
                "because the blank-line separator was missing"
            )
        return Finding(
            probe=self.name,
            severity=Severity.ERROR,
            headline=(
                f"{self._scope} scope: systemctl show output could not be read per unit: "
                + "; ".join(parts)
            ),
            measured={
                "scope": self._scope,
                "show_records_unattributable": anomalies.unattributable,
                "show_blocks_split_on_id": anomalies.id_split_blocks,
                "units_matching_prefix": units_matching,
            },
            inferred=(
                "units_matching_prefix counts only the units this parser could NAME. "
                "show_records_unattributable blocks name no unit, so at least that many "
                "daemons are absent from every per-unit count below — absent, not idle. "
                "show_blocks_split_on_id blocks were split at an Id rather than at a "
                "blank line; where systemd prints Id after MainPID/MemoryCurrent that "
                "split files a unit's readings under the unit before it, so per-unit "
                "attribution below cannot be trusted either."
            ),
            remedy=(
                f"Re-run the same read by hand and compare: `{self._scope_prefix()} show "
                f"$({self._scope_prefix()} list-units 'sibyl-*' --no-legend --plain "
                "| cut -d' ' -f1) "
                "-p Id -p MemoryCurrent -p MemoryMax -p MemoryHigh -p ActiveState -p SubState "
                "-p MainPID`. This probe reports the shape it got; it does not diagnose why "
                "the manager produced it."
            ),
        )

    def _unmeasurable_finding(self, units: list[_UnitMemory]) -> Finding:
        return Finding(
            probe=self.name,
            severity=Severity.WARN,
            headline=f"{_count(len(units), 'running sibyl unit')} reporting no MemoryCurrent",
            measured={
                "scope": self._scope,
                "unmeasurable_unit_count": len(units),
                "units": [u.unit for u in units],
                "memory_current_raw_by_unit": {u.unit: u.current_raw for u in units},
                "memory_max_raw_by_unit": {u.unit: u.max_raw for u in units},
            },
            inferred=(
                "These units are running but the manager is not accounting their "
                "memory, so their usage is unknown — not zero. They are excluded from "
                "every count above rather than being folded in as zeros."
            ),
            remedy=(
                "Enable accounting (`MemoryAccounting=yes`, implied by any MemoryMax=) "
                "so these units become visible; until then this probe cannot see them."
            ),
        )

    def _capped_ok_finding(self, units: list[_UnitMemory], mem_total_kb: int | None) -> Finding:
        """The all-clear bucket — and therefore the one that must justify itself.

        ``mem_total_kb`` rides along because "well below the ceiling" is a claim
        about the cap being under HOST RAM, and a reader has to be able to redo
        that comparison. A unit only reaches this bucket when host RAM was
        readable (``_effective_cap`` returns None otherwise), so this is never
        None here — it is carried anyway, because an OK finding is the most
        dangerous place to assert something unbacked. Nobody re-checks a green
        line.
        """
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=(
                f"{_count(len(units), 'running sibyl unit')} capped and well below the ceiling"
            ),
            measured={
                "scope": self._scope,
                "capped_ok_unit_count": len(units),
                "memory_current_bytes_by_unit": {u.unit: u.current_bytes for u in units},
                "memory_max_bytes_by_unit": {u.unit: u.max_bytes for u in units},
                "hot_share_of_cap_threshold": _HOT_SHARE_OF_CAP,
                "mem_total_kb": mem_total_kb,
            },
            inferred=(
                "Each has an effective ceiling below host RAM (mem_total_kb) and a "
                "memory_current_bytes_by_unit / memory_max_bytes_by_unit ratio below "
                f"hot_share_of_cap_threshold ({_HOT_SHARE_OF_CAP:.0%}). Listed so the "
                "reader can see what was checked rather than inferring it from silence."
            ),
        )
