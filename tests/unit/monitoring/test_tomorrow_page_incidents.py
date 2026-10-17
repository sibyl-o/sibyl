"""INC (DB-11): Tomorrow reads the open incidents from their route, and says "tomorrow is
unblocked" only when the kill-switch halts and the incidents were both read and show no halt
and no open critical incident (tomorrow-04).

Round 1 (review fold): the hero renders from /tomorrow at once ("incidents loading", never a
held verdict) and again when the incidents land; a body without a count is unavailable, not
blank; the hero's error clears the previous poll's tiles; an older poll never repaints a newer
one (the generation itself is pinned in test_tomorrow_page_release.py's ``_LOAD_ALL``).

CI runs no browser: these are properties of the page source, checked statically, each with a
must-fail control. The node tests below run the page's own ``renderHero``, ``renderHeroError``
and ``loadAll`` and skip without node. That the page renders is a browser check.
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
PAGE = (REPO / "src/sibyl/monitoring/static/portal/pages/tomorrow.html").read_text()
UNBLOCKED = "tomorrow is unblocked"


def _script(page: str) -> str:
    return page[page.index("<script>") : page.index("</script>")]


def _function(page: str, name: str) -> str:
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


def _flat(text: str) -> str:
    return " ".join(text.split())


def _chain(body: str) -> list[str | None]:
    """The verdict chain's guards in order (from its marker to the verdict's write); a final
    bare ``else`` is None."""
    start, end = (
        body.find("// ── verdict text ──"),
        body.find("verdictEl.textContent = verdictText;"),
    )
    if start < 0 or end < start:
        return []
    return [
        m.group("cond")
        for m in re.finditer(
            r"(?:\n    if|\} else if) \((?P<cond>.+?)\) \{|\} else \{", body[start:end]
        )
    ]


EXPECTED_CHAIN = [
    "haltCount > 0",
    "haltsErr || (inc !== undefined && crit !== 0)",
    "inc === undefined",
    "festStale",
    None,
]
#: #2582: a halts body without a numeric count is unread too (a stale server's shape).
_HALTS_ERR = (
    "const haltsErr = !data.halts || Boolean(data.halts.error) || data.halts.available === false"
    ' || typeof data.halts.count !== "number";'
)
_SEV = (
    'const sev = inc && !inc.error && typeof inc.n_open === "number" ? (inc.by_severity || {})'
    " : {};"
)
_CRIT = (
    'const crit = inc === undefined ? undefined : typeof sev.critical === "number" ?'
    " sev.critical : null;"
)


def _hero_problems(page: str) -> list[str]:
    hero = _function(page, "renderHero")
    flat = _flat(hero)
    problems = []
    if not hero.startswith("function renderHero(data, inc) {"):
        problems.append("the hero is not given the incidents")
    for line, why in (
        (_SEV, "a count-less body is read as counts"),
        (_CRIT, "an unread incidents table is not crit null (or loading is not undefined)"),
        (_HALTS_ERR, "a missing or failed halts read is not known to the hero"),
    ):
        if line not in flat:
            problems.append(why)
    if _chain(hero) != EXPECTED_CHAIN:
        problems.append(f"the verdict chain is {_chain(hero)}")
    last_else = hero.rfind("} else {")
    if page.count(UNBLOCKED) != 1 or hero.find(UNBLOCKED) < last_else:
        problems.append("'unblocked' is said outside the final (all-read, all-clear) branch")
    return problems


_INC_SECTION = (
    'section(timeboxed(App.fetchJSON("/api/portal/incidents/open"), 20000, "the incidents'
    ' read"), current(landed), current((msg) => landed({ error: msg })))'
)
#: Round 2, MUST 2: a visit is a token. Teardown retires it (and stops its poll); every
#: render checks it; the poll's self-check compares the visit, not only the mount.
_RETIRE = (
    "function retireVisit() { state.alive = false; state.gen++; if (state.pollTimer) {"
    " clearInterval(state.pollTimer); state.pollTimer = null; } }"
)
_TIMEBOXED = (
    "function timeboxed(read, ms, what) { let timer; const timeout = new Promise((_, reject) =>"
    ' { timer = setTimeout(() => reject(new Error(what + " timed out after " + ms / 1000 + "'
    ' s")), ms); }); return Promise.race([read, timeout]).finally(() => clearTimeout(timer)); }'
)


def _code(page: str, name: str) -> str:
    lines = [re.sub(r"\s*//.*$", "", line) for line in _function(page, name).split("\n")]
    return " ".join(" ".join(lines).split())


def _visit_problems(page: str) -> list[str]:
    problems = []
    if (
        "const current = (fn) => (x) => { if (state.alive && gen === state.gen) fn(x); };"
        not in _flat(_function(page, "loadAll"))
    ):
        problems.append("a render does not check the visit")
    if _code(page, "retireVisit") != _RETIRE:
        problems.append("retiring the visit does not kill its token, generation and poll")
    if 'App.pages["tomorrow"].teardown = retireVisit;' not in page:
        problems.append("no teardown: a left visit's reads paint the next one")
    if 'if (!state.alive || !document.getElementById("tomorrow-domains-mount")) {' not in page:
        problems.append("the poll's self-check sees the mount, not the visit")
    if _code(page, "timeboxed") != _TIMEBOXED:
        problems.append("a hung incidents read is not timed out")
    if 'if (subEl) { subEl.textContent = subText; subEl.style.color = ""; }' not in page:
        problems.append("the hero keeps an error's colour on its next verdict")
    return problems


def _load_problems(page: str) -> list[str]:
    load = _flat(_function(page, "loadAll"))
    problems = []
    if _INC_SECTION not in load:
        problems.append("a failed incidents read is not an error in its own section")
    if "current((data) => { renderTomorrow(data); got.data = data; hero(); })" not in load:
        problems.append("the hero does not render as soon as /tomorrow lands (after its parts)")
    if "const landed = (inc) => { got.inc = inc; renderIncidents(inc); hero(); };" not in load:
        problems.append("the incidents do not augment the hero when they land")
    hero_error = _flat(_function(page, "renderHeroError"))
    if (
        'if (hv) hv.textContent = "—";' not in hero_error
        or "verdict unavailable: " not in hero_error
    ):
        problems.append("a failed hero renders no error (a stale verdict would stand)")
    if "if (tiles) tiles.replaceChildren();" not in hero_error:
        problems.append("a failed hero keeps the previous poll's tiles")
    if "if (tiles) tiles.replaceChildren();" not in _flat(_function(page, "renderTomorrowError")):
        problems.append("a failed /tomorrow read keeps the previous poll's tiles")
    return problems


def _panel_problems(page: str) -> list[str]:
    body = _function(page, "renderIncidents")
    problems = []
    if 'id="tomorrow-incidents-mount"' not in page:
        problems.append("no incidents mount")
    if 'App.renderError(root, "incidents: "' not in body or "if (!inc || inc.error) {" not in body:
        problems.append("a failed read is not shown as an error")
    if 'if (typeof inc.n_open !== "number") {' not in body:
        problems.append("a count-less body renders blank, not unavailable")
    if "if (inc.n_open === 0) {" not in body:
        problems.append("'none open' is not tied to a read count of 0")
    if '(i.muted ? " · muted" : "")' not in body:
        problems.append("a muted incident is not labelled")
    if "unblocked" in _function(page, "renderHalts"):
        problems.append("the halts panel infers 'unblocked' from the halts alone")
    return problems


def test_the_hero_says_unblocked_only_after_halts_and_incidents_read_clear() -> None:
    assert _hero_problems(PAGE) == []


def test_tomorrow_reads_the_open_incidents_and_a_failure_is_an_error() -> None:
    assert _load_problems(PAGE) == []


def test_the_incidents_panel_never_reads_a_failure_as_none_open() -> None:
    assert _panel_problems(PAGE) == []


def test_a_visit_is_a_token() -> None:
    assert _visit_problems(PAGE) == []


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        (
            _hero_problems,
            "} else if (haltsErr || (inc !== undefined && crit !== 0)) {",
            "} else if (haltsErr || (inc !== undefined && crit > 0)) {",
        ),
        (
            _hero_problems,
            "} else if (haltsErr || (inc !== undefined && crit !== 0)) {",
            "} else if (inc !== undefined && crit !== 0) {",
        ),
        (_hero_problems, "    } else if (inc === undefined) {\n", "    } else if (false) {\n"),
        (
            _hero_problems,
            'typeof sev.critical === "number" ? sev.critical : null',
            "sev.critical || 0",
        ),
        (_hero_problems, ' && typeof inc.n_open === "number"', ""),
        (_hero_problems, "!data.halts || ", ""),
        (
            _hero_problems,
            'subText = "no halts or critical incidents, but',
            'subText = "tomorrow is unblocked, but',
        ),
        (
            _load_problems,
            "current((msg) => landed({ error: msg }))",
            "current(() => landed({ n_open: 0, by_severity: { critical: 0 } }))",
        ),
        (
            _load_problems,
            "renderTomorrow(data); got.data = data; hero(); }",
            "renderTomorrow(data); got.data = data; }",
        ),
        (
            _load_problems,
            "renderTomorrow(data); got.data = data; hero(); }",
            "got.data = data; renderTomorrow(data); hero(); }",
        ),
        (
            _visit_problems,
            "if (state.alive && gen === state.gen) fn(x);",
            "if (gen === state.gen) fn(x);",
        ),
        (_visit_problems, '  App.pages["tomorrow"].teardown = retireVisit;\n', ""),
        (
            _visit_problems,
            'if (!state.alive || !document.getElementById("tomorrow-domains-mount")) {',
            'if (!document.getElementById("tomorrow-domains-mount")) {',
        ),
        (_visit_problems, "    state.alive = false;\n    state.gen++;\n", "    state.gen++;\n"),
        (
            _visit_problems,
            'if (subEl) { subEl.textContent = subText; subEl.style.color = ""; }',
            "if (subEl) subEl.textContent = subText;",
        ),
        (
            _load_problems,
            "    if (tiles) tiles.replaceChildren();  // no previous poll's tile beside the error\n",
            "",
        ),
        (
            _load_problems,
            '    if (tiles) tiles.replaceChildren();\n    if (hv) hv.textContent = "—";\n    if (hs) { hs.textContent = "compositor',
            '    if (hv) hv.textContent = "—";\n    if (hs) { hs.textContent = "compositor',
        ),
        (_panel_problems, "if (inc.n_open === 0) {", "if (!items.length) {"),
        (_panel_problems, '    if (typeof inc.n_open !== "number") {\n', "    if (false) {\n"),
        (
            _panel_problems,
            'App.renderEmpty(root, "No active kill-switch halts.");',
            'App.renderEmpty(root, "No active halts — tomorrow is unblocked.");',
        ),
    ],
    ids=[
        "unread-is-unblocked",
        "unread-halts-unblocked",
        "loading-is-unblocked",
        "crit-defaults-zero",
        "countless-as-counts",
        "missing-halts-read",
        "unblocked-elsewhere",
        "failure-as-zero",
        "hero-waits-on-incidents",
        "hero-before-its-parts",
        "render-without-visit",
        "no-teardown",
        "poll-sees-mount-only",
        "retire-keeps-visit",
        "error-colour-kept",
        "error-keeps-tiles",
        "tomorrow-error-keeps-tiles",
        "page-not-count",
        "countless-blank",
        "halts-infer-unblocked",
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


_DOM = (
    "const node = () => ({ textContent: '', style: {}, kids: [],"
    " replaceChildren(...c) { this.kids = c; }, appendChild(c) { this.kids.push(c); } });\n"
    "const els = { 'tmw-hero-verdict': node(), 'tmw-hero-sub': node(),"
    " 'tmw-hero-tiles': node() };\n"
    "const document = { getElementById: (id) => els[id] || null };\n"
    "const el = (tag, o, kids) => ({ tag, o, kids });\n"
    "const fmtDur = (s) => s + 's';\n"
)
#: The producer's own shape: by_severity carries all four keys (portal_routes_incidents).
_SEV0 = {"critical": 0, "warning": 0, "info": 0, "other": 0}


def _inc(critical: int, n_open: int | None = None) -> dict[str, Any]:
    return {
        "incidents": [],
        "n_open": critical if n_open is None else n_open,
        "by_severity": {**_SEV0, "critical": critical},
        "limit": 100,
    }


def test_the_hero_executed() -> None:
    """The page's own renderHero over the cases that matter (round 1, MUSTs 2 and 6)."""
    base = {
        "halts": {"halts": [], "count": 0},
        "opportunities": {"domains": {"a": {"count": 2}}},
        "festina": {"staleness": {"is_stale": False, "age_days": 1}},
        "promotion_queue": {},
        "autonomous_activity": {},
    }
    cases = [
        [base, _inc(3)],
        [base, {"error": "HTTP 500"}],
        [base, {"incidents": [], "by_severity": _SEV0}],  # a 200 with no count
        [base, None],  # null: unread, not loading
        [base, "LOADING"],  # undefined in the page: still in flight
        [{**base, "halts": {"halts": [], "count": 0, "error": "internal error (id=1)"}}, _inc(0)],
        [{**base, "halts": None}, _inc(0)],
        [{**base, "halts": {"halts": [{}, {}], "count": 2}}, "LOADING"],
        [base, _inc(0, 2)],
    ]
    script = (
        _DOM
        + _function(PAGE, "renderHero")
        + "\nconsole.log(JSON.stringify(JSON.parse(process.argv[1]).map(([d, inc]) => {"
        " renderHero(d, inc === 'LOADING' ? undefined : inc);"
        " return [els['tmw-hero-verdict'].textContent, els['tmw-hero-sub'].textContent]; })));"
    )
    got = _node(script, cases)
    assert got[0] == [
        "3 critical incidents open",
        "no active kill-switch halts — triage the critical incidents before the session opens",
    ]
    assert got[1][0] == got[2][0] == got[3][0] == "incidents unreadable"
    assert got[4] == [
        "2 candidates teed up",
        "no active kill-switch halts · open incidents loading…",
    ]
    assert got[5][0] == got[6][0] == "halts unreadable"
    assert got[7] == ["2 halts active", "trading is blocked — clear halts before the session opens"]
    assert got[8] == [
        "2 candidates teed up",
        "no active kill-switch halts · no critical incidents open — tomorrow is unblocked",
    ]
    assert sum(UNBLOCKED in sub for _, sub in got) == 1


