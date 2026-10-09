"""INC (DB-11): Live's system health reads the open incidents from their route, calls the
kill-switch halts halts, triages failed units by their systemd kind, and its hero is never
TRADING CLEAN unless the incidents were read and no critical one is open (live-09).

CI runs no browser: these are properties of the page source, checked statically, each with a
must-fail control. That the page renders is a browser check (``--panels``).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PAGE = (REPO / "src/sibyl/monitoring/static/portal/pages/live.html").read_text()
ROUTE = "/api/portal/incidents/open"


def _script(page: str) -> str:
    return page[page.index("<script>") : page.index("</script>")]


def _function(page: str, name: str) -> str:
    js = _script(page)
    start = js.find(f"function {name}(")
    if start < 0:
        return ""
    end = js.find("\n  function ", start + 1)
    end2 = js.find("\n  async function ", start + 1)
    ends = [e for e in (end, end2) if e >= 0]
    return js[start : min(ends)] if ends else js[start:]


def _read_problems(page: str) -> list[str]:
    problems = []
    load = _function(page, "loadSystemHealth")
    if f'App.fetchJSON("{ROUTE}").catch((e) => ({{ error: why(e) }}))' not in load:
        problems.append("loadSystemHealth does not read the incidents route (a failure an error)")
    if "renderSystemHealth({ haltsResp, unitsResp, incResp })" not in load:
        problems.append("loadSystemHealth does not hand the incidents to the renderer")
    boot = _function(page, "bootComposite")
    if 'bad("incidents_open")' not in boot or "incResp: data.incidents_open" not in boot:
        problems.append("the composite's incidents section is not read (or not its fallback)")
    return problems


def _naming_problems(page: str) -> list[str]:
    body = _function(page, "renderSystemHealth")
    problems = []
    if re.search(r"\bincidents\s*=\s*haltsResp", body):
        problems.append("kill-switch halts are called incidents")
    if "TRADING INCIDENTS" in page:
        problems.append("the halts block is still labelled TRADING INCIDENTS")
    for label in ("KILL-SWITCH HALTS", "OPEN INCIDENTS"):
        if f'text: "{label}"' not in body:
            problems.append(f"no {label} block")
    if "const incidents = incErr ? [] : (incResp.incidents || []);" not in body:
        problems.append("the incidents block does not come from the incidents route")
    return problems


def _triage_problems(page: str) -> list[str]:
    body = _function(page, "renderSystemHealth")
    problems = []
    if re.search(r"BATCH\s*=\s*/", body) or ".test(u.unit" in body:
        problems.append("failed units are triaged by a name regex")
    if 'failed.filter(u => u.kind !== "batch")' not in body:
        problems.append("services are not every failed unit whose kind is not batch")
    if 'failed.filter(u => u.kind === "batch")' not in body:
        problems.append("batch is not the units whose kind is batch")
    return problems


def _verdict_feed_problems(page: str) -> list[str]:
    body = _function(page, "renderSystemHealth")
    problems = []
    for line in (
        'const incErr = !incResp || incResp.error ? String((incResp && incResp.error) || "no response") : null;',
        "_verdict.incidents = incErr ? { error: incErr } : { critical: sev.critical, open: nOpen };",
        "_verdict.haltsError = haltsErr;",
    ):
        if line not in body:
            problems.append(f"the hero is not fed: {line}")
    if "_verdict.incidents = null;" not in _script(page):
        problems.append("teardown does not reset the incidents (a re-entry would replay them)")
    return problems


def _branches(body: str) -> list[tuple[str | None, str]]:
    """The verdict's (guard, state) pairs in order; the last state's guard is None."""
    out: list[tuple[str | None, str]] = []
    pending: str | None = None
    for m in re.finditer(r'\n    if \((?P<cond>.+)\) \{|return \{ state: "(?P<state>[^"]+)"', body):
        if m.group("cond") is not None:
            pending = m.group("cond")
        else:
            out.append((pending, m.group("state")))
            pending = None
    return out


EXPECTED_BRANCHES = [
    ("v.halts == null || v.tripped == null || v.incidents == null", "READING…"),
    ("(v.halts || 0) > 0 || (v.tripped || 0) > 0", "BREACH"),
    # Main's K1+K2 cutout (fold-2): a halt, never a BREACH by itself (rebase onto #2551).
    ("(v.cutouts || 0) > 0", "HALTED (CUTOUT)"),
    ("(v.services || 0) > 0 || crit !== 0 || v.haltsError", "DEGRADED"),
    (None, "TRADING CLEAN"),
]


def _hero_problems(page: str) -> list[str]:
    body = _function(page, "heroVerdict")
    problems = []
    if _branches(body) != EXPECTED_BRANCHES:
        problems.append(f"the verdict's branches are {_branches(body)}")
    if "const crit = v.incidents.error ? null : v.incidents.critical;" not in body:
        problems.append("an unread incidents table is not crit null")
    if 'const tail = v.haltsError ? " — needs eyes" : " — book unhalted, needs eyes";' not in body:
        problems.append("the verdict says 'book unhalted' when the halts were unreadable")
    if "heroVerdict(_verdict)" not in _function(page, "renderHero"):
        problems.append("the hero does not render the verdict")
    return problems


def test_live_reads_the_open_incidents_route() -> None:
    assert _read_problems(PAGE) == []


def test_halts_are_halts_and_incidents_are_incidents() -> None:
    assert _naming_problems(PAGE) == []


def test_failed_units_are_triaged_by_their_kind() -> None:
    assert _triage_problems(PAGE) == []


def test_the_hero_is_fed_the_incidents() -> None:
    assert _verdict_feed_problems(PAGE) == []


def test_zero_halts_and_three_critical_incidents_are_degraded_never_clean() -> None:
    """With 0 halts and 0 tripped gates the verdict is DEGRADED unless crit === 0, and crit
    is null when the table was unreadable: 3 critical → DEGRADED, unread → DEGRADED, and only
    a read table with 0 critical (and no down service, no unread halts) → TRADING CLEAN."""
    assert _hero_problems(PAGE) == []


def _cutout_problems(page: str) -> list[str]:
    body = _function(page, "heroVerdict")
    start = body.find("if ((v.cutouts || 0) > 0) {")
    end = body.find('return { state: "HALTED (CUTOUT)"', start)
    if start < 0 or end < 0:
        return ["no HALTED (CUTOUT) branch"]
    branch = body[start:end]
    problems = []
    for bit, why in (
        ('bits.push(plural(v.services, "service") + " down")', "a down service"),
        ('bits.push("incidents unreadable")', "an unreadable incidents table"),
        ('bits.push(plural(crit, "critical incident") + " open")', "an open critical incident"),
    ):
        if bit not in branch:
            problems.append(f"the cutout verdict hides {why}")
    return problems


def test_a_cutout_still_says_what_else_needs_eyes() -> None:
    """Rebase onto #2551 (K1+K2): main's cutout verdict sits before DEGRADED, so it must
    still name what DEGRADED would have (a down service, an unread or critical incident):
    the cutout state never hides them."""
    assert _cutout_problems(PAGE) == []


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        (_read_problems, f'App.fetchJSON("{ROUTE}")', 'App.fetchJSON("/api/portal/halts/active")'),
        (
            _read_problems,
            ".catch((e) => ({ error: why(e) })),\n    ]);",
            ".catch(() => ({ incidents: [] })),\n    ]);",
        ),
        (_read_problems, ' || bad("incidents_open")', ""),
        (
            _naming_problems,
            "const halts = haltsResp.halts || [];",
            "const incidents = haltsResp.halts || [];",
        ),
        (_naming_problems, 'text: "OPEN INCIDENTS" }', 'text: "INCIDENTS" }'),
        (
            _triage_problems,
            'failed.filter(u => u.kind === "batch")',
            "failed.filter(u => /soak|cohort/.test(u.unit))",
        ),
        (
            _triage_problems,
            'failed.filter(u => u.kind !== "batch")',
            'failed.filter(u => u.kind === "service")',
        ),
        (_verdict_feed_problems, "incErr ? { error: incErr } :", "incErr ? { critical: 0 } :"),
        (
            _verdict_feed_problems,
            "_verdict.incidents = null;",
            "_verdict.incidents = _verdict.incidents;",
        ),
        (_hero_problems, "crit !== 0 || v.haltsError", "crit > 0 || v.haltsError"),
        (_hero_problems, " || v.incidents == null) {", ") {"),
        (_hero_problems, " || v.haltsError) {", ") {"),
        (
            _hero_problems,
            "v.incidents.error ? null : v.incidents.critical",
            "v.incidents.critical || 0",
        ),
        (
            _hero_problems,
            'v.haltsError ? " — needs eyes" : " — book unhalted, needs eyes"',
            '" — book unhalted, needs eyes"',
        ),
    ],
    ids=[
        "no-route",
        "failure-as-empty",
        "composite-unread",
        "halts-as-incidents",
        "no-incidents-block",
        "name-regex",
        "unknown-kind-hidden",
        "unread-as-zero",
        "no-teardown",
        "unread-is-clean",
        "clean-before-read",
        "unread-halts-clean",
        "crit-defaults-zero",
        "unread-halts-unhalted",
    ],
)
def test_each_check_rejects_its_regression(check, old: str, new: str) -> None:
    assert PAGE.count(old) == 1, old
    assert check(PAGE.replace(old, new)) != []
