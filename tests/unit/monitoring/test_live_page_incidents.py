"""INC (DB-11): Live's system health reads the open incidents from their route, calls the
kill-switch halts halts, triages failed units by their systemd kind, and its hero is never
TRADING CLEAN unless the incidents were read and no critical one is open (live-09).

Round 1 (review fold): a halts read that failed is never "no halts"; a real composite halt is
never swapped for a fallback body; the health section renders the halts and the services
without waiting on the incidents; and an older poll's late answer never repaints a newer one.

CI runs no browser: the page's functions are pinned statically, whole and comment-free, each
with a must-fail control. The node tests below run the page's own ``heroVerdict`` and
``loadSystemHealth`` and skip without node. That the page renders is a browser check.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
PAGE = (REPO / "src/sibyl/monitoring/static/portal/pages/live.html").read_text()
ROUTE = "/api/portal/incidents/open"


def _script(page: str) -> str:
    return page[page.index("<script>") : page.index("</script>")]


def _raw(page: str, name: str) -> str:
    """One top-level function, raw ('' if absent)."""
    js = _script(page)
    start = js.find(f"function {name}(")
    if start < 0:
        return ""
    ends = [
        e
        for e in (js.find("\n  function ", start + 1), js.find("\n  async function ", start + 1))
        if e >= 0
    ]
    return js[start : min(ends)] if ends else js[start:]


def _code(page: str, name: str) -> str:
    """One top-level function without ``//`` comments, whitespace-normalised."""
    lines = [re.sub(r"\s*//.*$", "", line) for line in _raw(page, name).split("\n")]
    return " ".join(" ".join(lines).split())


# ── the reads ───────────────────────────────────────────────────────────────

#: loadSystemHealth, whole: a generation per poll; each read the composite answered stands
#: and only a missing one is fetched; a failed read is an error; the halts and the services
#: render first, the incidents augment them; a stale generation never renders.
_LOAD_SYSTEM_HEALTH = (
    "function loadSystemHealth(have = {}) { const gen = ++_healthGen; const current = () =>"
    ' gen === _healthGen; const mount = document.getElementById("live-health-mount"); if'
    ' (mount && !mount.firstChild) App.renderLoading(mount, "loading health…"); const why ='
    " (e) => String((e && e.message) || e); const read = (got, url, onError) => (got ?"
    " Promise.resolve(got) : App.fetchJSON(url).catch(onError)); const incRead ="
    f' read(have.inc, "{ROUTE}", (e) => ({{ error: why(e) }})); const [haltsResp,'
    ' unitsResp] = await Promise.all([ read(have.halts, "/api/portal/halts/active", (e) =>'
    ' ({ halts: [], error: why(e) })), read(have.units, "/api/portal/units/failed", () =>'
    " ({ units: [] })), ]); if (!current()) return; if (!have.inc) renderSystemHealth({"
    " haltsResp, unitsResp, incResp: undefined }); const incResp = await incRead; if"
    " (!current()) return; renderSystemHealth({ haltsResp, unitsResp, incResp }); }"
)
_COMPOSITE_HEALTH = (
    'loadSystemHealth({ halts: good("halts_active"), units: good("units_failed"),'
    ' inc: good("incidents_open") });'
)


def _read_problems(page: str) -> list[str]:
    problems = []
    if _code(page, "loadSystemHealth") != _LOAD_SYSTEM_HEALTH:
        problems.append("loadSystemHealth is not its pinned body (reads, generations, order)")
    boot = _code(page, "bootComposite")
    if "const good = (sec) => (bad(sec) ? null : data[sec]);" not in boot:
        problems.append("the composite's health reads do not each stand on their own")
    if _COMPOSITE_HEALTH not in boot:
        problems.append("the composite does not hand its good health reads to the loader")
    if "renderSystemHealth(" in boot:
        problems.append("the composite renders health itself (a fallback could swap a real halt)")
    if "_healthGen++;" not in _script(page).split("App.pages.live.teardown", 1)[-1][:900]:
        problems.append("teardown does not retire the health generation")
    return problems


def _naming_problems(page: str) -> list[str]:
    body = _raw(page, "renderSystemHealth")
    problems = []
    if re.search(r"\bincidents\s*=\s*haltsResp", body):
        problems.append("kill-switch halts are called incidents")
    if "TRADING INCIDENTS" in page:
        problems.append("the halts block is still labelled TRADING INCIDENTS")
    for label in ("KILL-SWITCH HALTS", "OPEN INCIDENTS"):
        if f'text: "{label}"' not in body:
            problems.append(f"no {label} block")
    if "const incidents = incLoading || incErr ? [] : (incResp.incidents || []);" not in body:
        problems.append("the incidents block does not come from the incidents route")
    if '(i.muted ? " · muted" : "")' not in body:
        problems.append("a muted incident is not labelled")
    return problems


