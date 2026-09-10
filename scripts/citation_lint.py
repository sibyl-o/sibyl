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
  1. message = payload ``last_assistant_message`` (Stop carries it), else the
     final assistant turn reconstructed from ``transcript_path``.
  2. Code regions = fenced ``` blocks + inline `spans`. A region "looks like
     tool output" when it contains a ``$``-prefixed command, a ``name=value``
     assignment, a ``file:line`` reference, or a ``| a | b |`` table row.
  3. Prose = the message with code regions masked (offsets preserved). Split
     into sentences. A sentence is an ASSERTION when it matches any regex in
     ``citation_lint_vocab.txt``.
  4. An assertion is CITED when (a) the token ``UNVERIFIED`` (bracketed or
     bare) occurs within 200 chars of the match, OR (b) the SAME message holds
     a tool-output-looking code region. Everything else is flagged.

Exit: always 0. Bypass: ``SIBYL_CITATION_LINT_DISABLE=1``.
``--self-test`` runs five canned messages (two clean, three that must flag)
and exits 1 on any mismatch.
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
UNVERIFIED_WINDOW = 200
MAX_SAMPLES = 5
SAMPLE_LEN = 120

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_INLINE = re.compile(r"`[^`\n]+`")
_UNVERIFIED = re.compile(r"\[?UNVERIFIED\]?")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")

#: Shapes that mark a code region as a QUOTED TOOL RESULT rather than decoration.
_TOOL_OUTPUT_SHAPES = (
    re.compile(r"(^|\n)\s*\$\s+\S"),  # $-prefixed command
    re.compile(r"\b[A-Za-z_][A-Za-z0-9_.-]*\s?=\s?\S"),  # name=value / name = value
    re.compile(r"\S+\.[A-Za-z0-9]+:\d+"),  # file.ext:line
    re.compile(r"(^|\n)\s*\|[^\n]*\|"),  # | table | row |
)


def load_vocab(path: Path = VOCAB_PATH) -> list[re.Pattern[str]]:
    pats: list[re.Pattern[str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or _is_comment(line):
            continue
        pats.append(re.compile(line))
    return pats


def _is_comment(line: str) -> bool:
    """``# text`` / ``##`` / bare ``#`` are comments; ``#\\d{3,5}\\b`` is a regex."""
    return line == "#" or line.startswith("# ") or line.startswith("##")


def looks_like_tool_output(region: str) -> bool:
    inner = region.strip("`")
    return any(p.search(inner) for p in _TOOL_OUTPUT_SHAPES)


@dataclass
class LintResult:
    n_assertions: int = 0
    flagged: list[str] = field(default_factory=list)
    has_tool_output_region: bool = False

    @property
    def n_flagged(self) -> int:
        return len(self.flagged)


def _mask(text: str, pattern: re.Pattern[str]) -> tuple[str, bool]:
    """Blank every match (offset-preserving); report whether any looked like tool output."""
    any_tool = False

    def _sub(m: re.Match[str]) -> str:
        nonlocal any_tool
        if looks_like_tool_output(m.group(0)):
            any_tool = True
        return " " * len(m.group(0))

    return pattern.sub(_sub, text), any_tool


def lint_message(message: str, vocab: list[re.Pattern[str]]) -> LintResult:
    res = LintResult()
    if not message.strip():
        return res
    prose, tool_a = _mask(message, _FENCE)
    prose, tool_b = _mask(prose, _INLINE)
    res.has_tool_output_region = tool_a or tool_b

    # Sentence spans over the masked prose (offsets == original offsets).
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in _SENTENCE_SPLIT.finditer(prose):
        if m.start() > pos:
            spans.append((pos, m.start()))
        pos = m.end()
    if pos < len(prose):
        spans.append((pos, len(prose)))

    for start, end in spans:
        sentence = prose[start:end]
        if not sentence.strip():
            continue
        hit = None
        for pat in vocab:
            hit = pat.search(sentence)
            if hit:
                break
        if not hit:
            continue
        res.n_assertions += 1
        abs_pos = start + hit.start()
        lo, hi = max(0, abs_pos - UNVERIFIED_WINDOW), abs_pos + UNVERIFIED_WINDOW
        if _UNVERIFIED.search(message[lo:hi]):
            continue
        if res.has_tool_output_region:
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
    msg = payload.get("last_assistant_message")
    if isinstance(msg, str) and msg.strip():
        return msg
    tp = common.transcript_path(payload)
    if tp is None:
        return ""
    return common.last_assistant_text(tp)


def run_hook() -> int:
    if os.environ.get("SIBYL_CITATION_LINT_DISABLE"):
        return 0
    payload = common.read_payload()
    message = message_from_payload(payload)
    if not message:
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
]


def self_test() -> int:
    vocab = load_vocab()
    ok = True
    print(f"citation_lint --self-test  (vocab: {len(vocab)} patterns from {VOCAB_PATH.name})")
    for name, msg, expected in SELF_TEST_CASES:
        res = lint_message(msg, vocab)
        status = "PASS" if res.n_flagged == expected else "FAIL"
        ok &= status == "PASS"
        print(f"  {status}  {name:<48} expected={expected} got={res.n_flagged}")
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
