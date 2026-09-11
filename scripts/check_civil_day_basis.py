#!/usr/bin/env python3
"""Fail when a civil day is derived without naming its calendar.

A civil day is a function of (instant, calendar). Python's ``date`` keeps the
result and discards the calendar, so a UTC-derived day and an ET-derived day
compare equal while answering different questions. This gate makes the derivation
sites visible and stops new ones appearing.

WHAT THIS CATCHES, AND WHY EACH IS HERE
---------------------------------------

Python:

* ``date.today()`` / ``datetime.today()`` / ``datetime.utcnow()`` — the host's
  zone, or naive. On this deployment the host is ET, Postgres is UTC and CI is
  UTC, so the same expression means three different days in three places.
* ``.date()`` on any expression — not only an inline ``datetime.now(...)``. The
  gkx defect coarsened an ALREADY-HELD ``as_of``, so a rule that only matched the
  inline form would have missed the most expensive instance in this repo's
  history.
* a date-only ``strftime``/``format`` (``%Y`` present, no ``%H``/``%M``) and
  ``isoformat()[:10]`` — the kill switch builds its daily-loss day as
  ``datetime.now(UTC).strftime("%Y-%m-%d")``, which has no ``.date()`` call, no
  SQL, and passes ruff's ``DTZ`` rules because a tz argument is present. It was
  the single most dangerous item in the inventory and an earlier version of this
  script could not see it.
* ``tz_localize(None)`` / ``tz_convert(None)`` and ``.dt.date`` — this repo strips
  a UTC zone and then compares against a naive index.

SQL, in string literals and in ``.sql`` files:

* ``::date`` and ``CURRENT_DATE`` and ``date_trunc('day', ...)`` — all resolve in
  the **session** timezone, which nothing pins. ``date_trunc`` is ``civil_day()``
  written in SQL and matches neither of the other two tokens.

The SQL check is per-coercion, not per-statement. A statement-wide "does the text
contain AT TIME ZONE" test passes this:

    SELECT created_at::date, kickoff AT TIME ZONE 'America/New_York' FROM t

where ``created_at::date`` is still session-dependent, and it passes the
wrong-order form ``created_at::date AT TIME ZONE 'zone'``, where the zone is
applied after the instant was already discarded. Only
``(created_at AT TIME ZONE 'zone')::date`` is correct.

WHAT IS HONESTLY OUT OF REACH
-----------------------------

Stated rather than omitted, so nobody mistakes a green run for a clean tree:
interprocedural provenance (a datetime reaching ``.date()`` through several
function returns), dynamically concatenated SQL, ORM-generated expressions,
``resample("D")`` / ``floor("D")`` / ``normalize()`` (correct if and only if the
index's zone is right, which is a runtime property), and arithmetic like
``d - timedelta(days=1)`` that inherits an already-wrong basis. Those need the
carrying type, not a linter.

THE BASELINE IS A RATCHET, NOT AN ALLOWLIST
-------------------------------------------

The first run found 505 unnamed derivations. Individually waiving 505 sites would
be theatre, so the mechanism matches the scale: ``scripts/civil_baseline.txt``
holds one content fingerprint per line, sorted, and a NEW fingerprint fails the
gate. Retiring one is reported and does not fail.

That asymmetry is deliberate and it does not leak. Identity is a hash of the rule
plus the offending source text, never ``path:line`` — so adding a docstring above
a site does not disturb it, and a refactor that *changes* a site produces a new
fingerprint, which fails as new. A site cannot be quietly reworded out of the
baseline; it can only be removed by actually removing the derivation.

Per-rule deadlines live in ``scripts/civil_baseline.txt``'s header as
``# until:<rule>=<date>``: after that date the rule's remaining count must be
below its recorded baseline or the gate fails. A deadline on a class of 226 sites
is a schedule someone can meet; a deadline on each of 226 sites is a wall of
prose nobody reads.

One line per fingerprint, sorted, is also the shape that survives four parallel
worktrees: two branches adding lines merge without conflict.

Exit codes follow ``monitoring/exit_contract.py``: 0 clean, 1 BROKEN (the gate
could not run), 2 findings.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SCAN_ROOTS = ("src/sibyl", "scripts")
SQL_ROOTS = ("src/sibyl", "scripts", "migrations")
BASELINE = Path("scripts/civil_baseline.txt")
_UNTIL_RE = re.compile(r"^#\s*until:(?P<rule>[^=]+)=(?P<date>\d{4}-\d{2}-\d{2})\s*$")

# A date-only format: has a year, has no clock field. `%Y-%m-%d` is the shape the
# kill switch uses; `%Y-%m-%dT%H:%M` is an instant and is fine.
# %F is %Y-%m-%d, %D is %m/%d/%y, %x is the locale date — all civil days that the
# year-token rule alone would miss entirely. %j is the day of the YEAR, a date
# field; counting it as a clock token let `strftime("%Y-%j")` pass as an instant.
_DATE_ONLY_FMT = re.compile(r"%[YyGgFDx]")
_CLOCK_FMT = re.compile(r"%[HIMSfzZs]")

_BANNED_CALLS = {
    "date.today": "host-local; names no calendar",
    "datetime.today": "host-local; names no calendar",
    "datetime.utcnow": "naive UTC; deprecated and unzoned",
}

_BANNED_ATTRS = {
    "tz_localize": "tz_localize(None) deletes the zone but keeps the wall clock",
    "tz_convert": "tz_convert(None) deletes the zone but keeps the wall clock",
}

# `x::date`, `CURRENT_DATE`, `date_trunc('day', x)` — each resolves in the session
# timezone. Captured with a little left context so the correct form can be
# recognised.
_SQL_COERCIONS = (
    (re.compile(r"(?i)::\s*date\b"), "::date"),
    (
        re.compile(r"(?i)\bCAST\s*\((?P<inner>[^()]*(?:\([^()]*\)[^()]*)*)\bAS\s+DATE\s*\)"),
        "CAST AS date",
    ),
    (re.compile(r"(?i)\bCURRENT_DATE\b"), "CURRENT_DATE"),
    (re.compile(r"(?i)\bdate_trunc\s*\(\s*'day'\s*,([^)]*)\)"), "date_trunc('day')"),
)
# A zone literal is either an IANA area/name or a bare name like 'UTC'. Requiring
# a slash flagged `(x AT TIME ZONE 'UTC')::date` — the compliant form the contract
# itself recommends for INTERNAL_UTC — which would have taught people that
# baselining is how you handle UTC.
_ZONED = re.compile(r"(?i)AT\s+TIME\s+ZONE\s+'[A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)?'")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    detail: str
    snippet: str

    @property
    def fingerprint(self) -> str:
        """Rule + FILE + offending text. Not the line number, and not text alone.

        Not the line: adding a docstring above a recorded site would otherwise
        retire its entry and surface a new one in an unrelated PR, which trains
        people to leave defects alone.

        But the file is required, and leaving it out was a real hole. Panel review
        of this PR, five of seven legs independently: with identity as text alone,
        pasting an already-recorded line verbatim into a NEW file reproduces an
        existing fingerprint and the gate stays green. The smallest change that
        adds an unnamed derivation was a copy-paste. The ratchet was monotonic in
        the set of distinct line texts, which is not the thing it claims to bound.

        Per-rule counts are enforced separately, because two identical lines in one
        file still share a fingerprint and count is what bounds that.
        """
        h = hashlib.sha256(f"{self.rule}|{self.path}|{self.snippet.strip()}".encode())
        return h.hexdigest()[:16]


_COUNT_RE = re.compile(r"^#\s*count:(?P<rule>.+)=(?P<n>\d+)\s*$")


def _load_baseline(
    root: Path,
) -> tuple[set[str], dict[str, dt.date], dict[str, int], list[str]]:
    f = root / BASELINE
    if not f.is_file():
        return set(), {}, {}, [f"baseline missing: {BASELINE} (run --emit-baseline)"]
    fps: set[str] = set()
    untils: dict[str, dt.date] = {}
    counts: dict[str, int] = {}
    for line in f.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = _UNTIL_RE.match(line)
            if m:
                untils[m.group("rule").strip()] = dt.date.fromisoformat(m.group("date"))
            m = _COUNT_RE.match(line)
            if m:
                counts[m.group("rule").strip()] = int(m.group("n"))
            continue
        fps.add(line.split()[0])
    return fps, untils, counts, []


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str, lines: list[str]) -> None:
        self.path = path
        self.lines = lines
        self.found: list[Finding] = []

    def _snip(self, node: ast.AST) -> str:
        i = getattr(node, "lineno", 1) - 1
        return self.lines[i].strip() if 0 <= i < len(self.lines) else ""

    def _add(self, node: ast.AST, rule: str, detail: str) -> None:
        self.found.append(
            Finding(self.path, getattr(node, "lineno", 0), rule, detail, self._snip(node))
        )

    @staticmethod
    def _dotted(node: ast.AST) -> str:
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
        return ".".join(reversed(parts))

    def visit_Call(self, node: ast.Call) -> None:
        name = self._dotted(node.func)
        tail = name.rsplit(".", 2)[-2:] if "." in name else [name]
        joined = ".".join(tail)
        if joined in _BANNED_CALLS:
            self._add(node, joined, _BANNED_CALLS[joined])
        if isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr == "date" and not node.args and not node.keywords:
                self._add(node, ".date()", "coerces an instant to a day with no basis")
            elif attr in _BANNED_ATTRS and node.args:
                a = node.args[0]
                if isinstance(a, ast.Constant) and a.value is None:
                    self._add(node, f"{attr}(None)", _BANNED_ATTRS[attr])
            elif attr in ("strftime", "format"):
                for a in node.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        f = a.value
                        if _DATE_ONLY_FMT.search(f) and not _CLOCK_FMT.search(f):
                            self._add(
                                node,
                                "date-only strftime",
                                f"{f!r} renders a day, so it IS a civil-day derivation",
                            )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        # isoformat()[:10] — a day, spelled as a slice
        if (
            isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "isoformat"
            and isinstance(node.slice, ast.Slice)
            and isinstance(node.slice.upper, ast.Constant)
            and node.slice.upper.value == 10
        ):
            self._add(node, "isoformat()[:10]", "a civil day spelled as a slice")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            node.attr == "date"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "dt"
        ):
            self._add(node, ".dt.date", "drops the index zone")
        self.generic_visit(node)


def _operand_before(text: str, end: int) -> str:
    """The expression a cast at ``end`` applies to.

    When the cast follows ``)``, that is the balanced parenthesised group; the
    scan walks back to its opening bracket. Otherwise there is no group, and the
    cast applies to a bare column.

    This is what makes the check per-COERCION rather than per-statement. Only
    ``(col AT TIME ZONE 'z')::date`` is correct: the zone must be inside the group
    the cast consumes. ``col::date AT TIME ZONE 'z'`` applies the zone after the
    instant is already gone, and ``col::date, other AT TIME ZONE 'z'`` borrows a
    different column's zone. A substring test over the whole statement blesses
    both — the exact failure the first timer lint shipped with.
    """
    head = text[:end].rstrip()
    if not head.endswith(")"):
        return ""
    depth = 0
    for i in range(len(head) - 1, -1, -1):
        c = head[i]
        if c == ")":
            depth += 1
        elif c == "(":
            depth -= 1
            if depth == 0:
                return head[i : len(head)]
    return ""


def _scan_sql_text(path: str, text: str, base_line: int = 1) -> list[Finding]:
    out = []
    for line_no, line in enumerate(text.splitlines(), start=base_line):
        for pattern, label in _SQL_COERCIONS:
            for m in pattern.finditer(line):
                if label == "::date":
                    if _ZONED.search(_operand_before(line, m.start())):
                        continue
                elif m.re.groups and _ZONED.search(m.group(1) or ""):
                    continue
                out.append(
                    Finding(
                        path,
                        line_no,
                        f"sql {label}",
                        "resolves in the session timezone, which nothing pins",
                        line.strip(),
                    )
                )
    return out


def scan(root: Path) -> tuple[list[Finding], list[str]]:
    findings, broken = [], []
    seen_roots = 0
    for rel in SCAN_ROOTS:
        d = root / rel
        if not d.is_dir():
            broken.append(f"scan root missing: {rel}")
            continue
        seen_roots += 1
        for f in sorted(d.rglob("*.py")):
            try:
                src = f.read_text()
                tree = ast.parse(src)
            except Exception as exc:  # noqa: BLE001
                broken.append(f"{f}: {type(exc).__name__}: {exc}")
                continue
            rp = str(f.relative_to(root))
            v = _Visitor(rp, src.splitlines())
            v.visit(tree)
            findings.extend(v.found)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    # Case-INSENSITIVE, and `cast` is admitted. The patterns are
                    # themselves case-insensitive, so a lowercase-only prefilter
                    # silently skipped `SELECT CURRENT_DATE`, and admitting only
                    # `::` would have made `CAST(x AS date)` the idiom for getting
                    # past the gate with the defect fully intact.
                    low = node.value.lower()
                    if len(node.value) > 12 and (
                        "::" in low or "date_trunc" in low or "current_date" in low or "cast" in low
                    ):
                        findings.extend(_scan_sql_text(rp, node.value, getattr(node, "lineno", 1)))
    for rel in SQL_ROOTS:
        d = root / rel
        if not d.is_dir():
            continue
        for f in sorted(d.rglob("*.sql")):
            try:
                findings.extend(_scan_sql_text(str(f.relative_to(root)), f.read_text()))
            except Exception as exc:  # noqa: BLE001
                broken.append(f"{f}: {type(exc).__name__}: {exc}")
    if seen_roots == 0:
        broken.append("no scan root found — refusing to report a clean tree")
    return findings, broken


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--today", type=dt.date.fromisoformat, default=None)
    ap.add_argument(
        "--emit-baseline", action="store_true", help="print a baseline pinning current state"
    )
    args = ap.parse_args(argv)
    now = args.today or dt.datetime.now(dt.UTC).date()

    findings, broken = scan(args.root)
    if broken:
        for b in broken:
            print(f"BROKEN: {b}", file=sys.stderr)
        return 1

    by_rule: dict[str, int] = {}
    for f in findings:
        by_rule[f.rule] = by_rule.get(f.rule, 0) + 1

    if args.emit_baseline:
        print("# Civil-day derivation sites without a named basis.")
        print("# One content fingerprint per line, sorted. A NEW fingerprint fails the")
        print("# gate; a retired one is reported only. See check_civil_day_basis.py.")
        print("#")
        print("# Per-rule deadlines. After the date, the rule's count must be BELOW the")
        print("# number recorded here, or the gate fails — a class-level schedule someone")
        print("# can actually meet.")
        for rule in sorted(by_rule):
            print(f"# count:{rule}={by_rule[rule]}")
        print(f"# generated: {now}")
        for fp in sorted({f.fingerprint for f in findings}):
            print(fp)
        return 0

    baseline, untils, counts, missing = _load_baseline(args.root)
    if missing:
        for m in missing:
            print(f"BROKEN: {m}", file=sys.stderr)
        return 1

    current = {f.fingerprint for f in findings}
    # `Finding` is `@dataclass(frozen=True)` without `order=True`, so a bare
    # `sorted()` raises as soon as there are TWO new sites to compare — and one
    # new site is all any test had. Sort by the coordinates the operator needs,
    # which is also the order they want to read them in.
    new = sorted(
        (f for f in findings if f.fingerprint not in baseline),
        key=lambda f: (f.path, f.line, f.rule),
    )
    retired = baseline - current

    print(f"civil-day basis: {len(findings)} derivation site(s) across {len(by_rule)} rule(s)")
    for rule in sorted(by_rule, key=lambda r: -by_rule[r]):
        print(f"  {by_rule[rule]:4d}  {rule}")
    if retired:
        print(f"  ({len(retired)} baseline entr(y/ies) retired — reported, not a failure)")

    for f in new:
        print(
            f"NEW {f.path}:{f.line}  [{f.rule}] {f.detail}\n    {f.snippet}",
            file=sys.stderr,
        )

    # Two identical lines in ONE file share a fingerprint — same rule, same path,
    # same text — so identity alone cannot bound them. The per-rule count is what
    # does, and it is why the baseline header is checked rather than decorative.
    grew = []
    for rule, recorded in counts.items():
        seen = by_rule.get(rule, 0)
        if seen > recorded:
            grew.append(f"{rule}: {seen} site(s), baseline recorded {recorded}")
    for g in grew:
        print(f"GREW    {g}", file=sys.stderr)

    overdue = []
    for rule, deadline in untils.items():
        if now >= deadline and by_rule.get(rule, 0) > 0:
            overdue.append(f"{rule}: {by_rule[rule]} site(s) remain, deadline was {deadline}")
    for o in overdue:
        print(f"OVERDUE {o}", file=sys.stderr)

    if new or overdue or grew:
        print(
            f"\nDETECTED: {len(new)} new unnamed civil-day derivation(s), "
            f"{len(grew)} rule(s) above baseline, {len(overdue)} overdue rule(s)",
            file=sys.stderr,
        )
        return 2
    print("clean: no new unnamed civil-day derivations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
