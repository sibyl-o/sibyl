#!/usr/bin/env python3
"""Every inhibitor that names a referent must name one that resolves.

An INHIBITOR suppresses a check — an `xfail`, a `skip`, a deselect entry — and
usually cites a tracking item as its justification. Nothing validated that the
citation resolved. `.github/deselect-ttls.yaml` carried "Tracked as F13 in
TODOS.md"; its checker validated the DATE and that a reason string was non-empty,
never the pointer. F13 resolved to a different, already-shipped item, and the
dangling reference survived two TTL expiries — each time the locally rational
response was to bump the date, because the deadline was the only thing checked.

WHY A CITATION MARKER, NOT A BARE CODE. The obvious implementation greps for
`\\b[A-Z]\\d+\\b`, and it is wrong. `tests/unit/domains/equities/test_quality_screen.py`
discusses Piotroski F-score components as `F5-F8` and `F1-F4 + F9`; a bare
pattern reads those as tracking codes and reports confident nonsense. Worse, one
of them collides with a REAL but unrelated `F8` in TODOS.md, so a naive checker
would mark it resolved. Requiring an explicit `todo:CODE` marker makes a citation
something an author DECLARES rather than something a regex infers.

Exit codes (`a detection is not a failure`):
    0  every declared citation resolves
    1  BROKEN — the checker could not run (no TODOS.md, unreadable tree)
    2  DETECTED — a citation does not resolve
"""

from __future__ import annotations

import argparse
import ast
import functools
import re
import sys
from dataclasses import dataclass
from pathlib import Path

EXIT_OK, EXIT_BROKEN, EXIT_DETECTED = 0, 1, 2

#: An id as this repo actually writes them: `F13`, `VS-5`, `NFLP-4`, `AU-22-OP-1`.
#: The first draft used `[A-Z]{1,3}-?\d{1,3}`, which missed 103 of the 125 real
#: ids — 11 whole prefix families (`PR-`, `NFLP-`, `PROD-`, `CON-OP-`,
#: `AU-FOLLOWUP-`, …). A citation to one of those matched NEITHER the citation
#: pattern NOR the index, so it was invisible: not resolved, not dangling, not
#: counted. That is the first thing a real adopter would have hit.
_ID = r"[A-Z0-9][A-Z0-9]*(?:-[A-Z0-9]+)*-?\d{1,4}"
#: A citation is DECLARED, never inferred. `todo:F13` / `TODOS:F13`.
#: The optional space is allowed because `todo: F13` is what people type.
CITATION = re.compile(rf"\btodos?:\s?({_ID})\b", re.IGNORECASE)
#: A TODOS item declares its id somewhere inside its leading BOLD SPAN — not
#: necessarily as the first token. Requiring it immediately after `**` missed
#: every real shape this ledger uses:
#:     - [x] **[F13 / F14] CI flake hardening**   <- two ids, behind a bracket
#:     - [ ] **[P2] NFLP-12** — ...               <- priority tag first
#:     - [x] ~~**GA-FU-1 …**~~                    <- struck through
#:     - [x] ✓ #722 **AD-1 (P5) …**               <- prefixed
#: `F13` ITSELF did not parse, so a correct `todo:F13` citation was reported
#: "does not exist — file the item" when it is DONE. A false detection with the
#: wrong remedy attached is worse than the vacuum it replaced.
_ITEM_LINE = re.compile(r"^- \[([ x])\][^\n]*", re.MULTILINE | re.IGNORECASE)
_BOLD_SPAN = re.compile(r"\*\*([^*\n]+)\*\*")
_ANY_ID = re.compile(rf"\b({_ID})\b")
_INHIBITORS = re.compile(r"\b(xfail|skip|skipif)\b")

#: Below this share of item LINES yielding an id, the grammar is assumed broken
#: rather than the ledger sloppy. Anchored to the measured value, not guessed:
#: the current ledger parses ~88% (263 ids from 299 item lines), so a floor of
#: half that catches a real grammar regression while tolerating genuinely
#: id-less bullets. The first draft refused only at ZERO — and its own 41.8%
#: sailed past a 30% floor while `F13`, `NFLP-12`, `GA-FU-1` and the whole `AD-*`
#: family were unparseable, which is precisely the case a floor should catch.
_MIN_INDEX_COVERAGE = 0.44


class CheckerBroken(RuntimeError):
    """The instrument failed — distinct from the instrument finding something."""


@dataclass(frozen=True)
class Citation:
    file: str
    line: int
    kind: str
    code: str
    reason: str


def todos_index(todos: Path) -> tuple[set[str], set[str]]:
    try:
        text = todos.read_text()
    except OSError as exc:
        raise CheckerBroken(f"cannot read {todos}: {exc}") from exc
    open_ids: set[str] = set()
    done_ids: set[str] = set()
    boxes = 0
    lines_with_an_id = 0
    for m in _ITEM_LINE.finditer(text):
        boxes += 1
        bold = _BOLD_SPAN.search(m.group(0))
        if not bold:
            continue
        # EVERY id in the span, not the first. `**[P2] NFLP-12**` would otherwise
        # yield `P2` and silently drop the real one.
        ids = {i.upper() for i in _ANY_ID.findall(bold.group(1))}
        if not ids:
            continue
        lines_with_an_id += 1
        (done_ids if m.group(1).lower() == "x" else open_ids).update(ids)
    # COUNT LINES, NOT UNIQUE IDS. Comparing a set of ids against a count of
    # lines conflates two different denominators: a repeated id depresses the
    # ratio toward BROKEN, and a line carrying three ids inflates it.
    parsed = lines_with_an_id
    # A PARTIAL parse is the dangerous case, not an empty one. Refusing only at
    # zero lets a grammar that understands a minority of the ledger report
    # every citation to the rest as dangling — concluding absence from a
    # truncated search, with a confident message attached.
    if boxes and parsed / boxes < _MIN_INDEX_COVERAGE:
        raise CheckerBroken(
            f"{todos}: only {parsed} of {boxes} item lines yielded an id "
            f"({parsed / boxes:.0%} < {_MIN_INDEX_COVERAGE:.0%}) — the id grammar "
            "has drifted from the ledger. Refusing: a checker that understands a "
            "minority of the items must not report the majority as dangling."
        )
    if not open_ids and not done_ids:
        raise CheckerBroken(
            f"{todos} yielded no item ids — the id grammar has drifted, and a "
            "checker that cannot resolve anything must not report everything as "
            "dangling"
        )
    return open_ids, done_ids


