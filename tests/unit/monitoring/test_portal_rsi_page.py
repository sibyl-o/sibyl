"""Static checks for the RSI page and the nav chords (PR-1).

CI runs no JavaScript and no browser, so the page's client-side rules are pinned as Python
reads of the page source: what each check asserts is a property of the text, not a behaviour
seen in a browser. A browser would still be needed to see the page render.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PORTAL = REPO / "src" / "sibyl" / "monitoring" / "static" / "portal"
PAGE = (PORTAL / "pages" / "rsi.html").read_text()
ROUTE = (REPO / "src" / "sibyl" / "monitoring" / "portal_routes_rsi.py").read_text()
PORTAL_JS = (PORTAL / "js" / "portal.js").read_text()
INDEX = (PORTAL / "index.html").read_text()


def _g_page_keys(js: str) -> dict[str, str]:
    body = js[js.index("const G_PAGE_KEYS = {") : js.index("};", js.index("const G_PAGE_KEYS = {"))]
    body = "\n".join(line.split("//")[0] for line in body.splitlines())
    return dict(re.findall(r'"(.)":\s*"([\w-]+)"', body))


def _nav_chords(html: str) -> dict[str, str]:
    """{page: the second key of its advertised `g X` chord} for every nav link."""
    pat = r'<a class="nav-link" data-page="([^"]+)"[^>]*>.*?<span class="nav-key">g (\S)</span>'
    return dict(re.findall(pat, html))


def test_every_advertised_g_chord_reaches_its_page() -> None:
    """A nav link that advertises `g X` must be mapped to that page (`g g` never was)."""
    keys = _g_page_keys(PORTAL_JS)
    chords = _nav_chords(INDEX)
    assert chords, "no nav chords parsed"
    wrong = {page: key for page, key in chords.items() if keys.get(key) != page}
    assert not wrong, f"advertised chords that go elsewhere or nowhere: {wrong}"


def test_every_mapped_g_chord_is_a_nav_page_and_g_is_never_a_second_key() -> None:
    keys = _g_page_keys(PORTAL_JS)
    pages = set(re.findall(r'class="nav-link"[^>]*\bdata-page="([^"]+)"', INDEX))
    assert set(keys.values()) <= pages
    assert "g" not in keys  # a second `g` re-arms the prefix: the chord could never fire
    assert keys["n"] == "rsi" and keys["j"] == "promotion"


def test_the_detector_catches_a_dead_chord() -> None:
    """The chord check must be able to fail: a nav link advertising an unmapped key."""
    dead = INDEX.replace('<span class="nav-key">g n</span>', '<span class="nav-key">g z</span>')
    chords = _nav_chords(dead)
    assert _g_page_keys(PORTAL_JS).get(chords["rsi"]) != "rsi"


def test_the_page_is_pulse_migrated() -> None:
    migrated = PORTAL_JS[PORTAL_JS.index("const PULSE_MIGRATED") :].split(")", 1)[0]
    assert '"rsi"' in migrated


def test_the_page_fetches_the_route_as_a_whole_literal() -> None:
    """The panes gate sees only whole `/api/...` literals; the route is declared in OpenAPI."""
    assert 'App.fetchJSON("/api/portal/rsi/weather"' in PAGE
    assert (
        "  /api/portal/rsi/weather:\n    get:"
        in (REPO / "docs/api/portal_openapi.yaml").read_text()
    )


def _script(page: str) -> str:
    return page[page.index("<script>") : page.index("</script>")]


_ABORT = (
    "if (window.__sibylRsiAbort) { window.__sibylRsiAbort.abort(); window.__sibylRsiAbort = null; }"
)
_CLEAR = "if (window.__sibylRsiTimer) { clearInterval(window.__sibylRsiTimer); window.__sibylRsiTimer = null; }"
_BUMP = "window.__sibylRsiGen = (window.__sibylRsiGen || 0) + 1;"


def _polling_problems(js: str) -> list[str]:
    """Every rule the page's polling must keep (F8), as a list of what is broken. CI runs no
    browser, so these are properties of the source text, checked statically."""
    problems = []
    if js.count("setInterval(") != 1:
        problems.append("exactly one setInterval")
    if "setTimeout(" in js or "requestAnimationFrame(" in js:
        problems.append("no other timer (a recursive setTimeout escapes the guards)")
    start = js.index("App.pages.rsi = function") if "App.pages.rsi = function" in js else -1
    head = js[:start]
    if not (_CLEAR in head and _ABORT in head and _BUMP in head):
        problems.append("a re-run clears the timer, aborts the request and bumps the generation")
    tick = js[js.index("setInterval(") :] if "setInterval(" in js else ""
    if 'if (document.visibilityState !== "visible") return;' not in tick.split("}, 60000);")[0]:
        problems.append("the tick is gated on visibility")
    teardown = js[js.index("App.pages.rsi.teardown") :] if "App.pages.rsi.teardown" in js else ""
    if not (_CLEAR in teardown and _ABORT in teardown and _BUMP in teardown):
        problems.append("teardown clears the timer, aborts the request and bumps the generation")
    load = js[js.index("async function load()") :] if "async function load()" in js else ""
    fetch_at = load.find("await App.fetchJSON(")
    if not load.startswith("async function load() {\n    if (window.__sibylRsiAbort) return;"):
        problems.append("load() starts with the one-request-at-a-time guard")
    if not (0 <= load.find("const gen = window.__sibylRsiGen;") < fetch_at):
        problems.append("the generation is captured before the request")
    if "if (gen !== window.__sibylRsiGen) return;" not in load[fetch_at:]:
        problems.append("a stale response is dropped after the request")
    if "signal: ctl.signal" not in load:
        problems.append("the request can be aborted")
    return problems


def test_the_page_keeps_every_polling_guard() -> None:
    assert _polling_problems(_script(PAGE)) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "    load();\n    window.__sibylRsiTimer",
            "    setTimeout(load, 0);\n    window.__sibylRsiTimer",
        ),
        ("    if (gen !== window.__sibylRsiGen) return;  // a re-run", "    // a re-run"),
        ("    if (window.__sibylRsiAbort) return;  // one request at a time\n", ""),
        ("noCache: true, signal: ctl.signal", "noCache: true"),
        ('      if (document.visibilityState !== "visible") return;\n', ""),
    ],
    ids=[
        "recursive-settimeout",
        "no-stale-drop",
        "no-in-flight-guard",
        "no-abort",
        "no-visibility",
    ],
)
def test_the_polling_check_rejects_a_page_without_a_guard(old: str, new: str) -> None:
    js = _script(PAGE)
    assert js.count(old) == 1, old
    assert _polling_problems(js.replace(old, new)) != []


def test_the_rounds_table_redraws_on_a_recompute_not_on_the_state_sha() -> None:
    """A new archived verdict or the end of a freeze leaves the state sha unchanged; the
    route's ``computed_at`` changes exactly when the gate sections were recomputed."""
    js = _script(PAGE)
    assert "const computed = (d.provenance || {}).computed_at || null;" in js
    start = js.index("if (computed === null || computed !== lastComputed) {")
    block = js[start : js.index("}", start)]
    assert 'run("rounds", renderRounds);' in block and 'run("rescore", renderRescore);' in block
    assert "lastComputed = computed;" in block
    assert js.count('run("rounds"') == 1 and js.count('run("rescore"') == 1
    assert "sha256 || null" not in js