def test_the_hero_error_clears_the_tiles() -> None:
    script = (
        _DOM
        + _function(PAGE, "renderHeroError")
        + "\nels['tmw-hero-tiles'].kids = ['Critical incidents 0'];"
        " renderHeroError('timeout');"
        " console.log(JSON.stringify([els['tmw-hero-verdict'].textContent,"
        " els['tmw-hero-sub'].textContent, els['tmw-hero-tiles'].kids.length]));"
    )
    assert _node(script, None) == ["—", "verdict unavailable: timeout — retry in 30s", 0]


def test_an_older_polls_late_answer_never_repaints() -> None:
    """Two polls; the newer one's reads land first, the older one's after. Only the newer
    poll renders; its hero renders from /tomorrow at once, then with the incidents."""
    js = _script(PAGE)
    loader = js[js.index("  const why = ") : js.index("  // ── Renderers ──")]
    script = (
        "const state = { gen: 0, alive: true }; const log = []; const waiting = {};\n"
        "const App = { renderLoading() {}, fetchJSON: (url) => new Promise((res) =>"
        " (waiting[url] = waiting[url] || []).push(res)) };\n"
        "const document = { getElementById: () => ({ firstChild: true }) };\n"
        "const renderTomorrow = (d) => log.push(['tomorrow', d.tag]);\n"
        "const renderTomorrowError = (m) => log.push(['tomorrow-error', m]);\n"
        "const renderCalendar = (d) => log.push(['calendar', d.tag]);\n"
        "const renderRsiLine = (d) => log.push(['rsi', d.tag]);\n"
        "const renderIncidents = (d) => log.push(['incidents', d.tag]);\n"
        "const renderHero = (d, inc) => log.push(['hero', d.tag,"
        " inc === undefined ? 'loading' : inc.tag]);\n"
        "const renderHeroError = (m) => log.push(['hero-error', m]);\n"
        + loader
        + "\n(async () => {"
        " const older = loadAll(); const newer = loadAll();"
        " const T = '/api/portal/tomorrow', I = '/api/portal/incidents/open';"
        " const answer = (i, tag, url) => waiting[url][i]({ tag });"
        " answer(1, 'new', T); await new Promise((r) => setTimeout(r, 0));"
        " answer(1, 'new', I);"
        " for (const u of Object.keys(waiting)) if (u !== T && u !== I) answer(1, 'new', u);"
        " await newer;"
        " for (const u of Object.keys(waiting)) answer(0, 'old', u); await older;"
        " console.log(JSON.stringify(log)); })();"
    )
    log = _node(script, None)
    assert all("old" not in entry for entry in log), log
    assert [e for e in log if e[0] == "hero"] == [
        ["hero", "new", "loading"],
        ["hero", "new", "new"],
    ]


