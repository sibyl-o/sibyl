#!/usr/bin/env python3
"""Stop hook: citation linter — flag assertions about system state that quote no oracle.

WHY (transcript forensics 2026-09-08/09): of twelve wrong claims, EIGHT were
asserted while the correcting tool output was already in the context window —
three in the same tool result or sentence as the wrong claim. The only rule
that touches that is "every assertion of the form 'X is merged / closed / = N /
verified' either quotes the oracle's output produced in the same message, or
is tagged UNVERIFIED" — and it has to be a lint, not a paragraph, because the
paragraph was written mid-session and evicted sixteen minutes later.

WARN-ONLY (Step 3, week one): never blocks, never re-prompts. Prints a one-line
summary to stdout only when something is flagged, and appends one JSON line
``{ts, n_flagged, samples}`` to ``<project state>/citation_lint.log`` for the
Step-5 telemetry harvester.

ALGORITHM
  1. message = payload ``last_assistant_message`` (or ``lastAssistantMessage``),
     else the final assistant turn reconstructed from ``transcript_path``. No
     message at all ⇒ one stderr note and exit 0 — the lint is SKIPPED, never
     silently vacuous.
  2. Code regions = fenced ``` blocks + inline `spans`. A FENCED block is a
     quoted tool result when it contains a ``$``-prefixed command line, a
     ``file:line`` reference, or a ``LIVE STATE`` / ``sha256=`` line. A bare
     ``name=value`` no longer qualifies (round 2, R13): a fenced
     ``count_dl_experts = 4`` both MASKED the claim word and then counted as
     the evidence for it. An INLINE span qualifies only with a ``$ `` prefix or
     a ``file.ext:N`` reference — `` `timeout=30` `` and `` `x=1` `` are
     decoration — and a ``$ `` span must additionally share at least one
     vocab-matched token with the claim it is excusing, so ``$ echo hello``
     cannot cite a claim about a unit it never names.
  3. Prose = the message with code regions masked (offsets preserved). Split
     into sentences. A sentence is an ASSERTION when it matches any regex in
     ``citation_lint_vocab.txt``.
  4. An assertion is CITED when (a) the word ``UNVERIFIED`` (word-bounded;
     ``[UNVERIFIED]`` or bare) occurs in the SAME sentence — put the tag
     before the full stop — OR (b) a tool-output region's span lies within the
     assertion's PARAGRAPH (blank-line delimited) or within ±800 characters of
     the match. Evidence is attached to the claim, never to the message: a
     quote in paragraph 1 does not excuse a claim in paragraph 3. The window
     was ±400 and flagged a REAL quote a paragraph away from its claim
     (OpenAI); 800 is one screen of prose, still far short of "anywhere".

Exit: always 0. Bypass: ``SIBYL_CITATION_LINT_DISABLE=1``.
``--self-test`` runs the canned messages below (clean and must-flag) and
exits 1 on any mismatch.

Hooks registered for one event run in PARALLEL, not in settings order; this
one shares Stop with ``sync_stats.py --check`` and ``persist_nudge.sh`` and
depends on neither.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _claude_hook_common as common  # noqa: E402

HOOK = "citation_lint"
VOCAB_PATH = Path(__file__).resolve().parent / "citation_lint_vocab.txt"
EVIDENCE_WINDOW = 800
MAX_SAMPLES = 5
SAMPLE_LEN = 120

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_INLINE = re.compile(r"`[^`\n]+`")
_UNVERIFIED = re.compile(r"\bUNVERIFIED\b")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_PARAGRAPH_SPLIT = re.compile(r"\n[ \t]*\n")

#: Shapes that mark a FENCED region as a QUOTED TOOL RESULT rather than decoration.
#: A bare ``name=value`` is deliberately NOT one of them: a fenced
#: ``count_dl_experts = 4`` masked the claim word out of the prose AND then
#: counted as the evidence for it (round 2, R13, Kimi). ``LIVE STATE`` and
#: ``sha256=`` are the oracle brief's own shapes, which carry no ``$`` lines.
_FENCED_SHAPES = (
    re.compile(r"(^|\n)\s*\$\s+\S"),  # $-prefixed command
    re.compile(r"\S+\.[A-Za-z0-9]+:\d+"),  # file.ext:line
    re.compile(r"LIVE STATE|sha256="),  # the oracle brief
)
#: An INLINE span qualifies only as a command echo or a file:line reference.
_INLINE_COMMAND = re.compile(r"\A\s*\$\s+\S")
_FILE_LINE = re.compile(r"\S+\.[A-Za-z0-9]+:\d+")
#: Words inside a span / a vocab match, for the token-sharing rule.
_EVIDENCE_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@/-]*")


def load_vocab(path: Path = VOCAB_PATH) -> list[re.Pattern[str]]:
    pats: list[re.Pattern[str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or _is_comment(line):
            continue
        pats.append(re.compile(line))
    return pats


def _is_comment(line: str) -> bool:
    """Only a ``##``-prefixed line is a comment; ANY other non-blank line is a regex
    (so a pattern starting with a single ``#`` is never swallowed, and a ``#TODO``
    typo is a loud regex-compile error rather than a silent no-op)."""
    return line.startswith("##")


@dataclass(frozen=True)
class Evidence:
    """A quoted tool-output region and how far it is trusted.

    ``token_bound`` marks a region that only cites a claim it SHARES A TOKEN
    with. An inline ``$ `` span is the case: ``$ echo hello`` next to "the timer
    is active" is a decorative command echo, not that claim's oracle. A fenced
    block and a ``file:line`` reference cite their neighbourhood outright.
    """

    start: int
    end: int
    text: str
    token_bound: bool


def _evidence_tokens(text: str) -> set[str]:
    return {t.lower() for t in _EVIDENCE_TOKEN.findall(text) if len(t) >= 3}


def looks_like_tool_output(region: str, fenced: bool) -> bool:
    inner = region.strip("`")
    if fenced:
        return any(p.search(inner) for p in _FENCED_SHAPES)
    return bool(_INLINE_COMMAND.search(inner) or _FILE_LINE.search(inner))


@dataclass
class LintResult:
    n_assertions: int = 0
    flagged: list[str] = field(default_factory=list)
    tool_regions: list[Evidence] = field(default_factory=list)

    @property
    def n_flagged(self) -> int:
        return len(self.flagged)

    @property
    def has_tool_output_region(self) -> bool:
        return bool(self.tool_regions)


def _mask(text: str, pattern: re.Pattern[str], fenced: bool) -> tuple[str, list[Evidence]]:
    """Blank every match (offset-preserving); return the regions that looked like tool output."""
    spans: list[Evidence] = []

    def _sub(m: re.Match[str]) -> str:
        raw = m.group(0)
        if looks_like_tool_output(raw, fenced):
            inner = raw.strip("`")
            token_bound = not fenced and not _FILE_LINE.search(inner)
            spans.append(Evidence(m.start(), m.end(), inner, token_bound))
        return " " * len(raw)

    return pattern.sub(_sub, text), spans


def _spans(text: str, splitter: re.Pattern[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in splitter.finditer(text):
        if m.start() > pos:
            spans.append((pos, m.start()))
        pos = m.end()
    if pos < len(text):
        spans.append((pos, len(text)))
    return spans


def _evidence_near(
    hit: int, paragraph: tuple[int, int], regions: list[Evidence], claim_tokens: set[str]
) -> bool:
    ps, pe = paragraph
    for region in regions:
        near = (region.start < pe and region.end > ps) or (
            region.start <= hit + EVIDENCE_WINDOW and region.end >= hit - EVIDENCE_WINDOW
        )
        if not near:
            continue
        if region.token_bound and not (claim_tokens & _evidence_tokens(region.text)):
            continue
        return True
    return False


def lint_message(message: str, vocab: list[re.Pattern[str]]) -> LintResult:
    res = LintResult()
    if not message.strip():
        return res
    prose, fenced_regions = _mask(message, _FENCE, fenced=True)
    prose, inline_regions = _mask(prose, _INLINE, fenced=False)
    res.tool_regions = sorted(fenced_regions + inline_regions, key=lambda r: (r.start, r.end))
    paragraphs = _spans(message, _PARAGRAPH_SPLIT)

    for start, end in _spans(prose, _SENTENCE_SPLIT):
        sentence = prose[start:end]
        if not sentence.strip():
            continue
        hit = None
        matched: list[str] = []
        for pat in vocab:
            for m in pat.finditer(sentence):
                matched.append(m.group(0))
                if hit is None:
                    hit = m
        if not hit:
            continue
        res.n_assertions += 1
        if _UNVERIFIED.search(sentence):
            continue
        abs_pos = start + hit.start()
        paragraph = next((p for p in paragraphs if p[0] <= abs_pos < p[1]), (start, end))
        claim_tokens = _evidence_tokens(" ".join(matched))
        if _evidence_near(abs_pos, paragraph, res.tool_regions, claim_tokens):
            continue
        clean = " ".join(sentence.split())
        res.flagged.append(clean[:SAMPLE_LEN] + ("…" if len(clean) > SAMPLE_LEN else ""))
    return res


def summary_line(res: LintResult) -> str:
    samples = " | ".join(res.flagged[:MAX_SAMPLES])
    return (
        f"CITATION LINT (warn-only): {res.n_flagged} assertion(s) about system state without a "
        f"quoted tool result or [UNVERIFIED] tag: {samples}. "
        "Quote the source line or tag the claim."
    )


def message_from_payload(payload: dict) -> str:
    for key in ("last_assistant_message", "lastAssistantMessage"):
        msg = payload.get(key)
        if isinstance(msg, str) and msg.strip():
            return msg
    tp = common.transcript_path(payload)
    if tp is None:
        return ""
    return common.last_assistant_text(tp)


def run_hook() -> int:
    if os.environ.get("SIBYL_CITATION_LINT_DISABLE"):
        return 0
    payload = common.read_payload(HOOK)
    message = message_from_payload(payload)
    if not message:
        print(f"[{HOOK}] no message in payload/transcript — lint skipped", file=sys.stderr)
        return 0
    res = lint_message(message, load_vocab())
    if res.n_flagged == 0:
        return 0
    print(summary_line(res))
    common.append_jsonl(
        common.state_file("citation_lint.log", payload, env_var="SIBYL_CITATION_LINT_LOG"),
        {
            "ts": common.now_iso(),
            "n_flagged": res.n_flagged,
            "n_assertions": res.n_assertions,
            "samples": res.flagged[:MAX_SAMPLES],
            "session_id": str(payload.get("session_id", "")),
        },
    )
    return 0


# ── self-test ───────────────────────────────────────────────────────

#: Long enough to clear the ±800-character window (round 2, R13 widened it from 400).
_FILLER = "The deploy notes follow in the runbook and nothing here names a unit. " * 16
#: Deliberately INSIDE the widened window: a real quote a paragraph away used to
#: be flagged, which is the false positive R13 was raised against.
_NEAR_FILLER = "The deploy notes follow in the runbook and nothing here names a unit. " * 6

SELF_TEST_CASES: list[tuple[str, str, int]] = [
    (
        "clean: quoted oracle",
        "PR #2147 is merged — the oracle:\n\n```\n$ gh pr view 2147 --json state,mergedAt\n"
        '{"state":"MERGED","mergedAt":"2026-09-08T14:02:11Z"}\n```\n\nNext step is the deploy.',
        0,
    ),
    (
        "clean: tagged UNVERIFIED",
        "I believe sibyl-dispatch-listener.service is active on gmk [UNVERIFIED] — "
        "I have not run systemctl this session. The flag SIBYL_CRYPTO_V18_DENSITY= is "
        "probably unset [UNVERIFIED].",
        0,
    ),
    (
        "clean: $-prefixed inline span cites its own sentence",
        "Per `$ systemctl is-active sibyl-foo.service` → active, sibyl-foo.service is up.",
        0,
    ),
    (
        "flag: bare merged claim",
        "#2112 just merged, so the survey file is now stale. I'll open the follow-up next.",
        1,
    ),
    (
        "flag: bare env + unit + count",
        "SIBYL_CRYPTO_V18_DENSITY=1 is set on gmk. The sibyl-crypto-rv-soak.service is active. "
        "There are 1,234 settled rows in the ledger.",
        3,
    ),
    (
        "flag: decoration span does not count as a quote",
        "The `scoreboard` path shows the shadow is enabled and 12,400 rows are settled "
        "since #1858.",
        1,
    ),
    (
        "flag: quote in paragraph 1 does not excuse a claim in paragraph 3",
        'The oracle for #2147:\n\n```\n$ gh pr view 2147 --json state\n{"state":"MERGED"}\n```'
        f"\n\n{_FILLER}\n\nSo #2112 is merged too and the survey is stale.",
        1,
    ),
    (
        "flag: inline x=1 span does not excuse",
        "The env carries `x=1`, so sibyl-foo.service is active on gmk.",
        1,
    ),
    (
        "clean: a real quote a paragraph away is INSIDE the 800-char window",
        'The oracle:\n\n```\n$ gh pr view 2147 --json state\n{"state":"MERGED"}\n```'
        f"\n\n{_NEAR_FILLER}\n\nSo #2147 is merged.",
        0,
    ),
    (
        "flag: a $ span that names nothing in the claim does not cite it",
        "Per `$ git status --short` the tree is clean, so sibyl-foo.timer is active.",
        1,
    ),
    (
        "flag: a fenced name=value alone is not a quoted tool result",
        "gmk's env:\n```\ncount_dl_experts = 4\n```\nso 12,400 rows are settled.",
        1,
    ),
    (
        "clean: a fenced LIVE STATE block is the oracle brief's own shape",
        "The brief:\n```\nLIVE STATE 2026-09-10\ncount_dl_experts = 4\n```\n"
        "so 12,400 rows are settled.",
        0,
    ),
]


def self_test() -> int:
    vocab = load_vocab()
    ok = True
    print(f"citation_lint --self-test  (vocab: {len(vocab)} patterns from {VOCAB_PATH.name})")
    for name, msg, expected in SELF_TEST_CASES:
        res = lint_message(msg, vocab)
        status = "PASS" if res.n_flagged == expected else "FAIL"
        ok &= status == "PASS"
        print(f"  {status}  {name:<64} expected={expected} got={res.n_flagged}")
        for s in res.flagged:
            print(f"          ↳ {s}")
    print("RESULT:", "all self-test cases pass" if ok else "MISMATCH")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="citation_lint", description=__doc__.split("\n\n")[0])
    ap.add_argument("--self-test", action="store_true", help="run the canned cases and exit")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    return common.run_fail_open(run_hook, HOOK)


if __name__ == "__main__":
    raise SystemExit(main())
