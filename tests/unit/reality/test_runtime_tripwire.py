"""The runtime tripwire (conftest.py): what it catches, and that sibyl.reality runs under it.

The AST check bounds accidental coupling by the constructs it names; the tripwire covers
every path a reality test exercises, named or not. Each test here arms it (the autouse
fixture, or the context manager directly) and says what it must record.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

from .conftest import RealityTripwire, Tripwire, assert_untripped, tripwire
from .test_independence import _independence_violations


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


def test_a_swallowed_trip_still_fails_at_teardown():
    wire = Tripwire()
    wire.tripped.append("sibyl.learning")
    with pytest.raises(AssertionError, match="the runtime tripwire fired"):
        assert_untripped(wire)
    assert_untripped(Tripwire())  # and a clean record passes


@pytest.mark.parametrize(
    "module", ["sibyl.reality.determination_store", "sibyl.reality.kalshi_determination"]
)
def test_control_the_package_itself_loads_under_the_tripwire(monkeypatch, reality_tripwire, module):
    """MUST SURVIVE. Each reality module loaded FRESH (not from the cache) under the
    tripwire: nothing it imports reaches the settle path."""
    monkeypatch.delitem(sys.modules, module, raising=False)
    importlib.import_module(module)
    assert reality_tripwire.tripped == []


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
