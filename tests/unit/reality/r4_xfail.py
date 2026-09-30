"""ADR-026 R4's xfail discipline, shared by the unit and the Postgres R4 suites.

An unhandled branch is ``xfail(strict=True, raises=RequirementUnmet)``. Only an assertion
inside the test's ``with requirement():`` block becomes :class:`RequirementUnmet`, so only
the REQUIRED behaviour can be the expected failure. Everything else stays red:

* a broken precondition raises :class:`PreconditionError` (a ``RuntimeError``);
* an AssertionError raised OUTSIDE the block (a seam's guard, a fake's "unexpected
  statement", a guard written as ``assert``) is a plain AssertionError, which
  ``raises=RequirementUnmet`` does not admit.

Round 1 used ``raises=AssertionError``, under which any of those would have been counted
as the expected failure, and a fix could never turn the test red.

Round 4 (tau: the LAST discipline round) makes both halves RUNTIME properties, which no
spelling can dodge:

* :class:`requirement` converts only an AssertionError raised BY THE TEST'S OWN FRAME
  (an ``assert`` statement in the block), never one raised further down the stack (a
  seam, a property, a dunder, a lambda, a generator, a helper);
* :func:`pytest_runtest_makereport` (registered for the R4 files by
  ``tests/unit/reality/conftest.py`` and ``tests/integration/conftest.py``) turns into a
  FAILED report every xfailed report of an R4 item that is not exactly that: the CALL
  phase, a :class:`RequirementUnmet`, one well-formed xfail marker. ``run=False``, an
  imperative ``pytest.xfail`` in any spelling, a runtime-added marker, a setup-phase
  xfail: all red.

The collection and source checks below stay as early, readable diagnostics.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any

import pytest


class PreconditionError(RuntimeError):
    """A broken PRECONDITION of an xfail test: never the expected failure."""


class RequirementUnmet(AssertionError):
    """The REQUIRED behaviour is not there yet: the only failure an R4 xfail expects."""


def require(condition: bool, message: str) -> None:
    """A precondition: raises :class:`PreconditionError`, never an AssertionError."""
    if not condition:
        raise PreconditionError(message)


class requirement:  # noqa: N801 - used as ``with requirement():``, like a function
    """Wrap ONLY the assertions of the required behaviour.

    An AssertionError becomes :class:`RequirementUnmet` only when the INNERMOST frame of
    its traceback is the frame that executed ``with`` (recorded in ``__enter__``): an
    ``assert`` statement of the test itself. Raised anywhere below it (a seam's guard, a
    property, ``__eq__``/``__len__``/``__contains__``/``__str__``, a lambda, a generator
    consumed in the block, a helper), it propagates unchanged, and the xfail's
    ``raises=RequirementUnmet`` does not admit it. Entered from anywhere but the test's
    frame (``ExitStack.enter_context``), nothing converts: the test errors, fail-closed.
    """

    def __init__(self) -> None:
        self._frame: FrameType | None = None

    def __enter__(self) -> None:
        self._frame = sys._getframe(1)  # the frame executing the ``with`` statement

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        frame, self._frame = self._frame, None
        if not isinstance(exc, AssertionError) or isinstance(exc, RequirementUnmet):
            return False
        innermost = tb
        while innermost is not None and innermost.tb_next is not None:
            innermost = innermost.tb_next
        if innermost is not None and innermost.tb_frame is frame:
            raise RequirementUnmet(str(exc)) from exc
        return False


# ── round 3 (tau): the discipline enforced on what pytest COLLECTS, and on the source ──

#: The calls allowed inside a ``with requirement():`` block: builtins that only compute
#: over their arguments. A seam called in the block would have its own AssertionError
#: counted as the requirement (the verify's round-2 mutant b), so none is allowed there:
#: call it before the block and assert on its result.
ALLOWED_REQUIREMENT_CALLS = frozenset(
    {"len", "any", "all", "sorted", "set", "sum", "isinstance", "repr", "str", "tuple", "list"}
)


#: The only keywords an R4 xfail may carry. ``run=False`` (never run, reported XFAIL
#: whatever the body would raise) and a positional condition are refused.
ALLOWED_XFAIL_KWARGS = frozenset({"raises", "strict", "reason"})


def xfail_mark_problem(mark: Any) -> str | None:
    """Why one xfail marker is not an R4 requirement marker, or None."""
    if mark.args != ():
        return f"positional argument(s) {mark.args!r}"
    extra = set(mark.kwargs) - ALLOWED_XFAIL_KWARGS
    if extra:
        return f"keyword(s) {sorted(extra)}"
    raises, strict = mark.kwargs.get("raises"), mark.kwargs.get("strict")
    if raises is not RequirementUnmet or strict is not True:
        return f"raises={raises!r}, strict={strict!r}"
    return None


def bad_xfails(items: Any) -> list[str]:
    """Every EFFECTIVE xfail marker on the collected ``items`` (``iter_markers`` sees a
    function's, its class's, its module's, a ``pytest.param``'s and an inherited
    method's) that does not expect only the requirement (:func:`xfail_mark_problem`)."""
    out: list[str] = []
    for item in items:
        for mark in item.iter_markers("xfail"):
            why = xfail_mark_problem(mark)
            if why is not None:
                out.append(f"{item.nodeid}: xfail {why}")
    return out


# ── round 4 (tau): the runtime report check ────────────────────────────────────────────

_TESTS = Path(__file__).resolve().parents[2]
#: The files whose xfailed reports are checked. A set, so a planted file can be added
#: (the escape tests' subprocess does).
R4_PATHS: set[Path] = {
    _TESTS / "unit" / "reality" / "test_r4_weather_settlement_branches.py",
    _TESTS / "integration" / "test_r4_weather_pg.py",
}


def report_violation(item: Any, call: Any, report: Any) -> str | None:
    """Why an xfailed report of an R4 item is not the expected failure, or None. It is
    one only in the CALL phase, on a :class:`RequirementUnmet` (never pytest's own
    ``xfail`` exception), under exactly one well-formed xfail marker."""
    if report.when != "call":
        return f"an xfail in the {report.when} phase"
    excinfo = call.excinfo
    if excinfo is None or excinfo.errisinstance(pytest.xfail.Exception):
        return "an xfail that is not a raised requirement (imperative, or run=False)"
    if not excinfo.errisinstance(RequirementUnmet):
        return f"an xfail on {excinfo.typename}, not RequirementUnmet"
    marks = list(item.iter_markers("xfail"))
    if len(marks) != 1:
        return f"{len(marks)} xfail markers"
    return xfail_mark_problem(marks[0])


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Any:
    """Outermost wrapper, so it sees the report after pytest's own xfail handling: an
    xfailed report of an R4 item that :func:`report_violation` refuses becomes FAILED."""
    report = yield
    if hasattr(report, "wasxfail") and Path(str(item.path)).resolve() in R4_PATHS:
        why = report_violation(item, call, report)
        if why is not None:
            del report.wasxfail
            report.outcome = "failed"
            report.longrepr = f"R4 xfail discipline: {why} (was: {report.longrepr})"
    return report


def imperative_xfails(source: str) -> list[int]:
    """Lines calling ``pytest.xfail(...)`` (or a bare ``xfail(...)`` imported from pytest):
    an imperative xfail has no ``raises=`` at all, so it would mark ANY failure expected."""
    import ast

    tree = ast.parse(source)
    imported = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "pytest"
        for alias in node.names
        if alias.name == "xfail"
    }
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == "xfail"
                and isinstance(func.value, ast.Name) and func.value.id == "pytest") or (
                isinstance(func, ast.Name) and func.id in imported):  # fmt: skip
            lines.append(node.lineno)
    return lines


def requirement_block_violations(source: str) -> list[str]:
    """What is not allowed inside a ``with requirement():`` block: any statement other
    than ``assert`` (or a ``for`` loop of them), and any call outside
    :data:`ALLOWED_REQUIREMENT_CALLS` (a method call included)."""
    import ast

    def is_requirement(expr: Any) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        func = expr.func
        return (isinstance(func, ast.Name) and func.id in {"requirement", "_requirement"}) or (
            isinstance(func, ast.Attribute) and func.attr == "requirement"
        )

    out: list[str] = []

    def check_calls(node: Any) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and not (
                isinstance(sub.func, ast.Name) and sub.func.id in ALLOWED_REQUIREMENT_CALLS
            ):
                out.append(f"line {sub.lineno}: call to {ast.unparse(sub.func)} in a requirement")

    def check_body(stmts: list[Any]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Assert):
                check_calls(stmt)
            elif isinstance(stmt, ast.For) and not stmt.orelse:
                check_calls(stmt.target)
                check_calls(stmt.iter)
                check_body(stmt.body)
            else:
                out.append(f"line {stmt.lineno}: {type(stmt).__name__} in a requirement block")

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.With) and any(is_requirement(i.context_expr) for i in node.items):
            check_body(node.body)
    return out
