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
    "function loadSystemHealth(have = {}) { const gen = ++_healthGen; const current = () => "
    "_visit.alive && gen === _healthGen; const mount = "
    'document.getElementById("live-health-mount"); if (mount && !mount.firstChild) '
    'App.renderLoading(mount, "loading health…"); const why = (e) => String((e && '
    "e.message) || e); const read = (got, url, what, onError) => (got ? "
    "Promise.resolve(got) : timeboxed(App.fetchJSON(url), 20000, what).catch(onError)); "
    "const incRead = have.inc ? Promise.resolve(have.inc) : "
    'timeboxed(App.fetchJSON("/api/portal/incidents/open"), 20000, "the incidents '
    'read").catch((e) => ({ error: why(e) })); const [haltsResp, unitsResp] = await '
    'Promise.all([ read(have.halts, "/api/portal/halts/active", "the halts read", (e) => ({ '
    'halts: [], error: why(e) })), read(have.units, "/api/portal/units/failed", "the '
    'failed-units read", (e) => ({ units: [], error: why(e) })), ]); if (!current()) '
    "return; if (!have.inc) renderSystemHealth({ haltsResp, unitsResp, incResp: undefined "
    "}); const incResp = await incRead; if (!current()) return; renderSystemHealth({ "
    "haltsResp, unitsResp, incResp }); }"
)
_COMPOSITE_HEALTH = (
    'if (healthStands()) loadSystemHealth({ halts: good("halts_active"), units:'
    ' good("units_failed"), inc: good("incidents_open") });'
)
#: The composite's own generation (round 2, MUST 1): the health generation when it STARTED;
#: its health sections stand only if no newer health read started since, in a live visit.
_COMPOSITE_GEN = [
    "const healthGen = _healthGen;",
    "const healthStands = () => _visit.alive && _healthGen === healthGen;",
    "loadTraders(); if (healthStands()) loadSystemHealth(); loadPortfolioGreeks();",
]
_RETIRE = "function retireVisit() { _visit.alive = false; _healthGen++; }"
_TIMEBOXED = (
    "function timeboxed(read, ms, what) { let timer; const timeout = new Promise((_, reject) =>"
    ' { timer = setTimeout(() => reject(new Error(what + " timed out after " + ms / 1000 + "'
    ' s")), ms); }); return Promise.race([read, timeout]).finally(() => clearTimeout(timer)); }'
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
    for line in _COMPOSITE_GEN:
        if line not in boot:
            problems.append(f"the composite's health is not held to its start: {line}")
    if boot.count("if (!_visit.alive) return;") != 2:
        problems.append("a torn-down visit's composite can still paint")
    if "retireVisit();" not in _script(page).split("App.pages.live.teardown", 1)[-1][:900]:
        problems.append("teardown does not retire the visit")
    if _code(page, "retireVisit") != _RETIRE:
        problems.append("retiring a visit does not kill its token and its generation")
    if _code(page, "timeboxed") != _TIMEBOXED:
        problems.append("a hung incidents read is not timed out")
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
    if body.count('text: "SERVICE FAILURES"') != 1:
        problems.append("SERVICE FAILURES is labelled more (or less) than once")
    if "` · ${incText} · ${services.length} service · ${batch.length} batch` +" not in body:
        problems.append("an unread scan drops the service and batch counts it did read")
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
    # INC-2: a failed-unit scan that could not run is unread, never "no failures".
    "const unitsErr = unitsResp.error || unitsResp.available === false"
    ' ? String(unitsResp.error || "failed units unavailable") : null;',
    "_verdict.unitsError = unitsErr;",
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
    (
        "(v.services || 0) > 0 || (inc != null && crit !== 0) || v.haltsError || v.unitsError",
        "DEGRADED",
    ),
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
        ('if (v.unitsError) bits.push("failed units unreadable");', "an unread failed-unit scan"),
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
        (
            _read_problems,
            f'timeboxed(App.fetchJSON("{ROUTE}"), 20000',
            'timeboxed(App.fetchJSON("/api/portal/halts/active"), 20000',
        ),
        (
            _read_problems,
            '"the incidents read").catch((e) => ({ error: why(e) }));',
            '"the incidents read").catch(() => ({ incidents: [] }));',
        ),
        (
            _read_problems,
            "const current = () => _visit.alive && gen === _healthGen;",
            "const current = () => gen === _healthGen;",
        ),
        (
            _read_problems,
            "    const healthGen = _healthGen;\n",
            "    const healthGen = _healthGen + 0;\n",
        ),
        (
            _read_problems,
            "    if (healthStands()) loadSystemHealth({ halts:",
            "    loadSystemHealth({ halts:",
        ),
        (_read_problems, "    _visit.alive = false;\n", ""),
        (
            _read_problems,
            "    return Promise.race([read, timeout]).finally(() => clearTimeout(timer));",
            "    return Promise.race([read, read]).finally(() => clearTimeout(timer));",
        ),
        (
            _read_problems,
            '    if (healthStands()) loadSystemHealth({ halts: good("halts_active"), units:'
            ' good("units_failed"), inc: good("incidents_open") });',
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
            "    retireVisit();  // a read still in flight",
            "    // a read still in flight",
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
            "      if (unitsErr) blocks.push(",
            '      if (unitsErr) blocks.push(el("div", { cls: "lv-eyelabel", text: "SERVICE FAILURES" }));\n'
            "      if (unitsErr) blocks.push(",
        ),
        (
            _triage_problems,
            "` · ${incText} · ${services.length} service · ${batch.length} batch` +",
            '` · ${incText} · ` + (unitsErr ? "failed units unreadable" : `${services.length} service`) +',
        ),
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
        (_hero_problems, " || v.haltsError || v.unitsError) {", " || v.haltsError) {"),
        (_hero_problems, " || v.haltsError || v.unitsError) {", " || v.unitsError) {"),
        (
            _read_problems,
            '"/api/portal/units/failed", "the failed-units read", (e) => ({ units: [], error: why(e) })),',
            '"/api/portal/units/failed", "the failed-units read", () => ({ units: [] })),',
        ),
        (_verdict_feed_problems, " || unitsResp.available === false", ""),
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
        "generation-without-visit",
        "composite-gen-not-captured",
        "composite-health-unheld",
        "retire-keeps-visit",
        "no-timeout",
        "composite-swap",
        "stale-poll-paints",
        "blocks-on-incidents",
        "halts-failure-as-empty",
        "no-teardown-generation",
        "halts-as-incidents",
        "no-incidents-block",
        "muted-unlabelled",
        "service-failures-twice",
        "unread-drops-counts",
        "name-regex",
        "unknown-kind-hidden",
        "unread-as-zero",
        "unavailable-halts-clean",
        "countless-as-read",
        "no-teardown",
        "unread-is-clean",
        "clean-while-loading",
        "unread-units-clean",
        "unread-halts-clean",
        "units-failure-as-empty",
        "unavailable-units-clean",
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
    return {"halts": 0, "tripped": 0, "services": 0, "haltsError": None, "unitsError": None, **kw}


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
        _v(incidents={"critical": 0, "open": 0}, unitsError="systemctl could not list"),
        # A cutout never hides an unread failed-unit scan (rebase of INC-2 onto INC).
        _v(cutouts=1, incidents={"critical": 0, "open": 0}, unitsError="systemctl could not list"),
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
        ("DEGRADED", "failed units unreadable — book unhalted, needs eyes"),
        ("HALTED (CUTOUT)", f"1 book {cutout} · failed units unreadable"),
    ]


