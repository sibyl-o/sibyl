"""The runtime tripwire (conftest.py): what it catches, and that sibyl.reality runs under it.

The AST check bounds accidental coupling by the constructs it names; the tripwire covers
the loads a reality test executes through sys.meta_path while it is armed (its residuals
are named in conftest.py). Each test here arms it (the autouse fixture, the collection
arm, or the context manager directly) and says what it must record.
"""

from __future__ import annotations

import importlib
import importlib.util
import runpy
import sys
import types
from pathlib import Path

import pytest

from .conftest import RealityTripwire, Tripwire, assert_untripped, tripwire
from .test_independence import REALITY_MODULES, _independence_violations, _module_name


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_executed_evasion_the_ast_check_cannot_see_is_recorded(tmp_path, reality_tripwire):
    """`help("m")` imports m through pydoc: a residual the AST check is blind to. pydoc's
    safeimport catches BaseException around that import and re-raises it as
    ErrorDuringImport, an ordinary Exception (python 3.13.12, measured), so the plant's own
    `except Exception` SWALLOWS it: the raise alone would pass. The attempt is recorded all
    the same, and the fixture's teardown fails any test that leaves a record (this one
    consumes its own, having asserted it)."""
    plant = tmp_path / "zz_plant_help.py"
    plant.write_text(
        'def f():\n    try:\n        help("sibyl.learning")\n    except Exception:\n        pass\n'
    )
    assert _independence_violations(plant, "sibyl.reality") == [], "precondition: AST-blind"
    _load(plant, "zz_plant_help").f()  # returns normally: the error was swallowed
    assert reality_tripwire.tripped == ["sibyl.learning"]
    reality_tripwire.tripped.clear()


@pytest.mark.parametrize(
    ("load", "first"),
    [
        (lambda: importlib.import_module("sibyl.learning"), "sibyl.learning"),
        (lambda: importlib.import_module("sibyl.research.tournament"), "sibyl.research"),
        (lambda: __import__("sibyl.learning"), "sibyl.learning"),
        (lambda: exec("from sibyl import research"), "sibyl.research"),
    ],
    ids=["import_module", "a submodule", "__import__", "from-import"],
)
def test_a_load_raises_through_a_broad_except_and_is_recorded(reality_tripwire, load, first):
    with pytest.raises(RealityTripwire):
        try:
            load()
        except Exception:  # an `except Exception` fallback does not swallow it
            pytest.fail("RealityTripwire was caught as an Exception")
    assert reality_tripwire.tripped == [first]
    reality_tripwire.tripped.clear()


@pytest.mark.reality_tripwire_exempt("loads sibyl.learning BEFORE arming its own tripwire")
def test_a_module_another_test_already_loaded_is_hidden_then_restored(monkeypatch):
    """A cached module would be returned without the import system ever being asked: the
    tripwire hides it (sys.modules, and the `sibyl` package's attribute) for the test."""
    import sibyl.learning  # noqa: F401 (loaded, as a test in another directory would have)

    loaded = sys.modules["sibyl.learning"]
    with tripwire(monkeypatch) as wire:
        assert "sibyl.learning" not in sys.modules
        with pytest.raises(RealityTripwire):
            from sibyl import learning  # noqa: F401
    assert wire.tripped == ["sibyl.learning"]
    monkeypatch.undo()
    assert sys.modules["sibyl.learning"] is loaded


def test_asking_whether_a_forbidden_name_is_a_module_loads_nothing(reality_tripwire):
    """The AST check asks find_spec whether `sibyl.learning` is a module; that is not a load."""
    assert importlib.util.find_spec("sibyl.learning") is not None
    assert reality_tripwire.tripped == []


