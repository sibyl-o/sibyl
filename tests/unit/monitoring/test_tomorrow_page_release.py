"""TM1 (RSI PR-2): Tomorrow's §5 is the historical v1.0 note plus one RSI line, and each of
the page's reads renders its own section as it resolves, failing alone (tomorrow-03; INC added
the open incidents, and the hero's own section over /tomorrow and the incidents).

Round 1 (review fold): an RSI section ``{error}`` is never a stat, a round's pass count is
shown only when the round is positively under #2498's rule, and no section waits on another's
read. CI runs no browser: every branch of the RSI line and the section wiring is pinned
statically, whitespace-normalised (DB-03's static-chain style), so an early ``return`` cannot
pass; the node tests below run the page's own functions and skip without node.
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
RELABEL = "v1.0 shipped 2026-06-15 · historical, C4/C5 not live-tracked"
#: The page's reads, in source order (INC added the open incidents).
SOURCES = [
    "/api/portal/tomorrow",
    "/api/portal/incidents/open",
    "/api/portal/calendar/24h",
    "/api/portal/rsi/weather",
]


def _script(page: str) -> str:
    return page[page.index("<script>") : page.index("</script>")]


def _fn(page: str, name: str) -> str:
    """One top-level function of the page's script, whitespace-normalised ('' if absent)."""
    js = _script(page)
    start = js.find(f"function {name}(")
    if start < 0:
        return ""
    end = js.find("\n  function ", start + 1)
    end_async = js.find("\n  async function ", start + 1)
    ends = [e for e in (end, end_async) if e >= 0]
    lines = (js[start : min(ends)] if ends else js[start:]).rstrip().split("\n")
    while lines and lines[-1].strip().startswith("//"):  # the next function's comment
        lines.pop()
    return " ".join("\n".join(lines).split())


def _code(page: str, name: str) -> str:
    """``_fn`` without ``//`` line comments: rewording a comment is not a regression."""
    js = _script(page)
    start = js.find(f"function {name}(")
    if start < 0:
        return ""
    end = min(e for e in (js.find("\n  function ", start + 1), len(js)) if e >= 0)
    lines = [re.sub(r"\s*//.*$", "", line) for line in js[start:end].split("\n")]
    return " ".join(" ".join(lines).split())


def _release_problems(page: str) -> list[str]:
    problems = []
    if RELABEL not in page:
        problems.append("the v1.0 card is not relabelled historical")
    if "eligible to cut v1.0" in page:
        problems.append("the page still claims v1.0 readiness")
    if "/api/portal/v1_release_clock" in page:
        problems.append("the page still reads the live v1.0 clock")
    return problems


# ── the reads: one section each, rendered as its own read resolves ─────────

_SECTION = (
    "function section(read, render, renderFailure) { return read.then(render, (err) =>"
    " renderFailure(why(err))).catch((err) => renderFailure(why(err))); }"
)
#: The two reads the hero shares (INC: a failed incidents read is an error, never zero).
_SHARED_READS = (
    'const tmw = App.fetchJSON("/api/portal/tomorrow"); const inc ='
    ' App.fetchJSON("/api/portal/incidents/open").catch((err) => ({ error: why(err) }));'
)
#: Each read, its section's renderer and its failure renderer, in order. The hero is its
#: own section over both of its reads.
_SECTIONS = [
    "section(tmw, renderTomorrow, renderTomorrowError)",
    'section(App.fetchJSON("/api/portal/calendar/24h"), renderCalendar, (msg) =>'
    " renderCalendar({ _error: msg }))",
    'section(App.fetchJSON("/api/portal/rsi/weather"), renderRsiLine, (msg) =>'
    " renderRsiLine({ error: msg }))",
    "section(inc, renderIncidents, (msg) => renderIncidents({ error: msg }))",
    "section(Promise.all([tmw, inc]), ([data, incidents]) => renderHero(data, incidents),"
    " renderHeroError)",
]
_RENDER_TOMORROW = (
    "function renderTomorrow(data) { state.lastPayload = data; renderBadge(data);"
    " renderDomains(data); renderFestina(data); renderPromotion(data);"
    " renderHalts(data); renderAutonomous(data); }"
)


#: loadAll, whole (comments aside): the shimmer, then the reads. An early ``return`` dies.
_LOAD_ALL = (
    'function loadAll() { ["tomorrow-domains-mount", "tomorrow-festina-mount",'
    ' "tomorrow-promotion-mount", "tomorrow-halts-mount", "tomorrow-autonomous-mount"]'
    ".forEach(id => { const el = document.getElementById(id); if (el && !el.firstChild)"
    " App.renderLoading(el); });"
)