#: One Live visit, as the router makes it: the page's own health code (its generation, its
#: visit token, retireVisit, timeboxed, loadSystemHealth) and bootComposite, in a closure of
#: their own, sharing one recorder and one fetch queue with every other visit.
_VISIT_STUBS = """
const renders = []; const waiting = {};
const App = { renderLoading() {}, fetchJSON: (url) => new Promise((res, rej) =>
  (waiting[url] = waiting[url] || []).push({ res, rej })) };
const document = { getElementById: () => ({ firstChild: true }) };
const tick = () => new Promise((r) => setTimeout(r, 0));
const H = '/api/portal/halts/active', U = '/api/portal/units/failed',
  I = '/api/portal/incidents/open', C = '/api/portal/live';
const answer = (url, i, body) => waiting[url][i].res(body);
"""


def _visit_factory() -> str:
    js = _script(PAGE)
    health = js[js.index("  let _healthGen = 0;") : js.index("\n  function renderSystemHealth(")]
    boot = js[
        js.index("  async function bootComposite()") : js.index("\n  // ───────── hero verdict")
    ]
    noop_names = (
        "loadStats renderStats loadTraders renderTraders loadPortfolioGreeks renderPortfolioGreeks"
        " loadDxLive renderDxLive loadIPCFeeds renderIPCFeeds loadBrokerStatus renderBrokerStatus"
        " loadGates renderGates loadHeartbeats renderHeartbeats loadRecs renderRecs"
    ).split()
    return (
        "const visit = (name) => {"
        + "".join(f" const {n} = () => {{}};" for n in noop_names)
        + " function renderSystemHealth(x) { renders.push([name, x.haltsResp.tag,"
        " x.incResp === undefined ? 'loading' : x.incResp.tag]); }\n"
        + health
        + "\n"
        + boot
        # (retireVisit may be absent from an older page: the scenario still runs, so the
        # page's behaviour, not a missing name, is what fails.)
        + "\n return { bootComposite, loadSystemHealth,"
        " retireVisit: typeof retireVisit === 'function' ? retireVisit : () => {} }; };\n"
    )