def _reasons(tree_root: Path) -> list[Citation]:
    """Every inhibitor reason, with the code field left empty.

    ONE WALK, cached. Parsing every file under `tests/` is the expensive part —
    the first version called it twice (once for declared citations, once to
    count undeclared tokens) and the repo-wide test blew a 60s CI timeout that
    it cleared locally in 9s. A loaded runner is the honest measurement.
    """
    return list(_walk_cached(str(tree_root)))


def collect(tree_root: Path) -> list[Citation]:
    """Citations in pytest inhibitor reasons and in the deselect TTL file.

    Derived from the same single walk as `undeclared_tokens`, so the two can
    never disagree about which sites exist — and so the tree is parsed once.
    """
    out: list[Citation] = []
    for c in _reasons(tree_root):
        for code in CITATION.findall(c.reason):
            out.append(Citation(c.file, c.line, c.kind, code.upper(), c.reason))
    return out


@functools.lru_cache(maxsize=4)
def _walk_cached(tree_root: str) -> tuple[Citation, ...]:
    return tuple(_walk(Path(tree_root)))


def _walk(tree_root: Path) -> list[Citation]:
    """Every inhibitor reason in the tree, code field empty.

    Deliberately extracts SITES, not citations. Deciding what is a citation is a
    separate step (`collect`) so both consumers see the same set of sites and
    the tree is parsed exactly once — the two-pass version cleared locally in 9s
    and timed out at 60s on a loaded CI runner.
    """
    out: list[Citation] = []
    for path in sorted((tree_root / "tests").rglob("*.py")):
        try:
            parsed = ast.parse(path.read_text(errors="ignore"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(parsed):
            if not isinstance(node, ast.Call):
                continue
            fn = ast.unparse(node.func)
            if not _INHIBITORS.search(fn):
                continue
            for kw in node.keywords:
                if kw.arg != "reason":
                    continue
                if not (isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)):
                    continue
                out.append(
                    Citation(
                        str(path.relative_to(tree_root)),
                        node.lineno,
                        fn.split(".")[-1],
                        "",
                        kw.value.value,
                    )
                )
    ttl = tree_root / ".github/deselect-ttls.yaml"
    if ttl.is_file():
        for i, raw in enumerate(ttl.read_text().splitlines(), start=1):
            # Strip trailing comments: `# todo:F13 was the old pointer, do not
            # re-add` is prose ABOUT a citation, not a citation.
            line = raw.split("#", 1)[0]
            if line.strip():
                out.append(Citation(".github/deselect-ttls.yaml", i, "deselect", "", line))
    return out


#: Code-shaped tokens in a reason that are NOT declared citations. Counted,
#: never resolved — see `undeclared_tokens`.
_BARE_TOKEN = re.compile(rf"(?<![\w:]){_ID}(?![\w-])")


def undeclared_tokens(tree_root: Path) -> int:
    """How many inhibitor reasons carry a code-shaped token with no marker.

    COUNTED, NEVER RESOLVED. The count is a fact about the text; resolution is
    where inference lied — `F5-F8` in the equities quality screen are Piotroski
    components, and one collides with a real unrelated `F8`, so a checker that
    resolved bare tokens would vouch for a citation nobody made.

    It exists so the control has a NON-ZERO signal while adoption is at zero.
    Pinning only "0 declared citations" asserts the null, which means the one
    thing that pin cannot detect is its own collector silently breaking.
    """
    total = 0
    for c in _reasons(tree_root):
        stripped = CITATION.sub("", c.reason)
        total += len(_BARE_TOKEN.findall(stripped))
    return total


def check(tree_root: Path) -> tuple[int, list[str]]:
    open_ids, done_ids = todos_index(tree_root / "TODOS.md")
    citations = collect(tree_root)
    lines = [
        f"{len(citations)} declared citation(s); {len(open_ids)} open TODOS item(s); "
        f"{undeclared_tokens(tree_root)} undeclared code-shaped token(s)"
    ]
    bad = 0
    for c in citations:
        if c.code in open_ids:
            continue
        bad += 1
        if c.code in done_ids:
            # The distinction matters: "shipped" has a different fix from
            # "never existed", and collapsing them wastes the reader's time.
            lines.append(
                f"{c.file}:{c.line}: {c.kind} cites todo:{c.code}, which is DONE — "
                f"remove this inhibitor and run the test"
            )
        else:
            lines.append(
                f"{c.file}:{c.line}: {c.kind} cites todo:{c.code}, which does not "
                f"exist in TODOS.md (open or done) — fix the citation or file the item"
            )
    return (EXIT_DETECTED if bad else EXIT_OK), lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = ap.parse_args(argv)
    try:
        code, lines = check(Path(args.root))
    except CheckerBroken as exc:
        print(f"CHECKER BROKEN: {exc}", file=sys.stderr)
        return EXIT_BROKEN
    for line in lines:
        print(line)
    print("REFERENTS=" + ("OK" if code == EXIT_OK else "DANGLING"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
