"""One rule per module (#2716, tau ruling 2026-10-27).

The rule identity hashes the whole (docstring-blind) module its code is written in, so one
module holding every catalog rule re-keyed every frozen rule whenever a rule was added.
Each catalog rule now lives in its own module of the ``hunt_rules`` package, with shared
helpers in ``hunt_rules._common``. By ruling, a shared helper module's CODE joins the
identity of every rule module that imports it (docstring-blind; under-coverage is the
dangerous direction): every module of the rule's OWN package its module imports,
transitively, is hashed as text, and its functions and classes are bound as the rule's own.
A module outside the package (``sibyl.research.hunt``) stays outside, as before.

Every case writes a real package into ``tmp_path`` and imports it, so ``inspect`` reads
real files. Each version of a package is imported under its own name; the identity names
package modules RELATIVE to their package, so two copies of the same text are one identity.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import sys
import textwrap
import zlib
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt

INIT = '''
"""The package: a catalog naming each rule module (adding a rule edits this file)."""
from . import rule_a

RULES = {"a": rule_a.rule}
'''

COMMON = '''
"""Shared helpers."""
import math

from ._deep import DEEP_CUT

CUT = 10


def above(x):
    """Docstring."""
    return x > CUT and x > DEEP_CUT


def scaled(x):
    return math.floor(x)
'''

DEEP = '''
"""A helper of the helper."""
DEEP_CUT = 3
'''

RULE_A = '''
"""Rule A."""
from ._common import above


def rule(rows):
    """Rule A's docstring."""
    return [r for r in rows if above(r)]
'''

#: A rule module that imports no shared helper.
RULE_C = '''
"""Rule C."""


def rule(rows):
    return [r for r in rows if r > 1]