def _triage_problems(page: str) -> list[str]:
    body = _raw(page, "renderSystemHealth")
    problems = []
    if re.search(r"BATCH\s*=\s*/", body) or ".test(u.unit" in body:
        problems.append("failed units are triaged by a name regex")
    if 'failed.filter(u => u.kind !== "batch")' not in body:
        problems.append("services are not every failed unit whose kind is not batch")
    if 'failed.filter(u => u.kind === "batch")' not in body:
        problems.append("batch is not the units whose kind is batch")
    return problems


_FEED = [
    "const haltsErr = haltsResp.error || haltsResp.available === false"
    ' ? String(haltsResp.error || "halts unavailable") : null;',
    "const incLoading = incResp === undefined;",
    "const incErr = incLoading ? null"
    ' : !incResp || incResp.error ? String((incResp && incResp.error) || "no response")'
    ' : typeof incResp.n_open !== "number" ? "no count in the response" : null;',
    "_verdict.incidents = incLoading ? null"
    " : incErr ? { error: incErr } : { critical: sev.critical, open: nOpen };",
    "_verdict.haltsError = haltsErr;",
]


def _verdict_feed_problems(page: str) -> list[str]:
    body = _code(page, "renderSystemHealth")
    problems = [f"the hero is not fed: {line}" for line in _FEED if line not in body]
    if "_verdict.incidents = null;" not in _script(page):
        problems.append("teardown does not reset the incidents (a re-entry would replay them)")
    return problems


# ── the hero ────────────────────────────────────────────────────────────────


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
    ("v.halts == null || v.tripped == null", "READING…"),
    ("(v.halts || 0) > 0 || (v.tripped || 0) > 0", "BREACH"),
    # Main's K1+K2 cutout (fold-2): a halt, never a BREACH by itself (rebase onto #2551).
    ("(v.cutouts || 0) > 0", "HALTED (CUTOUT)"),
    ("(v.services || 0) > 0 || (inc != null && crit !== 0) || v.haltsError", "DEGRADED"),
    ("inc == null", "READING…"),
    (None, "TRADING CLEAN"),
]
_CRIT = (
    'const crit = inc == null ? undefined : typeof inc.critical === "number" ? inc.critical : null;'
)
_TAIL = 'const tail = v.haltsError ? " — needs eyes" : " — book unhalted, needs eyes";'


def _hero_problems(page: str) -> list[str]:
    body = _raw(page, "heroVerdict")
    problems = []
    if _branches(body) != EXPECTED_BRANCHES:
        problems.append(f"the verdict's branches are {_branches(body)}")
    if _CRIT not in _code(page, "heroVerdict"):
        problems.append("an unread (or count-less) incidents table is not crit null")
    if _TAIL not in body:
        problems.append("the verdict says 'book unhalted' when the halts were unreadable")
    if "heroVerdict(_verdict)" not in _raw(page, "renderHero"):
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
    """The chain, pinned: with 0 halts and 0 tripped gates the verdict is DEGRADED when a read
    table has crit !== 0 (crit is null when unreadable), READING while the incidents are in
    flight, and TRADING CLEAN only on a read table with 0 critical. Executed below."""
    assert _hero_problems(PAGE) == []


def _cutout_problems(page: str) -> list[str]:
    body = _code(page, "heroVerdict")
    start = body.find("if ((v.cutouts || 0) > 0) {")
    end = body.find('return { state: "HALTED (CUTOUT)"', start)
    if start < 0 or end < 0:
        return ["no HALTED (CUTOUT) branch"]
    branch = body[start:end]
    problems = []
    for bit, why in (
        ('if (v.services) bits.push(plural(v.services, "service") + " down");', "a down service"),
        (
            'if (inc != null && crit === null) bits.push("incidents unreadable");',
            "an unreadable incidents table",
        ),
        (
            'else if (inc != null && crit !== 0) bits.push(plural(crit, "critical incident")',
            "an open critical incident",
        ),
    ):
        if bit not in branch:
            problems.append(f"the cutout verdict hides {why}")
    return problems


