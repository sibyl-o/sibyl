"""A RUNTIME tripwire for sibyl.reality's independence from the settle path.

What it guarantees: while it is armed, a load of sibyl.learning or sibyl.research (or any
submodule) whose spec is found through sys.meta_path, where its finder is first, fails
the test, or the module's collection, and is recorded even if caught: an import, a
find_spec whose loader is then run, runpy. The residuals below are what it cannot see.
The AST check in test_independence.py bounds accidental coupling by the constructs it
names, and three rounds showed that list does not converge; this covers the loads
reality's own tests EXECUTE through sys.meta_path while it is armed.

- Modules another test already imported are HIDDEN for the test's duration (removed from
  sys.modules and from the `sibyl` package's attributes, restored after), so an import of
  them has to go through the import system.
- A sys.meta_path finder, first in line, answers for those names with a spec whose loader
  refuses to load. `importlib.util.find_spec` still answers (the AST check asks it whether
  a name is a module), but loading raises RealityTripwire. That is a BaseException, so an
  `except ImportError` or `except Exception` fallback does not swallow it directly, and
  every attempt is RECORDED, so one swallowed anyway still fails the test at teardown
  (pydoc's `help("m")` catches BaseException around its import and re-raises it as an
  ordinary Exception, which a caller's `except Exception` then swallows).

It is armed twice: around every test (the autouse fixture), and around the COLLECTION of
every test module under this directory (``pytest_make_collect_report``), so a top-level
import in a test module, which runs before any fixture, fails that module's collection.
And every sibyl.reality module, the package included, is re-imported FRESH under it
(test_runtime_tripwire.py), so one another directory imported first, unarmed, still
executes armed. No non-exempt test under tests/unit/reality loads either package (measured
when this landed: the whole directory collects and passes with the tripwire on). A test
that must is marked `@pytest.mark.reality_tripwire_exempt("<why>")`.

Residuals, named (the tripwire sees NAMES asked of sys.meta_path, only while armed):
- any spec built, or source executed, WITHOUT consulting sys.meta_path, under ANY name,
  the forbidden name itself included: ``spec_from_file_location``, ``PathFinder`` or
  ``FileFinder`` ``find_spec`` called directly, then ``exec_module``; or ``exec`` of the
  source;
- a reload of a retained module hidden from sys.modules: ``importlib.reload`` refuses it
  (ImportError, an ordinary Exception) before asking any finder, so nothing forbidden
  runs, and nothing is recorded;
- a SUBPROCESS: the child has its own import system and its own sys.meta_path;
- sys.meta_path MUTATION: code that removes or reorders the finder, or inserts one ahead
  of it;
- the windows OUTSIDE the arming: a module- or session-scoped fixture's setup and
  teardown run around the per-test arming, not inside it;
- a RETAINED reference: a forbidden module object captured while unarmed (by a fixture
  above, or by code outside this directory) stays usable without another import;
- a test-owned THREAD still running after the test's teardown checked the record;
- this conftest's own imports, which run before either arming (stdlib and pytest only).

One side effect, only after a test that already failed: a reload the wire refused (the
module put back in sys.modules first) leaves that module's ``__loader__`` pointing at the
Tripwire after teardown.

The exempt marker skips both the hiding and the check: it is for a test that must load
the settle path, named with its reason, never a way around the tripwire.
"""

from __future__ import annotations

import contextlib
import importlib.abc
import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

FORBIDDEN = ("sibyl.learning", "sibyl.research")


class RealityTripwire(BaseException):
    """sibyl.learning or sibyl.research was loaded while a sibyl.reality test ran."""


def forbidden(name: str) -> bool:
    return any(name == p or name.startswith(f"{p}.") for p in FORBIDDEN)


class Tripwire(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """The finder, and the loader of the specs it hands out: `tripped` lists every forbidden
    module something tried to load, in order."""

    def __init__(self) -> None:
        self.tripped: list[str] = []

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        if not forbidden(fullname):
            return None
        return importlib.util.spec_from_loader(fullname, self)

    def _trip(self, name: str) -> RealityTripwire:
        """RECORD, then hand back the error to raise: the raise can be swallowed, the
        record cannot."""
        self.tripped.append(name)
        return RealityTripwire(
            f"{name} loaded while a sibyl.reality test ran "
            "(the runtime tripwire, tests/unit/reality/conftest.py)"
        )

    def create_module(self, spec: Any) -> Any:
        raise self._trip(spec.name)

    def exec_module(self, module: Any) -> None:
        # Reached without create_module when a caller runs this spec's loader itself:
        # find_spec hands out the wire's spec.
        raise self._trip(module.__name__)

    def get_code(self, fullname: str) -> Any:
        # runpy asks the loader for the module's code instead of loading it.
        raise self._trip(fullname)


def assert_untripped(wire: Tripwire) -> None:
    assert wire.tripped == [], (
        f"the runtime tripwire fired: {wire.tripped} was loaded while this sibyl.reality "
        "test ran, even if something caught the RealityTripwire it raised"
    )


@contextlib.contextmanager
def tripwire(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tripwire]:
    """Hide what is loaded, refuse what is asked for; yields the Tripwire, whose record the
    caller checks. `monkeypatch` restores what was hidden when it is undone."""
    import sibyl

    for name in [m for m in sys.modules if forbidden(m)]:
        monkeypatch.delitem(sys.modules, name)
    for attr in ("learning", "research"):
        monkeypatch.delattr(sibyl, attr, raising=False)
    wire = Tripwire()
    sys.meta_path.insert(0, wire)
    try:
        yield wire
    finally:
        with contextlib.suppress(ValueError):  # already removed: nothing to undo
            sys.meta_path.remove(wire)


HERE = Path(__file__).resolve().parent


@contextlib.contextmanager
def _armed_by_hand() -> Iterator[Tripwire]:
    """The fixture's arming without monkeypatch (there is none at collection): hide what is
    loaded, insert the finder, and restore both after."""
    import sibyl

    hidden = {name: sys.modules.pop(name) for name in [m for m in sys.modules if forbidden(m)]}
    attrs = {a: getattr(sibyl, a) for a in ("learning", "research") if hasattr(sibyl, a)}
    for attr in attrs:
        delattr(sibyl, attr)
    wire = Tripwire()
    sys.meta_path.insert(0, wire)
    try:
        yield wire
    finally:
        with contextlib.suppress(ValueError):  # already removed: nothing to undo
            sys.meta_path.remove(wire)
        sys.modules.update(hidden)
        for attr, value in attrs.items():
            setattr(sibyl, attr, value)


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector):
    """Arm the tripwire around importing a test module of this directory. A RealityTripwire
    raised at import fails collection; one the module swallowed still does, from the
    record."""
    path = getattr(collector, "path", None)
    if not isinstance(collector, pytest.Module) or path is None or not path.is_relative_to(HERE):
        yield
        return
    with _armed_by_hand() as wire:
        outcome = yield
    report = outcome.get_result()
    if wire.tripped and report.passed:
        report.outcome = "failed"
        report.longrepr = (
            f"the runtime tripwire fired while collecting {path.name}: {wire.tripped} was "
            "loaded at import time, even if something caught the RealityTripwire it raised"
        )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "reality_tripwire_exempt(reason): this sibyl.reality test may load sibyl.learning or "
        "sibyl.research (the runtime tripwire, tests/unit/reality/conftest.py)",
    )


@pytest.fixture(autouse=True)
def reality_tripwire(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    if request.node.get_closest_marker("reality_tripwire_exempt") is not None:
        yield None
        return
    with tripwire(monkeypatch) as wire:
        yield wire
    assert_untripped(wire)
