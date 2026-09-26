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

import pytest

REPO = Path(__file__).resolve().parents[3]

#: The package under guard. Its modules are ENUMERATED, never listed: a file added
#: to ``sibyl.reality`` is on the decode path the day it lands, and a hard-coded list
#: checks only the files that existed when someone wrote it.
REALITY = REPO / "src" / "sibyl" / "reality"


def _package_modules(root: Path) -> list[Path]:
    """Every ``.py`` file under ``root``, subpackages included, in a stable order."""
    return sorted(root.rglob("*.py"))


def _module_name(path: Path) -> str:
    """``src/sibyl/reality/x.py`` → ``sibyl.reality.x``; an ``__init__.py`` is its package."""
    parts = path.relative_to(REPO / "src").with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


REALITY_MODULES = _package_modules(REALITY)
_IDS = [str(p.relative_to(REALITY)) for p in REALITY_MODULES]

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
    @pytest.mark.parametrize("path", REALITY_MODULES, ids=_IDS)
    def test_no_module_in_the_package_imports_anything_that_decides_a_settlement(self, path):
        offenders = _offenders(_imported_closure(_module_name(path)))
        assert offenders == [], (
            f"{_module_name(path)} reached the settle path: "
            f"{offenders}. ADR-031 §1.0: the stored value must be the venue's own "
            "field, and anything richer needs a second implementation that does "
            "not import the first."
        )

    def test_the_enumeration_finds_the_modules_the_package_is_known_to_hold(self):
        # An empty parameter set SKIPS rather than fails, so a glob that found
        # nothing would turn every parametrized check in this file into a green
        # no-op. Pin it to the modules the package already holds.
        assert {"__init__.py", "kalshi_determination.py", "determination_store.py"} <= {
            p.name for p in REALITY_MODULES
        }

    def test_the_probe_imports_each_module_by_its_real_name(self):
        # A wrong name does not even fail loudly: ``src.sibyl.reality.x`` imports
        # cleanly from the repo root, where the probe runs. Under it, a relative
        # import resolves outside ``sibyl.`` and the prefix check cannot see it.
        assert _module_name(REALITY / "__init__.py") == "sibyl.reality"
        assert (
            _module_name(REALITY / "kalshi_determination.py")
            == "sibyl.reality.kalshi_determination"
        )
        assert _module_name(REALITY / "sub" / "newcomer.py") == "sibyl.reality.sub.newcomer"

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

#: What a relative import resolves to when it cannot be resolved: no package to
#: resolve it against, or more dots than the package has levels. Refused like a
#: computed module name.
_UNRESOLVED_RELATIVE = "<relative import that cannot be resolved against its package>"


def _package_of(path: Path) -> str | None:
    """The package ``path``'s relative imports resolve against; None outside ``src/``."""
    try:
        name = _module_name(path)
    except ValueError:
        return None
    return name if path.name == "__init__.py" else name.rpartition(".")[0]


def _every_import(path: Path, package: str | None = None) -> set[str]:
    """Every module this file names as an import, at ANY nesting level.

    Covers three shapes: `import x`, `from x import y`, and a call to a dynamic
    importer with a constant string argument. A RELATIVE `from` is resolved against
    ``package`` (default: the file's own) the way the interpreter resolves it, so
    `from ..learning import x` in ``sibyl.reality`` is ``sibyl.learning``, not a
    top-level ``learning`` that no ``sibyl.`` prefix matches.
    """
    import ast
    import importlib.util

    package = package if package is not None else _package_of(path)
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module
            if node.level:
                relative = "." * node.level + (module or "")
                try:
                    module = importlib.util.resolve_name(relative, package)
                except ImportError:
                    names.add(_UNRESOLVED_RELATIVE)
                    continue
            # A `from` binds only the names it imports. Its base runs but is not
            # bound, and a bare top-level base (`sibyl` in `from sibyl import db`, or
            # `from .. import db` here) matches no forbidden prefix: what that
            # package's __init__ imports is the closure test's to check. `import
            # sibyl` BINDS the package and still records it.
            if "." in module:
                names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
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