def test_a_cutout_still_says_what_else_needs_eyes() -> None:
    """Rebase onto #2551 (K1+K2): main's cutout verdict sits before DEGRADED, so it must
    still name what DEGRADED would have (a down service, an unread or critical incident),
    and, like DEGRADED, speak of the incidents only once their read has answered."""
    assert _cutout_problems(PAGE) == []


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        (_read_problems, f'read(have.inc, "{ROUTE}"', 'read(have.inc, "/api/portal/halts/active"'),
        (
            _read_problems,
            f'"{ROUTE}", (e) => ({{ error: why(e) }}));',
            f'"{ROUTE}", () => ({{ incidents: [] }}));',
        ),
        (
            _read_problems,
            '    loadSystemHealth({ halts: good("halts_active"), units: good("units_failed"),'
            ' inc: good("incidents_open") });',
            '    if (bad("incidents_open")) loadSystemHealth();\n    else renderSystemHealth({'
            " haltsResp: data.halts_active, unitsResp: data.units_failed, incResp:"
            " data.incidents_open });",
        ),
        (
            _read_problems,
            "    ]);\n    if (!current()) return;\n",
            "    ]);\n",
        ),
        (
            _read_problems,
            "    if (!have.inc) renderSystemHealth({ haltsResp, unitsResp, incResp: undefined });\n",
            "",
        ),
        (
            _read_problems,
            "(e) => ({ halts: [], error: why(e) })),\n      read(have.units",
            "() => ({ halts: [] })),\n      read(have.units",
        ),
        (
            _read_problems,
            "    _healthGen++;  // a health read still in flight",
            "    // a health read still in flight",
        ),
        (
            _naming_problems,
            "const halts = haltsResp.halts || [];",
            "const incidents = haltsResp.halts || [];",
        ),
        (_naming_problems, 'text: "OPEN INCIDENTS" }', 'text: "INCIDENTS" }'),
        (_naming_problems, '(i.muted ? " · muted" : "")', '""'),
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
        (_verdict_feed_problems, " || haltsResp.available === false", ""),
        (
            _verdict_feed_problems,
            ': typeof incResp.n_open !== "number" ? "no count in the response" : null;',
            ": null;",
        ),
        (
            _verdict_feed_problems,
            "_verdict.incidents = null;",
            "_verdict.incidents = _verdict.incidents;",
        ),
        (
            _hero_problems,
            "(inc != null && crit !== 0) || v.haltsError",
            "(inc != null && crit > 0) || v.haltsError",
        ),
        (
            _hero_problems,
            '    if (inc == null) {\n      return { state: "READING…"',
            '    if (false) {\n      return { state: "READING…"',
        ),
        (_hero_problems, " || v.haltsError) {", ") {"),
        (
            _hero_problems,
            'typeof inc.critical === "number" ? inc.critical : null',
            "inc.critical || 0",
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
        "composite-swap",
        "stale-poll-paints",
        "blocks-on-incidents",
        "halts-failure-as-empty",
        "no-teardown-generation",
        "halts-as-incidents",
        "no-incidents-block",
        "muted-unlabelled",
        "name-regex",
        "unknown-kind-hidden",
        "unread-as-zero",
        "unavailable-halts-clean",
        "countless-as-read",
        "no-teardown",
        "unread-is-clean",
        "clean-while-loading",
        "unread-halts-clean",
        "crit-defaults-zero",
        "unread-halts-unhalted",
    ],
)
def test_each_check_rejects_its_regression(check, old: str, new: str) -> None:
    assert PAGE.count(old) == 1, old
    assert check(PAGE.replace(old, new)) != []


# ── executed (node; skips without it) ───────────────────────────────────────