_INC_OK = {
    "incidents": [],
    "n_open": 0,
    "by_severity": {"critical": 0, "warning": 0, "info": 0, "other": 0},
    "limit": 100,
}


def _composite(*, inc_bad: bool) -> dict[str, Any]:
    """The composite's body from BEFORE a halt tripped: 0 halts."""
    return {
        "trading": {"states": []},
        "risk": {},
        "recommendations": {},
        "nav": {},
        "halts_active": {"tag": "old-composite", "halts": [], "count": 0},
        "units_failed": {"tag": "old-composite", "units": [], "count": 0},
        "incidents_open": {"error": "internal error (id=1)"}
        if inc_bad
        else {**_INC_OK, "tag": "old-composite"},
    }


def _run(body: str) -> Any:
    return _node(
        _VISIT_STUBS
        + _visit_factory()
        + "(async () => {"
        + body
        + " console.log(JSON.stringify(renders)); })();",
        None,
    )


def test_an_older_polls_late_answer_never_repaints() -> None:
    """Two polls; the newer one's reads land first, the older one's after. Only the newer
    poll renders, its halts and services before its incidents (round 1, MUSTs 2 and 3)."""
    renders = _run(
        " const v = visit('A'); const older = v.loadSystemHealth({}); const newer = v.loadSystemHealth({});"
        " for (const u of [H, U, I]) answer(u, 1, { tag: 'new', halts: [], units: [] }); await newer;"
        " for (const u of [H, U, I]) answer(u, 0, { tag: 'old', halts: [], units: [] }); await older;"
        " for (let i = 0; i < 5; i++) await tick();"
    )
    assert renders == [["A", "new", "loading"], ["A", "new", "new"]]


@pytest.mark.parametrize(
    "inc_bad", [False, True], ids=["composite-all-good", "composite-incidents-bad"]
)
def test_a_late_composite_never_repaints_a_newer_health_read(inc_bad: bool) -> None:
    """The reviewer's repro (round 2, MUST 1): the composite is in flight, a newer health read
    (a kill_switch_change, the 30 s poll) answers 1 halt, then the composite lands with its
    older 0-halt body. The page ends on the newer read; nothing the composite carried paints."""
    composite = json.dumps(_composite(inc_bad=inc_bad))
    renders = _run(
        " const v = visit('A'); const boot = v.bootComposite(); const fresh = v.loadSystemHealth();"
        " await tick();"
        " answer(H, 0, { tag: 'new', halts: [{ strategy: 'x' }], count: 1 });"
        " answer(U, 0, { tag: 'new', units: [] }); answer(I, 0, { tag: 'new' });"
        " await fresh; await tick();"
        f" answer(C, 0, {composite}); await boot; for (let i = 0; i < 5; i++) await tick();"
    )
    assert all(r[1] != "old-composite" for r in renders), renders
    assert renders[-1] == ["A", "new", "new"]


def test_an_in_order_composite_still_renders_its_health() -> None:
    """The control: a composite with no newer read in flight renders its health."""
    composite = json.dumps(_composite(inc_bad=False))
    renders = _run(
        " const v = visit('A'); const boot = v.bootComposite();"
        f" answer(C, 0, {composite}); await boot; for (let i = 0; i < 5; i++) await tick();"
    )
    assert renders == [["A", "old-composite", "old-composite"]]


