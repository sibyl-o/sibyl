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

import importlib
import inspect
import sys
import textwrap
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
def _forget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test's packages leave sys.modules as they found it."""
    monkeypatch.setattr(sys, "modules", dict(sys.modules))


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


def test_a_file_rule_outside_any_package_imports_nothing() -> None:
    assert hunt.rule_package_imports(__name__) == []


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
