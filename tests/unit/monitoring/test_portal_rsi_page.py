"""Static checks for the RSI page and the nav chords (PR-1).

CI runs no JavaScript and no browser, so the page's client-side rules are pinned as Python
reads of the page source: what each check asserts is a property of the text, not a behaviour
seen in a browser. A browser would still be needed to see the page render.
"""

from __future__ import annotations

import re
from pathlib import Path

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


def test_one_timer_cleared_on_rerun_gated_on_visibility_and_torn_down() -> None:
    js = _script(PAGE)
    assert js.count("setInterval(") == 1
    assigned = js.index("App.pages.rsi = function")
    cleared = js.index("if (window.__sibylRsiTimer) { clearInterval(window.__sibylRsiTimer)")
    assert cleared < assigned, "a same-page re-run must clear the previous timer first"
    tick = js[js.index("setInterval(") : js.index("}, 60000);")]
    assert 'if (document.visibilityState !== "visible") return;' in tick
    teardown = js[js.index("App.pages.rsi.teardown = function") :]
    assert "clearInterval(window.__sibylRsiTimer)" in teardown


def test_the_rounds_table_redraws_on_a_recompute_not_on_the_state_sha() -> None:
    """A new archived verdict or the end of a freeze leaves the state sha unchanged; the
    route's ``computed_at`` changes exactly when the gate sections were recomputed."""
    js = _script(PAGE)
    assert "const computed = (d.provenance || {}).computed_at || null;" in js
    assert 'computed !== lastComputed) { run("rounds", renderRounds);' in js
    assert "sha256 || null" not in js


def test_the_page_builds_no_html_from_strings() -> None:
    js = _script(PAGE)
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "outerHTML" not in js


def test_every_table_is_wrapped_for_horizontal_scroll() -> None:
    js = _script(PAGE)
    assert js.count('el("table"') == 1  # the one table builder
    builder = js[js.index("function table(") : js.index("function critText(")]
    assert 'el("div", { cls: "rsi-x" }, [el("table"' in builder
    assert "#rsi-root .rsi-x { overflow-x: auto;" in PAGE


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
