"""Render the ``state`` probe's findings as a bounded, hashable text brief.

This is the form that gets INJECTED — at session start, after a compaction, and
into every expert-panel leg's prompt — so its two hard properties are the whole
design:

* **≤ 8 KB.** The panel was unanimous that an unbounded dump becomes a new,
  cheaper proxy to re-derive from. Every section has a byte budget; a section
  that would exceed it truncates with a count and says so; a final guard caps
  the whole thing regardless.
* **Stable and stamped.** Keys are sorted so two runs diff cleanly, and the last
  line is a sha256 of the CONTENT — computed over the rendered lines with every
  observation timestamp excluded — so a value change moves the hash and a mere
  re-observation does not. A reader who quotes a line can name the hash it came
  from; a reader handed a stale brief can see that it is stale.

No sibyl imports beyond the probe contract: the panel bridge that consumes this
text is a standalone tool and parses the first and last lines with a regex, so
the shape of those two lines is part of the contract (see :func:`parse_stamp`).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sibyl.doctor.probe import Finding

#: Hard cap on the rendered brief, in bytes (UTF-8).
BRIEF_CAP_BYTES = 8192

#: Per-section budgets. **These are STATIC, hand-calibrated constants — nothing
#: derives them at render time.** They were calibrated against snapshots of one
#: fleet (gmk, 2026-09-10) and against the worst case each section's renderer can
#: produce; they are not a computed fit and they are not an invariant. The
#: measured requirement, per section, is ``rendered header + 1 + reserve + every
#: rank-0 body line``, and on that snapshot it was:
#:
#:   flags     164 header, ~72/flag        units      121 header, 3,669 rank-0
#:   registry  109 header,   569 total     ledger     178 header, 1,066 rank-0
#:   calendar   77 header,   733 rank-0
#:
#: What that buys, stated honestly rather than as a guarantee: on THAT fleet
#: every ``FAILED`` line, every running service and every domain row fits. It is
#: not a promise for a larger fleet — ``units`` has roughly 100 bytes of spare
#: over its measured rank-0 (ONE more running service, not two), ``ledger`` and
#: ``calendar`` have room for one more row each, and past those numbers ``_fit``
#: starts cutting rank-0 lines and says so in the truncation notice. A fleet that
#: outgrows a budget is a reason to re-measure and re-calibrate this table, not a
#: silent degradation: the notice names the count and digests the omitted lines.
#:
#: They sum to 8,020, which with the 81-byte header and 72-byte footer leaves
#: 19 bytes under the 8,192 cap, so the global guard stays idle in practice.
#: flags is deliberately the tight one: its uniform ``file=set units=38/39`` tail
#: is the one thing here designed to be cut, and the interestingness order puts
#: every ``file=unset`` flag above it. ``registry`` carries the third-largest
#: reserve because its ``CAVEAT backend=`` line only renders on the NON-pg path —
#: a budget calibrated against a ``backend=pg`` run is 100 bytes short the moment
#: a Mac (or a gmk process that cannot read ``_backend``) renders the caveat, and
#: that dropped ``weather``, the last domain alphabetically.
SECTION_BUDGET_BYTES: Mapping[str, int] = {
    "flags": 940,
    "units": 4000,
    "registry": 660,
    "ledger": 1420,
    "calendar": 1000,
}

#: Names shown inline for a long list (the rest is a count; the full list is in --json).
_INLINE_NAMES = 5

#: Body-line ranks WITHIN a section. ``_fit`` drops the highest rank first, so a
#: budget squeeze eats waiting timers before it touches a FAILED or a running
#: unit. It was a plain prefix cut: on gmk that hid 7 of 39 running services and
#: every ``sibyl-settle-*`` — the settle-path liveness this probe exists for —
#: and a reader could not tell "omitted" from "absent".
RANK_KEEP = 0
RANK_DROP_FIRST = 1

#: Notice worst case: 5-digit count + noun + the omitted-lines digest.
#:
#: The digest is rendered at 16 hex, not 64. Its ONE job is to make the footer
#: hash move when the omitted content changes, and 64 bits does that; the other
#: 48 bytes are five sections' worth of live facts (measured on gmk: they cost
#: one running service, one ledger domain and five flags).
_TRUNCATION_RESERVE = 110
_OMITTED_DIGEST_HEX = 16
_SHA_LINE_BYTES = len("sha256=") + 64 + 1
_ORDER = ("flags", "units", "registry", "ledger", "calendar")

#: Drop order for the GLOBAL guard, highest first. Ledger and calendar bodies
#: outrank flags/units/registry bodies, and section headers are the last resort
#: — the guard used to pop from the end of the document, which made CALENDAR
#: (the section that dates everything else) the first casualty.
_GLOBAL_RANK_HEADER = 0
_GLOBAL_RANK_DATED = 1  # ledger, calendar
_GLOBAL_RANK_BODY = 2
_GLOBAL_RANK_LOW = 3  # a section's own drop-first lines
_DATED_SECTIONS = ("ledger", "calendar")


#: Stamp tokens dropped from a line's HASHED form: clocks, not facts, so a
#: re-observation of unchanged state must not move the digest.
#:
#: The panel bridge cannot import this module (it is a standalone tool), so it
#: RECONSTRUCTS the hashed form from the shown bytes with its own copy of these
#: two lists (``server.py::_state_hashed_line``). Two things therefore have to
#: agree, not one: which tokens are dropped, AND how whitespace is normalised —
#: the bridge split on a single space, so one double space anywhere in a header
#: would leave it an empty token the filter kept, and every brief would go
#: INVALID. Both sides now collapse runs of whitespace, and the renderer derives
#: `hashed` FROM `shown` by the bridge's own rule rather than building it
#: separately. `tools/mcp-expert-panel/testdata/state_brief_golden.*` pins the
#: pair from both trees.
_HEADER_STAMPS: tuple[str, ...] = ("measured=",)
_SECTION_STAMPS: tuple[str, ...] = ("observed=", "db_now=", "now_utc=")


def _one_space(text: str) -> str:
    """Single-space between tokens, none at the ends — the form both sides hash."""
    return " ".join(text.split())


def drop_stamps(shown: str, stamps: tuple[str, ...]) -> str:
    """The hashed form of a shown line: stamp tokens out, whitespace collapsed."""
    return " ".join(t for t in shown.split() if not t.startswith(stamps))


@dataclass
class _Line:
    """A rendered line plus the version of it that participates in the hash."""

    shown: str
    hashed: str
    rank: int = _GLOBAL_RANK_HEADER


@dataclass
class SectionText:
    """One section, rendered: a header (timestamps split out) and body lines."""

    section: str
    # Rendered into the header, EXCLUDED from the content hash. Holds the
    # observation stamp and any CLOCK the section read (db_now, now_utc) —
    # everything that changes on a re-read of unchanged state.
    observed: str
    header: str  # static header tail, hashed
    lines: list[str] = field(default_factory=list)
    unit_noun: str = "line"  # SINGULAR; the notice pluralises on the count
    ranks: list[int] = field(default_factory=list)

    def add(self, text: str, rank: int = RANK_KEEP) -> None:
        self.lines.append(text)
        self.ranks.append(rank)

    def rank_at(self, index: int) -> int:
        """Rank of a body line. Lines appended straight to ``lines`` are rank 0."""
        return self.ranks[index] if index < len(self.ranks) else RANK_KEEP

    def header_line(self) -> _Line:
        shown = _one_space(f"## {self.section} observed={self.observed} {self.header}")
        return _Line(shown, drop_stamps(shown, _SECTION_STAMPS), _GLOBAL_RANK_HEADER)


# ---------------------------------------------------------------------------
# Value compaction (display only — `measured` keeps the raw strings)
# ---------------------------------------------------------------------------


def short_systemd_ts(raw: Any) -> str:
    """``Mon 2026-09-07 15:51:46 EDT`` -> ``2026-09-07 15:51 EDT``; empty -> ``-``."""
    text = str(raw or "").strip()
    if not text:
        return "-"
    parts = text.split()
    if len(parts) == 4 and len(parts[2]) >= 5:
        return f"{parts[1]} {parts[2][:5]} {parts[3]}"
    return text


#: The footer contract, mirrored by the panel bridge and the injection script.
_SHA_FOOTER = re.compile(r"^sha256=[0-9a-f]{64}\s*$")

_ISO_MINUTE = re.compile(
    r"^(?P<minute>\d{4}-\d{2}-\d{2}T\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?P<zone>Z|[+-]\d{2}:?\d{2})?$"
)


def short_iso(raw: Any) -> str:
    """``2026-08-01T12:34:56.789+00:00`` -> ``2026-08-01T12:34Z``; None -> ``-``.

    Seconds are dropped for display only; a non-UTC offset is kept verbatim so
    a reader is never handed a shifted clock. Anything not ISO-shaped is
    returned unchanged rather than guessed at.
    """
    if raw is None:
        return "-"
    text = str(raw)
    match = _ISO_MINUTE.match(text)
    if not match:
        return text
    zone = match.group("zone") or ""
    if zone in ("Z", "+00:00", "+0000"):
        zone = "Z"
    return f"{match.group('minute')}{zone}"


def _unit_short(name: str) -> str:
    """``sibyl-a.service[system]`` -> ``sibyl-a[system]``; the scope stays."""
    base, sep, scope = name.partition("[")
    return base.removesuffix(".service") + (sep + scope if sep else "")


#: A DB identity whose host is one of these is THIS box's own database. IPv6
#: loopback has several spellings and every one of them used to slip the caveat.
_LOOPBACK_DB_HOSTS = ("localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1", "0.0.0.0")

#: Container/compose service names the project's databases answer to. A service
#: name is not a hostname the wider network resolves — it names a process on THIS
#: box, so a count read through one is exactly as local as 127.0.0.1, and
#: ``DB_HOST=sibyl-db-1`` is a plausible Mac setting (it is gmk's own).
_CONTAINER_DB_HOSTS = ("sibyl-db-1", "sibyl-db", "db", "postgres", "timescaledb")


def db_host_of(identity: Any) -> str:
    """The host out of a ``host:port/dbname`` identity — IPv6 and sockets intact.

    Splitting on the FIRST colon returned ``""`` for ``::1:5432/sibyl`` and the
    directory root for a unix-socket handle, so neither ever matched a local
    host and neither ever got a caveat. The dbname comes off first (a socket
    host is itself a path), then a trailing ``:<digits>`` port, then brackets.
    """
    text = str(identity or "").strip()
    if not text:
        return ""
    head = text.rsplit("/", 1)[0]
    base, sep, tail = head.rpartition(":")
    host = base if sep and tail.isdigit() else head
    return host.strip().strip("[]").lower()


def db_locality(identity: Any, host: Any = "") -> str:
    """The caveat a HOST-LOCAL DB handle needs, naming the host it is local TO.

    A Mac run reads the local ``sibyl_test`` on 5433 and renders its counts
    under an ``OK`` header, which is indistinguishable from a remote read unless
    the caveat travels WITH the number. Three identities are host-local and only
    one of them used to be caught: loopback (in any spelling), a unix socket, and
    a container/compose service name.

    It names ``host`` rather than naming a machine the read is NOT on, because
    the first live run of this probe was on the production box itself, where
    127.0.0.1:5432 IS the production database — a "not the production box"
    caveat would have been a false statement stamped onto every ledger line,
    the exact failure mode this whole probe exists to prevent.
    """
    db_host = db_host_of(identity)
    if not db_host:
        return ""
    if db_host.startswith("/"):
        kind = "unix socket"
    elif db_host in _LOOPBACK_DB_HOSTS:
        kind = "loopback"
    elif db_host in _CONTAINER_DB_HOSTS:
        kind = "container"
    else:
        return ""
    where = str(host).strip() or "this host"
    return f" ({kind}: the DB on {where}, NOT another machine's)"


# ---------------------------------------------------------------------------
# Per-section renderers
# ---------------------------------------------------------------------------


def _unmeasurable_lines(measured: Mapping[str, Any]) -> list[str]:
    problems = measured.get("unmeasurable") or []
    if isinstance(problems, Mapping):
        return [f"UNMEASURABLE {k}: {v}" for k, v in sorted(problems.items())]
    return [f"UNMEASURABLE: {p}" for p in problems]


def _flag_sort_key(item: tuple[str, Mapping[str, Any]]) -> tuple[int, int, str]:
    """Interestingness, so a truncation keeps the ODD flags, not the alphabetical head.

    A flag set in a unit but not in the env file is the claim-1 case the probe
    exists for; a flag carried by 2 of 39 units is odder than one carried by all
    39. Both survive a squeeze; the uniform tail is what goes.
    """
    name, row = item
    return (0 if row.get("env_file") == "unset" else 1, len(row.get("units") or []), name)


def _render_flags(m: Mapping[str, Any]) -> SectionText:
    flags: Mapping[str, Mapping[str, Any]] = m.get("flags") or {}
    examined = int(m.get("units_examined") or 0)
    running = int(m.get("units_running") or 0)
    unreadable = m.get("units_unreadable") or {}
    header = (
        f"env_file={m.get('env_file')} readable={str(m.get('env_file_readable')).lower()} "
        f"units_running={running} units_examined={examined} "
        f"units_unreadable={len(unreadable)} "
        f"secret_named_omitted={m.get('secret_named_omitted', 0)}"
    )
    text = SectionText("flags", str(m.get("observed_at", "")), header, unit_noun="flag")
    for line in _unmeasurable_lines(m):
        text.add(line)
    # Secret-NAMED flags never reach the brief: this text is injected into
    # external providers' prompts, where "SIBYL_DASHBOARD_TOKEN is set" is
    # itself a security-posture fact. `--json` is local and keeps them.
    visible = [(n, r) for n, r in flags.items() if not r.get("secret_named")]
    for name, row in sorted(visible, key=_flag_sort_key):
        units = list(row.get("units") or [])
        carried = f"units={len(units)}/{examined}"
        if 0 < len(units) <= 3:
            carried += "{" + ",".join(_unit_short(u) for u in units) + "}"
        text.add(f"{name} file={row.get('env_file')} {carried}")
    if unreadable:
        names = ",".join(f"{u}={why}" for u, why in sorted(unreadable.items()))
        text.add(f"environ unreadable for {len(unreadable)} unit(s): {names}")
    return text


def _is_timer(row: Mapping[str, Any]) -> bool:
    return str(row.get("name", "")).endswith(".timer")


def _is_running(row: Mapping[str, Any]) -> bool:
    # Mirrors UnitState.is_running: a timer mid-trigger is `active/running` too,
    # and belongs with the timers, not the daemons.
    return (
        not _is_timer(row)
        and row.get("active_state") == "active"
        and row.get("sub_state") == "running"
    )


def _render_units(m: Mapping[str, Any]) -> SectionText:
    rows: Sequence[Mapping[str, Any]] = m.get("units") or []
    header = (
        f"system={m.get('system_units', 0)} user={m.get('user_units', 0)} "
        f"running={m.get('running_services', 0)} failed={m.get('failed_units', 0)} "
        f"timers_active={m.get('timers_active', 0)} both_scopes={len(m.get('both_scopes') or [])}"
    )
    text = SectionText("units", str(m.get("observed_at", "")), header, unit_noun="unit")
    for line in _unmeasurable_lines(m):
        text.add(line)
    both = list(m.get("both_scopes") or [])
    if both:
        # gmk 2026-09-10: 200 unit files exist in both scopes. Listed in full this
        # one line is ~5 KB and would blank the whole section; the count is the
        # fact, the names are in --json.
        text.add(f"both-scopes: {len(both)} ({_inline_names(both)})")
    # Summary lines first, then one line per unit. Every FAILED and every running
    # service is RANK_KEEP: those are the settle-path liveness facts, and a
    # prefix cut hid seven of them on gmk. Waiting timers go first instead.
    failed = [r for r in rows if r.get("active_state") == "failed"]
    running = [r for r in rows if _is_running(r)]
    timers_active = [r for r in rows if _is_timer(r) and r.get("active_state") == "active"]
    services_other = [
        r for r in rows if not _is_timer(r) and not _is_running(r) and r not in failed
    ]
    timers_other = [r for r in rows if _is_timer(r) and r not in timers_active and r not in failed]
    if services_other:
        text.add("services not running: " + _state_census(services_other))
    if timers_other:
        text.add("timers not active: " + _state_census(timers_other))
    for r in failed:
        text.add(
            f"FAILED {r['name']}[{r['scope']}] {r.get('unit_file_state')} "
            f"since={short_systemd_ts(r.get('exec_main_start'))}"
        )
    for r in running:
        text.add(
            f"running {_unit_short(str(r['name']))}[{r['scope']}] {r.get('unit_file_state')} "
            f"since={short_systemd_ts(r.get('exec_main_start'))}"
        )
    for r in timers_active:
        nxt = short_systemd_ts(r.get("next_elapse"))
        last = short_systemd_ts(r.get("last_trigger"))
        text.add(
            f"timer {r['name']}[{r['scope']}] {r.get('unit_file_state')} next={nxt} last={last}",
            RANK_DROP_FIRST,
        )
    return text


def _inline_names(names: Sequence[str]) -> str:
    shown = ", ".join(names[:_INLINE_NAMES])
    rest = len(names) - _INLINE_NAMES
    return f"{shown}, +{rest} more" if rest > 0 else shown


def _state_census(rows: Sequence[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for r in rows:
        key = f"{r.get('unit_file_state') or '?'}/{r.get('active_state') or '?'}"
        counts[key] = counts.get(key, 0) + 1
    return f"{len(rows)} (" + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) + ")"


def _render_registry(m: Mapping[str, Any]) -> SectionText:
    backend = str(m.get("backend", "?"))
    header = (
        f"backend={backend} dl_expert_tagged={m.get('dl_expert_tagged', '?')} "
        f"dl_expert_gate_count={m.get('dl_expert_gate_count', '?')}"
    )
    text = SectionText("registry", str(m.get("observed_at", "")), header, unit_noun="domain")
    for line in _unmeasurable_lines(m):
        text.add(line)
    if backend != "pg":
        # The caveat lived only in `inferred`, which the brief never carries — so
        # a run with a non-pg backend injected `production=None` for eight
        # domains under an OK header, which reads as a fleet fact and is not one.
        #
        # It names the host it ran ON rather than a host it is NOT: `backend`
        # falls back to "unknown" whenever `_backend` is unreadable, so this line
        # is reachable ON the production box, where "NOT <that box>" would be
        # false — the same correction `db_locality` already carries.
        where = str(m.get("host") or "").strip() or "this host"
        text.add(
            f"CAVEAT backend={backend}: THIS process's registry on {where}, "
            "not the fleet's pg registry"
        )
    production: Mapping[str, Any] = m.get("production") or {}
    for domain in sorted(production):
        entry = production[domain]
        if entry:
            text.add(f"{domain} production={entry.get('model_id')} v{entry.get('version')}")
        else:
            text.add(f"{domain} production=None")
    return text


def _render_ledger(m: Mapping[str, Any]) -> SectionText:
    domains: Mapping[str, Mapping[str, Any]] = m.get("domains") or {}
    zero = list(m.get("domains_with_zero_rows") or [])
    # db_now is a CLOCK, not a value: it rides in the observed slot so a ledger
    # that has not changed hashes the same across two reads a day apart.
    observed = f"{m.get('observed_at', '')} db_now={short_iso(m.get('db_now'))}"
    identity = m.get("database", "?")
    locality = db_locality(identity, m.get("host"))
    header = f"db={identity}{locality} non_backtest zero_row_domains={len(zero)}"
    text = SectionText("ledger", observed, header, unit_noun="domain")
    for line in _unmeasurable_lines(m):
        text.add(line)
    for domain in sorted(domains):
        t = domains[domain]
        # `open` EXCLUDES quarantined rows (they are excluded from every
        # scoreboard read, so counting them open never resolves), and the last
        # settlement is split by settle_reason — a live sweep that has stopped
        # still looks alive when the reconciler's back-fills share one MAX.
        text.add(
            f"{domain} rows={t.get('rows', 0)} settled={t.get('settled', 0)} "
            f"open={t.get('active_open', 0)} quar={t.get('quarantined', 0)} "
            f"oldest_open={short_iso(t.get('oldest_open_predicted_at'))} "
            f"newest_pred={short_iso(t.get('newest_predicted_at'))} "
            f"live_settle={short_iso(t.get('newest_settled_live'))} "
            f"recon_settle={short_iso(t.get('newest_settled_reconciler'))}"
        )
    if m.get("truncated"):
        text.add(
            f"[more than {m.get('unexpected_domains_examined', 0)} UNEXPECTED domains; "
            "every expected domain above is complete]"
        )
    return text


def _render_calendar(m: Mapping[str, Any]) -> SectionText:
    # now_utc is the clock the civil days were derived from — a stamp, not a value.
    observed = f"{m.get('observed_at', '')} now_utc={short_iso(m.get('now_utc'))}"
    text = SectionText("calendar", observed, "", unit_noun="line")
    for line in _unmeasurable_lines(m):
        text.add(line)
    civil: Mapping[str, str] = m.get("civil_day") or {}
    if civil:
        text.add("civil " + " ".join(f"{k}={v}" for k, v in sorted(civil.items())))
    nfl: Mapping[str, Any] = m.get("nfl") or {}
    if nfl:
        extra = ""
        if nfl.get("season") is not None:
            extra = f" season={nfl.get('season')} week={nfl.get('week')} game={nfl.get('game_id')}"
        identity = nfl.get("database", "?")
        text.add(
            f"nfl next_kickoff={short_iso(nfl.get('next_kickoff'))} "
            f"future_games={nfl.get('future_games', 0)}{extra} "
            f"db={identity}{db_locality(identity, m.get('host'))}"
        )
        # Without these two, a schedule table nobody has re-ingested since June
        # is indistinguishable from an offseason.
        text.add(
            f"nfl schedule max_kickoff={short_iso(nfl.get('max_kickoff'))} "
            f"ingested={short_iso(nfl.get('schedule_ingested_at'))} "
            f"league_filtered={str(bool(nfl.get('league_filtered'))).lower()}"
        )
    fomc: Mapping[str, Any] = m.get("fomc") or {}
    if fomc:
        text.add(
            f"fomc next={short_iso(fomc.get('next'))} "
            f"calendar_ends={short_iso(fomc.get('calendar_last_entry'))}"
        )
    timers: Mapping[str, Sequence[Mapping[str, Any]]] = m.get("retrain_timers") or {}
    read = list(m.get("scopes_read") or [])
    unreadable = list(m.get("scopes_unreadable") or [])
    for name in sorted(timers):
        rows = timers[name]
        if not rows:
            # "ABSENT in both scopes" was said even when a scope never answered.
            # Absent and unknown are different claims, and only one of them is
            # evidence that a retrain is not scheduled.
            absent = f"ABSENT in {','.join(read)}" if read else "not looked for"
            note = f", unknown in {','.join(unreadable)}" if unreadable else ""
            text.add(f"timer {name} {absent}{note}")
            continue
        for r in rows:
            nxt = short_systemd_ts(r.get("next_elapse"))
            last = short_systemd_ts(r.get("last_trigger"))
            text.add(
                f"timer {name}[{r.get('scope')}] {r.get('unit_file_state')} "
                f"{r.get('active_state')}/{r.get('sub_state')} next={nxt} last={last}"
            )
    return text


_RENDERERS = {
    "flags": _render_flags,
    "units": _render_units,
    "registry": _render_registry,
    "ledger": _render_ledger,
    "calendar": _render_calendar,
}


def section_text(finding: Finding) -> SectionText:
    """Render one finding. The section name comes from ``measured['section']``."""
    section = str(finding.measured.get("section", finding.probe))
    renderer = _RENDERERS.get(section)
    if renderer is None:
        return SectionText(section, str(finding.measured.get("observed_at", "")), finding.headline)
    text = renderer(finding.measured)
    text.header = f"{finding.severity.label} {text.header}".strip()
    return text


# ---------------------------------------------------------------------------
# Assembly, budgets, hash
# ---------------------------------------------------------------------------


def _nbytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _plural(noun: str, count: int) -> str:
    return noun if count == 1 else f"{noun}s"


def omitted_digest(lines: Iterable[str]) -> str:
    """sha256 over the lines a truncation dropped.

    Without it the footer hash is blind to everything below the cut: a unit that
    failed inside the omitted tail would leave the brief byte-identical, and the
    hash is documented as "the rendered facts changed". The digest rides IN the
    notice, so it is itself hashed.
    """
    digest = hashlib.sha256()
    for line in lines:
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _fit(section: SectionText, budget: int | None) -> list[str]:
    """Body lines that fit the budget, plus a truncation notice if any were cut.

    Lines are chosen by RANK, not position: rank-0 lines are taken first (in
    order), then rank-1, so a squeeze eats waiting timers rather than the
    running services above them. An oversized line is SKIPPED, not treated as
    the end of the section — one 5 KB `both-scopes` line used to blank
    everything after it.

    Skipping is bounded to its OWN rank. `continue`-ing past an oversized line
    used to leak across the rank boundary: a 400-byte running-service line that
    did not fit left room a small waiting timer then took, so the budget bought
    a rank-1 line at a rank-0 line's expense — the exact inversion the ranking
    exists to prevent. Once anything at rank R is skipped, rank R+1 is not
    considered at all.
    """
    if budget is None:
        return list(section.lines)
    header_cost = _nbytes(section.header_line().shown) + 1
    remaining = budget - header_cost - _TRUNCATION_RESERVE
    order = sorted(range(len(section.lines)), key=lambda i: (section.rank_at(i), i))
    kept: set[int] = set()
    starved_rank: int | None = None
    for index in order:
        rank = section.rank_at(index)
        if starved_rank is not None and rank > starved_rank:
            break
        cost = _nbytes(section.lines[index]) + 1
        if cost > remaining:
            starved_rank = rank
            continue
        kept.add(index)
        remaining -= cost
    if len(kept) == len(section.lines):
        return list(section.lines)
    omitted = [line for i, line in enumerate(section.lines) if i not in kept]
    notice = (
        f"[truncated: {len(omitted)} more {_plural(section.unit_noun, len(omitted))} not shown "
        f"(omitted sha256[:16]={omitted_digest(omitted)[:_OMITTED_DIGEST_HEX]}); "
        "full table in --json]"
    )
    return [section.lines[i] for i in sorted(kept)] + [notice]


def content_sha256(lines: Iterable[_Line]) -> str:
    digest = hashlib.sha256()
    for line in lines:
        digest.update(line.hashed.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def render_brief(
    findings: Sequence[Finding],
    *,
    host: str,
    measured_at: str,
    cap: int = BRIEF_CAP_BYTES,
    budgets: Mapping[str, int] | None = SECTION_BUDGET_BYTES,
) -> str:
    """The injectable text: header, five sections, ``sha256=`` footer; ≤ ``cap`` bytes.

    ``budgets=None`` renders every section in full (the human ``sibyl doctor
    state`` view uses that); the ``cap`` still applies.
    """
    sections = [section_text(f) for f in findings]
    sections.sort(key=lambda s: _ORDER.index(s.section) if s.section in _ORDER else len(_ORDER))

    head = _one_space(
        f"LIVE STATE host={host} measured={measured_at} sections={len(sections)} cap_bytes={cap}"
    )
    lines: list[_Line] = [_Line(head, drop_stamps(head, _HEADER_STAMPS))]
    for section in sections:
        lines.append(section.header_line())
        budget = budgets.get(section.section) if budgets is not None else None
        base = _GLOBAL_RANK_DATED if section.section in _DATED_SECTIONS else _GLOBAL_RANK_BODY
        by_text = {text: section.rank_at(i) for i, text in enumerate(section.lines)}
        for body in _fit(section, budget):
            rank = _GLOBAL_RANK_LOW if by_text.get(body, RANK_KEEP) else base
            lines.append(_Line(body, body, rank))

    # Global guard. The budgets keep this from engaging in practice, but the cap
    # is a promise to the prompt, not to the budgets table, so it is enforced
    # here regardless — and the notice itself is counted. Victims come off the
    # HIGHEST rank first (a section's own drop-first lines, then ordinary bodies,
    # then ledger/calendar, and only last a header): popping from the end of the
    # document made calendar — which dates every other section — go first.
    limit = cap - _SHA_LINE_BYTES
    total = sum(_nbytes(line.shown) + 1 for line in lines)
    if total > limit:
        limit -= _nbytes("[brief truncated: 99999 lines dropped to fit 99999 bytes]") + 1
        order = sorted(range(len(lines)), key=lambda i: (-lines[i].rank, -i))
        doomed: set[int] = set()
        for index in order:
            if total <= limit or index == 0:
                break
            doomed.add(index)
            total -= _nbytes(lines[index].shown) + 1
        notice = f"[brief truncated: {len(doomed)} lines dropped to fit {cap} bytes]"
        lines = [line for i, line in enumerate(lines) if i not in doomed]
        lines.append(_Line(notice, notice, _GLOBAL_RANK_HEADER))

    sha = content_sha256(lines)
    rendered = "\n".join(line.shown for line in lines) + f"\nsha256={sha}\n"
    if _nbytes(rendered) > cap:
        # A raise, not an assert: `python -O` strips asserts, and the cap is a
        # promise to the prompt, not a debugging aid.
        raise ValueError(f"rendered brief is {_nbytes(rendered)} bytes, over the {cap} cap")
    return rendered


def parse_stamp(brief: str) -> tuple[str, str]:
    """``(measured_at, sha256)`` from a rendered brief; ``('unknown', 'unknown')`` if absent.

    The panel bridge mirrors this with a regex; keep the two in step.
    """
    measured = "unknown"
    sha = "unknown"
    stripped = brief.strip().splitlines()
    if stripped:
        for token in stripped[0].split():
            if token.startswith("measured="):
                measured = token.removeprefix("measured=")
        # The bridge validates 64 hex; so does this, or the two disagree about
        # what counts as stamped and `sha256=oops` reads as a real stamp here.
        if _SHA_FOOTER.match(stripped[-1]):
            sha = stripped[-1].removeprefix("sha256=").strip()
    return measured, sha


__all__ = [
    "BRIEF_CAP_BYTES",
    "RANK_DROP_FIRST",
    "RANK_KEEP",
    "SECTION_BUDGET_BYTES",
    "SectionText",
    "content_sha256",
    "db_host_of",
    "db_locality",
    "drop_stamps",
    "omitted_digest",
    "parse_stamp",
    "render_brief",
    "section_text",
    "short_iso",
    "short_systemd_ts",
]