def test_a_load_through_the_wires_own_spec_raises_and_is_recorded_even_when_swallowed(
    reality_tripwire,
):
    """Round 5: find_spec consults the finders, so it hands back the wire's spec, and calling
    that loader's exec_module directly never runs create_module. It raises, and the raise
    can be swallowed; the record is what fails the test, so exec_module records too."""
    spec = importlib.util.find_spec("sibyl.learning")
    assert spec is not None and isinstance(spec.loader, Tripwire)
    with pytest.raises(RealityTripwire):
        spec.loader.exec_module(types.ModuleType("sibyl.learning"))
    assert reality_tripwire.tripped == ["sibyl.learning"]
    try:
        spec.loader.exec_module(types.ModuleType("sibyl.learning"))
    except BaseException:
        pass
    assert reality_tripwire.tripped == ["sibyl.learning", "sibyl.learning"]
    reality_tripwire.tripped.clear()


def test_running_a_forbidden_module_with_runpy_raises_and_is_recorded(reality_tripwire):
    """runpy asks the finders too, then the loader for its code: that refuses and records,
    rather than failing on a missing get_code (an AttributeError, an ordinary Exception a
    caller's `except Exception` would swallow unrecorded)."""
    with pytest.raises(RealityTripwire):
        try:
            runpy.run_module("sibyl.learning")
        except Exception:
            pass
    assert reality_tripwire.tripped == ["sibyl.learning"]
    reality_tripwire.tripped.clear()


def test_a_swallowed_trip_still_fails_at_teardown():
    wire = Tripwire()
    wire.tripped.append("sibyl.learning")
    with pytest.raises(AssertionError, match="the runtime tripwire fired"):
        assert_untripped(wire)
    assert_untripped(Tripwire())  # and a clean record passes


def _fresh_import(monkeypatch: pytest.MonkeyPatch, module: str) -> types.ModuleType:
    """Import `module` again, executing it, not returning the cached object; undoing
    `monkeypatch` restores both sys.modules and the parent package's attribute, so no
    later test sees two module objects."""
    parent_name, _, leaf = module.rpartition(".")
    parent = importlib.import_module(parent_name)
    monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.delattr(parent, leaf, raising=False)
    return importlib.import_module(module)


@pytest.mark.parametrize("module", [_module_name(p) for p in REALITY_MODULES])
def test_control_the_package_itself_loads_under_the_tripwire(monkeypatch, reality_tripwire, module):
    """MUST SURVIVE. The package and every module in it (ENUMERATED, as the AST check's
    are) loaded FRESH under the tripwire: one another directory imported first, unarmed,
    is re-executed armed, and nothing it imports reaches the settle path."""
    _fresh_import(monkeypatch, module)
    assert reality_tripwire.tripped == []


def test_the_fresh_import_executes_the_module_and_leaves_one_object():
    module = "sibyl.reality.determination_store"
    cached = importlib.import_module(module)
    parent = sys.modules["sibyl.reality"]
    with pytest.MonkeyPatch.context() as mp:
        fresh = _fresh_import(mp, module)
        assert fresh is not cached, "returned the cached object: nothing was executed"
        assert sys.modules[module] is fresh and parent.determination_store is fresh
    assert sys.modules[module] is cached and parent.determination_store is cached


def test_the_fixtures_arm_tolerates_its_finder_already_removed(monkeypatch):
    """Code under test may remove the finder (a named residual): leaving the arm must not
    then raise ValueError over the test's own outcome."""
    with tripwire(monkeypatch) as wire:
        sys.meta_path.remove(wire)
    assert wire not in sys.meta_path


@pytest.mark.reality_tripwire_exempt(
    "it loads sibyl.learning to check the collection arm restores it after its finder went"
)
def test_the_collection_arm_restores_what_it_hid_when_its_finder_was_removed():
    """The collection arm's exit, like the fixture's, tolerates a finder already removed,
    and still puts back what it hid."""
    import sibyl
    import sibyl.learning

    from .conftest import _armed_by_hand

    before, attr = sys.modules["sibyl.learning"], sibyl.learning
    raised = None
    try:
        with _armed_by_hand() as wire:
            sys.meta_path.remove(wire)
    except ValueError as exc:
        raised = exc
    assert raised is None, raised
    assert sys.modules["sibyl.learning"] is before and sibyl.learning is attr


