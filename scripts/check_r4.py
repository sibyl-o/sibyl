#!/usr/bin/env python3
"""R4/weather's scorecard row, DERIVED from the R4 fixture registry (ADR-026 R4).

tau's ruling (2026-09-30): R4/weather reads from the registry, never from a hard-coded
string.
- **FAIL** naming each unhandled settlement-rule branch and its issue while any remain;
- **PASS** at zero;
- **NOT INSTRUMENTED** only if the registry is absent.

**The registry** is the two ``EXPECTED_XFAILS`` sets of the R4 files (``REGISTRY``). Each
entry names a test that strict-xfails because the branch it pins is not handled yet. The
test's xfail ``reason`` starts with the issue (``"#2393: …"``), and its class or function
name carries the branch (``TestB3…`` / ``test_b3_…``).

**Fail-closed.** Anything this cannot read is a FAIL, never a PASS:
- a registry file that is present while its sibling is not;
- a file without its ``EXPECTED_XFAILS``;
- an entry with no xfail, issue or branch;
- an xfail-marked test the registry omits. The discipline tests enforce that in CI, but
  a scorecard can read a HEAD that never ran CI.

**Parsing.** It reads the files' AST and imports nothing from the test suite, so it runs
anywhere with a stdlib Python. It reads source, not collected items:
- a string literal that merely contains ``@pytest.mark.xfail`` (the R4 files plant such
  probes) is not a marker;
- a marker applied through ``pytest.param(marks=…)`` or a class decorator is not read.
  The R4 discipline tests forbid those in R4 files.

**Usage:** ``check_r4.py --root DIR [--ref REF]`` prints ONE line, ``STATE<TAB>detail``.
With ``--ref`` it reads the committed blobs (``git show REF:path``), which is what the
scorecard does, so the row describes a commit and not a working tree.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

#: (path relative to the repo root, the class holding EXPECTED_XFAILS or None for module level)
REGISTRY: tuple[tuple[str, str | None], ...] = (
    ("tests/unit/r4/test_r4_weather_settlement_branches.py", "TestTheXfailDiscipline"),
    ("tests/integration/test_r4_weather_pg.py", None),
)
_ISSUE = re.compile(r"#(\d+)\b")
_BRANCH = re.compile(r"^(?:TestB|test_b)(\d+)(?:[A-Z_]|$)")


@dataclass(frozen=True)
class OpenBranch:
    branch: str
    issue: int
    tests: tuple[str, ...]


@dataclass
class Report:
    state: str
    open: list[OpenBranch] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    files: tuple[str, ...] = ()


def _source(root: Path, rel: str, ref: str | None) -> str | None:
    if ref is None:
        path = root / rel
        return path.read_text() if path.is_file() else None
    proc = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{rel}"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout if proc.returncode == 0 else None


def _is_xfail(decorator: ast.expr) -> ast.Call | None:
    """``@pytest.mark.xfail(...)`` as a Call, else None."""
    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "xfail"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "mark"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "pytest"
    ):
        return decorator
    return None


def _tests(tree: ast.Module) -> Iterator[tuple[str, str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """(registry name, branch-bearing name, node) for every module-level test function and
    every method of a module-level class."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node.name, node.name, node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    yield f"{node.name}.{item.name}", node.name, item


def _registry(tree: ast.Module, holder: str | None) -> frozenset[str] | None:
    body: list[ast.stmt] = tree.body
    if holder is not None:
        cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == holder), None)
        if cls is None:
            return None
        body = cls.body
    for stmt in body:
        if (
            isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "EXPECTED_XFAILS" for t in stmt.targets)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
            and stmt.value.func.id == "frozenset"
        ):
            args = stmt.value.args
            if not args:
                return frozenset()
            if len(args) == 1:
                try:
                    return frozenset(ast.literal_eval(args[0]))
                except ValueError:
                    return None
    return None


def read(root: Path, *, ref: str | None) -> Report:
    files = tuple(rel for rel, _ in REGISTRY)
    sources = {rel: _source(root, rel, ref) for rel, _ in REGISTRY}
    if all(text is None for text in sources.values()):
        return Report(state="NOT INSTRUMENTED", files=files)
    problems: list[str] = []
    found: dict[tuple[str, int], list[str]] = {}
    for rel, holder in REGISTRY:
        text = sources[rel]
        if text is None:
            problems.append(f"{rel} is missing while the rest of the registry exists")
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            problems.append(f"{rel} does not parse ({exc.msg}, line {exc.lineno})")
            continue
        names = _registry(tree, holder)
        where = f"{holder}.EXPECTED_XFAILS" if holder else "EXPECTED_XFAILS"
        if names is None:
            problems.append(f"{rel} has no readable {where}")
            continue
        tests = {name: (label, node) for name, label, node in _tests(tree)}
        marked = {
            name
            for name, (_label, node) in tests.items()
            if any(_is_xfail(d) is not None for d in node.decorator_list)
        }
        for name in sorted(marked - names):
            problems.append(f"{rel}::{name} is xfail-marked but not in {where}")
        for name in sorted(names):
            if name not in tests:
                problems.append(f"{rel}::{name} is in {where} but no such test exists")
                continue
            label, node = tests[name]
            call = next((c for d in node.decorator_list if (c := _is_xfail(d)) is not None), None)
            reason = next(
                (
                    kw.value.value
                    for kw in (call.keywords if call is not None else [])
                    if kw.arg == "reason"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ),
                None,
            )
            issue = _ISSUE.match(reason) if reason is not None else None
            branch = _BRANCH.match(label)
            if call is None or issue is None or branch is None:
                problems.append(
                    f"{rel}::{name} is in {where} without "
                    + (
                        "an xfail marker"
                        if call is None
                        else "an issue ('#NNNN: …' reason)"
                        if issue is None
                        else "a branch label (TestB<n>… / test_b<n>_…)"
                    )
                )
                continue
            found.setdefault((f"B{branch.group(1)}", int(issue.group(1))), []).append(
                f"{rel}::{name}"
            )
    open_ = [
        OpenBranch(branch=b, issue=i, tests=tuple(sorted(t)))
        for (b, i), t in sorted(found.items(), key=lambda kv: (int(kv[0][0][1:]), kv[0][1]))
    ]
    state = "FAIL" if problems or open_ else "PASS"
    return Report(state=state, open=open_, problems=problems, files=files)


def row(report: Report) -> tuple[str, str]:
    files = ", ".join(report.files)
    if report.state == "NOT INSTRUMENTED":
        return report.state, f"no R4 fixture registry ({files} absent)"
    if report.problems:
        return "FAIL", "the R4 fixture registry cannot be read, so R4 cannot PASS: " + "; ".join(
            report.problems
        )
    if not report.open:
        return (
            "PASS",
            "every enumerated settlement-rule branch is handled: no strict xfail left in the "
            f"R4 fixture registry ({files})",
        )
    listed = ", ".join(
        f"{b.branch} #{b.issue} ({len(b.tests)} test{'s' if len(b.tests) != 1 else ''})"
        for b in report.open
    )
    return (
        "FAIL",
        f"{len(report.open)} unhandled settlement-rule branch(es) still strict-xfail in the R4 "
        f"fixture registry: {listed} ({files})",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True, help="the repository root")
    parser.add_argument("--ref", default=None, help="read the committed blobs at this ref")
    args = parser.parse_args(argv)
    state, detail = row(read(args.root, ref=args.ref))
    print(f"{state}\t{detail.replace(chr(9), ' ').replace(chr(10), ' ')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