_TWO_VISITS_DOM = (
    "const node = () => ({ textContent: '', style: {}, kids: [], firstChild: true,"
    " replaceChildren(...c) { this.kids = c; }, appendChild(c) { this.kids.push(c); } });\n"
    "const els = { 'tmw-hero-verdict': node(), 'tmw-hero-sub': node(), 'tmw-hero-tiles': node() };\n"
    "const document = { getElementById: (id) => els[id] || node() };\n"
    "const el = (tag, o, kids) => ({ tag, o, kids }); const fmtDur = (s) => s + 's';\n"
    "const waiting = [];\n"
    "const App = { renderLoading() {}, fetchJSON: (url) => new Promise((res) => waiting.push({ url, res })) };\n"
    "const tick = () => new Promise((r) => setTimeout(r, 0));\n"
    "const SEV0 = { critical: 0, warning: 0, info: 0, other: 0 };\n"
    "const base = (halts) => ({ halts, opportunities: { domains: { a: { count: 2 } } },"
    " festina: { staleness: { is_stale: false, age_days: 1 } }, promotion_queue: {}, autonomous_activity: {} });\n"
    "const answer = (i, body) => { waiting[i].done = true; waiting[i].res(body); };\n"
    "const show = () => els['tmw-hero-verdict'].textContent + ' | ' + els['tmw-hero-sub'].textContent;\n"
)


