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
import re
import sys
from dataclasses import dataclass
from pathlib import Path

EXIT_OK, EXIT_BROKEN, EXIT_DETECTED = 0, 1, 2

#: A citation is DECLARED, never inferred. `todo:F13` / `TODOS:F13`.
CITATION = re.compile(r"\btodos?:([A-Z]{1,3}-?\d{1,3})\b", re.IGNORECASE)
#: A TODOS item declares its own id in bold at the head of the bullet.
_OPEN_ITEM = re.compile(r"^- \[ \]\s+\*\*([A-Z]{1,3}-?\d{1,3})\b", re.MULTILINE)
_DONE_ITEM = re.compile(r"^- \[x\]\s+\*\*([A-Z]{1,3}-?\d{1,3})\b", re.MULTILINE | re.IGNORECASE)
_INHIBITORS = re.compile(r"\b(xfail|skip|skipif)\b")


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
    open_ids = {m.upper() for m in _OPEN_ITEM.findall(text)}
    done_ids = {m.upper() for m in _DONE_ITEM.findall(text)}
    if not open_ids and not done_ids:
        # An index that resolves NOTHING would mark every citation dangling —
        # loud nonsense rather than a silent pass, but nonsense either way.
        raise CheckerBroken(
            f"{todos} yielded no item ids — the id grammar has drifted, and a "
            "checker that cannot resolve anything must not report everything as "
            "dangling"
        )
    return open_ids, done_ids


def collect(tree_root: Path) -> list[Citation]:
    """Citations in pytest inhibitor reasons and in the deselect TTL file."""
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
                for code in CITATION.findall(kw.value.value):
                    out.append(
                        Citation(
                            str(path.relative_to(tree_root)),
                            node.lineno,
                            fn.split(".")[-1],
                            code.upper(),
                            kw.value.value,
                        )
                    )
    ttl = tree_root / ".github/deselect-ttls.yaml"
    if ttl.is_file():
        for i, line in enumerate(ttl.read_text().splitlines(), start=1):
            for code in CITATION.findall(line):
                out.append(
                    Citation(".github/deselect-ttls.yaml", i, "deselect", code.upper(), line)
                )
    return out


def check(tree_root: Path) -> tuple[int, list[str]]:
    open_ids, done_ids = todos_index(tree_root / "TODOS.md")
    citations = collect(tree_root)
    lines = [f"{len(citations)} declared citation(s); {len(open_ids)} open TODOS item(s)"]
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