def _section_problems(page: str) -> list[str]:
    load = _fn(page, "loadAll")
    problems = []
    if _fn(page, "section") != _SECTION:
        problems.append("a section does not render on its own read and fail alone")
    if re.findall(r'App\.fetchJSON\("([^"]+)"', load) != SOURCES:
        problems.append("loadAll does not read exactly its sources")
    wiring = _SHARED_READS + " await Promise.allSettled([ " + ", ".join(_SECTIONS) + ", ]); }"
    if not load.endswith(wiring):
        problems.append("the reads are not started together, each wired to its own section")
    if _code(page, "loadAll") != _LOAD_ALL + " " + wiring:
        problems.append("loadAll is not the shimmer then the reads (an early return?)")
    rest = load.replace(wiring, "")
    if re.search(r"\brender(?!Loading)[A-Z]\w*\(", rest) or "await App.fetchJSON" in rest:
        problems.append("loadAll renders (or reads) outside a section")
    if _fn(page, "renderTomorrow") != _RENDER_TOMORROW:
        problems.append("the /tomorrow section does not render each of its parts")
    return problems


# ── the RSI line: every branch pinned ──────────────────────────────────────

_RENDER_RSI_LINE = (
    'function renderRsiLine(d) { const mount = document.getElementById("tmw-rsi-line");'
    " if (!mount) return; const failure = rsiLineFailure(d); const text = failure ?"
    ' "RSI status unavailable (" + failure + ")" : rsiLineText(d); mount.replaceChildren(el('
    '"span", { text: text + " · " }), el("a", { text: "RSI page →", attrs: { href: "#rsi" } }));'
    " }"
)
#: rsiLineFailure: (condition, what it returns), in order; the last returns null.
_FAILURE_BRANCHES = [
    ("!d || d.error", 'String((d && d.error) || "no data")'),
    (
        "!Array.isArray(d.rounds)",
        '"rounds: " + String((d.rounds && d.rounds.error) || "unavailable")',
    ),
    (
        "!Array.isArray(d.thetas)",
        '"thetas: " + String((d.thetas && d.thetas.error) || "unavailable")',
    ),
    (
        "!d.timeline || d.timeline.error",
        '"timeline: " + String((d.timeline && d.timeline.error) || "unavailable")',
    ),
    (None, "null"),
]
#: rsiLineText: (guard, part pushed), in order; ``else`` guards are marked "else".
_TEXT_BRANCHES = [
    ("!d.thetas.length", '"no θ in the family"'),
    (
        "else",
        '"best streak " + Math.max(...d.thetas.map((t) => t.streak || 0)) + " of " +'
        ' (req == null ? "?" : req)',
    ),
    ("!scored", '"no scored round"'),
    (
        "else if (scored.rescore || {}).under_rule === true",
        'scored.n_pass + " of " + scored.n_judged + " θ pass G2 in round " +'
        " String(scored.round_at).slice(0, 10)",
    ),
    (
        "else",
        '"round " + String(scored.round_at).slice(0, 10) + ": re-score pending, no pass count"',
    ),
    ("next", '"next round " + String(next).slice(0, 16).replace("T", " ") + "Z"'),
    ("d.frozen", '"frozen: " + (d.frozen_reason || "round running")'),
]
_TEXT_FRAME = (
    "function rsiLineText(d) { const scored = d.rounds.find((r) => r.round_at ==="
    " d.timeline.latest_scored) || null; const req = d.thetas.length ?"
    " d.thetas[0].streak_required : null; const next = (d.clock || {}).next_round; const parts"
    ' = ["Weather v3 → v1.1.1"]; '
)


def _failure_branches(page: str) -> list[tuple[str | None, str]]:
    body = _fn(page, "rsiLineFailure")
    out: list[tuple[str | None, str]] = [
        (m.group(1), m.group(2)) for m in re.finditer(r"if \((.+?)\) return (.+?);", body)
    ]
    if body.endswith(" return null; }"):
        out.append((None, "null"))
    return out


def _text_branches(page: str) -> list[tuple[str, str]]:
    body = _fn(page, "rsiLineText")
    out = []
    for m in re.finditer(
        r"(?:else if \((?P<elif>.+?)\)|(?<!else )if \((?P<if>.+?)\)|(?P<else>else))"
        r" parts\.push\((?P<part>.+?)\);",
        body,
    ):
        guard = "else if " + m["elif"] if m["elif"] else m["if"] or "else"
        out.append((guard, m["part"]))
    return out


def _whole_failure() -> str:
    """rsiLineFailure as its branches compose it, whole: nothing before or between them."""
    ifs = " ".join(f"if ({c}) return {r};" for c, r in _FAILURE_BRANCHES if c is not None)
    return f"function rsiLineFailure(d) {{ {ifs} return null; }}"


