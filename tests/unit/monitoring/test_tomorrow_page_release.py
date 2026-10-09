"""TM1 (RSI PR-2): Tomorrow's §5 is the historical v1.0 note plus one RSI line, and the
page reads its three sources in parallel, each failing alone (tomorrow-03).

CI runs no browser: these are properties of the page source, checked statically. That the
page renders is a browser check (`--panels`).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PAGE = (REPO / "src/sibyl/monitoring/static/portal/pages/tomorrow.html").read_text()
RELABEL = "v1.0 shipped 2026-06-15 · historical, C4/C5 not live-tracked"
SOURCES = ["/api/portal/tomorrow", "/api/portal/calendar/24h", "/api/portal/rsi/weather"]


def _script(page: str) -> str:
    return page[page.index("<script>") : page.index("</script>")]


def _release_problems(page: str) -> list[str]:
    problems = []
    if RELABEL not in page:
        problems.append("the v1.0 card is not relabelled historical")
    if "eligible to cut v1.0" in page:
        problems.append("the page still claims v1.0 readiness")
    if "/api/portal/v1_release_clock" in page:
        problems.append("the page still reads the live v1.0 clock")
    return problems


def _fetch_problems(page: str) -> list[str]:
    js = _script(page)
    load = js[js.index("async function loadAll()") : js.index("// ── Renderers ──")]
    problems = []
    if re.findall(r'App\.fetchJSON\("([^"]+)"', load) != SOURCES:
        problems.append("loadAll does not read exactly its three sources")
    if "await Promise.allSettled([" not in load:
        problems.append("the reads are not in parallel")
    if re.search(r"await\s+App\.fetchJSON", load):
        problems.append("a read is awaited on its own (sequential)")
    for name in ("tmw", "cal", "rsi"):
        if f'{name}.status === "fulfilled"' not in load:
            problems.append(f"{name}'s failure is not handled on its own")
    return problems


def _rsi_line_problems(page: str) -> list[str]:
    js = _script(page)
    start = js.find("function renderRsiLine(")
    body = js[start : js.index("\n  function ", start + 1)] if start >= 0 else ""
    problems = []
    if 'document.getElementById("tmw-rsi-line")' not in body:
        problems.append("no RSI line renderer")
    if body.count('attrs: { href: "#rsi" }') != 2:
        problems.append("the RSI line (and its error) does not link to the RSI page")
    if "crit" in body:
        problems.append("the RSI line shows a crit (a pre-rule crit belongs beside its marker)")
    if 'id="tmw-rsi-line"' not in page:
        problems.append("no RSI line mount")
    return problems


def test_the_v1_card_is_historical() -> None:
    assert _release_problems(PAGE) == []


def test_the_three_reads_are_parallel_and_fail_alone() -> None:
    assert _fetch_problems(PAGE) == []


def test_section_5_is_one_rsi_line_and_a_link() -> None:
    assert _rsi_line_problems(PAGE) == []


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        (_release_problems, RELABEL, "ADR-006 §C4 + §C5 · soaking"),
        (
            _fetch_problems,
            "    const [tmw, cal, rsi] = await Promise.allSettled([\n"
            '      App.fetchJSON("/api/portal/tomorrow"),\n',
            '    const first = await App.fetchJSON("/api/portal/tomorrow");\n'
            "    const [tmw, cal, rsi] = await Promise.allSettled([\n"
            "      Promise.resolve(first),\n",
        ),
        (_fetch_problems, 'if (tmw.status === "fulfilled") {', "if (true) {"),
        (
            _rsi_line_problems,
            "parts.push(scored.n_pass",
            'parts.push("crit " + scored.crit, scored.n_pass',
        ),
    ],
    ids=["unlabelled", "sequential-read", "unhandled-failure", "crit-shown"],
)
def test_each_check_rejects_its_regression(check, old: str, new: str) -> None:
    assert PAGE.count(old) == 1, old
    assert check(PAGE.replace(old, new)) != []
