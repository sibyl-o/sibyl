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


def xfail_marks(module: Any) -> list[tuple[str, Any]]:
    """Every ``xfail`` mark on a test function or a Test-class method of ``module``, with
    the test's name: what a meta-test checks for ``raises=RequirementUnmet, strict=True``."""
    out: list[tuple[str, Any]] = []

    def visit(name: str, obj: Any) -> None:
        out.extend((name, m) for m in getattr(obj, "pytestmark", []) if m.name == "xfail")

    for name, obj in vars(module).items():
        if name.startswith("test_"):
            visit(name, obj)
        elif name.startswith("Test") and isinstance(obj, type):
            for attr, member in vars(obj).items():
                if attr.startswith("test_"):
                    visit(f"{name}.{attr}", member)
    return out
