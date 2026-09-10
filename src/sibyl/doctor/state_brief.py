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

#: Per-section budgets. They sum to 7,300 so header + footer + notices fit under
#: the cap without the global guard ever engaging in normal operation.
SECTION_BUDGET_BYTES: Mapping[str, int] = {
    "flags": 1400,
    "units": 3300,
    "registry": 500,
    "ledger": 1100,
    "calendar": 1000,
}

#: Names shown inline for a long list (the rest is a count; the full list is in --json).
_INLINE_NAMES = 5

_TRUNCATION_RESERVE = 64  # bytes kept back in each section for its own notice
_SHA_LINE_BYTES = len("sha256=") + 64 + 1
_ORDER = ("flags", "units", "registry", "ledger", "calendar")


@dataclass
class _Line:
    """A rendered line plus the version of it that participates in the hash."""

    shown: str
    hashed: str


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
    unit_noun: str = "lines"

    def header_line(self) -> _Line:
        shown = f"## {self.section} observed={self.observed} {self.header}".rstrip()
        hashed = f"## {self.section} {self.header}".rstrip()
        return _Line(shown, hashed)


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
    return name.removesuffix(".service")


# ---------------------------------------------------------------------------
# Per-section renderers
# ---------------------------------------------------------------------------


def _unmeasurable_lines(measured: Mapping[str, Any]) -> list[str]:
    problems = measured.get("unmeasurable") or []
    if isinstance(problems, Mapping):
        return [f"UNMEASURABLE {k}: {v}" for k, v in sorted(problems.items())]
    return [f"UNMEASURABLE: {p}" for p in problems]


def _render_flags(m: Mapping[str, Any]) -> SectionText:
    flags: Mapping[str, Mapping[str, Any]] = m.get("flags") or {}
    examined = int(m.get("units_examined") or 0)
    header = (
        f"env_file={m.get('env_file')} readable={str(m.get('env_file_readable')).lower()} "
        f"units_examined={examined} secret_named_omitted={m.get('secret_named_omitted', 0)}"
    )
    lines = _unmeasurable_lines(m)
    for name in sorted(flags):
        row = flags[name]
        units = list(row.get("units") or [])
        carried = f"units={len(units)}/{examined}"
        if 0 < len(units) <= 3:
            carried += "[" + ",".join(_unit_short(u) for u in units) + "]"
        lines.append(f"{name} file={row.get('env_file')} {carried}")
    unreadable = m.get("units_unreadable") or {}
    if unreadable:
        names = ",".join(sorted(unreadable))
        lines.append(f"environ unreadable for {len(unreadable)} unit(s): {names}")
    return SectionText("flags", str(m.get("observed_at", "")), header, lines, "flags")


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
    lines = _unmeasurable_lines(m)
    both = list(m.get("both_scopes") or [])
    if both:
        # gmk 2026-09-10: 200 unit files exist in both scopes. Listed in full this
        # one line is ~5 KB and would blank the whole section; the count is the
        # fact, the names are in --json.
        lines.append(f"both-scopes: {len(both)} ({_inline_names(both)})")
    # Summary lines FIRST, then one line per unit, grouped so the truncation —
    # when it comes — eats whole unit lines from the least decisive group
    # (active timers) and the "[truncated: N more units]" count stays exact.
    failed = [r for r in rows if r.get("active_state") == "failed"]
    running = [r for r in rows if _is_running(r)]
    timers_active = [r for r in rows if _is_timer(r) and r.get("active_state") == "active"]
    services_other = [
        r for r in rows if not _is_timer(r) and not _is_running(r) and r not in failed
    ]
    timers_other = [r for r in rows if _is_timer(r) and r not in timers_active and r not in failed]
    if services_other:
        lines.append("services not running: " + _state_census(services_other))
    if timers_other:
        lines.append("timers not active: " + _state_census(timers_other))
    for r in failed:
        lines.append(
            f"FAILED {r['name']}[{r['scope']}] {r.get('unit_file_state')} "
            f"since={short_systemd_ts(r.get('exec_main_start'))}"
        )
    for r in running:
        lines.append(
            f"running {_unit_short(str(r['name']))}[{r['scope']}] {r.get('unit_file_state')} "
            f"since={short_systemd_ts(r.get('exec_main_start'))}"
        )
    for r in timers_active:
        nxt = short_systemd_ts(r.get("next_elapse"))
        last = short_systemd_ts(r.get("last_trigger"))
        lines.append(
            f"timer {r['name']}[{r['scope']}] {r.get('unit_file_state')} next={nxt} last={last}"
        )
    return SectionText("units", str(m.get("observed_at", "")), header, lines, "units")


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
    header = (
        f"backend={m.get('backend', '?')} dl_expert_tagged={m.get('dl_expert_tagged', '?')} "
        f"dl_expert_gate_count={m.get('dl_expert_gate_count', '?')}"
    )
    lines = _unmeasurable_lines(m)
    production: Mapping[str, Any] = m.get("production") or {}
    for domain in sorted(production):
        entry = production[domain]
        if entry:
            lines.append(f"{domain} production={entry.get('model_id')} v{entry.get('version')}")
        else:
            lines.append(f"{domain} production=None")
    return SectionText("registry", str(m.get("observed_at", "")), header, lines, "domains")