def test_the_fixture_fails_a_test_that_swallowed_a_trip(tmp_path):
    """The WIRING, end to end, in a separate pytest run: this directory's conftest, and a
    test that swallows the RealityTripwire with `except BaseException`. The test body passes;
    the autouse fixture's teardown must still fail it."""
    import shutil
    import subprocess

    here = Path(__file__).resolve().parent
    run = tmp_path / "planted"
    run.mkdir()
    shutil.copy(here / "conftest.py", run / "conftest.py")
    (run / "test_swallows.py").write_text(
        "def test_swallows_the_trip():\n"
        "    try:\n"
        "        import sibyl.learning  # noqa: F401\n"
        "    except BaseException:\n"
        "        pass\n"
    )
    src = here.parents[2] / "src"
    p = subprocess.run(
        [sys.executable, "-m", "pytest", str(run), "-q", "-p", "no:cacheprovider",
         "-o", "addopts=", "--rootdir", str(run)],
        cwd=run, capture_output=True, text=True, timeout=120,
        env={**__import__("os").environ, "PYTHONPATH": str(src)},
    )  # fmt: skip
    out = p.stdout + p.stderr
    assert p.returncode == 1, out
    assert "1 passed, 1 error" in out, out
    assert "the runtime tripwire fired: ['sibyl.learning']" in out, out


def _planted_run(tmp_path: Path, files: dict[str, str]) -> tuple[int, str]:
    """A separate pytest run on a copy of this directory's conftest plus `files`."""
    import os
    import shutil
    import subprocess

    here = Path(__file__).resolve().parent
    run = tmp_path / "planted"
    run.mkdir()
    shutil.copy(here / "conftest.py", run / "conftest.py")
    for name, text in files.items():
        (run / name).write_text(text)
    src = here.parents[2] / "src"
    p = subprocess.run(
        [sys.executable, "-m", "pytest", str(run), "-q", "-p", "no:cacheprovider",
         "-o", "addopts=", "--rootdir", str(run)],
        cwd=run, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(src)},
    )  # fmt: skip
    return p.returncode, p.stdout + p.stderr


def test_a_top_level_import_fails_the_modules_collection(tmp_path):
    """Round 4: a test module's top-level import runs at COLLECTION, before any fixture
    arms. The collection arm refuses it, and the module errors instead of running."""
    rc, out = _planted_run(
        tmp_path,
        {"test_top.py": "import sibyl.research  # noqa: F401\n\n\ndef test_x():\n    pass\n"},
    )
    assert rc != 0, out
    assert "RealityTripwire" in out and "sibyl.research loaded" in out, out
    assert "1 error" in out and "passed" not in out, out


def test_a_top_level_import_swallowed_at_collection_still_fails_it(tmp_path):
    rc, out = _planted_run(
        tmp_path,
        {
            "test_top.py": (
                "try:\n    import sibyl.learning  # noqa: F401\nexcept BaseException:\n"
                "    pass\n\n\ndef test_x():\n    pass\n"
            )
        },
    )
    assert rc != 0, out
    assert "tripwire fired while collecting test_top.py: ['sibyl.learning']" in out, out


def test_control_a_clean_module_collects_and_runs(tmp_path):
    """MUST SURVIVE: the collection arm refuses only the settle path."""
    rc, out = _planted_run(
        tmp_path,
        {"test_ok.py": "import sibyl.reality  # noqa: F401\n\n\ndef test_x():\n    pass\n"},
    )
    assert rc == 0 and "1 passed" in out, out


@pytest.mark.reality_tripwire_exempt(
    "it loads sibyl.learning to check the collection arm restores it"
)
def test_the_collection_arm_restores_exactly_what_it_hid():
    """Collection runs once per process, and the rest of the suite imports sibyl.learning
    freely: the hand-rolled arm must put back the same module objects and package
    attributes it removed, or later tests get fresh duplicates."""
    import sibyl
    import sibyl.learning

    from .conftest import _armed_by_hand

    before, attr = sys.modules["sibyl.learning"], sibyl.learning
    with _armed_by_hand() as wire:
        assert "sibyl.learning" not in sys.modules and not hasattr(sibyl, "learning")
        assert wire in sys.meta_path
    assert sys.modules["sibyl.learning"] is before and sibyl.learning is attr
    assert wire not in sys.meta_path
