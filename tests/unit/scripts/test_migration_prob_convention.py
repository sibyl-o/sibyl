"""Migration 071 (alpha_event_ledger.prob_convention), pinned without a database.

The real-Postgres half is ``tests/integration/test_prob_convention_pg.py``. This half pins
what must hold even where no DB runs (CI unit job, a Mac worktree):

- the chain position;
- the fail-closed DEFAULT;
- the vocabulary is the SAME set the writer enforces (one drift lock between DDL and code);
- VALIDATE runs outside alembic's transaction, where it cannot hold ACCESS EXCLUSIVE.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

MIGRATION = Path("migrations/versions/071_ael_prob_convention.py")


def _src() -> str:
    return MIGRATION.read_text()


def test_chain_position():
    src = _src()
    assert 'revision: str = "071"' in src
    assert 'down_revision: str | None = "070"' in src


def test_the_default_is_unknown_and_nothing_defaults_to_p_yes():
    src = _src()
    assert "prob_convention TEXT NOT NULL DEFAULT 'unknown'" in src
    assert not re.search(r"DEFAULT\s+'p_yes'", src, re.IGNORECASE)
    assert not re.search(r"DEFAULT\s+'not_p_yes'|DEFAULT\s+'not_probability'", src)


def test_the_ddl_vocabulary_is_the_writers_vocabulary():
    """One drift lock: a value the writer accepts but the CHECK refuses loses the row
    (the INSERT fails, fail-soft); a value the CHECK accepts but the writer never emits
    is a label no code path can produce."""
    from sibyl.learning.prob_convention import ProbConvention

    m = re.search(r"prob_convention IN \(([^)]*)\)", _src())
    assert m, "the vocabulary CHECK is missing"
    ddl = {v.strip().strip("'") for v in m.group(1).split(",")}
    assert ddl == {c.value for c in ProbConvention}


def test_the_provenance_check_exempts_only_unknown():
    src = _src()
    assert "prob_convention = 'unknown' OR prob_convention_basis IS NOT NULL" in src


def test_both_checks_are_added_not_valid():
    src = _src()
    assert src.count("NOT VALID") >= 2


def _autocommit_blocks(tree: ast.AST) -> list[ast.With]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "autocommit_block"
                ):
                    out.append(node)
    return out


def _execute_sql(call: ast.Call) -> str:
    """The SQL text of an ``op.execute(...)`` call (plain or f-string literal parts)."""
    parts: list[str] = []
    for arg in call.args:
        for n in ast.walk(arg):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                parts.append(n.value)
    return "".join(parts)


def _execute_calls(tree: ast.AST) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "execute"
    ]


def test_validate_runs_only_inside_an_autocommit_block():
    """Inside alembic's transaction, VALIDATE would run while the ADD's ACCESS EXCLUSIVE
    is still held, so the scan of a 1.1 GB table would block every writer. Outside it,
    VALIDATE takes SHARE UPDATE EXCLUSIVE, which does not conflict with DML."""
    tree = ast.parse(_src())
    blocks = _autocommit_blocks(tree)
    assert blocks, "no autocommit_block: VALIDATE would hold the ADD's lock"
    inside = {id(n) for b in blocks for n in ast.walk(b)}
    validates = [c for c in _execute_calls(tree) if "VALIDATE CONSTRAINT" in _execute_sql(c)]
    assert len(validates) == 2, "both constraints must be validated"
    for call in validates:
        assert id(call) in inside, "VALIDATE outside the autocommit block"


def test_the_add_is_not_inside_the_autocommit_block():
    """The mirror image: the ADD must stay in the transaction, bounded by lock_timeout."""
    tree = ast.parse(_src())
    inside = {id(n) for b in _autocommit_blocks(tree) for n in ast.walk(b)}
    adds = [c for c in _execute_calls(tree) if "ADD COLUMN" in _execute_sql(c)]
    assert adds and all(id(c) not in inside for c in adds)
