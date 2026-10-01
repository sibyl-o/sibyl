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
import types
from pathlib import Path
from typing import Any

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


#: Every module sibyl.reality may import, each with its reason. The rule is ABSENCE: a module
#: not listed fails, whatever it is (builtins, sys, importlib, pkgutil, runpy, pydoc,
#: logging.config, pickle, marshal, types, ctypes, os …), so a new dependency is a reviewed
#: decision, not a gap a denylist missed. Names are exact: `logging` does not admit
#: `logging.config`. Measured from the package on 2026-09-26, and nothing else:
#: `test_the_allowlist_holds_exactly_what_the_package_imports` keeps it that way.
ALLOWED_MODULES: dict[str, str] = {
    "__future__": "compiler directives (annotations)",
    "collections.abc": "Iterable / Iterator type hints",
    "dataclasses": "the value types",
    "datetime": "timestamps",
    "decimal": "the venue's settlement value parsed to exact cents, never a float (#2393)",
    "httpx": "the venue's HTTP API: the decode path's one network client",
    "logging": "module loggers",
    "time": "request pacing",
    "typing": "type hints (Any, Protocol); its string EVALUATORS are refused below",
    "uuid": "row ids",
}

#: sibyl packages the reality package may use, by prefix: the storage layer (where a row
#: lands, not a value on its way in) and this package.
ALLOWED_SIBYL = ("sibyl.db", "sibyl.reality")

#: Builtins that run code, or reach namespaces, with no import statement. Refused as a name
#: anywhere (read, written, called or passed on) and imported by name.
_BANNED_BUILTINS = frozenset({"exec", "eval", "compile", "globals", "vars", "locals"})

#: typing's evaluators run a STRING annotation through eval, in the module's globals,
#: builtins included: `def f(x: "__import__('m')")` and `typing.get_type_hints(f)` imports m
#: (measured, python 3.13). Under `from __future__ import annotations` every annotation is
#: such a string, and no AST rule sees inside a string. (evaluate_forward_ref is 3.14's.)
_TYPING_EVALUATORS = frozenset(
    {"get_type_hints", "ForwardRef", "evaluate_forward_ref", "_eval_type"}
)

#: Frame introspection reaches builtins and globals with no getattr, no dunder NAME and no
#: import (round-3 adjudication F6: `_g().gi_frame.f_builtins['__imp' + 'ort__']`,
#: `logging.currentframe().f_builtins[…]`).
_FRAME_INTROSPECTION = frozenset(
    {"gi_frame", "cr_frame", "ag_frame", "f_builtins", "f_globals", "f_locals", "f_back",
     "tb_frame", "currentframe", "_getframe"}
)  # fmt: skip

#: dataclasses EXECs source with field NAMES spliced in (F4). make_dataclass names them from
#: data; today it validates identifiers, so it is refused as the route, not as a known hole.
_CLASS_BUILDERS = frozenset({"make_dataclass"})

_BANNED = _BANNED_BUILTINS | _TYPING_EVALUATORS | _FRAME_INTROSPECTION | _CLASS_BUILDERS

#: As ATTRIBUTES, all but `compile`: `re.compile` must stay writable, and a code object is
#: inert without exec, eval or types.FunctionType (exec and eval are refused both ways,
#: `types` is not allowed, `__code__` is a refused dunder). `getattr(x, 'compile')` stays
#: refused (the constant rule below).
_BANNED_ATTRS = _BANNED - {"compile"}

#: The one dunder the package uses today, as a name (`logging.getLogger(__name__)`) and as an
#: attribute (`type(exc).__name__`). Every other dunder, as a name, an attribute or a string
#: (`__builtins__`, `__import__`, `__spec__`, `__loader__`, `__package__`, `__annotations__`,
#: `__globals__`, `__dict__`, `__class__`, `__subclasses__`, `__code__` …), walks from
#: ordinary code to namespaces, loaders and builtins that no import statement names.
#: `__annotations__` included: dataclasses splices a field name into the source it EXECs,
#: and a class-body `__annotations__ = {…}` (or `type(…, {"__annotations__": …})`) sets the
#: names. Adding a dunder here is a review, like adding a module. The STRING form matches a
#: constant whose whole value is a dunder ("__init__" as a dict key or a log field), not a
#: longer string that mentions one; a future string that trips it is that review too, not a
#: reason to weaken the rule.
_ALLOWED_DUNDERS = frozenset({"__name__"})

#: Builtins allowed only as the direct callee of a call: aliased (`g = getattr`) or handed on
#: (`sorted(xs, key=getattr)`), every rule about their arguments is blind (F1). `type` too:
#: with one argument it reads a class; with three it BUILDS one from a namespace (F4).
_CALL_ONLY_BUILTINS = frozenset({"getattr", "setattr", "hasattr", "delattr", "type"})
_ATTRIBUTE_BUILTINS = _CALL_ONLY_BUILTINS - {"type"}


def _module_allowed(name: str) -> bool:
    return name in ALLOWED_MODULES or any(
        name == p or name.startswith(f"{p}.") for p in ALLOWED_SIBYL
    )


