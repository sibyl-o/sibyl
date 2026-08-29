"""The wiring audit must not call a registry-wired module 'dark'.

`_is_nonruntime` excludes EVERY `__init__.py` from the runtime set, and
`sibyl/auditing/checks/*.py` are wired solely by `checks/__init__.py` importing
them for their `@register_check` side-effect. So a check module is structurally
invisible to the symbol-import test — all ~48 of them are.

They never surfaced only because none had a test. The first one to gain a test
(`outbox_tripwires.py`, #1845) was reported as "tested but unwired", which is
exactly backwards: having a test made a wired module look dark.

Baselining it as DARK_TOOL/DARK_DEFERRED would have recorded a falsehood. The
exemption is keyed on the decorator that does the wiring, and must stay narrow.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "audit_wiring", Path(__file__).resolve().parents[3] / "scripts" / "audit_wiring.py"
)
_AW = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(_AW)


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "m.py"
    p.write_text(body)
    return p


def test_a_register_check_module_is_wired(tmp_path):
    p = _write(
        tmp_path,
        "from sibyl.auditing.framework import register_check\n"
        "@register_check(surface='s', check_id='c', description='d')\n"
        "def check_thing():\n    return None\n",
    )
    assert _AW._is_registry_wired(p) is True


def test_a_plain_module_is_NOT_exempt(tmp_path):
    """NARROWNESS. The audit must keep its teeth for modules with no route."""
    p = _write(tmp_path, "def helper():\n    return 1\n")
    assert _AW._is_registry_wired(p) is False


def test_a_mere_MENTION_of_the_decorator_is_not_enough(tmp_path):
    """Prose and imports do not wire anything — it must be an applied decorator.
    (Three separate bugs today came from matching text instead of structure.)"""
    p = _write(
        tmp_path,
        '"""This module talks about register_check but does not use it."""\n'
        "from sibyl.auditing.framework import register_check  # noqa: F401\n"
        "def helper():\n    return 1\n",
    )
    assert _AW._is_registry_wired(p) is False


def test_an_unparseable_module_is_not_silently_exempt(tmp_path):
    """Fail closed: a file we cannot read is not evidence of wiring."""
    p = _write(tmp_path, "def broken(:\n")
    assert _AW._is_registry_wired(p) is False


def test_the_real_check_module_is_recognised():
    root = Path(__file__).resolve().parents[3]
    assert _AW._is_registry_wired(root / "src/sibyl/auditing/checks/outbox_tripwires.py") is True


def test_a_TYPE_CHECKING_only_decorator_does_not_count_as_wired(tmp_path):
    """Panel #2020: fail-OPEN, the one direction that matters here.

    A decorator under `if TYPE_CHECKING:` is in the AST but NEVER EXECUTES, so
    a plain `ast.walk` reported the module as registry-wired and exempted it —
    widening exactly the blind spot this audit exists to close. Every other way
    the name-match can be fooled (an aliased import, a decorator held in a
    variable) fails CLOSED: the module is merely reported, which is safe.
    """
    p = tmp_path / "type_checking_only.py"
    p.write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    @register_check\n"
        "    def never_runs(): ...\n"
        "def real_entrypoint(): ...\n"
    )
    assert _AW._is_registry_wired(p) is False


def test_the_else_branch_of_a_TYPE_CHECKING_block_still_counts(tmp_path):
    """The control: `orelse` DOES run at runtime, so pruning must not eat it."""
    p = tmp_path / "runtime_else.py"
    p.write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    pass\n"
        "else:\n"
        "    @register_check\n"
        "    def really_runs(): ...\n"
    )
    assert _AW._is_registry_wired(p) is True
