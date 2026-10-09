"""INC (DB-11): Tomorrow reads the open incidents from their route, and says "tomorrow is
unblocked" only when the kill-switch halts and the incidents were both read and show no halt
and no open critical incident (tomorrow-04).

CI runs no browser: these are properties of the page source, checked statically, each with a
must-fail control. That the page renders is a browser check (``--panels``).
"""

from __future__ import annotations

import re
from pathlib import Path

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
    end = js.find("\n  function ", start + 1)
    return js[start:end] if end >= 0 else js[start:]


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


EXPECTED_CHAIN = ["haltCount > 0", "haltsErr || crit !== 0", "festStale", None]


def _hero_problems(page: str) -> list[str]:
    hero = _function(page, "renderHero")
    problems = []
    if not hero.startswith("function renderHero(data, inc) {"):
        problems.append("the hero is not given the incidents")
    if "const crit = !inc || inc.error ? null : (inc.by_severity || {}).critical;" not in hero:
        problems.append("an unread incidents table is not crit null")
    if "const haltsErr = Boolean(data.halts && data.halts.error);" not in hero:
        problems.append("an unread halts read is not known to the hero")
    if _chain(hero) != EXPECTED_CHAIN:
        problems.append(f"the verdict chain is {_chain(hero)}")
    last_else = hero.rfind("} else {")
    if page.count(UNBLOCKED) != 1 or hero.find(UNBLOCKED) < last_else:
        problems.append("'unblocked' is said outside the final (all-read, all-clear) branch")
    return problems


def _load_problems(page: str) -> list[str]:
    js = _script(page)
    load = js[js.index("async function loadAll()") : js.index("// ── Renderers ──")]
    problems = []
    if (
        'const inc = App.fetchJSON("/api/portal/incidents/open").catch((err) => ({ error: why(err) }));'
        not in load
    ):
        problems.append("a failed incidents read is not an error")
    if (
        "section(Promise.all([tmw, inc]), ([data, incidents]) => renderHero(data, incidents),"
        " renderHeroError)" not in load
    ):
        problems.append("the hero does not get the incidents (or does not fail alone)")
    if "section(inc, renderIncidents, (msg) => renderIncidents({ error: msg }))" not in load:
        problems.append("the incidents are not rendered in their own section")
    hero_error = " ".join(_function(page, "renderHeroError").split())
    if (
        'if (hv) hv.textContent = "—";' not in hero_error
        or "verdict unavailable: " not in hero_error
    ):
        problems.append("a failed hero renders no error (a stale verdict would stand)")
    return problems


def _panel_problems(page: str) -> list[str]:
    body = _function(page, "renderIncidents")
    problems = []
    if 'id="tomorrow-incidents-mount"' not in page:
        problems.append("no incidents mount")
    if 'App.renderError(root, "incidents: "' not in body or "if (!inc || inc.error) {" not in body:
        problems.append("a failed read is not shown as an error")
    if "if (inc.n_open === 0) {" not in body:
        problems.append("'none open' is not tied to a read count of 0")
    if "unblocked" in _function(page, "renderHalts"):
        problems.append("the halts panel infers 'unblocked' from the halts alone")
    return problems


def test_the_hero_says_unblocked_only_after_halts_and_incidents_read_clear() -> None:
    assert _hero_problems(PAGE) == []


def test_tomorrow_reads_the_open_incidents_and_a_failure_is_an_error() -> None:
    assert _load_problems(PAGE) == []


def test_the_incidents_panel_never_reads_a_failure_as_none_open() -> None:
    assert _panel_problems(PAGE) == []


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        (
            _hero_problems,
            "} else if (haltsErr || crit !== 0) {",
            "} else if (haltsErr || crit > 0) {",
        ),
        (_hero_problems, "} else if (haltsErr || crit !== 0) {", "} else if (crit !== 0) {"),
        (
            _hero_problems,
            "!inc || inc.error ? null : (inc.by_severity || {}).critical",
            "(inc.by_severity || {}).critical || 0",
        ),
        (
            _hero_problems,
            'subText = "no halts or critical incidents, but',
            'subText = "tomorrow is unblocked, but',
        ),
        (
            _load_problems,
            ".catch((err) => ({ error: why(err) }));",
            ".catch(() => ({ n_open: 0, by_severity: { critical: 0 } }));",
        ),
        (_load_problems, "renderHero(data, incidents)", "renderHero(data)"),
        (_panel_problems, "if (inc.n_open === 0) {", "if (!items.length) {"),
        (
            _panel_problems,
            'App.renderEmpty(root, "No active kill-switch halts.");',
            'App.renderEmpty(root, "No active halts — tomorrow is unblocked.");',
        ),
    ],
    ids=[
        "unread-is-unblocked",
        "unread-halts-unblocked",
        "crit-defaults-zero",
        "unblocked-elsewhere",
        "failure-as-zero",
        "hero-blind",
        "page-not-count",
        "halts-infer-unblocked",
    ],
)
def test_each_check_rejects_its_regression(check, old: str, new: str) -> None:
    assert PAGE.count(old) == 1, old
    assert check(PAGE.replace(old, new)) != []