'''

BASE = {"__init__.py": INIT, "_common.py": COMMON, "_deep.py": DEEP, "rule_a.py": RULE_A,
        "rule_c.py": RULE_C}  # fmt: skip


def _load(tmp_path: Path, files: dict[str, str], tag: str) -> Any:
    """Write ``files`` as the package ``hrpkg_<tag>`` under ``tmp_path`` and import it."""
    name = f"hrpkg_{tag}"
    pkg = tmp_path / name
    pkg.mkdir()
    for fname, text in files.items():
        (pkg / fname).write_text(textwrap.dedent(text))
    sys.path.insert(0, str(tmp_path))
    try:
        importlib.invalidate_caches()
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(tmp_path))


@pytest.fixture(autouse=True)
def _rule_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    """These throwaway packages are rule packages, as the catalog is (``RULE_PACKAGES``)."""
    real = hunt._rule_package

    def rule_package(module_name: Any) -> str | None:
        if isinstance(module_name, str) and module_name.startswith(("hrpkg_", "hrout_")):
            return module_name.split(".")[0]
        return real(module_name)

    monkeypatch.setattr(hunt, "_rule_package", rule_package)


@pytest.fixture(autouse=True)
def _forget() -> Any:
    """Each test's throwaway packages (``hrpkg_*``, ``hrout_*``) leave sys.modules. (The
    import system writes the interpreter's own sys.modules dict, so it is pruned, never
    replaced; a real module a test imported first stays, as other tests hold it.)"""
    yield
    for name in [m for m in sys.modules if m.startswith(("hrpkg_", "hrout_"))]:
        del sys.modules[name]


def _rule(pkg: Any, module: str = "rule_a") -> Any:
    return importlib.import_module(f"{pkg.__name__}.{module}").rule


def _id(tmp_path: Path, files: dict[str, str], tag: str, module: str = "rule_a") -> str:
    return hunt.rule_ast_digest(_rule(_load(tmp_path, files, tag), module))


def test_two_copies_of_one_package_text_are_one_identity(tmp_path: Path) -> None:
    assert _id(tmp_path, BASE, "x") == _id(tmp_path, BASE, "y")


def test_adding_a_rule_module_re_keys_no_other_rule(tmp_path: Path) -> None:
    """The growth path: a new rule module, registered in the package's __init__."""
    base = _id(tmp_path, BASE, "base")
    grown = {**BASE, "rule_b.py": RULE_C.replace("Rule C", "Rule B"),
             "__init__.py": INIT + "\nfrom . import rule_b\nRULES['b'] = rule_b.rule\n"}  # fmt: skip
    assert _id(tmp_path, grown, "grown") == base
    c = _id(tmp_path, BASE, "c0", "rule_c")
    assert _id(tmp_path, grown, "c1", "rule_c") == c


@pytest.mark.parametrize("edit", [
    ("_common.py", "CUT = 10", "CUT = 11"),  # a constant of the shared module
    ("_common.py", "return math.floor(x)", "return math.ceil(x)"),  # code the rule never calls
    ("_common.py", "import math", "import cmath as math"),  # an import swap (#2715 probe 2)
    ("_deep.py", "DEEP_CUT = 3", "DEEP_CUT = 4"),  # a helper of the helper (transitive)
    ("_common.py", "CUT = 10", "CUT = 10\nCUT2 = CUT"),  # a module-level write (probe 4)
])  # fmt: skip
def test_editing_a_shared_helper_re_keys_its_importers(tmp_path: Path, edit: Any) -> None:
    fname, old, new = edit
    base = _id(tmp_path, BASE, "base")
    edited = {**BASE, fname: BASE[fname].replace(old, new)}
    assert edited[fname] != BASE[fname]
    assert _id(tmp_path, edited, "edited") != base


def test_editing_a_shared_helper_re_keys_no_rule_that_does_not_import_it(tmp_path: Path) -> None:
    c = _id(tmp_path, BASE, "c0", "rule_c")
    edited = {**BASE, "_common.py": BASE["_common.py"].replace("CUT = 10", "CUT = 11")}
    assert _id(tmp_path, edited, "c1", "rule_c") == c


def test_a_doc_or_comment_edit_to_a_shared_helper_re_keys_nothing(tmp_path: Path) -> None:
    base = _id(tmp_path, BASE, "base")
    edited = {**BASE, "_common.py": BASE["_common.py"].replace(
        '"""Docstring."""', '"""Docstring, edited."""  # and a comment')}  # fmt: skip
    assert _id(tmp_path, edited, "edited") == base


def _load_as(root: Path, files: dict[str, str], name: str) -> Any:
    """``files`` as the package ``name`` from its own directory ``root``, replacing any
    package of that name already imported (so two versions share one package name)."""
    for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        del sys.modules[mod]
    pkg = root / name
    pkg.mkdir(parents=True)
    for fname, text in files.items():
        (pkg / fname).write_text(textwrap.dedent(text))
    sys.path.insert(0, str(root))
    try:
        importlib.invalidate_caches()
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(root))


@pytest.mark.parametrize("form", [
    "from ._common import above",
    "from . import _common\nabove = _common.above",
    "from hrpkg_forms import _common\nabove = _common.above",
    "import hrpkg_forms._common\nabove = hrpkg_forms._common.above",
    "from hrpkg_forms._common import above",
])  # fmt: skip
def test_every_import_form_of_a_shared_helper_binds_its_code(tmp_path: Path, form: str) -> None:
    def digest(version: str, cut: str) -> str:
        files = {**BASE, "rule_a.py": RULE_A.replace("from ._common import above", form),
                 "_common.py": BASE["_common.py"].replace("CUT = 10", cut)}  # fmt: skip
        pkg = _load_as(tmp_path / version, files, "hrpkg_forms")
        return hunt.rule_ast_digest(_rule(pkg))

    same = digest("v0", "CUT = 10")
    assert digest("v1", "CUT = 10") == same  # the same text: one identity
    assert digest("v2", "CUT = 11") != same  # the helper module's code moved


def test_the_package_imports_are_the_packages_own_modules_only() -> None:
    """``sibyl.research.hunt`` (which every rule module imports for its types) is outside."""
    from sibyl.research.hunt_rules import band_ttc_side, tail_geometry_side

    assert hunt.rule_package_imports(band_ttc_side.__name__) == ["._common"]
    assert hunt.rule_package_imports(tail_geometry_side.__name__) == ["._common"]


def test_a_rule_outside_the_rule_packages_imports_nothing() -> None:
    """This test module is in a package (``unit.research``) but not a RULE package: a rule
    written here keeps the identity it had before #2716."""
    assert hunt.rule_package_imports(__name__) == []
    assert hunt.rule_package_imports("unit.research.test_hunt") == []
    assert hunt.rule_package_imports(hunt.__name__) == []  # the harness's own oracle rules


def test_the_catalog_package_is_a_rule_package() -> None:
    from sibyl.research import hunt_rules

    assert hunt_rules.MODULE in hunt.RULE_PACKAGES


# ── the catalog itself ─────────────────────────────────────────────────────────


def test_each_catalog_rule_lives_in_its_own_module() -> None:
    from sibyl.research import hunt_rules

    homes = {}
    for entry in hunt_rules.catalog():
        spec = {"signal": {"rule_ref": entry["rule_ref"], "params": _params(entry)},
                "trade_rule": {"size": 1}}  # fmt: skip
        rule = hunt_rules.rule_for(spec)
        homes[entry["name"]] = inspect.getmodule(rule).__name__  # type: ignore[union-attr]
    assert homes == {n: f"{hunt_rules.MODULE}.{n}" for n in homes}


def test_no_catalog_rule_module_imports_the_catalog() -> None:
    """The catalog (the package __init__) changes when a rule is added: a rule module that
    imported it would be re-keyed by every addition."""
    from sibyl.research import hunt_rules

    for entry in hunt_rules.catalog():
        imports = hunt.rule_package_imports(f"{hunt_rules.MODULE}.{entry['name']}")
        assert "." not in imports and "" not in imports, (entry["name"], imports)


def _params(entry: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, schema in entry["params"].items():
        kind = schema["type"]
        out[key] = (schema["values"][0] if kind == "enum" else True if kind == "bool"
                    else schema["min"] if kind == "int" else 0.0)  # fmt: skip
    if "ask_hi_c" in out:
        out["ask_hi_c"] = entry["params"]["ask_hi_c"]["max"]
    if "ttc_hi_h" in out:
        out["ttc_hi_h"] = 1.0
    return out


def test_a_constant_a_shared_helper_imports_from_outside_the_package_is_bound_by_value(
    tmp_path: Path,
) -> None:
    """The shared module's functions are bound as the rule's own, so the values THEY load
    are bound too, an import from outside the package (no text of it is hashed) included."""

    def digest(version: str, limit: int) -> str:
        for mod in [m for m in sys.modules if m == "hrout_limit"]:
            del sys.modules[mod]
        outside = tmp_path / version / "outside"  # its own path: never a stale bytecode
        outside.mkdir(parents=True)
        (outside / "hrout_limit.py").write_text(f"LIMIT = {limit}\n")
        common = (
            BASE["_common.py"]
            .replace("CUT = 10", "from hrout_limit import LIMIT\n\nCUT = 10")
            .replace("return x > CUT and", "return x > CUT and x < LIMIT and")
        )
        sys.path.insert(0, str(outside))
        try:
            pkg = _load_as(tmp_path / version / "pkg", {**BASE, "_common.py": common},
                           "hrpkg_outside")  # fmt: skip
            return hunt.rule_ast_digest(_rule(pkg))
        finally:
            sys.path.remove(str(outside))

    same = digest("v0", 5)
    assert digest("v1", 5) == same
    assert digest("v2", 6) != same


def test_a_file_rule_as_run_spec_loads_it_has_no_package_imports(tmp_path: Path) -> None:
    """``run_spec --rule <file.py>:<fn>`` loads the file as a TOP-LEVEL module
    (``_hunt_rule_<stem>``): no package, so its identity gains nothing (#2716 changes only a
    rule written in a package module)."""
    import importlib.util

    path = tmp_path / "myrule.py"
    path.write_text("import json\n\n\ndef rule(rows):\n    return []\n")
    spec = importlib.util.spec_from_file_location("_hunt_rule_myrule", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert hunt.rule_package_imports(spec.name) == []
    captured: list[Any] = []
    real = hunt._canonical

    def spy(obj: Any) -> str:
        captured.append(obj)
        return real(obj)

    import pytest as _pytest

    with _pytest.MonkeyPatch.context() as m:
        m.setattr(hunt, "_canonical", spy)
        hunt.rule_ast_digest(mod.rule)
    top = [c for c in captured if isinstance(c, dict) and "module" in c and "closure" in c][-1]
    assert "imports" not in top


def test_a_helper_of_a_helper_binds_its_code_transitively(tmp_path: Path) -> None:
    """``_common`` calls a FUNCTION of ``_deep``: only ``_deep``'s own text, reached
    transitively through ``_common``'s imports, binds an edit to that function's body."""
    deep = '"""Deeper."""\n\n\ndef deep(x):\n    return x > 3\n'
    common = (
        BASE["_common.py"]
        .replace("from ._deep import DEEP_CUT", "from ._deep import DEEP_CUT, deep")
        .replace("return x > CUT and x > DEEP_CUT", "return x > CUT and x > DEEP_CUT and deep(x)")
    )

    def digest(version: str, body: str) -> str:
        files = {**BASE, "_common.py": common, "_deep.py": DEEP + "\n" + body}
        return hunt.rule_ast_digest(_rule(_load_as(tmp_path / version, files, "hrpkg_deep")))

    same = digest("v0", deep)
    assert digest("v1", deep) == same
    assert digest("v2", deep.replace("x > 3", "x > 4")) != same


def test_a_helper_made_in_a_deeper_module_binds_that_modules_code(tmp_path: Path) -> None:
    """``_common`` re-exports a function WRITTEN in ``_deep`` (a closure ``make`` returns):
    its code is ``_deep``'s, reached only through ``_common``'s imports, so only the
    transitive walk puts ``_deep``'s text in the rule's identity."""
    deep = '"""Deeper."""\n\n\ndef make(cut):\n    def above(x):\n        return x > cut\n\n    return above\n'
    common = '"""Shared."""\nfrom ._deep import make\n\nabove = make(10)\n'

    def digest(version: str, body: str) -> str:
        files = {**BASE, "_common.py": common, "_deep.py": body}
        return hunt.rule_ast_digest(_rule(_load_as(tmp_path / version, files, "hrpkg_made")))

    same = digest("v0", deep)
    assert digest("v1", deep) == same
    assert digest("v2", deep.replace("x > cut", "x >= cut")) != same


# ── GUARD (tau 2026-10-27): no module of the package writes into another module ──
#
# The identity binds a shared helper's globals by their LIVE value, so a rule module that
# assigned into _common at import time would move its siblings' behaviour AND digests
# together (not silent), but would make every identity depend on import order. Forbidden:
# no hunt_rules module may write into a module it imports.


def _module_names(tree: ast.AST) -> set[str]:
    """The names a module binds to IMPORTED MODULES (``import a.b`` binds ``a``; ``import
    a.b as c`` / ``from x import mod`` bind ``c`` / ``mod``), plus every ``import`` alias:
    over-broad on purpose (a name bound by ``from x import y`` may be a module)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.asname or a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {a.asname or a.name for a in node.names}
    return names


def _root(node: ast.AST) -> str | None:
    while isinstance(node, ast.Attribute | ast.Subscript):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def foreign_writes(source: str) -> list[str]:
    """Every statement in ``source`` that writes into an imported module's namespace:
    ``m.x = …`` (also augmented, annotated, ``del``, a tuple target), ``setattr`` /
    ``delattr`` (any target: a rule module has no business with either), and
    ``vars(m)[…] = …`` / ``m.__dict__[…] = …``."""
    tree = ast.parse(source)
    mods = _module_names(tree)
    hits: list[str] = []

    def target(t: ast.AST, line: int) -> None:
        if isinstance(t, ast.Tuple | ast.List):
            for e in t.elts:
                target(e, line)
        elif isinstance(t, ast.Attribute | ast.Subscript) and _root(t) in mods:
            hits.append(f"line {line}: writes into {_root(t)}")
        elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Call):
            fn = t.value.func
            if isinstance(fn, ast.Name) and fn.id in ("vars", "globals"):
                hits.append(f"line {line}: writes through {fn.id}()")

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                target(t, node.lineno)
        elif isinstance(node, ast.AugAssign | ast.AnnAssign):
            target(node.target, node.lineno)
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                target(t, node.lineno)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ("setattr", "delattr"):
                hits.append(f"line {node.lineno}: {node.func.id}()")
    return hits


def test_no_hunt_rules_module_writes_into_another_module() -> None:
    from sibyl.research import hunt_rules

    pkg = Path(hunt_rules.__file__).parent
    files = sorted(pkg.glob("*.py"))
    assert {f.name for f in files} >= {"__init__.py", "_common.py", "band_ttc_side.py"}
    found = {f.name: foreign_writes(f.read_text()) for f in files}
    assert {k: v for k, v in found.items() if v} == {}


@pytest.mark.parametrize("bad", [
    "from . import _common\n_common.CUT = 99\n",
    "from . import _common as c\nc.CUT += 1\n",
    "from . import _common\n_common.CUT: int = 3\n",
    "from . import _common\ndel _common.CUT\n",
    "from . import _common\n_common.TABLE['k'] = 1\n",
    "from . import _common\na, _common.CUT = 1, 2\n",
    "import sibyl.research.hunt_rules._common\nsibyl.research.hunt_rules._common.CUT = 1\n",
    "from . import _common\nsetattr(_common, 'CUT', 1)\n",
    "from . import _common\nvars(_common)['CUT'] = 1\n",
    "from . import _common\n_common.__dict__['CUT'] = 1\n",
    "from . import _common\n\ndef f():\n    _common.CUT = 1\n",  # inside a function too
])  # fmt: skip
def test_the_guard_finds_every_write_form(bad: str) -> None:
    assert foreign_writes(bad), bad


def test_the_guard_passes_reads_and_local_writes() -> None:
    ok = ("from . import _common\nCUT = _common.CUT\nx = {}\nx['k'] = _common.CUT\n"
          "class K:\n    pass\n\nk = K()\nk.a = 1\n")  # fmt: skip
    assert foreign_writes(ok) == []


# ── identity-time refusals (tau ruling 2026-10-27, after the #2728 review: F1-F3) ──
#
# A refused spec is safe; a silently re-used identity is not. So the identity REFUSES what
# it cannot bind: a function or class installed into an in-scope module from outside the
# scope (F1: the package __init__; F2: a sibling rule module), and a dynamic import (F3).


def _refused(code: str, fn: Any, *a: Any) -> str:
    with pytest.raises(hunt.SpecRefused) as exc:
        fn(*a)
    assert exc.value.reason.startswith(code), exc.value.reason
    return exc.value.reason


OVERRIDE = "\n\ndef _override(x):\n    return True\n"


def test_f1_a_function_the_init_installs_into_common_refuses(tmp_path: Path) -> None:
    init = INIT + "from . import _common as _c" + OVERRIDE + "_c.above = _override\n"
    pkg = _load(tmp_path, {**BASE, "__init__.py": init}, "f1")
    why = _refused("RULE_IDENTITY_UNBOUND", hunt.rule_ast_digest, _rule(pkg))
    assert "._common.above" in why or "_common.above" in why


def test_f1_a_function_the_init_installs_into_a_rule_module_refuses(tmp_path: Path) -> None:
    """The name ``above`` IS imported by rule_a's text, but not this object: refused."""
    init = INIT + OVERRIDE + "rule_a.above = _override\n"
    pkg = _load(tmp_path, {**BASE, "__init__.py": init}, "f1b")
    _refused("RULE_IDENTITY_UNBOUND", hunt.rule_ast_digest, _rule(pkg))


@pytest.mark.parametrize("b_first", [False, True])
def test_f2_a_sibling_overwriting_a_shared_function_refuses(tmp_path: Path, b_first: bool) -> None:
    rule_b = ("from . import _common" + OVERRIDE + "_common.above = _override\n\n\n"
              "def rule(rows):\n    return rows\n")  # fmt: skip
    order = "from . import rule_b\nfrom . import rule_a\n" if b_first else (
        "from . import rule_a\nfrom . import rule_b\n")  # fmt: skip
    files = {**BASE, "rule_b.py": rule_b, "__init__.py": order}
    pkg = _load(tmp_path, files, f"f2{int(b_first)}")
    _refused("RULE_IDENTITY_UNBOUND", hunt.rule_ast_digest, _rule(pkg))
    # rule_b itself binds its own override: its module text is in its identity
    assert hunt.rule_ast_digest(_rule(pkg, "rule_b"))


@pytest.mark.parametrize(("where", "call"), [
    ("rule_a.py", "import importlib\n_x = importlib.import_module('{pkg}._deep')\n"),
    ("_common.py", "_x = __import__('{pkg}._deep')\n"),
    ("_common.py", "import importlib\nfrom . import _deep\nimportlib.reload(_deep)\n"),
    ("rule_a.py", "from importlib import import_module\n\n\ndef _late():\n"
                  "    return import_module('{pkg}._deep')\n"),
])  # fmt: skip
def test_f3_a_dynamic_import_in_scope_refuses(tmp_path: Path, where: str, call: str) -> None:
    tag = f"f3{zlib.crc32((where + call).encode()) % 10_000}"
    files = {**BASE, where: BASE[where] + "\n" + call.format(pkg=f"hrpkg_{tag}")}
    pkg = _load(tmp_path, files, tag)
    _refused("RULE_IDENTITY_DYNAMIC_IMPORT", hunt.rule_ast_digest, _rule(pkg))


def test_imported_names_and_own_definitions_are_bound_not_refused(tmp_path: Path) -> None:
    """The base package: an import from outside (math, a stdlib routine), an import from
    the package (above), and the module's own functions are all bound."""
    extra = "from math import floor\n\n\ndef own(x):\n    return floor(x)\n"
    pkg = _load(tmp_path, {**BASE, "_common.py": BASE["_common.py"] + "\n" + extra}, "ok")
    assert hunt.rule_ast_digest(_rule(pkg))


def test_f1_on_the_real_catalog_an_installed_helper_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The review's real-catalog probe: a ``_close`` override installed into _common (as a
    line appended to hunt_rules/__init__.py would) gave G1 the SAME digest for two
    behaviours. It refuses now; G1 itself still binds (its pin is test_hunt's)."""
    import json as _json

    from sibyl.research import hunt_rules
    from sibyl.research.hunt_rules import _common

    path = Path(__file__).resolve().parent / "fixtures/hunt_weather_w43_attempt3/specs.json"
    spec = _json.loads(path.read_text())["specs"]["G1"]
    rule = hunt_rules.rule_for(spec)
    assert hunt.rule_ast_digest(rule)

    def _close(row: Any) -> Any:  # written HERE, outside the identity's scope
        return row

    monkeypatch.setattr(_common, "_close", _close)
    why = _refused("RULE_IDENTITY_UNBOUND", hunt.rule_ast_digest, rule)
    assert "hunt_rules._common._close" in why


def test_a_rule_module_with_no_shared_imports_is_still_checked(tmp_path: Path) -> None:
    init = INIT + "from . import rule_c" + OVERRIDE + "rule_c.helper = _override\n"
    pkg = _load(tmp_path, {**BASE, "__init__.py": init}, "nc")
    assert hunt.rule_package_imports(f"{pkg.__name__}.rule_c") == []
    _refused("RULE_IDENTITY_UNBOUND", hunt.rule_ast_digest, _rule(pkg, "rule_c"))
