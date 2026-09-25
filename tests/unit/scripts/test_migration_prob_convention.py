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


def _executed_sql(function: str | None = None) -> str:
    """ONLY the SQL the migration executes (``op.execute`` arguments), whitespace-flattened.

    Never assert DDL against ``_src()``. The module docstring quotes the DDL, so a
    whole-file search is satisfied by the documentation after the SQL itself has been
    weakened. #2330 round 2's sweep proved it: `CHECK (... basis IS NOT NULL)` SURVIVED a
    source-level pin that the docstring kept green.
    """
    tree = ast.parse(_src())
    scope = _function(tree, function) if function else tree
    flat = " ".join(" ".join(_ordered_sql(scope)).split())
    return re.sub(r"\s+\)", ")", re.sub(r"\(\s+", "(", flat))  # "( x )" -> "(x)"


def test_chain_position():
    src = _src()
    assert 'revision: str = "071"' in src
    assert 'down_revision: str | None = "070"' in src


def test_the_default_is_unknown_and_nothing_defaults_to_p_yes():
    sql = _executed_sql("upgrade")
    assert "prob_convention TEXT NOT NULL DEFAULT 'unknown'" in sql
    assert not re.search(r"DEFAULT\s+'p_yes'", sql, re.IGNORECASE)
    assert not re.search(r"DEFAULT\s+'not_p_yes'|DEFAULT\s+'not_probability'", sql)


def test_the_ddl_vocabulary_is_the_writers_vocabulary():
    """One drift lock: a value the writer accepts but the CHECK refuses loses the row
    (the INSERT fails, fail-soft); a value the CHECK accepts but the writer never emits
    is a label no code path can produce."""
    from sibyl.learning.prob_convention import ProbConvention

    m = re.search(r"prob_convention IN \(([^)]*)\)", _executed_sql("upgrade"))
    assert m, "the vocabulary CHECK is missing"
    ddl = {v.strip().strip("'") for v in m.group(1).split(",")}
    assert ddl == {c.value for c in ProbConvention}


def test_the_provenance_check_exempts_only_unknown_and_refuses_a_blank_basis():
    """#2330 round 1: `basis IS NOT NULL` admitted '' and '   ' (the survivor
    `OR basis = ''` changed nothing). A basis must carry a non-blank reason, and
    'blank' includes tabs and newlines, not only spaces."""
    flat = _executed_sql("upgrade")
    assert (
        "prob_convention = 'unknown' OR "
        "(prob_convention_basis IS NOT NULL AND prob_convention_basis ~ '[^[:space:]]')"
    ) in flat
    # Not btrim: btrim(text) trims only SPACES, so a tab basis passed it (dev DB, measured).
    assert "btrim(prob_convention_basis)" not in flat


def test_both_checks_are_added_not_valid():
    sql = _executed_sql("upgrade")
    for name in ("{_VALID}", "{_BASIS}"):
        start = sql.find(f"ADD CONSTRAINT {name}")
        assert start != -1, name
        end = sql.find(";", start)
        assert sql[start:end].rstrip().endswith("NOT VALID"), f"{name} is added VALIDATING"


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
    """The SQL text of an ``op.execute(...)`` call. f-string interpolations render as
    ``{name}`` so a statement's shape (e.g. ``ADD CONSTRAINT {_VALID}``) stays visible."""

    def render(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(render(v) for v in node.values)
        if isinstance(node, ast.FormattedValue):
            return "{" + ast.unparse(node.value) + "}"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return render(node.left) + render(node.right)
        return ""

    return "".join(render(arg) for arg in call.args)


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


# --- #2330 round 1: the lock bounds and the idempotency are PINNED, not assumed ---------


def _function(tree: ast.AST, name: str) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"no {name}()")


def _ordered_sql(fn: ast.AST) -> list[str]:
    calls = sorted(_execute_calls(fn), key=lambda c: (c.lineno, c.col_offset))
    return [_execute_sql(c) for c in calls]


def test_the_upgrade_transaction_bounds_its_lock_wait_before_any_ddl():
    """Survivors: the upgrade's `SET LOCAL lock_timeout` deleted, and '3s' -> '30s'. The
    ADD's ACCESS EXCLUSIVE queue blocks every settle-path writer while it waits."""
    sql = _ordered_sql(_function(ast.parse(_src()), "upgrade"))
    assert sql[0] == "SET LOCAL lock_timeout = '3s'", sql[0]
    assert "ALTER TABLE" in sql[1], "the timeout must precede the first DDL"


def test_the_downgrade_bounds_its_lock_wait_before_any_ddl():
    sql = _ordered_sql(_function(ast.parse(_src()), "downgrade"))
    assert sql[0] == "SET LOCAL lock_timeout = '3s'", sql[0]
    assert "DROP COLUMN" in sql[1]


def test_validate_runs_under_its_own_session_lock_timeout():
    """`SET LOCAL` dies with the transaction the autocommit block commits, so VALIDATE
    needs its own bound, set before it and reset after it (session scope outlives the
    block otherwise)."""
    tree = ast.parse(_src())
    (block,) = _autocommit_blocks(tree)
    sql = _ordered_sql(block)
    assert sql[0] == "SET lock_timeout = '3s'", sql
    assert all("VALIDATE CONSTRAINT" in s for s in sql[1:3]), sql
    assert sql[-1] == "RESET lock_timeout", sql
    tries = [n for n in ast.walk(block) if isinstance(n, ast.Try)]
    assert tries and any(
        "RESET lock_timeout" in _execute_sql(c)
        for t in tries
        for f in t.finalbody
        for c in _execute_calls(f)
    ), "the RESET must run even when a VALIDATE raises"


def test_the_upgrade_is_idempotent_by_construction():
    """Survivor: `IF NOT EXISTS` removed. A VALIDATE failure leaves step 1 committed and
    the revision unstamped; the operator's re-run must skip what exists."""
    upgrade_sql = _executed_sql("upgrade")
    assert "ADD COLUMN IF NOT EXISTS prob_convention TEXT NOT NULL DEFAULT 'unknown'" in upgrade_sql
    assert "ADD COLUMN IF NOT EXISTS prob_convention_basis TEXT" in upgrade_sql
    for name in ("{_VALID}", "{_BASIS}"):
        guard = upgrade_sql.find(f"AND conname = '{name}'")
        add = upgrade_sql.find(f"ADD CONSTRAINT {name}")
        assert -1 < guard < add, f"ADD CONSTRAINT {name} is not behind its pg_constraint guard"


def test_the_docstring_cannot_satisfy_a_ddl_pin():
    """The regression that made S4 survive, pinned: the provenance clause the tests check
    appears in the DOCSTRING too, so the pin must be reading the executed SQL."""
    doc = ast.get_docstring(ast.parse(_src())) or ""
    flat_doc = re.sub(r"\s+\)", ")", re.sub(r"\(\s+", "(", " ".join(doc.split())))
    clause = "prob_convention_basis IS NOT NULL AND prob_convention_basis ~ '[^[:space:]]'"
    assert clause in flat_doc, "precondition: the docstring quotes the DDL"
    assert clause in _executed_sql("upgrade")
    assert _executed_sql() != flat_doc