def _whole_text() -> str:
    """rsiLineText as its frame and branches compose it, whole."""
    parts = []
    for guard, part in _TEXT_BRANCHES:
        if guard == "else":
            parts.append(f"else parts.push({part});")
        elif guard.startswith("else if "):
            parts.append(f"else if ({guard.removeprefix('else if ')}) parts.push({part});")
        else:
            parts.append(f"if ({guard}) parts.push({part});")
    return _TEXT_FRAME + " ".join(parts) + ' return parts.join(" · "); }'


def _rsi_line_problems(page: str) -> list[str]:
    problems = []
    if _fn(page, "rsiLineFailure") != _whole_failure():
        problems.append("rsiLineFailure is not exactly its branches (an early return?)")
    if _fn(page, "rsiLineText") != _whole_text():
        problems.append("rsiLineText is not exactly its frame and branches (an early return?)")
    if _fn(page, "renderRsiLine") != _RENDER_RSI_LINE:
        problems.append("renderRsiLine is not the failure-or-text line with its link")
    if _failure_branches(page) != _FAILURE_BRANCHES:
        problems.append(f"rsiLineFailure's branches are {_failure_branches(page)}")
    text = _fn(page, "rsiLineText")
    if not text.startswith(_TEXT_FRAME) or not text.endswith('return parts.join(" · "); }'):
        problems.append("rsiLineText's frame changed")
    if _text_branches(page) != _TEXT_BRANCHES:
        problems.append(f"rsiLineText's branches are {_text_branches(page)}")
    if any("crit" in _fn(page, f) for f in ("renderRsiLine", "rsiLineFailure", "rsiLineText")):
        problems.append("the RSI line shows a crit (a pre-rule crit belongs beside its marker)")
    if 'id="tmw-rsi-line"' not in page:
        problems.append("no RSI line mount")
    return problems


def test_the_v1_card_is_historical() -> None:
    assert _release_problems(PAGE) == []


def test_each_read_renders_its_own_section_and_fails_alone() -> None:
    assert _section_problems(PAGE) == []


def test_section_5_is_one_rsi_line_and_a_link() -> None:
    assert _rsi_line_problems(PAGE) == []


@pytest.mark.parametrize(
    ("check", "old", "new"),
    [
        (_release_problems, RELABEL, "ADR-006 §C4 + §C5 · soaking"),
        (
            _section_problems,
            "      section(tmw, renderTomorrow, renderTomorrowError),\n",
            "      tmw.then(renderTomorrow),\n",
        ),
        (
            _section_problems,
            ".catch((err) => renderFailure(why(err)));",
            ";",
        ),
        (
            _section_problems,
            "    await Promise.allSettled([\n",
            '    const first = await App.fetchJSON("/api/portal/tomorrow");\n'
            "    await Promise.allSettled([\n",
        ),
        (
            _section_problems,
            "    renderHalts(data);\n    renderAutonomous(data);\n  }\n",
            "    renderHalts(data);\n  }\n",
        ),
        (
            _rsi_line_problems,
            "  function renderRsiLine(d) {\n",
            "  function renderRsiLine(d) {\n    return;\n",
        ),
        (
            _section_problems,
            "  async function loadAll() {\n",
            "  async function loadAll() {\n    return;\n",
        ),
        (
            _rsi_line_problems,
            "  function rsiLineFailure(d) {\n",
            "  function rsiLineFailure(d) {\n    return null;\n",
        ),
        (
            _rsi_line_problems,
            '    const parts = ["Weather v3 → v1.1.1"];\n',
            '    const parts = ["Weather v3 → v1.1.1"];\n    return parts.join(" · ");\n',
        ),
        (
            _rsi_line_problems,
            "    else if ((scored.rescore || {}).under_rule === true) parts.push(",
            "    else if (true) parts.push(",
        ),
        (
            _rsi_line_problems,
            '    if (!Array.isArray(d.rounds)) return "rounds: "',
            '    if (false) return "rounds: "',
        ),
        (
            _rsi_line_problems,
            '    if (!d.timeline || d.timeline.error) return "timeline: "',
            '    if (!d.timeline) return "timeline: "',
        ),
        (
            _rsi_line_problems,
            '    if (d.frozen) parts.push("frozen: "',
            '    parts.push("crit " + d.crit);\n    if (d.frozen) parts.push("frozen: "',
        ),
    ],
    ids=[
        "unlabelled",
        "no-failure-render",
        "renderer-throw-unhandled",
        "waits-on-a-read",
        "part-skipped",
        "early-return",
        "loadall-early-return",
        "failure-early-return",
        "text-early-return",
        "pre-rule-count",
        "section-error-as-stat",
        "timeline-error-as-stat",
        "crit-shown",
    ],
)
def test_each_check_rejects_its_regression(check, old: str, new: str) -> None:
    assert PAGE.count(old) == 1, old
    assert check(PAGE.replace(old, new)) != []


