"""The decode path shares no code with the settle path (ADR-031 §1.0).

ADR-031's independence requirement is about the DERIVATION PATH, not the file:

    "a separate file that imports the same ticker parser, reuses its geometry, or
     re-derives the outcome from our own recorded fields satisfies 'different
     module' and fails this requirement completely."

So this asserts the property mechanically rather than by inspection: import the
determination modules into a FRESH interpreter and require that nothing which
decides a weather settlement came along for the ride. It is deliberately a
subprocess and not an ``import`` in this process — pytest has already imported half
the repository by the time a test runs, so an in-process ``sys.modules`` assertion
would pass no matter what the module imported.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

#: Every module that stands between a Kalshi weather contract and the outcome we
#: score it with. If one of these is reachable from the decode path, the two
#: columns are outputs of the same code and will agree forever.
FORBIDDEN_PREFIXES = (
    "sibyl.domains.weather",  # the ticker parser, the geometry, the city→station map
    "sibyl.domains.crypto",  # incl. data.kalshi_public_results, the crypto settle resolver
    "sibyl.exchanges",  # the Kalshi client and schemas.parse_contract
    "sibyl.markets",  # our Contract model
    "sibyl.learning",  # AlphaEventLedger and the settlement bus / reconciler
    "sibyl.execution",  # LiveTrader's settle sweeps
    "sibyl.cli",  # factory._make_weather_settler
    "sibyl.monitoring",  # the scoreboards computed from our own outcome
    "sibyl.trading",
    "sibyl.risk",
)

_PROBE = """
import json, sys
import {module}
print(json.dumps(sorted(m for m in sys.modules if m.startswith("sibyl."))))
"""


def _imported_closure(module: str) -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE.format(module=module)],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _offenders(modules: list[str]) -> list[str]:
    return sorted(m for m in modules if m.startswith(FORBIDDEN_PREFIXES))


class TestDerivationPathIndependence:
    def test_the_fetcher_imports_nothing_that_decides_a_settlement(self):
        offenders = _offenders(_imported_closure("sibyl.reality.kalshi_determination"))
        assert offenders == [], (
            "the decode path reached the settle path: "
            f"{offenders}. ADR-031 §1.0: the stored value must be the venue's own "
            "field, and anything richer needs a second implementation that does "
            "not import the first."
        )

    def test_the_store_imports_nothing_that_decides_a_settlement(self):
        offenders = _offenders(_imported_closure("sibyl.reality.determination_store"))
        assert offenders == [], f"the writer reached the settle path: {offenders}"

    def test_the_probe_can_actually_fail(self):
        # A guard that cannot go red is not a guard. Importing the real weather
        # parser must trip the same predicate the two tests above rely on.
        offenders = _offenders(_imported_closure("sibyl.domains.weather.parser"))
        assert "sibyl.domains.weather.parser" in offenders


#: Callables that import by NAME rather than by statement. An AST walk that only
#: looks at `ast.Import`/`ast.ImportFrom` is blind to
#: `import_module("sibyl.domains.weather.parser")` inside a function — the module's
#: import closure stays clean and the settle path is reached at call time. A panel
#: round constructed exactly this and the suite stayed green.
_DYNAMIC_IMPORTERS = {"import_module", "__import__", "find_spec", "load_module"}


def _every_import(path: Path) -> set[str]:
    """Every module this file names as an import, at ANY nesting level.

    Covers three shapes: `import x`, `from x import y`, and a call to a dynamic
    importer with a constant string argument.
    """
    import ast

    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            called = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else None
            )
            if called in _DYNAMIC_IMPORTERS:
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        names.add(arg.value)
                    else:
                        # A non-constant argument cannot be resolved statically, so
                        # the guard refuses it outright rather than passing blind.
                        names.add("<dynamic import with a non-constant module name>")
    return names


class TestNoLazyImportDodge:
    """The import-closure test above is the real one; this closes its one hole.

    ``def f(): from sibyl.domains.weather.parser import ...`` leaves the module's
    import closure clean and reaches the settle path at call time. An AST walk sees
    a function-level import exactly as it sees a top-level one. Docstrings are not
    imports, so this can name the forbidden modules in prose without tripping.
    """

    def test_no_settle_path_import_at_any_nesting_level(self):
        for name in ("kalshi_determination.py", "determination_store.py"):
            imported = _every_import(REPO / "src" / "sibyl" / "reality" / name)
            offenders = sorted(m for m in imported if m.startswith(FORBIDDEN_PREFIXES))
            assert offenders == [], f"{name} imports {offenders}"
            # A dynamic import whose target cannot be read statically is refused
            # outright: "we cannot tell what this imports" is not a pass.
            assert not any("non-constant" in m for m in imported), (
                f"{name} imports by a computed module name, which no static guard can resolve"
            )

    def test_the_only_sibyl_imports_are_storage_and_this_package(self):
        # `sibyl.db` is the storage layer — the place the row lands, not a value
        # on its way in. `sibyl.reality.*` is this package. Nothing else.
        for name in ("kalshi_determination.py", "determination_store.py"):
            imported = _every_import(REPO / "src" / "sibyl" / "reality" / name)
            sibyl_imports = {m for m in imported if m.split(".")[0] == "sibyl"}
            unexpected = {
                m
                for m in sibyl_imports
                if not (m == "sibyl.db" or m.startswith(("sibyl.db.", "sibyl.reality")))
            }
            assert unexpected == set(), f"{name} imports {sorted(unexpected)}"

    def test_a_dynamic_import_of_the_settle_path_is_caught(self, tmp_path):
        # The dodge the statement-only walk misses. Written to a temp file so the
        # guard is tested on the shape, not on the real module.
        probe = tmp_path / "probe.py"
        probe.write_text(
            "from importlib import import_module\n\n"
            "def f():\n"
            "    return import_module('sibyl.domains.weather.parser')\n"
        )
        imported = _every_import(probe)
        assert "sibyl.domains.weather.parser" in imported
        assert sorted(m for m in imported if m.startswith(FORBIDDEN_PREFIXES)) != []

    def test_an_unresolvable_dynamic_import_is_refused_rather_than_passed(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "from importlib import import_module\n\ndef f(name):\n    return import_module(name)\n"
        )
        imported = _every_import(probe)
        assert any("non-constant" in m for m in imported)