def _tomorrow_visit() -> str:
    """One Tomorrow visit, as the router makes it: the page's own state, loadAll (with its
    section, timeboxed and retireVisit), renderHero and renderHeroError, in a closure."""
    js = _script(PAGE)
    loader = js[js.index("  const why = ") : js.index("  // ── Renderers ──")]
    return (
        "(() => { const state = { pollTimer: null, lastPayload: null, gen: 0, alive: true };"
        " const renderTomorrow = () => {}; const renderTomorrowError = () => {};"
        " const renderCalendar = () => {}; const renderRsiLine = () => {};"
        " const renderIncidents = () => {};\n"
        + loader
        + "\n"
        + _function(PAGE, "renderHero")
        + "\n"
        + _function(PAGE, "renderHeroError")
        + "\n return { loadAll,"
        " retireVisit: typeof retireVisit === 'function' ? retireVisit : () => {} }; })()"
    )


def test_a_left_visits_late_incidents_never_repaint_the_next_visit() -> None:
    """The reviewer's repro (round 2, MUST 2): visit A's /tomorrow lands, the operator leaves
    and comes back (visit B: a new closure), B renders "1 halt active", then A's incidents
    land late. Retired, A paints nothing; B's verdict stands."""
    script = (
        _TWO_VISITS_DOM
        + "(async () => { const log = [];"
        + " const A = "
        + _tomorrow_visit()
        + "; A.loadAll();"
        " const T = () => waiting.findIndex((w) => !w.done && w.url === '/api/portal/tomorrow');"
        " const I = () => waiting.findIndex((w) => !w.done && w.url === '/api/portal/incidents/open');"
        " answer(T(), base({ halts: [], count: 0 })); await tick();"
        " A.retireVisit();" + " const B = " + _tomorrow_visit() + "; B.loadAll(); await tick();"
        " const aInc = I(); waiting[aInc].done = true;"
        " answer(T(), base({ halts: [{}], count: 1 }));"
        " answer(I(), { incidents: [], n_open: 1, by_severity: { ...SEV0, warning: 1 }, limit: 100 });"
        " await tick(); log.push(show());"
        " waiting[aInc].res({ incidents: [], n_open: 0, by_severity: SEV0, limit: 100 });"
        " for (let i = 0; i < 4; i++) await tick(); log.push(show());"
        " console.log(JSON.stringify(log)); })();"
    )
    before, after = _node(script, None)
    assert before.startswith("1 halt active")
    assert after == before  # A's late incidents changed nothing
    assert UNBLOCKED not in after