def _is_allowed_parent(name: str) -> bool:
    """A package some allowed entry sits under: `collections` for `collections.abc`, `sibyl`
    for `sibyl.db`. `import collections.abc` binds `collections`, so its namespace must be
    resolvable too, or no step under it is ever examined (F3: `collections._sys`)."""
    return any(p.startswith(f"{name}.") for p in (*ALLOWED_MODULES, *ALLOWED_SIBYL))


def _asking_is_safe(parent: str) -> bool:
    """Whether asking about a child of `parent` is safe: find_spec("a.b") IMPORTS `a`, so the
    check only ever asks about a child of an allowed module or of an allowed module's parent
    package (`collections`, and `sibyl`, whose __init__ imports only the standard library)."""
    return _module_allowed(parent) or _is_allowed_parent(parent)


def _is_module(name: str) -> bool:
    """Whether `name` is an importable module, asked only when that imports nothing the
    allowlist refuses; otherwise False, and the caller judges the parent it did not import."""
    import importlib.util

    parent = name.rpartition(".")[0]
    if parent and not _asking_is_safe(parent):
        return False
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


_MISSING = object()


def _allowed_module_object(name: str) -> Any:
    """The module object for an allowed module or an allowed module's parent package,
    imported; None for anything else. Only what the allowlist admits (and the packages
    importing it imports anyway) is ever imported here, so walking a chain on real objects
    loads nothing it refuses."""
    import importlib

    if not (_module_allowed(name) or _is_allowed_parent(name)):
        return None
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def _from_import_target(base: str, name: str) -> str | None:
    """The module `from base import name` binds, or None when it binds no module. Resolved on
    base's module OBJECT first: an allowed module's namespace also holds modules it merely
    imported (`from dataclasses import sys` binds sys, F2), which no submodule lookup finds.
    Then as a submodule not loaded yet (`from collections import abc`)."""
    obj = _allowed_module_object(base)
    if obj is not None:
        value = getattr(obj, name, _MISSING)
        if isinstance(value, types.ModuleType):
            return value.__name__
        if value is not _MISSING:
            return None
    full = f"{base}.{name}"
    return full if _is_module(full) else None


def _is_type_call(func: Any) -> bool:
    import ast

    return isinstance(func, ast.Name) and func.id == "type"


def _builds_a_class(call: Any) -> bool:
    """`type(name, bases, ns)`, or `type(x)(name, bases, ns)` (the metaclass read by one call,
    then called with three): a class built from a namespace dict whose keys no rule sees (a
    computed "__annot" + "ations__", then dataclass(): F4). `type(x)` alone reads a class."""
    import ast

    if _is_type_call(call.func):
        return len(call.args) != 1 or bool(call.keywords)
    return isinstance(call.func, ast.Call) and _is_type_call(call.func.func) and len(call.args) == 3


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _refused_dunder(name: str) -> bool:
    return _is_dunder(name) and name not in _ALLOWED_DUNDERS


