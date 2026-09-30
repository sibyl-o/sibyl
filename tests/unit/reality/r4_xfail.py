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
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


class PreconditionError(RuntimeError):
    """A broken PRECONDITION of an xfail test: never the expected failure."""


class RequirementUnmet(AssertionError):
    """The REQUIRED behaviour is not there yet: the only failure an R4 xfail expects."""


def require(condition: bool, message: str) -> None:
    """A precondition: raises :class:`PreconditionError`, never an AssertionError."""
    if not condition:
        raise PreconditionError(message)


@contextmanager
def requirement() -> Iterator[None]:
    """Wrap ONLY the assertions of the required behaviour: an AssertionError raised in
    here becomes :class:`RequirementUnmet`. Call seams before entering it."""
    try:
        yield
    except RequirementUnmet:
        raise
    except AssertionError as exc:
        raise RequirementUnmet(str(exc)) from exc


# ── round 3 (tau): the discipline enforced on what pytest COLLECTS, and on the source ──

#: The calls allowed inside a ``with requirement():`` block: builtins that only compute
#: over their arguments. A seam called in the block would have its own AssertionError
#: counted as the requirement (the verify's round-2 mutant b), so none is allowed there:
#: call it before the block and assert on its result.
ALLOWED_REQUIREMENT_CALLS = frozenset(
    {"len", "any", "all", "sorted", "set", "sum", "isinstance", "repr", "str", "tuple", "list"}
)


def bad_xfails(items: Any) -> list[str]:
    """Every EFFECTIVE xfail marker on the collected ``items`` (``iter_markers`` sees a
    function's, its class's, its module's, a ``pytest.param``'s and an inherited
    method's) that does not expect only the requirement: ``raises=RequirementUnmet``
    and ``strict=True``."""
    out: list[str] = []
    for item in items:
        for mark in item.iter_markers("xfail"):
            raises, strict = mark.kwargs.get("raises"), mark.kwargs.get("strict")
            if raises is not RequirementUnmet or strict is not True:
                out.append(f"{item.nodeid}: xfail(raises={raises!r}, strict={strict!r})")
    return out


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