def test_the_theta_sort_keeps_a_zero_gap() -> None:
    """``||`` would sort a θ with LB − δ exactly 0 as if it had none; ``??`` does not."""
    js = _script(PAGE)
    assert "const gap = (t) => ((t.judged || {}).lb_minus_delta ?? -Infinity);" in js
    assert "|| -1e9" not in js


def test_the_archive_pill_names_every_archive_state() -> None:
    js = _script(PAGE)
    pill = js[js.index("function archivePill(") : js.index("function renderRounds(")]
    for state in ('"refused"', '"corrupt"', '"error"', '"archived"'):
        assert f"a.state === {state}" in pill or f"a.state !== {state}" in pill, state


def _marker_problems(js: str) -> list[str]:
    """LIVE-1, fail closed: ``critText`` is the page's one crit formatter (hero and rounds
    table), it appends ``pendingText``, and the ONLY bare path is a round positively under
    the rule; an unreadable status is marked too."""
    problems = []
    crit = js[js.index("function critText(") : js.index("function archiveText(")]
    if crit.count("+ pendingText(r)") != 2:
        problems.append("critText does not append the marker on both paths")
    if js.count(".toFixed(6)") != 1:
        problems.append("a second crit formatter")
    body = crit[crit.index("function pendingText(") :] if "function pendingText(" in crit else ""
    bare = body.count('return "";')
    if bare != 2 or 'if (s.under_rule === true) return "";' not in body:
        problems.append("a bare crit on a path other than under_rule === true (or a non-number)")
    if '" (re-score pending / status unavailable)"' not in body:
        problems.append("an unreadable status is not marked")
    hero = js[js.index("function renderHero(") : js.index("function renderHonesty(")]
    rounds = js[js.index("function renderRounds(") : js.index("function renderRescore(")]
    if "critText(scored)" not in hero or "critText(r)" not in rounds:
        problems.append("a crit rendered without critText")
    return problems


def test_a_pre_rule_crit_is_never_shown_bare() -> None:
    assert _marker_problems(_script(PAGE)) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('if (s.under_rule === true) return "";', 'if (s.pending !== true) return "";'),
        (" (re-score pending / status unavailable)", " (re-score pending)"),
        ("return r.crit.toFixed(6) + pendingText(r);", "return r.crit.toFixed(6);"),
    ],
    ids=["keyed-on-pending", "unread-unmarked", "bare-number"],
)
def test_the_marker_check_rejects_a_bare_crit(old: str, new: str) -> None:
    js = _script(PAGE)
    assert js.count(old) == 1, old
    assert _marker_problems(js.replace(old, new)) != []