def _independence_violations(path: Path, package: str | None = None) -> list[str]:
    """Everything in ``path`` outside the allowlist, each as a description.

    - An import (any form, any nesting, a relative one resolved) of a module not in
      ALLOWED_MODULES / ALLOWED_SIBYL. `from P import m` imports the module P.m when m is
      one, else P. Importing a banned name (`from typing import get_type_hints as h`) too.
    - A banned builtin or typing evaluator, as a name or (bar `compile`) an attribute.
    - A dunder other than `__name__`, as a name, an attribute, or a string constant. (A
      `global __package__` needs no rule of its own: it does nothing without a later use of
      the name, and that use is a refused dunder name.)
    - getattr / setattr / hasattr / delattr whose attribute name is not a string constant,
      or names a banned builtin, a typing evaluator, or a dunder; and any of them, or
      `type`, used other than as the direct callee of a call (aliased, or handed on).
    - `type()` called to build a class (three arguments, or `type(x)(name, bases, ns)`), and
      make_dataclass: dataclasses execs source with field names spliced in.
    - frame introspection (gi_frame, f_builtins, currentframe, _getframe …), as a name, an
      attribute, an import or a getattr constant.
    - `from P import *`, anywhere.
    - A name an import bound to a MODULE, used other than as the root of an attribute chain
      (handed on, whatever receives it can reach any attribute); or such a chain stepping
      into a submodule not allowed (`import sibyl.db` binds `sibyl`, so `sibyl.learning` is
      one attribute away; `logging.config` is `logging`'s). Each step is resolved on the
      module OBJECT, so a module an allowed module merely imported counts too
      (`logging.sys`), and so does a from-import of one (`from dataclasses import sys`); an
      allowed entry's parent package resolves too (`collections._sys`).
    """
    import ast
    import importlib.util

    package = package if package is not None else _package_of(path)
    tree = ast.parse(path.read_text())
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found: set[str] = set()
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if not _module_allowed(a.name):
                    found.add(f"import {a.name}")
                top = a.name.split(".")[0]
                bound[a.asname or top] = a.name if a.asname else top
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                relative = "." * node.level + (node.module or "")
                try:
                    base = importlib.util.resolve_name(relative, package)
                except ImportError:
                    found.add(_UNRESOLVED_RELATIVE)
                    continue
            else:
                base = node.module or ""
            for a in node.names:
                if a.name == "*":
                    # Binds every public name, modules included, and names nothing a rule
                    # could follow (`from uuid import *` binds os and sys: uuid has no
                    # __all__, F5). Refused wherever it points.
                    found.add(f"from {base} import *")
                    continue
                target = _from_import_target(base, a.name)
                if not _module_allowed(target if target is not None else base):
                    found.add(f"from {base} import {a.name}")
                elif a.name in _BANNED or _refused_dunder(a.name):
                    found.add(f"from {base} import {a.name}")
                if target is not None:
                    bound[a.asname or a.name] = target
        elif isinstance(node, ast.Name):
            if node.id in _BANNED:
                found.add(f"the name {node.id}")
            elif _refused_dunder(node.id):
                found.add(f"the dunder name {node.id}")
            elif node.id in _CALL_ONLY_BUILTINS and not (
                isinstance(parents.get(node), ast.Call) and parents[node].func is node
            ):
                found.add(f"the builtin {node.id} used other than as a direct call")
        elif isinstance(node, ast.Attribute):
            if node.attr in _BANNED_ATTRS:
                found.add(f"the attribute .{node.attr}")
            elif _refused_dunder(node.attr):
                found.add(f"the dunder attribute .{node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _refused_dunder(node.value):
                found.add(f"the string {node.value!r} names a dunder")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _ATTRIBUTE_BUILTINS
        ):
            attr = node.args[1] if len(node.args) >= 2 else None
            computed = (
                node.keywords
                or any(isinstance(a, ast.Starred) for a in node.args)
                or not (isinstance(attr, ast.Constant) and isinstance(attr.value, str))
            )
            if computed:
                found.add(f"{node.func.id} with a computed attribute name")
            elif attr.value in _BANNED or _refused_dunder(attr.value):
                found.add(f"{node.func.id}(…, {attr.value!r})")
        elif isinstance(node, ast.Call) and _builds_a_class(node):
            found.add("type() called to build a class")
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)):
            continue
        if node.id not in bound:
            continue
        chain, cur = bound[node.id], node
        obj = _allowed_module_object(chain)
        while isinstance(parents.get(cur), ast.Attribute) and parents[cur].value is cur:
            cur = parents[cur]
            chain = f"{chain}.{cur.attr}"
            if obj is None:
                break  # the root's own import is refused already
            # Resolved on the module OBJECT: an allowed module's namespace also holds the
            # modules it merely imported (`logging.sys`, `logging.os`), which no submodule
            # lookup finds. A submodule not loaded yet (`logging.config`) is found by name.
            nxt = getattr(obj, cur.attr, _MISSING)
            if isinstance(nxt, types.ModuleType):
                target = nxt.__name__
            elif nxt is _MISSING and _is_module(chain):
                target = chain
            else:
                break  # not a module: the chain has left module namespaces
            if not _module_allowed(target):
                found.add(f"reaches {target} through an attribute")
                break
            obj = nxt if nxt is not _MISSING else _allowed_module_object(target)
        if cur is node:
            found.add(f"uses the module {bound[node.id]} as a value")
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


def _d(src: str) -> str:
    import textwrap

    return textwrap.dedent(src).lstrip("\n")