def _node(script: str, arg: Any) -> Any:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    done = subprocess.run(
        [node, "-e", script, json.dumps(arg)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(done.stdout)


def _v(**kw: Any) -> dict[str, Any]:
    return {"halts": 0, "tripped": 0, "services": 0, "haltsError": None, **kw}


def test_the_verdict_executed() -> None:
    """The hero's own function over the cases that matter (round 1, MUST 6)."""
    cases = [
        _v(incidents={"critical": 3, "open": 5}),
        _v(incidents={"error": "PG unreachable: incidents are not shown"}),
        _v(incidents={"critical": None, "open": None}),
        _v(incidents=None),
        _v(incidents=None, services=1),
        _v(incidents=None, halts=1),
        _v(incidents={"critical": 0, "open": 0}, haltsError="internal error (id=ab12cd34)"),
        _v(incidents={"critical": 0, "open": 4}),
        _v(tripped=None, incidents={"critical": 0, "open": 0}),
        # Main's K1+K2 cutout, carried into the verdict by the rebase onto #2551.
        _v(cutouts=1, incidents={"critical": 0, "open": 0}),
        _v(cutouts=1, services=2, incidents={"error": "PG unreachable"}),
        _v(cutouts=2, incidents=None),
        _v(cutouts=1, halts=1, incidents={"critical": 0, "open": 0}),
    ]
    script = (
        _raw(PAGE, "heroVerdict")
        + "\nconsole.log(JSON.stringify(JSON.parse(process.argv[1]).map(heroVerdict)));"
    )
    got = [(g["state"], g["sub"]) for g in _node(script, cases)]
    cutout = "halted by a daily-loss cutout (stays until manually reset)"
    assert got == [
        ("DEGRADED", "3 critical incidents open — book unhalted, needs eyes"),
        ("DEGRADED", "incidents unreadable — book unhalted, needs eyes"),
        ("DEGRADED", "incidents unreadable — book unhalted, needs eyes"),
        ("READING…", "no halts · no latched gates · services up · incidents loading"),
        ("DEGRADED", "1 service down — book unhalted, needs eyes"),
        ("BREACH", "1 halt — trading is NOT clean"),
        ("DEGRADED", "halts unreadable — needs eyes"),
        ("TRADING CLEAN", "no halts · no latched gates · no critical incidents · services up"),
        ("READING…", "gathering halts and risk gates"),
        ("HALTED (CUTOUT)", f"1 book {cutout}"),
        ("HALTED (CUTOUT)", f"1 book {cutout} · 2 services down · incidents unreadable"),
        ("HALTED (CUTOUT)", f"2 books {cutout}"),
        ("BREACH", "1 halt · 1 cut out — trading is NOT clean"),
    ]


def test_an_older_polls_late_answer_never_repaints() -> None:
    """Two polls; the newer one's reads land first, the older one's after. Only the newer
    poll renders, its halts and services before its incidents (round 1, MUSTs 2 and 3)."""
    js = _script(PAGE)
    loader = js[
        js.index("async function loadSystemHealth(") : js.index("\n  function renderSystemHealth(")
    ]
    script = (
        "let _healthGen = 0; const renders = []; const waiting = {};\n"
        "const App = { renderLoading() {}, fetchJSON: (url) => new Promise((res) =>"
        " (waiting[url] = waiting[url] || []).push(res)) };\n"
        "const document = { getElementById: () => ({ firstChild: true }) };\n"
        "function renderSystemHealth(x) { renders.push([x.haltsResp.tag, x.unitsResp.tag,"
        " x.incResp === undefined ? 'loading' : x.incResp.tag]); }\n" + loader + "\n(async () => {"
        " const older = loadSystemHealth({}); const newer = loadSystemHealth({});"
        " const answer = (i, tag) => { for (const url of Object.keys(waiting))"
        " waiting[url][i]({ tag, halts: [], units: [] }); };"
        " answer(1, 'new'); await newer; answer(0, 'old'); await older;"
        " console.log(JSON.stringify(renders)); })();"
    )
    assert _node(script, None) == [["new", "new", "loading"], ["new", "new", "new"]]


PORTAL_JS = (REPO / "src/sibyl/monitoring/static/portal/js/portal.js").read_text()
_TOPBAR = (
    "const halts = (haltsData && !haltsData.error && Array.isArray(haltsData.halts))"
    " ? haltsData.halts : null;"
)


def test_the_topbar_reads_a_halts_error_as_unknown() -> None:
    """The fail-closed halts body (an error and an empty list) is the amber "?" on every
    page's topbar, never the reassuring "—" of a confirmed empty list (round 1, MUST 1)."""
    assert PORTAL_JS.count(_TOPBAR) == 1
    regressed = PORTAL_JS.replace(_TOPBAR, _TOPBAR.replace("!haltsData.error && ", ""))
    assert regressed.count(_TOPBAR) == 0  # the control: the pin sees the regression
    script = (
        "const pick = (haltsData) => { " + _TOPBAR + " return halts; };"
        "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(pick)));"
    )
    got = _node(
        script,
        [
            {"halts": [], "count": None, "available": False, "error": "internal error (id=1)"},
            {"halts": [], "count": 0},
            None,
        ],
    )
    assert got == [None, [], None]
