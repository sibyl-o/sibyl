"""The rule identity is docstring-blind over the whole module (tau rulings, 2026-10-25).

(i)/(ii): ``rule_ast_digest`` and ``rule_digest`` hash the AST with every docstring (the
LEADING string ``Expr`` of a module, class or function body) stripped, so a doc edit is not
a new fingerprint and does not strand a frozen forward test ("rule changed since freeze").
The identity keeps the WHOLE module's (docstring-blind) text: the narrowing that replaced it
with only the code the rule reaches was reverted (tau ruling 2026-10-25) after four
under-coverage probes (ported below). The same-module helper and class identities stay as a
purely ADDITIVE binding on top of the module text. Adding unrelated code to the module DOES
re-key its rules: intended and pinned, until #2716 rules otherwise.

Every case writes a real ``.py`` into ``tmp_path`` and imports it, so ``inspect`` reads a
real file, exactly as ``run_spec --rule <file.py>:<name>`` loads one.
"""

from __future__ import annotations

import importlib.util
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt_cache_key_docblind import PINNED

#: The base rule module. ``rule`` reaches ``_helper`` (directly), ``_deep`` (through
#: ``_helper``), ``CUT`` (read by ``_deep``), ``Box`` (a same-module class whose method reads
#: ``LIMIT``) and ``_PAT`` (a compiled regex read by ``_tick``). ``_unrelated`` and
#: ``OTHER`` are never reached.
BASE = textwrap.dedent('''
    """Module docstring."""
    import re

    CUT = 50
    LIMIT = 3
    OTHER = 7
    _PAT = re.compile(r"T\\d+")


    class Box:
        """Class docstring."""

        def size(self):
            """Method docstring."""
            return LIMIT


    def _deep(x):
        """Deep helper docstring."""
        return x < CUT


    def _helper(x):
        """Helper docstring."""

        def inner(y):
            """Inner docstring."""
            return _deep(y)

        return inner(x)


    def _tick(t):
        return _PAT.fullmatch(t) is not None


    def _unrelated(x):
        """Never called by rule."""
        return x + OTHER


    def rule(rows):
        """Rule docstring."""
        # a comment

        def nested(r):
            """Nested docstring."""
            return _helper(r.quote.yes_ask) and _tick(r.ticker)

        return [(r.ticker, "YES", Box().size()) for r in rows if nested(r)]
''')

_COUNTER = [0]


def _load(tmp_path: Path, src: str, monkeypatch: pytest.MonkeyPatch, attr: str = "rule") -> Any:
    _COUNTER[0] += 1
    name = f"_rule_identity_mod_{_COUNTER[0]}"
    d = tmp_path / name
    d.mkdir()
    path = d / f"{name}.py"
    path.write_text(src)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec.loader.exec_module(mod)
    return getattr(mod, attr)


def _ids(rule: Any) -> tuple[str, str]:
    return hunt.rule_ast_digest(rule), hunt.rule_digest(rule)


def _edit(old: str, new: str) -> str:
    assert BASE.count(old) == 1, old
    return BASE.replace(old, new)


# ── (i)/(ii): docstrings and comments are not the rule ──────────────────────────

DOC_EDITS = {
    "module_doc_changed": ('"""Module docstring."""', '"""Another module docstring."""'),
    "module_doc_removed": ('"""Module docstring."""\n', ""),
    "class_doc_changed": ('"""Class docstring."""', '"""Edited class docstring."""'),
    "class_doc_removed": ('    """Class docstring."""\n', ""),
    "method_doc_changed": ('"""Method docstring."""', '"""Edited method doc."""'),
    "rule_doc_changed": ('"""Rule docstring."""', '"""An edited rule docstring."""'),
    "rule_doc_removed": ('    """Rule docstring."""\n', ""),
    "reached_helper_doc_added": (
        "def _tick(t):\n", 'def _tick(t):\n    """A new docstring."""\n'
    ),
    "nested_doc_changed": ('"""Nested docstring."""', '"""Edited nested docstring."""'),
    "nested_doc_removed": ('        """Nested docstring."""\n', ""),
    "helper_doc_changed": ('"""Helper docstring."""', '"""Edited helper docstring."""'),
    "inner_doc_changed": ('"""Inner docstring."""', '"""Edited inner docstring."""'),
    "deep_doc_changed": ('"""Deep helper docstring."""', '"""Edited deep docstring."""'),
    "comment_changed": ("# a comment", "# a different comment, longer"),
    "comment_added_in_helper": ("    return inner(x)", "    # why\n    return inner(x)"),
}  # fmt: skip