def _settle_path_imports(path: Path, package: str | None = None) -> list[str]:
    """What ``path`` imports, at any nesting level, that sits on the settle path."""
    return sorted(m for m in _every_import(path, package) if m.startswith(FORBIDDEN_PREFIXES))


def _unreadable_imports(path: Path, package: str | None = None) -> list[str]:
    """The imports of ``path`` no static guard can resolve: each is a ``<…>`` marker."""
    return sorted(m for m in _every_import(path, package) if m.startswith("<"))


#: Builtins that import, or run code that imports, past any static reading.
_REFUSED_BUILTINS = {"__import__", "exec", "eval", "compile"}


def _dynamic_import_constructs(path: Path) -> list[str]:
    """Each construct in ``path`` that can import past a static reading.

    sibyl.reality has no use for any of them, so they are refused OUTRIGHT, whatever
    their argument (a panel round built each one past the name-based check in
    `_every_import`): any import of ``importlib`` (so an aliased or relative
    ``import_module`` never arises); the builtins ``__import__``, ``exec``, ``eval`` and
    ``compile`` named anywhere (called, aliased or passed on); and ``__import__``
    reached as an attribute (``builtins.__import__``) or by name in a string
    (``getattr(…, "__import__")``). ``re.compile`` is an attribute, not the builtin.
    """
    import ast

    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(
                f"import {a.name}" for a in node.names if a.name.split(".")[0] == "importlib"
            )
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "importlib":
            found.add(f"from {node.module} import")
        elif isinstance(node, ast.Name) and node.id in _REFUSED_BUILTINS:
            found.add(f"the builtin {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr == "__import__":
            found.add("__import__ as an attribute")
        elif isinstance(node, ast.Constant) and node.value == "__import__":
            found.add("__import__ named in a string")
    return sorted(found)


def _unexpected_sibyl_imports(path: Path, package: str | None = None) -> list[str]:
    """``path``'s ``sibyl`` imports beyond storage (``sibyl.db``) and this package.

    ``sibyl.db`` is the storage layer: the place the row lands, not a value on its
    way in. ``sibyl.reality.*`` is this package. Nothing else.
    """
    return sorted(
        m
        for m in _every_import(path, package)
        if m.split(".")[0] == "sibyl"
        and not (m == "sibyl.db" or m.startswith(("sibyl.db.", "sibyl.reality")))
    )


class TestNoLazyImportDodge:
    """The import-closure test above is the real one; this closes its one hole.

    ``def f(): from sibyl.domains.weather.parser import ...`` leaves the module's
    import closure clean and reaches the settle path at call time. An AST walk sees
    a function-level import exactly as it sees a top-level one, and it reads a
    relative import as the absolute name it resolves to. Docstrings are not
    imports, so this can name the forbidden modules in prose without tripping.
    """

    @pytest.mark.parametrize("path", REALITY_MODULES, ids=_IDS)
    def test_no_settle_path_import_at_any_nesting_level(self, path):
        offenders = _settle_path_imports(path)
        assert offenders == [], f"{path.name} imports {offenders}"
        # An import whose target cannot be read statically is refused outright (a
        # computed module name, or a relative import that does not resolve): "we
        # cannot tell what this imports" is not a pass.
        unreadable = _unreadable_imports(path)
        assert unreadable == [], f"{path.name}: {unreadable}, which no static guard can resolve"

    @pytest.mark.parametrize("path", REALITY_MODULES, ids=_IDS)
    def test_the_only_sibyl_imports_are_storage_and_this_package(self, path):
        unexpected = _unexpected_sibyl_imports(path)
        assert unexpected == [], f"{path.name} imports {unexpected}"

    def test_a_module_added_to_the_package_is_checked_without_editing_a_list(self, tmp_path):
        # The hole the enumeration closes: a NEW file (in a subpackage, too) that
        # imports the settle path. A list of the two original modules never read it.
        pkg = tmp_path / "reality"
        (pkg / "sub").mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "sub" / "__init__.py").write_text("")
        newcomer = pkg / "sub" / "newcomer.py"
        newcomer.write_text("import sibyl.learning\n")
        assert newcomer in _package_modules(pkg)
        assert _settle_path_imports(newcomer) == ["sibyl.learning"]
        assert _unexpected_sibyl_imports(newcomer) == ["sibyl.learning"]

    def test_a_clean_new_module_is_enumerated_and_passes(self, tmp_path):
        # The control: the new file is found, and it is not flagged merely for being
        # new. Storage and this package are the allowed imports.
        pkg = tmp_path / "reality"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        newcomer = pkg / "newcomer.py"
        newcomer.write_text(
            "from sibyl.db import SibylDatabase\nfrom sibyl.reality import kalshi_determination\n"
        )
        assert newcomer in _package_modules(pkg)
        assert _settle_path_imports(newcomer) == []
        assert _unexpected_sibyl_imports(newcomer) == []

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
        assert _unreadable_imports(probe) == ["<dynamic import with a non-constant module name>"]

    @pytest.mark.parametrize("nested", [False, True], ids=["top", "in-function"])
    @pytest.mark.parametrize(
        "relative, absolute",
        [
            ("from ..learning import ledger", "from sibyl.learning import ledger"),
            ("from .. import learning", "from sibyl import learning"),
            (
                "from .kalshi_determination import x",
                "from sibyl.reality.kalshi_determination import x",
            ),
            ("from . import determination_store", "from sibyl.reality import determination_store"),
        ],
        ids=["level2-module", "level2-no-module", "level1-module", "level1-no-module"],
    )
    def test_a_relative_import_is_read_as_its_absolute_spelling(
        self, tmp_path, relative, absolute, nested
    ):
        # The property the prefix checks need: what they conclude about the absolute
        # spelling, they conclude about the relative one. Resolved in the package
        # these modules live in, by the interpreter's own rule.
        def read(line: str, name: str) -> set[str]:
            probe = tmp_path / name
            probe.write_text(f"def f():\n    {line}\n" if nested else f"{line}\n")
            return _every_import(probe, "sibyl.reality")

        assert read(relative, "relative.py") == read(absolute, "absolute.py")

    @pytest.mark.parametrize(
        "line",
        ["from ..learning import alpha_event_ledger", "from .. import learning"],
        ids=["dotdot-module", "dotdot-no-module"],
    )
    def test_a_relative_import_of_the_settle_path_is_caught(self, tmp_path, line):
        # The dodge before the resolver: the first shape read as a top-level
        # `learning` and the second as nothing at all (the `from` names no module),
        # so no `sibyl.` prefix matched, and inside a function the import closure
        # never ran it either.
        probe = tmp_path / "probe.py"
        probe.write_text(f"def f():\n    {line}\n")
        assert "sibyl.learning" in _settle_path_imports(probe, "sibyl.reality")
        assert "sibyl.learning" in _unexpected_sibyl_imports(probe, "sibyl.reality")

    def test_control_a_relative_import_inside_the_package_is_allowed(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("from . import determination_store\nfrom .kalshi_determination import x\n")
        assert _settle_path_imports(probe, "sibyl.reality") == []
        assert _unexpected_sibyl_imports(probe, "sibyl.reality") == []

    @pytest.mark.parametrize(
        "line, package",
        [("from ... import anything", "sibyl.reality"), ("from . import anything", None)],
        ids=["above-the-top-level-package", "no-package"],
    )
    def test_a_relative_import_that_cannot_be_resolved_is_refused(self, tmp_path, line, package):
        probe = tmp_path / "probe.py"
        probe.write_text(f"{line}\n")
        assert _every_import(probe, package) == {_UNRESOLVED_RELATIVE}
        assert _unreadable_imports(probe, package) == [_UNRESOLVED_RELATIVE]

    def test_by_default_a_file_resolves_against_its_own_package(self, tmp_path, monkeypatch):
        # The real checks pass no package, so the file's own is looked up. Without
        # that lookup every relative import in a real module would read as
        # unresolvable, and the resolver above would guard nothing.
        probe = tmp_path / "probe.py"
        probe.write_text("def f():\n    from ..learning import alpha_event_ledger\n")
        monkeypatch.setattr(sys.modules[__name__], "_package_of", lambda path: "sibyl.reality")
        assert "sibyl.learning" in _settle_path_imports(probe)

    def test_a_module_s_relative_imports_resolve_against_its_own_package(self, tmp_path):
        # A module resolves against its PARENT package, a package's __init__ against
        # itself. One level off and `from ..learning` reads as sibyl.reality.learning,
        # which no forbidden prefix matches.
        assert _package_of(REALITY / "kalshi_determination.py") == "sibyl.reality"
        assert _package_of(REALITY / "__init__.py") == "sibyl.reality"
        assert _package_of(REALITY / "sub" / "newcomer.py") == "sibyl.reality.sub"
        assert _package_of(tmp_path / "probe.py") is None

    def test_control_the_storage_layer_reached_through_its_package_is_allowed(self, tmp_path):
        # `from .. import db` (and `from sibyl import db`) reach sibyl.db, the
        # permitted storage layer, through the bare package, which they do not bind.
        probe = tmp_path / "probe.py"
        probe.write_text("from .. import db\nfrom sibyl import db as storage\n")
        assert _unexpected_sibyl_imports(probe, "sibyl.reality") == []
        assert _settle_path_imports(probe, "sibyl.reality") == []

    def test_the_package_bound_by_import_sibyl_is_still_refused(self, tmp_path):
        # `import sibyl` BINDS the package, so sibyl.learning is one attribute chain
        # away in any process that has already loaded it.
        probe = tmp_path / "probe.py"
        probe.write_text("def f():\n    import sibyl\n    return sibyl.learning\n")
        assert _unexpected_sibyl_imports(probe, "sibyl.reality") == ["sibyl"]


class TestNoDynamicImportAtAll:
    """Imports no static reading can follow are refused outright in sibyl.reality.

    The name-based check in `_every_import` reads `import_module("x")` with a constant
    name. It cannot follow an aliased importer, a relative name handed to one,
    `__import__` through an alias or an attribute, or an import written as a string
    for exec/eval/compile. sibyl.reality has no use for any of them, so the rule is
    their absence, not a reading of them.
    """

    @pytest.mark.parametrize("path", REALITY_MODULES, ids=_IDS)
    def test_no_module_in_the_package_imports_past_a_static_reading(self, path):
        constructs = _dynamic_import_constructs(path)
        assert constructs == [], f"{path.name}: {constructs}; sibyl.reality has no use for them"

    @pytest.mark.parametrize(
        "body, construct",
        [
            (["from importlib import import_module as im", "im('sibyl.learning')"],
             "from importlib import"),
            (["import importlib", "importlib.import_module('..learning', package=__package__)"],
             "import importlib"),
            (["import importlib.util", "importlib.util.find_spec('sibyl.learning')"],
             "import importlib.util"),
            (["imp = __import__", "imp('sibyl.learning')"], "the builtin __import__"),
            (["import builtins", "builtins.__import__('sibyl.learning')"], "__import__ as an attribute"),
            (["getattr(__builtins__, '__import__')('sibyl.learning')"], "__import__ named in a string"),
            (["exec('import sibyl.learning')"], "the builtin exec"),
            (["eval(\"__import__('sibyl.learning')\")"], "the builtin eval"),
            (["compile('import sibyl.learning', '<s>', 'exec')"], "the builtin compile"),
        ],
        ids=["aliased-importer", "relative-name", "importlib-util", "aliased-__import__",
             "builtins-attribute", "getattr-string", "exec", "eval", "compile"],
    )  # fmt: skip
    @pytest.mark.parametrize("nested", [True, False], ids=["in-function", "top"])
    def test_each_dynamic_import_shape_is_refused(self, tmp_path, body, construct, nested):
        probe = tmp_path / "probe.py"
        lines = [f"    {line}" for line in body] if nested else body
        probe.write_text(("def f():\n" if nested else "") + "\n".join(lines) + "\n")
        assert construct in _dynamic_import_constructs(probe)

    def test_control_ordinary_code_is_not_a_dynamic_import(self, tmp_path):
        # `re.compile` is an attribute, not the builtin; getattr of any other name is
        # ordinary (kalshi_determination.py reads `getattr(resp, "status_code", None)`).
        probe = tmp_path / "probe.py"
        probe.write_text(
            "import re\nPAT = re.compile('x')\n\n"
            "def f(resp):\n    return getattr(resp, 'status_code', None)\n"
        )
        assert _dynamic_import_constructs(probe) == []