def test_next_to_rescore_renders_the_servers_reason() -> None:
    """The page renders ``next_reason`` (older_pending / no_identity_row / no_valid_matrix),
    never its own guess at why."""
    js = _script(PAGE)
    rescore = js[js.index("function renderRescore(") : js.index("function renderThetas(")]
    assert '"no: " + (s.next_reason || "unknown")' in rescore
    assert "an older round is pending" not in js


def test_a_truncated_stopped_count_is_a_dash() -> None:
    js = _script(PAGE)
    assert '(cf.stopped_lines == null ? "—" : cf.stopped_lines) + " line(s)' in js


def test_a_missing_error_count_is_a_dash() -> None:
    js = _script(PAGE)
    assert '(ks.consecutive_errors == null ? "—" : ks.consecutive_errors) + " of "' in js


#: Each PR-1b section: its mount and the renderer that fills it.
_SECTIONS = {
    "rsi-rescore": "renderRescore",
    "rsi-books": "renderBooks",
    "rsi-incidents": "renderIncidents",
    "rsi-recorders": "renderRecorders",
    "rsi-postflip": "renderPostflip",
}


def _section_problems(page: str) -> list[str]:
    """A section is wired when its mount exists, its renderer fills that mount, and load()
    runs the renderer on a read."""
    js = _script(page)
    load = js[js.index("async function load()") :]
    problems = []
    for mount, fn in _SECTIONS.items():
        if f'id="{mount}"' not in page:
            problems.append(f"{mount}: no mount")
        start = js.find(f"function {fn}(d) {{")
        body = js[start : js.find("\n  function ", start + 1)] if start >= 0 else ""
        if f'document.getElementById("{mount}")' not in body:
            problems.append(f"{fn}: does not fill {mount}")
        if f", {fn});" not in load:
            problems.append(f"{fn}: never run by load()")
    return problems


def test_every_section_is_mounted_rendered_and_run() -> None:
    assert _section_problems(PAGE) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('    run("postflip", renderPostflip);\n', ""),
        ('<div id="rsi-recorders"></div>', "<div></div>"),
        ('document.getElementById("rsi-books")', 'document.getElementById("rsi-bookz")'),
    ],
    ids=["not-run", "no-mount", "wrong-mount"],
)
def test_the_section_check_rejects_an_unwired_section(old: str, new: str) -> None:
    assert PAGE.count(old) == 1, old
    assert _section_problems(PAGE.replace(old, new)) != []


def test_the_page_builds_no_html_from_strings() -> None:
    js = _script(PAGE)
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "outerHTML" not in js


def test_every_table_is_wrapped_for_horizontal_scroll() -> None:
    js = _script(PAGE)
    assert js.count('el("table"') == 1  # the one table builder
    builder = js[js.index("function table(") : js.index("function critText(")]
    assert 'el("div", { cls: "rsi-x" }, [el("table"' in builder
    assert "#rsi-root .rsi-x { overflow-x: auto;" in PAGE


def test_the_page_carries_no_halt_or_clear_control() -> None:
    """CRITIC M5: no halt or clear control on the RSI page (a weather book resets through
    #2501's gated path); it only GETs its own route."""
    for needle in ("clear-killswitch", "/halt", "POST", "<button", "method:", "<form"):
        assert needle not in PAGE, needle
    assert re.findall(r'fetchJSON\("([^"]+)"', _script(PAGE)) == ["/api/portal/rsi/weather"]


#: The round-1 pins and the M4 date: none may be written into the page or the route.
_PINNED = [
    r"699\.28",
    r"1\.99728",
    r"1\.9973",
    r"1\.94933",
    r"1\.9493",
    r"2\.0945",
    r"2\.0715",
    r"11-02",
    r"0\.0474",
    r"0\.0563",
]


def test_no_gate_number_is_hardcoded_in_the_page_or_the_route() -> None:
    for name, text in (("rsi.html", PAGE), ("portal_routes_rsi.py", ROUTE)):
        hits = [p for p in _PINNED if re.search(p, text)]
        assert not hits, f"{name} hardcodes {hits}"


def test_the_route_never_rebuilds_the_bootstrap() -> None:
    """crit, method, LB and passed come from paired_streak's judged: the route calls no
    bootstrap, max-stat or bound function of the gate's."""
    for fn in (
        "maxstat_bounds",
        "bootstrap_indices",
        "bootstrap_seed",
        "round_lower_bound",
        "own_bootstrap_t_lb",
        "matrix_crit",
    ):
        assert f"{fn}(" not in ROUTE, fn
    assert "pg.paired_streak(" in ROUTE and "t._paired_verdict(" in ROUTE