@pytest.mark.parametrize("case", sorted(DOC_EDITS))
def test_a_docstring_or_comment_edit_is_not_a_new_identity(tmp_path, monkeypatch, case) -> None:
    base = _ids(_load(tmp_path, BASE, monkeypatch))
    edited = _ids(_load(tmp_path, _edit(*DOC_EDITS[case]), monkeypatch))
    assert edited == base


#: Code edits INSIDE the rule function: both digests move.
RULE_CODE_EDITS = {
    "string_constant": ('"YES", Box()', '"NO", Box()'),
    "operator": ("if nested(r)]", "if not nested(r)]"),
    "nested_code": ("_helper(r.quote.yes_ask) and", "_helper(r.quote.yes_bid) and"),
    "later_bare_string_in_rule": (
        "    return [(r.ticker,", '    "a bare string, not leading: code"\n    return [(r.ticker,'
    ),
    "later_bare_string_in_nested": (
        "        return _helper(",
        '        "bare, after the docstring: code"\n        return _helper(',
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", sorted(RULE_CODE_EDITS))
def test_a_code_edit_in_the_rule_moves_both_digests(tmp_path, monkeypatch, case) -> None:
    base = _ids(_load(tmp_path, BASE, monkeypatch))
    edited = _ids(_load(tmp_path, _edit(*RULE_CODE_EDITS[case]), monkeypatch))
    assert edited[0] != base[0] and edited[1] != base[1]


def test_only_the_leading_string_is_a_docstring(tmp_path, monkeypatch) -> None:
    """A string that LEADS an ``if``/``for`` body, or follows another statement, is code;
    a function whose body is ONLY a docstring hashes as ``pass`` (the stripped body is
    replaced by ``Pass``: the hash is over ``ast.dump`` text, nothing is compiled)."""
    src = textwrap.dedent('''
        def a(rows):
            """doc"""

        def b(rows):
            """another doc"""

        def c(rows):
            pass

        def d(rows):
            return None

        def e(rows):
            if rows:
                "leads an if body: code"
            return []

        def f(rows):
            if rows:
                "a different if-body string"
            return []
    ''')
    rules = {k: _load(tmp_path, src, monkeypatch, k) for k in "abcdef"}
    digest = {k: hunt.rule_digest(v) for k, v in rules.items()}
    # the name is part of the AST, and the module text is part of the identity, so compare
    # bodies via a renamed twin ALONE in its own module
    defs = {k: "def " + part for k, part in zip("abcdef", src.split("def ")[1:], strict=True)}
    renamed = {k: _load(tmp_path, d.replace(f"def {k}(", "def z("), monkeypatch, "z")
               for k, d in defs.items()}  # fmt: skip
    body = {k: _ids(v) for k, v in renamed.items()}
    assert body["a"] == body["b"] == body["c"]  # docstring-only == pass
    assert body["c"] != body["d"]  # pass vs return None: different code
    assert body["e"] != body["f"]  # a string leading an if body is code
    assert len(set(digest.values())) == 6


# ── end to end: freeze_problems and spec_fingerprint ────────────────────────────


def _frozen(rule: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    from unit.research.test_hunt import CARD
    from unit.research.test_hunt import _spec as harness_spec

    spec = harness_spec()
    spec["signal"] = {**spec["signal"], "rule_digest": hunt.rule_digest(rule)}
    return spec, CARD


def _digest_problems(spec: Any, card: Any, rule: Any) -> list[str]:
    return [p for p in hunt.freeze_problems(spec, card, rule) if "rule_digest" in p]


def test_a_spec_frozen_before_a_doc_edit_still_freezes_after_it(tmp_path, monkeypatch) -> None:
    before = _load(tmp_path, BASE, monkeypatch)
    spec, card = _frozen(before)
    assert _digest_problems(spec, card, before) == []
    fps = {k: hunt.spec_fingerprint(spec, card, before, k) for k in ("validate", "forward")}
    for old, new in DOC_EDITS.values():
        after = _load(tmp_path, _edit(old, new), monkeypatch)
        assert _digest_problems(spec, card, after) == [], (old, new)
        assert {k: hunt.spec_fingerprint(spec, card, after, k) for k in fps} == fps, (old, new)
    code = _load(tmp_path, _edit(*RULE_CODE_EDITS["string_constant"]), monkeypatch)
    assert _digest_problems(spec, card, code) == [
        "signal.rule_digest is not the rule's source digest"
    ]
    assert hunt.spec_fingerprint(spec, card, code, "forward") != fps["forward"]


# ── what the rule reaches: ON TOP OF the whole-module text, a same-module helper or
# class is also bound by its own identity (so the values it loads, e.g. an imported
# constant or a regex, are bound), transitively. Purely additive since the narrowing was
# reverted (tau ruling 2026-10-25).

REACHED_EDITS = {
    "direct_helper": ("    return inner(x)", "    return not inner(x)"),
    "nested_fn_in_helper": ("        return _deep(y)", "        return _deep(y + 1)"),
    "transitive_helper": ("    return x < CUT", "    return x <= CUT"),
    "constant_a_helper_reads": ("CUT = 50", "CUT = 51"),
    "class_method_body": ("        return LIMIT", "        return LIMIT + 1"),
    "constant_a_method_reads": ("LIMIT = 3", "LIMIT = 4"),
    "regex_a_helper_reads": ('_PAT = re.compile(r"T\\d+")', '_PAT = re.compile(r"B\\d+")'),
}  # fmt: skip


@pytest.mark.parametrize("case", sorted(REACHED_EDITS))
def test_editing_reached_code_moves_the_identity(tmp_path, monkeypatch, case) -> None:
    base = _ids(_load(tmp_path, BASE, monkeypatch))
    edited = _ids(_load(tmp_path, _edit(*REACHED_EDITS[case]), monkeypatch))
    assert edited[0] != base[0]
    assert edited[1] == base[1]  # rule_digest is the rule FUNCTION's own text


def test_a_helper_reading_an_imported_constant_is_bound(tmp_path, monkeypatch) -> None:
    """What the helper recursion ADDS over the module text: a constant a reached helper
    imports from another module is in no AST of this module (ADR-032 A17, for helpers)."""
    _lib(tmp_path, monkeypatch, {"_probe_const": "CUT = 50\n"})
    src = textwrap.dedent("""
        from _probe_const import CUT

        def _helper(x):
            return x < CUT

        def rule(rows):
            return [r for r in rows if _helper(r)]
    """)
    base = hunt.rule_ast_digest(_load(tmp_path, src, monkeypatch))
    _lib(tmp_path, monkeypatch, {"_probe_const": "CUT = 90\n"})
    edited = _load(tmp_path, src, monkeypatch)
    assert edited([70]) == [70]  # the new value is live
    assert hunt.rule_ast_digest(edited) != base


def test_a_recursive_helper_pair_terminates_and_is_bound(tmp_path, monkeypatch) -> None:
    src = textwrap.dedent("""
        LIMIT = {n}

        def _even(n):
            return n <= 0 or _odd(n - 1)

        def _odd(n):
            return n > 0 and _even(n - 1) and n < LIMIT

        def rule(rows):
            return [(r.ticker, "YES", 1) for r in rows if _even(r.quote.yes_ask)]
    """)
    a = hunt.rule_ast_digest(_load(tmp_path, src.format(n=5), monkeypatch))
    assert a == hunt.rule_ast_digest(_load(tmp_path, src.format(n=5), monkeypatch))
    assert a != hunt.rule_ast_digest(_load(tmp_path, src.format(n=6), monkeypatch))


def test_another_modules_function_is_outside_the_identity(tmp_path, monkeypatch) -> None:
    """The coverage boundary is the rule's own module, as the old whole-module text was:
    a function imported from another module is skipped (its code is not a value), so an
    edit to it is not a new identity. Pinned: widening it is a ruling, not a refactor."""
    monkeypatch.syspath_prepend(str(tmp_path))
    lib = "_rule_identity_lib"
    src = f"from {lib} import cut\n\ndef rule(rows):\n    return [r for r in rows if cut(r)]\n"
    digests = []
    try:
        for cut in (50, 90):
            (tmp_path / f"{lib}.py").write_text(f"def cut(x):\n    return x < {cut}\n")
            sys.modules.pop(lib, None)
            importlib.invalidate_caches()
            rule = _load(tmp_path, src, monkeypatch)
            assert rule.__globals__["cut"](70) is (70 < cut)  # the edit is live
            digests.append(hunt.rule_ast_digest(rule))
    finally:
        sys.modules.pop(lib, None)
    assert digests[0] == digests[1]


def test_a_regex_without_a_text_pattern_refuses(tmp_path, monkeypatch) -> None:
    src = (
        "import re\n_P = re.compile(rb'x')\n\ndef rule(rows):\n    return [r for r in rows if _P]\n"
    )
    with pytest.raises(SpecRefused, match="JSON"):
        hunt.rule_ast_digest(_load(tmp_path, src, monkeypatch))


# ── the narrowing reverted (tau ruling 2026-10-25): the whole module's text is code ──
# The reviewer's probes against the narrow identity. Each edit below changes what the rule
# DOES and sits in the rule's own module, so the whole-module (docstring-blind) text binds
# it. The narrow identity bound none of them (under-coverage, the dangerous side).

_FOREIGN_DECO = "def deco(f):\n    def g(*a, **k):\n        return f(*a, **k)\n    return g\n"


def _lib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
    """Write other-module files on ``sys.path`` (each one imported fresh)."""
    monkeypatch.syspath_prepend(str(tmp_path))
    for name, text in files.items():
        (tmp_path / f"{name}.py").write_text(text)
        monkeypatch.delitem(sys.modules, name, raising=False)
    importlib.invalidate_caches()


def _moves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, a: str, b: str, rows: Any) -> None:
    rule_a = _load(tmp_path, a, monkeypatch)
    rule_b = _load(tmp_path, b, monkeypatch)
    assert rule_a(rows) != rule_b(rows)  # the edit changes behaviour
    assert hunt.rule_ast_digest(rule_a) != hunt.rule_ast_digest(rule_b)


def test_probe1_a_helper_under_a_foreign_plain_decorator_is_bound(tmp_path, monkeypatch) -> None:
    """Probe 1: another module's NON-wraps decorator hides a same-module helper (the global
    is the foreign wrapper, so nothing reaches the helper's code but the module text)."""
    _lib(tmp_path, monkeypatch, {"_probe_deco1": _FOREIGN_DECO})
    src = textwrap.dedent("""
        from _probe_deco1 import deco

        @deco
        def helper(x):
            return x + 1

        def rule(rows):
            return [helper(r) for r in rows]
    """)
    _moves(tmp_path, monkeypatch, src, src.replace("x + 1", "x - 1000"), [1, 2])


IMPORT_SWAPS = {
    "from_import_as": ("from _probe_m1 import f as h", "from _probe_m2 import f as h"),
    "module_alias": ("import math as m", "import _probe_m3 as m"),
}


@pytest.mark.parametrize("case", sorted(IMPORT_SWAPS))
def test_probe2_swapping_what_a_name_imports_moves_the_identity(
    tmp_path, monkeypatch, case
) -> None:
    """Probe 2: the import statement is this module's code. Swapping which object a name is
    bound to (``from m1 import f as h`` -> ``m2``; ``import math as m`` -> another module)
    changes the rule; the narrow identity skipped modules and other modules' functions."""
    _lib(tmp_path, monkeypatch, {
        "_probe_m1": "def f(x):\n    return x + 1\n",
        "_probe_m2": "def f(x):\n    return -x\n",
        "_probe_m3": "def floor(x):\n    return x * 99\n",
    })  # fmt: skip
    src = textwrap.dedent("""
        import math as m
        from _probe_m1 import f as h

        def rule(rows):
            return [(h(r), m.floor(r)) for r in rows]
    """)
    old, new = IMPORT_SWAPS[case]
    assert src.count(old) == 1
    _moves(tmp_path, monkeypatch, src, src.replace(old, new), [1.5, 2.5])


def test_probe3_a_method_under_a_foreign_plain_decorator_is_bound(tmp_path, monkeypatch) -> None:
    """Probe 3: a same-module class's method wrapped by another module's non-wraps
    decorator. The class member is the foreign wrapper, so the constant the method reads
    was bound by nothing but the module text."""
    _lib(tmp_path, monkeypatch, {"_probe_deco3": _FOREIGN_DECO})
    src = textwrap.dedent("""
        from _probe_deco3 import deco

        LIMIT = 3

        class K:
            @deco
            def ok(self, x):
                return x > LIMIT

        def rule(rows):
            return [r for r in rows if K().ok(r)]
    """)
    _moves(tmp_path, monkeypatch, src, src.replace("LIMIT = 3", "LIMIT = 300"), [4, 400])


POST_HOC_WRITES = {
    "class_attribute": (
        "class K:\n    T = 0\n\n    def ok(self, x):\n        return x > self.T\n\n\nK.T = {v}\n\n\n"
        "def rule(rows):\n    return [r for r in rows if K().ok(r)]\n",
        (5, 50), [10],
    ),
    "class_dict_item": (
        "class K:\n    TABLE = {{}}\n\n\nK.TABLE['a'] = {v}\n\n\n"
        "def rule(rows):\n    return [K.TABLE.get(r, 0) for r in rows]\n",
        (1, 2), ["a"],
    ),
    "function_attribute": (
        "def helper(x):\n    return helper.k * x\n\n\nhelper.k = {v}\n\n\n"
        "def rule(rows):\n    return [helper(r) for r in rows]\n",
        (1, -7), [1],
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", sorted(POST_HOC_WRITES))
def test_probe4_a_module_level_write_after_a_definition_is_bound(
    tmp_path, monkeypatch, case
) -> None:
    """Probe 4: a module-level attribute write AFTER a definition (``K.T = 5``,
    ``K.TABLE['a'] = 1``, ``helper.k = 1``) is in no definition's text: it is module code."""
    src, (a, b), rows = POST_HOC_WRITES[case]
    _moves(tmp_path, monkeypatch, src.format(v=a), src.format(v=b), rows)


def test_adding_unrelated_code_to_the_module_moves_the_identity(tmp_path, monkeypatch) -> None:
    """INTENDED, pinned (tau ruling 2026-10-25, the narrowing reverted): the identity binds
    the whole docstring-blind module text, so adding an unrelated rule, constant, helper or
    class DOES re-key every rule in that module (over-coverage, the safe side). Narrowing
    it again is #2716's work and needs its own ruling: do not re-narrow
    silently by flipping this test."""
    from unit.research.test_hunt import CARD
    from unit.research.test_hunt import _spec as harness_spec

    spec = harness_spec()
    before = _load(tmp_path, BASE, monkeypatch)
    for addition in (
        "\n\ndef other_rule(rows):\n    return [(r.ticker, 'NO', 2) for r in rows]\n",
        "\n\nNEW_CONSTANT = 99\n",
        "\n\ndef _new_helper(x):\n    return x * OTHER\n",
        "\n\nclass Other:\n    X = 1\n",
    ):
        after = _load(tmp_path, BASE + addition, monkeypatch)
        assert hunt.rule_ast_digest(after) != hunt.rule_ast_digest(before), addition
        assert hunt.rule_digest(after) == hunt.rule_digest(before)  # the rule FUNCTION's text
        assert hunt.spec_fingerprint(spec, CARD, after, "forward") != hunt.spec_fingerprint(
            spec, CARD, before, "forward"
        )


def test_editing_unreached_module_code_moves_the_identity(tmp_path, monkeypatch) -> None:
    """INTENDED (the narrowing reverted): an edit to module code the rule never calls still
    moves ``rule_ast_digest`` (over-coverage); ``rule_digest`` stays the rule's own text."""
    base = _ids(_load(tmp_path, BASE, monkeypatch))
    for old, new in (("    return x + OTHER", "    return x - OTHER"), ("OTHER = 7", "OTHER = 8")):
        edited = _ids(_load(tmp_path, _edit(old, new), monkeypatch))
        assert edited[0] != base[0] and edited[1] == base[1], old


# ── review fold F1: a same-module decorator's wrapper is code the rule runs ─────────
# (the reviewer's probe cases A and A2: ``functools.wraps`` copies ``__wrapped__``, so
# ``inspect.unwrap``/``inspect.getsource`` see only the innermost function and the
# wrapper's body was bound by nothing)

_TWICE = textwrap.dedent("""
    import functools

    def twice(f):
        @functools.wraps(f)
        def w(rows):
            \"\"\"Wrapper docstring.\"\"\"
            return f(rows) * 2
        return w
""")
WRAPPED = {
    # A: the decorator wraps a HELPER the rule reaches
    "helper": _TWICE
    + textwrap.dedent("""
        @twice
        def helper(rows):
            \"\"\"Helper docstring.\"\"\"
            return [r for r in rows if r > 1]

        def rule(rows):
            return helper(rows)
    """),
    # A2: the decorator wraps the RULE itself
    "rule": _TWICE
    + textwrap.dedent("""
        @twice
        def rule(rows):
            \"\"\"Rule docstring.\"\"\"
            return [r for r in rows if r > 1]
    """),
}


@pytest.mark.parametrize("case", sorted(WRAPPED))
def test_a_same_module_wrapper_edit_moves_the_identity(tmp_path, monkeypatch, case) -> None:
    src = WRAPPED[case]
    base = _load(tmp_path, src, monkeypatch)
    edited = _load(tmp_path, src.replace("f(rows) * 2", "f(rows) * 3"), monkeypatch)
    assert base([1, 2, 3]) != edited([1, 2, 3])  # the edit changes behaviour
    assert hunt.rule_ast_digest(edited) != hunt.rule_ast_digest(base)
    if case == "rule":  # the declared digest covers every Python layer of the rule
        assert hunt.rule_digest(edited) != hunt.rule_digest(base)


@pytest.mark.parametrize("case", sorted(WRAPPED))
def test_a_wrapped_functions_body_edit_still_moves_the_identity(
    tmp_path, monkeypatch, case
) -> None:
    src = WRAPPED[case]
    base = _load(tmp_path, src, monkeypatch)
    edited = _load(tmp_path, src.replace("if r > 1]", "if r > 2]"), monkeypatch)
    assert hunt.rule_ast_digest(edited) != hunt.rule_ast_digest(base)
    if case == "rule":
        assert hunt.rule_digest(edited) != hunt.rule_digest(base)


@pytest.mark.parametrize("case", sorted(WRAPPED))
def test_a_wrapper_or_wrapped_docstring_edit_moves_nothing(tmp_path, monkeypatch, case) -> None:
    src = WRAPPED[case]
    base = _ids(_load(tmp_path, src, monkeypatch))
    for old in ('"""Wrapper docstring."""', '"""Helper docstring."""', '"""Rule docstring."""'):
        if old in src:
            edited = src.replace(old, old[:-3] + ' edited\n    more"""')
            assert _ids(_load(tmp_path, edited, monkeypatch)) == base, old


def test_a_wrapped_rule_binds_its_layers_innermost_out(tmp_path, monkeypatch) -> None:
    """``rule_digest`` of an undecorated rule is the one layer's AST digest (unchanged), and
    a decorated rule's is over every Python layer, innermost first."""
    import hashlib
    import inspect

    rule = _load(tmp_path, WRAPPED["rule"], monkeypatch)
    inner = hunt._ast_text(inspect.getsource(rule.__wrapped__.__code__))
    outer = hunt._ast_text(inspect.getsource(rule.__code__))
    assert inner != outer
    assert hunt.rule_digest(rule) == hashlib.sha256(f"{inner}\n{outer}".encode()).hexdigest()
    plain = _load(tmp_path, "def rule(rows):\n    return rows\n", monkeypatch)
    one = hunt._ast_text(inspect.getsource(plain))
    assert hunt.rule_digest(plain) == hashlib.sha256(one.encode()).hexdigest()


def test_a_layer_reached_only_through_wrapped_is_bound(tmp_path, monkeypatch) -> None:
    """A wrapper that does NOT close over the function it wraps (it calls it through its own
    ``__wrapped__``): the inner layer is reached by no closure cell and no global, only by
    the ``__wrapped__`` chain, which the identity binds."""
    src = textwrap.dedent("""
        def deco(f):
            def w(rows):
                return w.__wrapped__(rows)
            w.__wrapped__ = f
            return w

        def _make(k):
            def inner(rows):
                return [r for r in rows if r > k]
            return inner

        rule = deco(_make(1))
    """)
    base = _load(tmp_path, src, monkeypatch)
    edited = _load(tmp_path, src.replace("_make(1)", "_make(2)"), monkeypatch)
    assert base([1, 2, 3]) != edited([1, 2, 3])
    assert hunt.rule_ast_digest(edited) != hunt.rule_ast_digest(base)


LRU = textwrap.dedent("""
    import functools

    @functools.lru_cache(maxsize=8)
    def c(x):
        \"\"\"Cached helper docstring.\"\"\"
        return x + 1

    def rule(rows):
        return [r for r in rows if c(r) > 2]
""")


def test_an_lru_cache_helper_is_bound_through_its_library_wrapper(tmp_path, monkeypatch) -> None:
    """``functools.lru_cache``'s wrapper is another module's (C) object with no source: it is
    bound by its type name only (no cache parameters read off the object), and the function
    it wraps by its identity, whose source text starts at its decorator line: so a doc edit
    moves nothing, while a body edit or a decorator-argument edit moves the identity."""
    base = _ids(_load(tmp_path, LRU, monkeypatch))
    doc = LRU.replace('"""Cached helper docstring."""', '"""Edited."""')
    assert _ids(_load(tmp_path, doc, monkeypatch)) == base
    deco = _ids(_load(tmp_path, LRU.replace("maxsize=8", "maxsize=16"), monkeypatch))
    assert deco[0] != base[0]
    body = _ids(_load(tmp_path, LRU.replace("x + 1", "x + 2"), monkeypatch))
    assert body[0] != base[0]


def test_another_modules_python_wrapper_is_outside_the_identity(tmp_path, monkeypatch) -> None:
    """A Python decorator imported from ANOTHER module that wraps a same-module helper keeps
    today's boundary: the wrapper layer is bound by its type name, not its code, and the
    same-module function it wraps by its identity."""
    monkeypatch.syspath_prepend(str(tmp_path))
    lib = "_rule_identity_wraplib"
    src = textwrap.dedent(f"""
        from {lib} import deco

        @deco
        def helper(rows):
            return [r for r in rows if r > 1]

        def rule(rows):
            return helper(rows)
    """)
    lib_src = textwrap.dedent("""
        import functools

        def deco(f):
            @functools.wraps(f)
            def w(rows):
                return f(rows) * {k}
            return w
    """)
    digests = []
    try:
        for k in (2, 3):
            (tmp_path / f"{lib}.py").write_text(lib_src.format(k=k))
            sys.modules.pop(lib, None)
            importlib.invalidate_caches()
            digests.append(hunt.rule_ast_digest(_load(tmp_path, src, monkeypatch)))
        edited = src.replace("if r > 1]", "if r > 2]")
        moved = hunt.rule_ast_digest(_load(tmp_path, edited, monkeypatch))
    finally:
        sys.modules.pop(lib, None)
    assert digests[0] == digests[1]
    assert moved != digests[1]


# ── review fold F2: a docstring READ AS DATA is behaviour the identity cannot see ──
# (the reviewer's probe cases B and G). Fail closed: the identity is docstring-blind by
# ruling, so a rule whose walked code loads ``__doc__`` as an attribute is refused.

DOC_READS = {
    # B: a helper reads its own docstring
    "helper_attr": '''
        def helper(rows):
            """2"""
            return [r * int(helper.__doc__) for r in rows]

        def rule(rows):
            return helper(rows)
    ''',
    # G: a method reads its class's docstring through self
    "method_self": '''
        class K:
            """2"""
            def m(self):
                return int(self.__doc__)

        def rule(rows):
            return [r * K().m() for r in rows]
    ''',
    "method_class": '''
        class K:
            """2"""
            def m(self):
                return int(K.__doc__)

        def rule(rows):
            return [r * K().m() for r in rows]
    ''',
    "rule_getattr_literal": '''
        def helper(rows):
            """2"""
            return rows

        def rule(rows):
            return [r * int(getattr(helper, "__doc__")) for r in rows]
    ''',
    "rule_nested_attr": '''
        def helper(rows):
            """2"""
            return rows

        def rule(rows):
            def inner(r):
                return r * int(helper.__doc__)
            return [inner(r) for r in rows]
    ''',
    "class_scope_name": '''
        class K:
            """2"""
            N = int(__doc__)

        def rule(rows):
            return [r * K.N for r in rows]
    ''',
    "wrapper_layer": '''
        import functools

        def deco(f):
            @functools.wraps(f)
            def w(rows):
                return f(rows) * int(w.__doc__)
            return w

        @deco
        def rule(rows):
            """2"""
            return rows
    ''',
}


@pytest.mark.parametrize("case", sorted(DOC_READS))
def test_a_docstring_read_as_data_refuses(tmp_path, monkeypatch, case) -> None:
    rule = _load(tmp_path, textwrap.dedent(DOC_READS[case]), monkeypatch)
    with pytest.raises(SpecRefused, match=r"reads a docstring \(__doc__\) as data"):
        hunt.rule_ast_digest(rule)


def test_the_module_docstring_read_through_a_global_is_bound_by_value(
    tmp_path, monkeypatch
) -> None:
    """Probe case C: ``__doc__`` loaded as a GLOBAL is the module's docstring, a string
    constant the identity binds by value (no refusal; an edit moves the identity)."""
    src = '"""2"""\n\ndef rule(rows):\n    return [r * int(__doc__) for r in rows]\n'
    base = hunt.rule_ast_digest(_load(tmp_path, src, monkeypatch))
    edited = hunt.rule_ast_digest(_load(tmp_path, src.replace('"""2"""', '"""3"""'), monkeypatch))
    assert base != edited


#: Probe case H: every docstring kind at once, including a property, a staticmethod, a
#: nested function and an lru_cache helper. A pure doc edit moves nothing.
OVER = textwrap.dedent('''
    """mod"""
    import functools

    class K:
        """cls"""
        @property
        def p(self):
            """prop"""
            return 2

        @staticmethod
        def s():
            """st"""
            return 1

    def h(x):
        """h"""
        def inner():
            """inner"""
            return x
        return inner()

    @functools.lru_cache
    def c(x):
        """c"""
        return x

    def rule(rows):
        """rule"""
        return [h(r) * K().p * K.s() + c(1) for r in rows]
''')


def test_every_docstring_kind_edited_at_once_moves_nothing(tmp_path, monkeypatch) -> None:
    edited = OVER
    for doc in ('"""mod"""', '"""cls"""', '"""prop"""', '"""st"""', '"""h"""', '"""inner"""',
                '"""c"""', '"""rule"""'):  # fmt: skip
        assert edited.count(doc) == 1, doc
        edited = edited.replace(doc, doc[:-3] + ' edited\n    more"""')
    assert _ids(_load(tmp_path, edited, monkeypatch)) == _ids(_load(tmp_path, OVER, monkeypatch))


# ── SCOPE GUARD: the calibration key did not move ───────────────────────────────


def test_the_statistic_code_digest_did_not_move() -> None:
    # pinned so an accidental touch of the calibration key fails loudly (tau/0c 2026-10-25);
    # docstring-blind since #2713, which re-pinned it once (test_hunt_cache_key_docblind)
    assert hunt.statistic_code_digest() == PINNED["statistic"]