def test_a_single_visit_still_renders_in_order() -> None:
    """The control: one visit, its reads in order, renders the incidents-aware verdict."""
    script = (
        _TWO_VISITS_DOM + "(async () => { const A = " + _tomorrow_visit() + "; A.loadAll();"
        " const T = waiting.findIndex((w) => w.url === '/api/portal/tomorrow');"
        " const I = waiting.findIndex((w) => w.url === '/api/portal/incidents/open');"
        " answer(T, base({ halts: [], count: 0 })); await tick();"
        " const loading = show();"
        " answer(I, { incidents: [], n_open: 0, by_severity: SEV0, limit: 100 });"
        " for (let i = 0; i < 4; i++) await tick();"
        " console.log(JSON.stringify([loading, show()])); })();"
    )
    loading, final = _node(script, None)
    assert "open incidents loading" in loading
    assert final.endswith("— " + UNBLOCKED)


def test_a_verdict_after_an_error_is_not_painted_in_the_errors_colour() -> None:
    script = (
        _DOM
        + _function(PAGE, "renderHeroError")
        + "\n"
        + _function(PAGE, "renderHero")
        + "\nrenderHeroError('timeout'); const during = els['tmw-hero-sub'].style.color;"
        " renderHero({ halts: { halts: [], count: 0 }, opportunities: {}, festina: { staleness: {} },"
        " promotion_queue: {}, autonomous_activity: {} }, { incidents: [], n_open: 0,"
        " by_severity: { critical: 0, warning: 0, info: 0, other: 0 }, limit: 100 });"
        " console.log(JSON.stringify([during, els['tmw-hero-sub'].style.color]));"
    )
    assert _node(script, None) == ["var(--warn)", ""]