def _render_ledger(m: Mapping[str, Any]) -> SectionText:
    domains: Mapping[str, Mapping[str, Any]] = m.get("domains") or {}
    zero = list(m.get("domains_with_zero_rows") or [])
    # db_now is a CLOCK, not a value: it rides in the observed slot so a ledger
    # that has not changed hashes the same across two reads a day apart.
    observed = f"{m.get('observed_at', '')} db_now={short_iso(m.get('db_now'))}"
    header = f"db={m.get('database', '?')} non_backtest zero_row_domains={len(zero)}"
    lines = _unmeasurable_lines(m)
    for domain in sorted(domains):
        t = domains[domain]
        lines.append(
            f"{domain} rows={t.get('rows', 0)} settled={t.get('settled', 0)} "
            f"open={t.get('unsettled', 0)} "
            f"oldest_open={short_iso(t.get('oldest_unsettled_predicted_at'))} "
            f"newest_pred={short_iso(t.get('newest_predicted_at'))} "
            f"newest_settled={short_iso(t.get('newest_settled_at'))}"
        )
    if m.get("truncated"):
        lines.append("[domain rows hit the query LIMIT — junk domains present]")
    return SectionText("ledger", observed, header, lines, "domains")


def _render_calendar(m: Mapping[str, Any]) -> SectionText:
    # now_utc is the clock the civil days were derived from — a stamp, not a value.
    observed = f"{m.get('observed_at', '')} now_utc={short_iso(m.get('now_utc'))}"
    header = ""
    lines = _unmeasurable_lines(m)
    civil: Mapping[str, str] = m.get("civil_day") or {}
    if civil:
        lines.append("civil " + " ".join(f"{k}={v}" for k, v in sorted(civil.items())))
    nfl: Mapping[str, Any] = m.get("nfl") or {}
    if nfl:
        extra = ""
        if nfl.get("season") is not None:
            extra = f" season={nfl.get('season')} week={nfl.get('week')} game={nfl.get('game_id')}"
        lines.append(
            f"nfl next_kickoff={short_iso(nfl.get('next_kickoff'))} "
            f"future_games={nfl.get('future_games', 0)}{extra} db={nfl.get('database', '?')}"
        )
    fomc: Mapping[str, Any] = m.get("fomc") or {}
    if fomc:
        lines.append(
            f"fomc next={short_iso(fomc.get('next'))} "
            f"calendar_ends={short_iso(fomc.get('calendar_last_entry'))}"
        )
    timers: Mapping[str, Sequence[Mapping[str, Any]]] = m.get("retrain_timers") or {}
    for name in sorted(timers):
        rows = timers[name]
        if not rows:
            lines.append(f"timer {name} ABSENT in both scopes")
            continue
        for r in rows:
            nxt = short_systemd_ts(r.get("next_elapse"))
            last = short_systemd_ts(r.get("last_trigger"))
            lines.append(
                f"timer {name}[{r.get('scope')}] {r.get('unit_file_state')} "
                f"{r.get('active_state')}/{r.get('sub_state')} next={nxt} last={last}"
            )
    return SectionText("calendar", observed, header, lines, "lines")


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


def _fit(section: SectionText, budget: int | None) -> list[str]:
    """Body lines that fit the budget, plus a truncation notice if any were cut."""
    if budget is None:
        return list(section.lines)
    header_cost = _nbytes(section.header_line().shown) + 1
    remaining = budget - header_cost - _TRUNCATION_RESERVE
    kept: list[str] = []
    for line in section.lines:
        cost = _nbytes(line) + 1
        if cost > remaining:
            break
        kept.append(line)
        remaining -= cost
    dropped = len(section.lines) - len(kept)
    if dropped:
        kept.append(
            f"[truncated: {dropped} more {section.unit_noun} not shown; full table in --json]"
        )
    return kept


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

    static_head = f"host={host} sections={len(sections)} cap_bytes={cap}"
    lines: list[_Line] = [
        _Line(
            f"LIVE STATE host={host} measured={measured_at} sections={len(sections)} "
            f"cap_bytes={cap}",
            f"LIVE STATE {static_head}",
        )
    ]
    for section in sections:
        lines.append(section.header_line())
        budget = budgets.get(section.section) if budgets is not None else None
        lines.extend(_Line(body, body) for body in _fit(section, budget))

    # Global guard. The budgets keep this from engaging in practice, but the cap
    # is a promise to the prompt, not to the budgets table, so it is enforced
    # here regardless — and the notice itself is counted.
    limit = cap - _SHA_LINE_BYTES
    total = sum(_nbytes(line.shown) + 1 for line in lines)
    if total > limit:
        limit -= _nbytes("[brief truncated: 99999 lines dropped to fit 99999 bytes]") + 1
        dropped = 0
        while total > limit and len(lines) > 1:
            victim = lines.pop()
            total -= _nbytes(victim.shown) + 1
            dropped += 1
        notice = f"[brief truncated: {dropped} lines dropped to fit {cap} bytes]"
        lines.append(_Line(notice, notice))

    sha = content_sha256(lines)
    rendered = "\n".join(line.shown for line in lines) + f"\nsha256={sha}\n"
    assert _nbytes(rendered) <= cap, (_nbytes(rendered), cap)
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
        last = stripped[-1]
        if last.startswith("sha256="):
            sha = last.removeprefix("sha256=").strip()
    return measured, sha


__all__ = [
    "BRIEF_CAP_BYTES",
    "SECTION_BUDGET_BYTES",
    "SectionText",
    "content_sha256",
    "parse_stamp",
    "render_brief",
    "section_text",
    "short_iso",
    "short_systemd_ts",
]