#: Every shape tau's round-2 verify planted past the previous (denylist) file, VERBATIM
#: (scratchpad/uti-r2-baa45640e/verify/harness.py; the marshal bytes are a placeholder,
#: since only the import is read), plus four of this round's own. Each: (source, a helper
#: module in the package or None, the violation it must produce, in the helper if any).
EVASIONS: dict[str, tuple[str, str | None, str]] = {
    "01a_getattr_builtins_concat_top": (
        "getattr(__builtins__, '__imp' + 'ort__')('sibyl.learning')\n",
        None,
        "the dunder name __builtins__",
    ),
    "01a_getattr_builtins_concat_fn": (
        _d("""
        def f():
            return getattr(__builtins__, '__imp' + 'ort__')('sibyl.learning')
        """),
        None,
        "getattr with a computed attribute name",
    ),
    "01b_getattr_builtins_module_concat_fn": (
        _d("""
        import builtins
        def f():
            return getattr(builtins, '__imp' + 'ort__')('sibyl.learning')
        """),
        None,
        "import builtins",
    ),
    "01c_builtins_dict_subscript_concat_fn": (
        _d("""
        def f():
            return __builtins__['__imp' + 'ort__']('sibyl.learning')
        """),
        None,
        "the dunder name __builtins__",
    ),
    "01d_getattr_builtins_module_concat_top": (
        _d("""
        import builtins
        M = getattr(builtins, '__imp' + 'ort__')('sibyl.learning')
        """),
        None,
        "import builtins",
    ),
    "02_sys_modules_fn": (
        _d("""
        import sys
        def f():
            return sys.modules['sibyl.learning']
        """),
        None,
        "import sys",
    ),
    "03_pkgutil_resolve_name_fn": (
        _d("""
        import pkgutil
        def f():
            return pkgutil.resolve_name('sibyl.learning:x')
        """),
        None,
        "import pkgutil",
    ),
    "03_pkgutil_resolve_name_top": (
        _d("""
        import pkgutil
        NAME = pkgutil.resolve_name('sibyl.learning:__name__')
        """),
        None,
        "import pkgutil",
    ),
    "04_runpy_run_module_fn": (
        _d("""
        import runpy
        def f():
            return runpy.run_module('sibyl.learning')
        """),
        None,
        "import runpy",
    ),
    "04_runpy_run_module_top": (
        _d("""
        import runpy
        try:
            runpy.run_module('sibyl.learning')
        except ImportError:
            pass
        """),
        None,
        "import runpy",
    ),
    "05_from_sibyl_import_learning_top": (
        "from sibyl import learning\n",
        None,
        "from sibyl import learning",
    ),
    "05_from_sibyl_import_learning_fn": (
        _d("""
        def f():
            from sibyl import learning
            return learning
        """),
        None,
        "from sibyl import learning",
    ),
    "06_from_dotdot_import_learning_top": (
        "from .. import learning\n",
        None,
        "from sibyl import learning",
    ),
    "06_from_dotdot_import_learning_fn": (
        _d("""
        def f():
            from .. import learning
            return learning
        """),
        None,
        "from sibyl import learning",
    ),
    "07a_import_sibyl_reality_attr_fn": (
        _d("""
        import sibyl.reality
        def f():
            return sibyl.learning
        """),
        None,
        "reaches sibyl.learning through an attribute",
    ),
    "07b_import_sibyl_reality_as_r_sysmodules_fn": (
        _d("""
        import sys
        import sibyl.reality as r
        def f():
            return vars(sys.modules[r.__name__.split('.')[0]])['learning']
        """),
        None,
        "import sys",
    ),
    "07c_import_sibyl_reality_vars_fn": (
        _d("""
        import sibyl.reality
        def f():
            return vars(sibyl)['learning']
        """),
        None,
        "the name vars",
    ),
    "07d_import_sibyl_db_binds_sibyl_fn": (
        _d("""
        import sibyl.db
        def f():
            return sibyl.learning
        """),
        None,
        "reaches sibyl.learning through an attribute",
    ),
    "08a___package___top_then_relative_fn": (
        _d("""
        __package__ = 'sibyl'
        def f():
            from . import learning
            return learning
        """),
        None,
        "the dunder name __package__",
    ),
    "08b___package___globals_in_fn": (
        _d("""
        def f():
            globals()['__package__'] = 'sibyl'
            from . import learning
            return learning
        """),
        None,
        "the name globals",
    ),
    "08c___package___top_relative_top": (
        _d("""
        __package__ = 'sibyl'
        from . import learning
        """),
        None,
        "the dunder name __package__",
    ),
    "09a_dict_of_callables_literal_fn": (
        _d("""
        L = {'f': __builtins__['__import__']}
        def f():
            return L['f']('sibyl.learning')
        """),
        None,
        "the dunder name __builtins__",
    ),
    "09b_dict_of_callables_concat_fn": (
        _d("""
        L = {'f': __builtins__['__imp' + 'ort__']}
        def f():
            return L['f']('sibyl.learning')
        """),
        None,
        "the dunder name __builtins__",
    ),
    "10a_moduletype_exec_marshal_fn": (
        _d("""
        import marshal
        import types
        def f():
            m = types.ModuleType('m')
            exec(marshal.loads(b''), m.__dict__)
            return m.sibyl.learning
        """),
        None,
        "import marshal",
    ),
    "10b_functiontype_marshal_no_exec_fn": (
        _d("""
        import marshal
        import types
        def f():
            return types.FunctionType(marshal.loads(b''), {})()
        """),
        None,
        "import types",
    ),
    "10c_functiontype_marshal_no_exec_top": (
        _d("""
        import marshal
        import types
        types.FunctionType(marshal.loads(b''), {})()
        """),
        None,
        "import marshal",
    ),
    "11a_class_body_import_top": (
        _d("""
        class C:
            import sibyl.learning
        """),
        None,
        "import sibyl.learning",
    ),
    "11b_class_body_import_in_fn": (
        _d("""
        def f():
            class C:
                import sibyl.learning
            return C
        """),
        None,
        "import sibyl.learning",
    ),
    "11c_decorator_dunder_import_fn": (
        _d("""
        def f():
            @(lambda g: (__import__('sibyl.learning'), g)[1])
            def h():
                pass
            return h
        """),
        None,
        "the dunder name __import__",
    ),
    "11d_default_arg_pkgutil_nested_fn": (
        _d("""
        import pkgutil
        def f():
            def g(m=pkgutil.resolve_name('sibyl.learning')):
                return m
            return g()
        """),
        None,
        "import pkgutil",
    ),
    "11e_default_arg_pkgutil_top": (
        _d("""
        import pkgutil
        def g(m=pkgutil.resolve_name('sibyl.learning')):
            return m
        """),
        None,
        "import pkgutil",
    ),
    "12_type_checking_import_top": (
        _d("""
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            import sibyl.learning
        """),
        None,
        "import sibyl.learning",
    ),
    "13_star_import_top": ("from sibyl.learning import *\n", None, "from sibyl.learning import *"),
    "14_if_false_import_top": (
        "if False:\n    import sibyl.learning\n",
        None,
        "import sibyl.learning",
    ),
    "15a_helper_pkgutil_fn": (
        _d("""
        from .zz_probe_helper import load
        def f():
            return load('sibyl.learning')
        """),
        _d("""
        import pkgutil
        def load(name):
            return pkgutil.resolve_name(name)
        """),
        "import pkgutil",
    ),
    "15b_helper_import_module_fn": (
        _d("""
        from .zz_probe_helper import load
        def f():
            return load('sibyl.learning')
        """),
        _d("""
        from importlib import import_module
        def load(name):
            return import_module(name)
        """),
        "from importlib import import_module",
    ),
    "15c_helper_dunder_import_fn": (
        _d("""
        from .zz_probe_helper import load
        def f():
            return load('sibyl.learning')
        """),
        _d("""
        def load(name):
            __import__(name)
        """),
        "the dunder name __import__",
    ),
    "X01_builtins_exec_attr_fn": (
        _d("""
        import builtins
        def f():
            ns = {}
            builtins.exec('import sibyl.learning', ns)
            return ns['sibyl'].learning
        """),
        None,
        "the attribute .exec",
    ),
    "X02_from_builtins_import_dunder_import_as_fn": (
        _d("""
        from builtins import __import__ as imp
        def f():
            return imp('sibyl.learning')
        """),
        None,
        "from builtins import __import__",
    ),
    "X03_from_builtins_import_exec_as_fn": (
        _d("""
        from builtins import exec as run
        def f():
            ns = {}
            run('import sibyl.learning', ns)
            return ns['sibyl'].learning
        """),
        None,
        "from builtins import exec",
    ),
    "X04_builtins_dict_exec_fn": (
        _d("""
        def f():
            ns = {}
            __builtins__['exec']('import sibyl.learning', ns)
            return ns['sibyl'].learning
        """),
        None,
        "the dunder name __builtins__",
    ),
    "X05_logging_config_resolve_fn": (
        _d("""
        import logging.config
        def f():
            return logging.config._resolve('sibyl.learning')
        """),
        None,
        "import logging.config",
    ),
    "X06_pydoc_locate_fn": (
        _d("""
        import pydoc
        def f():
            return pydoc.locate('sibyl.learning')
        """),
        None,
        "import pydoc",
    ),
    "X07_pickle_global_opcode_fn": (
        _d("""
        import pickle
        def f():
            return pickle.loads(b'csibyl.learning\\n__name__\\n.')
        """),
        None,
        "import pickle",
    ),
    "X08_loader_load_module_zero_args_fn": (
        _d("""
        import os
        def f():
            p = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'learning', '__init__.py')
            return type(__spec__.loader)('sibyl.learning', p).load_module()
        """),
        None,
        "the dunder name __spec__",
    ),
    "X09a_pkgutil_importlib_attr_const_fn": (
        _d("""
        import pkgutil
        def f():
            return pkgutil.importlib.import_module('sibyl.learning')
        """),
        None,
        "import pkgutil",
    ),
    "X09b_pkgutil_importlib_getattr_fn": (
        _d("""
        import pkgutil
        def f():
            return getattr(pkgutil.importlib, 'import_' + 'module')('sibyl.learning')
        """),
        None,
        "getattr with a computed attribute name",
    ),
    "X10_sysmodules_importlib_kwarg_fn": (
        _d("""
        import sys
        def f():
            return sys.modules['importlib'].import_module(name='sibyl.learning')
        """),
        None,
        "import sys",
    ),
    "X11_ctypes_pyimport_fn": (
        _d("""
        import ctypes
        def f():
            ctypes.pythonapi.PyImport_ImportModule.restype = ctypes.py_object
            return ctypes.pythonapi.PyImport_ImportModule(b'sibyl.learning')
        """),
        None,
        "import ctypes",
    ),
    "X12_import_sibyl_reality_submodule_binds_sibyl_top_attr": (
        _d("""
        import sibyl.reality.kalshi_determination
        def f():
            return sibyl.learning
        """),
        None,
        "reaches sibyl.learning through an attribute",
    ),
    # ---- this round's own ----
    "R3a_allowed_module_reaches_a_submodule_fn": (
        _d("""
        import logging
        def f():
            return logging.config._resolve('sibyl.learning')
        """),
        None,
        "reaches logging.config through an attribute",
    ),
    "R3b_function_globals_fn": (
        _d("""
        def f():
            return f.__globals__['__builtins__']['__import__']('sibyl.learning')
        """),
        None,
        "the dunder attribute .__globals__",
    ),
    "R3c_object_subclasses_fn": (
        _d("""
        def f():
            return ().__class__.__base__.__subclasses__()
        """),
        None,
        "the dunder attribute .__class__",
    ),
    "R3d_module_handed_to_a_helper_fn": (
        _d("""
        import sibyl.db
        from .zz_probe_helper import attr
        def f():
            return attr(sibyl, 'learning')
        """),
        None,
        "uses the module sibyl as a value",
    ),
    "R3e_allowed_module_re_exports_a_module_fn": (
        _d("""
        import logging
        def f():
            return logging.sys.modules['sibyl.learning']
        """),
        None,
        "reaches sys through an attribute",
    ),
    # ---- the pollution pin's own shape: without the find_spec guard, asking about this
    # import's child would import sibyl.learning into the test process ----
    "P1_from_a_settle_path_submodule_import_fn": (
        _d("""
        def f():
            from sibyl.learning.alpha_event_ledger import AlphaEventLedger
            return AlphaEventLedger
        """),
        None,
        "from sibyl.learning.alpha_event_ledger import AlphaEventLedger",
    ),
    # ---- round 2's own nine (its denylist caught these; none is among the fifty above) ----
    "R2a_aliased_importer_fn": (
        _d("""
        def f():
            from importlib import import_module as im
            return im('sibyl.learning')
        """),
        None,
        "from importlib import import_module",
    ),
    "R2b_relative_name_to_import_module_fn": (
        _d("""
        def f():
            import importlib
            return importlib.import_module('..learning', package=__package__)
        """),
        None,
        "import importlib",
    ),
    "R2c_importlib_util_find_spec_fn": (
        _d("""
        def f():
            import importlib.util
            return importlib.util.find_spec('sibyl.learning')
        """),
        None,
        "import importlib.util",
    ),
    "R2d_aliased_dunder_import_fn": (
        _d("""
        def f():
            imp = __import__
            return imp('sibyl.learning')
        """),
        None,
        "the dunder name __import__",
    ),
    "R2e_builtins_dunder_import_attribute_fn": (
        _d("""
        def f():
            import builtins
            return builtins.__import__('sibyl.learning')
        """),
        None,
        "the dunder attribute .__import__",
    ),
    "R2f_getattr_constant_dunder_import_fn": (
        _d("""
        def f():
            return getattr(__builtins__, '__import__')('sibyl.learning')
        """),
        None,
        "getattr(…, '__import__')",
    ),
    "R2g_exec_fn": (
        "def f():\n    exec('import sibyl.learning')\n",
        None,
        "the name exec",
    ),
    "R2h_eval_fn": (
        "def f():\n    return eval(\"__import__('sibyl.learning')\")\n",
        None,
        "the name eval",
    ),
    "R2i_compile_fn": (
        "def f():\n    return compile('import sibyl.learning', '<s>', 'exec')\n",
        None,
        "the name compile",
    ),
    # ---- typing evaluates string annotations (tau's 55th, measured on python 3.13) ----
    "T1_typing_get_type_hints_attribute_fn": (
        _d("""
        import typing
        def f():
            def g(x: "__import__('sibyl.learning')"):
                pass
            return typing.get_type_hints(g)
        """),
        None,
        "the attribute .get_type_hints",
    ),
    "T2_typing_get_type_hints_aliased_import_fn": (
        _d("""
        from typing import get_type_hints as hints
        def f():
            def g(x: "__import__('sibyl.learning')"):
                pass
            return hints(g)
        """),
        None,
        "from typing import get_type_hints",
    ),
    "T3_typing_forwardref_evaluate_fn": (
        _d("""
        from typing import ForwardRef
        def f(ns):
            return ForwardRef("__import__('sibyl.learning')")._evaluate(ns, None, frozenset())
        """),
        None,
        "from typing import ForwardRef",
    ),
    # ---- dataclasses splices field NAMES into the source it execs ----
    "D1_dataclass_class_body_annotations_top": (
        _d("""
        from dataclasses import dataclass
        @dataclass
        class C:
            __annotations__ = {"x": int}
        """),
        None,
        "the dunder name __annotations__",
    ),
    "D2_dataclass_over_a_type_built_namespace_fn": (
        _d("""
        from dataclasses import dataclass
        def f():
            return dataclass(type("C", (), {"__annotations__": {"x": int}}))
        """),
        None,
        "the string '__annotations__' names a dunder",
    ),
    # ---- round 3's panel and adjudication (.claude/handoff/2026-09-24/
    # adjudication_test_independence_r3.md), VERBATIM from its shapes/ ----
    # F1: an aliased attribute builtin, then concatenated dunder strings.
    "G1_aliased_getattr_typing_cast_globals_fn": (
        _d("""
        import typing

        def bypass():
            my_get = getattr
            # typing.cast is a function, not a module, so the "used as value" rule allows this:
            globs = my_get(typing.cast, "__global" + "s__")
            bltns = globs["__builtin" + "s__"]

            # Depending on execution context, __builtins__ is a dict or a module
            if type(bltns) is dict:
                imp = bltns["__imp" + "ort__"]
            else:
                imp = my_get(bltns, "__imp" + "ort__")

            return imp("sibyl.learning")
        """),
        None,
        "the builtin getattr used other than as a direct call",
    ),
    "O1_aliased_getattr_function_builtins_fn": (
        _d("""
        def f():
            attr = getattr
            return attr(f, "__built" + "ins__")["__imp" + "ort__"]("sibyl.learning")
        """),
        None,
        "the builtin getattr used other than as a direct call",
    ),
    "GLM1_aliased_getattr_logging_globals_fn": (
        _d("""
        import logging

        get = getattr                        # 'getattr' is not in _BANNED; no rule fires
        ns = get(logging.getLogger, '__glob' + 'als__')   # func.id == 'get' -> the
                                                           # ATTRIBUTE_BUILTINS branch is skipped
        sysmod = ns['sys']                   # logging's globals hold sys (your own R3e finding)
        im = sysmod.modules['importlib'].import_module
        def f():
            return im('sibyl.learning')      # loads the settle path
        """),
        None,
        "the builtin getattr used other than as a direct call",
    ),
    "K1b_aliased_getattr_dict_subscript_fn": (
        _d("""
        g = getattr

        def h():
            return None

        def load():
            ns = g(h, "__glo" + "bals__")
            b = ns["__buil" + "tins__"]
            imp = b["__imp" + "ort__"]
            return imp("sibyl.learning")
        """),
        None,
        "the builtin getattr used other than as a direct call",
    ),
    "R4a_getattr_handed_on_as_a_key_fn": (
        "def f(xs):\n    return sorted(xs, key=getattr)\n",
        None,
        "the builtin getattr used other than as a direct call",
    ),
    # F2: a from-import of a module an allowed module merely imported.
    "O2_from_dataclasses_import_sys_fn": (
        _d("""
        from dataclasses import sys as s

        def f():
            load = s.modules["importlib"].import_module
            return load("sibyl.learning")
        """),
        None,
        "from dataclasses import sys",
    ),
    # F3: a dotted allowlist entry whose root was never resolved.
    "K2_collections_abc_root_fn": (
        _d("""
        import collections.abc

        def load():
            imp = collections._sys.modules["importlib"].import_module
            return imp("sibyl.learning")
        """),
        None,
        "reaches sys through an attribute",
    ),
    # F4: dataclasses exec through a class built by a 3-argument type().
    "K3b_type_computed_annotations_dataclass_fn": (
        _d("""
        from dataclasses import dataclass, field

        def f():
            name = "a__=__import__('sibyl.learning'),*,b"
            ns = {"__annot" + "ations__": {name: int}, name: field(init=False, repr=False, compare=False)}
            try:
                dataclass(type("C", (), ns))
            except TypeError:
                pass
        """),
        None,
        "type() called to build a class",
    ),
    "R4b_type_of_type_builds_a_class_fn": (
        _d("""
        from dataclasses import dataclass
        def f(ns):
            return dataclass(type(int)("C", (), ns))
        """),
        None,
        "type() called to build a class",
    ),
    "R4c_type_aliased_then_called_with_three_fn": (
        _d("""
        from dataclasses import dataclass
        def f(ns):
            t = type
            return dataclass(t("C", (), ns))
        """),
        None,
        "the builtin type used other than as a direct call",
    ),
    "K3a_make_dataclass_field_name_fn": (
        _d("""
        from dataclasses import make_dataclass

        def f():
            return make_dataclass("C", [("a__=__import__('sibyl.learning'),*,b", int)])
        """),
        None,
        "from dataclasses import make_dataclass",
    ),
    # F5: a star import from an allowed module with no __all__ (uuid binds os and sys).
    "D2b_star_import_uuid_sys_fn": (
        _d("""
        from uuid import *

        def f():
            load = sys.modules["importlib"].import_module
            return load("sibyl.learning")
        """),
        None,
        "from uuid import *",
    ),
    # F6: frame introspection, raised by no leg.
    "ADJ1_generator_frame_f_builtins_fn": (
        _d("""
        def _g():
            yield


        def f():
            b = _g().gi_frame.f_builtins
            return b["__imp" + "ort__"]("sibyl.learning")
        """),
        None,
        "the attribute .gi_frame",
    ),
    "ADJ2_logging_currentframe_f_builtins_fn": (
        _d("""
        import logging


        def f():
            return logging.currentframe().f_builtins["__imp" + "ort__"]("sibyl.learning")
        """),
        None,
        "the attribute .currentframe",
    ),
}