def test_a_torn_down_visits_late_answers_never_paint_the_next_visit() -> None:
    """Re-entry (round 2, MUST 1): visit A's composite and health read are in flight; A is torn
    down; visit B renders; A's answers land late. A's closure bumps its own generation, but its
    visit is dead, so nothing of A's paints."""
    composite = json.dumps(_composite(inc_bad=True))
    renders = _run(
        " const a = visit('A'); const bootA = a.bootComposite(); const pollA = a.loadSystemHealth();"
        " a.retireVisit(); const b = visit('B'); const pollB = b.loadSystemHealth();"
        " for (const u of [H, U, I]) answer(u, 1, { tag: 'B', halts: [{ strategy: 'x' }], units: [] });"
        " await pollB; for (const u of [H, U, I]) answer(u, 0, { tag: 'A-late', halts: [], units: [] });"
        f" answer(C, 0, {composite}); await pollA; await bootA;"
        " for (let i = 0; i < 6; i++) await tick();"
        " for (const u of Object.keys(waiting)) for (const w of waiting[u].slice(2)) w.res({ tag: 'A-refetch', halts: [], units: [] });"
        " for (let i = 0; i < 6; i++) await tick();"
    )
    assert all(r[0] == "B" for r in renders), renders
    assert renders[-1] == ["B", "B", "B"]


def test_a_hung_incidents_read_times_out_to_an_error() -> None:
    """A read that never answers is an error after its timeout, not an endless READING."""
    js = _script(PAGE)
    timeboxed = js[
        js.index("  function timeboxed(") : js.index("\n  async function loadSystemHealth(")
    ]
    script = (
        timeboxed + "\ntimeboxed(new Promise(() => {}), 50, 'the incidents read')"
        ".then(() => console.log(JSON.stringify('answered')), (e) => console.log(JSON.stringify(e.message)));"
    )
    assert _node(script, None) == "the incidents read timed out after 0.05 s"


PORTAL_JS = (REPO / "src/sibyl/monitoring/static/portal/js/portal.js").read_text()


def _js_slice(start: str, end: str) -> str:
    """A span of portal.js's real bytes, from ``start`` up to (not including) ``end``."""
    a = PORTAL_JS.index(start)
    return PORTAL_JS[a : PORTAL_JS.index(end, a)]


def _topbar(cases: list[Any], kind: str) -> list[str]:
    """Drive the real topbar code: the poll's extraction line (``kind="poll"``, each case a
    /halts/active body) or the WS push's halt block (``kind="push"``, each case a push event),
    then the real ``renderTopbarHalt``; return the cell's label for each case."""
    # topbarHaltArgs + renderTopbarHalt (#2582: the poll maps the body through the first).
    render = _js_slice("    topbarHaltArgs(haltsData) {", "\n\n    /* ─────── Latency annotation")
    if kind == "poll":
        step = _js_slice(
            "        this.renderTopbarHalt(...this.topbarHaltArgs(haltsData));",
            "\n      } catch (err) {",
        )
        body = "(haltsData) => { " + step.replace("this.", "app.") + " }"
    else:
        step = _js_slice("          if (evt.halt_count !== undefined) {", "\n          // Worklist")
        body = "(evt) => { " + step.replace("this.", "app.") + " }"
    script = (
        "const cell = { title: '', classList: { add() {}, remove() {}, toggle() {} } };"
        " const link = { textContent: 'START' };"
        " const document = { getElementById: (id) => (id === 'topbar-halt-cell' ? cell : link) };"
        " const app = { " + render + " };"
        " const run = " + body + ";"
        " console.log(JSON.stringify(JSON.parse(process.argv[1]).map((c) => { link.textContent ="
        " 'START'; run(c); return link.textContent; })));"
    )
    return list(_node(script, cases))


def test_the_topbar_poll_reads_a_halts_error_as_unknown() -> None:
    """The fail-closed halts body (an error and an empty list) is the amber "?" on every
    page's topbar, never the reassuring "—" of a confirmed empty list (round 1, MUST 1); the
    real portal.js code, sliced and run (round 2, MUST 3)."""
    got = _topbar(
        [
            {"halts": [], "count": None, "available": False, "error": "internal error (id=1)"},
            {"halts": [], "count": 0},
            {"halts": [{}, {}], "count": 2},
            None,
        ],
        "poll",
    )
    assert got == ["⚠ ?", "—", "⏹ 2", "⚠ ?"]


def test_the_topbar_push_reads_an_unknown_halt_count_as_unknown() -> None:
    """The WS push (round 2, MUST 4): ``halt_count: null`` (the server could not read the
    halts) is the amber "?", never "—"; a halt count paints at once; an absent field leaves
    the cell to the poll, and so does a 0 (#2582 fold-1: only the poll's measured answer may
    paint "no halts")."""
    got = _topbar([{"halt_count": None}, {"halt_count": 0}, {"halt_count": 3}, {}], "push")
    assert got == ["⚠ ?", "START", "⏹ 3", "START"]