# ── the RSI line, executed (node; skips without it) ────────────────────────


def _lines(cases: list[Any]) -> list[str]:
    """Run the page's own renderRsiLine (and its two helpers) over payloads."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    js = _script(PAGE)
    src = "\n".join(
        js[js.index(f"function {n}(") : js.index("\n  function ", js.index(f"function {n}(") + 1)]
        for n in ("renderRsiLine", "rsiLineFailure", "rsiLineText")
    )
    script = (
        "const mount = { kids: [], replaceChildren(...c) { this.kids = c; } };"
        "const document = { getElementById: (id) => (id === 'tmw-rsi-line' ? mount : null) };"
        "const el = (tag, o) => ({ tag, text: String(o.text), href: o.attrs && o.attrs.href });"
        f"\n{src}\n"
        "const out = JSON.parse(process.argv[1]).map((d) => { renderRsiLine(d);"
        " return mount.kids.map((k) => k.text + (k.href ? '[' + k.href + ']' : '')).join(''); });"
        "console.log(JSON.stringify(out));"
    )
    done = subprocess.run(
        [node, "-e", script, json.dumps(cases)], capture_output=True, text=True, check=True
    )
    return list(json.loads(done.stdout))


_ERR = {"error": "timeout: the gate read did not finish in 30 s"}
_SCORED = "2026-10-05T17:05:00+00:00"


def _rsi(under_rule: bool | None, **kw: Any) -> dict[str, Any]:
    return {
        "frozen": False,
        "clock": {"next_round": "2026-10-12T06:49:40+00:00"},
        "timeline": {"latest_scored": _SCORED},
        "rounds": [
            {
                "round_at": _SCORED,
                "n_pass": 2,
                "n_judged": 12,
                "crit": 2.41,
                "rescore": {"under_rule": under_rule},
            }
        ],
        "thetas": [{"streak": 1, "streak_required": 4}, {"streak": 0, "streak_required": 4}],
        **kw,
    }


def test_a_section_error_is_never_a_stat() -> None:
    """The reviewer's drive: HTTP 200 with every section ``{error}`` (a gate-read timeout; a
    freeze with no stable snapshot) rendered "best streak 0 of ?" (round 1, MUST 1)."""
    timeout, frozen = _lines(
        [
            {
                "frozen": False,
                "clock": {"next_round": "2026-10-16T14:00:00+00:00"},
                "rounds": _ERR,
                "thetas": _ERR,
                "timeline": _ERR,
            },
            {
                "frozen": True,
                "clock": {},
                "rounds": {"error": "round running; no stable snapshot"},
                "thetas": {"error": "x"},
                "timeline": {"error": "x"},
            },
        ]
    )
    assert (
        timeout
        == "RSI status unavailable (rounds: timeout: the gate read did not finish in 30 s) · RSI page →[#rsi]"
    )
    assert (
        frozen
        == "RSI status unavailable (rounds: round running; no stable snapshot) · RSI page →[#rsi]"
    )
    assert not re.search(
        r"\d", timeout.split("(")[1].replace("30 s", "")
    )  # no number but the error's own


def test_a_pre_rule_round_shows_no_pass_count() -> None:
    """Fail closed (round 1, MUST 2): only ``under_rule === true`` shows n_pass."""
    pre, unknown, under = _lines([_rsi(False), _rsi(None), _rsi(True)])
    tail = " · next round 2026-10-12 06:49Z · RSI page →[#rsi]"
    pending = "Weather v3 → v1.1.1 · best streak 1 of 4 · round 2026-10-05: re-score pending, no pass count"
    assert pre == pending + tail and unknown == pending + tail
    assert (
        under
        == "Weather v3 → v1.1.1 · best streak 1 of 4 · 2 of 12 θ pass G2 in round 2026-10-05" + tail
    )


def test_the_other_shapes() -> None:
    top, empty, unscored, frozen = _lines(
        [
            {"generated_at": "x", "error": "boom"},
            _rsi(True, thetas=[]),
            _rsi(True, timeline={"latest_scored": None}),
            _rsi(True, frozen=True, frozen_reason="the weekly round is running"),
        ]
    )
    assert top == "RSI status unavailable (boom) · RSI page →[#rsi]"
    assert empty.startswith("Weather v3 → v1.1.1 · no θ in the family · 2 of 12")
    assert "no scored round" in unscored
    assert frozen.endswith("· frozen: the weekly round is running · RSI page →[#rsi]")


def test_rewording_a_load_all_comment_is_not_a_regression() -> None:
    """A control: the loadAll pin is on code, not on comments."""
    old = "    // Three independent reads, started together: no section waits on another's read.\n"
    assert PAGE.count(old) == 1
    assert _section_problems(PAGE.replace(old, "    // Reads, together.\n")) == []