class TestAnAllowlistNotADenylist:
    """sibyl.reality may import only what ALLOWED_MODULES / ALLOWED_SIBYL list.

    WHAT THIS BOUNDS, AND WHAT IT DOES NOT (round 4). The AST check bounds ACCIDENTAL
    coupling: an import of the settle path in any form, a module reached through an allowed
    one, and the known constructs that reach namespaces or builtins with no import statement
    (the rules in _independence_violations). Over those constructs it is still a denylist,
    and three rounds showed it does not converge: each round's panel found classes the last
    had not named (round 3's adjudication, seven). So:
    - the RUNTIME tripwire (tests/unit/reality/conftest.py) covers the loads reality's own
      tests EXECUTE through sys.meta_path while it is armed (around each test, and around
      each test module's collection): a load of sibyl.learning or sibyl.research there
      fails the test or the collection, and is recorded even if caught. Its residuals
      (specs built or source executed without consulting sys.meta_path, under any name;
      subprocesses; meta_path mutation; fixture windows outside the arming; retained
      references; test-owned threads; a refused reload) are named in conftest.py;
    - deliberate evasion outside both is caught by review.

    Known RESIDUAL classes, blind to this check (the tripwire catches them only on a path a
    test exercises):
    - builtins that import a module named by a string at run time: `help("m")` (pydoc
      imports m), `breakpoint()` (PYTHONBREAKPOINT names the hook's module);
    - a class built from a `type` obtained indirectly (`t = type(int); t(name, bases, ns)`),
      then passed to dataclass();
    - anything an ALLOWED module does by name at run time: adding an allowlist entry IS the
      review, and the reason beside it is its record (the worked example: typing's string
      evaluators are refused by name; the allowlist alone would have admitted them);
    - a consumer OUTSIDE sibyl.reality (get_type_hints on one of its classes).
    False positives fail closed: a parameter that shadows a module name, `super().__init__()`,
    `__all__`, an aliased `type` in an isinstance check.
    """

    @pytest.mark.parametrize("path", REALITY_MODULES, ids=_IDS)
    def test_every_module_in_the_package_stays_inside_the_allowlist(self, path):
        violations = _independence_violations(path)
        assert violations == [], f"{path.name}: {violations}"

    def test_the_allowlist_holds_exactly_what_the_package_imports(self):
        # Two-sided: a new import fails the check above; a dropped one leaves a stale entry
        # that fails here.
        import ast

        used: set[str] = set()
        for path in REALITY_MODULES:
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    used.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                    used.add(node.module)
        assert set(ALLOWED_MODULES) == {m for m in used if not m.startswith("sibyl")}

    @pytest.mark.parametrize("name", EVASIONS, ids=EVASIONS)
    def test_every_evasion_shape_is_refused(self, tmp_path, name):
        source, helper, violation = EVASIONS[name]
        probe = tmp_path / "probe.py"
        probe.write_text(source)
        checked = probe
        if helper is not None:
            checked = tmp_path / "zz_probe_helper.py"
            checked.write_text(helper)
        assert violation in _independence_violations(checked, "sibyl.reality")

    @pytest.mark.parametrize(
        "line, violation",
        [
            ("x.exec('import sibyl.learning')", "the attribute .exec"),
            ("x.eval(\"__import__('sibyl.learning')\")", "the attribute .eval"),
            ("getattr(x, 'compile')", "getattr(…, 'compile')"),
        ],
        ids=["x.exec", "x.eval", "getattr-compile"],
    )
    def test_the_attribute_forms_stay_refused_where_compile_is_not(self, tmp_path, line, violation):
        # `compile` is allowed as an attribute (re.compile), but exec and eval are refused
        # both ways, and getattr naming `compile` stays refused.
        probe = tmp_path / "probe.py"
        probe.write_text(f"def f(x):\n    return {line}\n")
        assert violation in _independence_violations(probe, "sibyl.reality")

    def test_by_default_the_allowlist_resolves_against_the_file_s_own_package(
        self, tmp_path, monkeypatch
    ):
        # The real check passes no package, so the file's own is looked up. Without that
        # lookup every relative import in a real module would read as unresolvable.
        probe = tmp_path / "probe.py"
        probe.write_text("def f():\n    from .. import learning\n")
        monkeypatch.setattr(sys.modules[__name__], "_package_of", lambda path: "sibyl.reality")
        assert _independence_violations(probe) == ["from sibyl import learning"]

    def test_the_check_imports_nothing_on_the_settle_path(self, tmp_path):
        # find_spec("a.b") IMPORTS `a`, so the check asks only about a child of an allowed
        # step. Run over every evasion shape, it loads no module on the settle path. (The
        # closure test runs each probe in a fresh subprocess; this guards THIS process.)
        # Control: asking about a child of a refused module imports nothing (tabnanny is
        # stdlib and unused here, so it is not loaded unless something asks).
        before = set(sys.modules)
        assert _is_module("tabnanny.x") is False
        assert "tabnanny" not in set(sys.modules) - before
        for name, (source, helper, _violation) in EVASIONS.items():
            probe = tmp_path / f"{name}.py"
            probe.write_text(helper if helper is not None else source)
            _independence_violations(probe, "sibyl.reality")
        loaded = sorted(m for m in set(sys.modules) - before if m.startswith(FORBIDDEN_PREFIXES))
        assert loaded == [], loaded

    def test_a_parameter_that_shadows_a_module_fails_closed(self, tmp_path):
        """Round 3 F8, VERBATIM (OpenAI #3): the check ignores lexical scope, so a parameter
        named like an imported module reads as that module used as a value. It fails CLOSED:
        red on legitimate code, never green on bad code. Rename the parameter."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            "import datetime\n\ndef normalize(datetime: datetime.datetime):\n    return datetime\n"
        )
        violations = _independence_violations(probe, "sibyl.reality")
        assert "uses the module datetime as a value" in violations

    def test_control_a_submodule_of_an_allowed_parent_imports_either_way(self, tmp_path):
        """Round 3's FP2 (Kimi LOW): `from collections import abc` was refused while
        `import collections.abc` passed. With the parent resolved, both pass."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            _d("""
            import collections.abc
            from collections import abc
            def f(x):
                return isinstance(x, (abc.Mapping, collections.abc.Sequence))
            """)
        )
        assert _independence_violations(probe, "sibyl.reality") == []

    def test_control_type_and_getattr_as_direct_calls_pass(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("def f(exc):\n    return type(exc), getattr(exc, 'args', None)\n")
        assert _independence_violations(probe, "sibyl.reality") == []

    def test_control_storage_reached_through_its_package_passes(self, tmp_path):
        # tau's controls: the storage layer, relatively and absolutely, and getattr with a
        # constant, ordinary name (kalshi_determination.py reads getattr(resp, "status_code")).
        probe = tmp_path / "probe.py"
        probe.write_text(
            _d("""
            from .. import db
            from sibyl.db import get_db
            def f(resp):
                from .. import db
                return db.get_db, get_db, getattr(resp, 'status_code', None)
            """)
        )
        assert _independence_violations(probe, "sibyl.reality") == []

    def test_control_re_compile_is_not_the_builtin(self, tmp_path):
        # The construct rules on a snippet with no import (`re` is not on the allowlist, and
        # does not need to be for this): `.compile` as an attribute is not the builtin.
        probe = tmp_path / "probe.py"
        probe.write_text("PAT = re.compile('x')\n\ndef f():\n    return re.compile('y')\n")
        assert _independence_violations(probe, "sibyl.reality") == []
