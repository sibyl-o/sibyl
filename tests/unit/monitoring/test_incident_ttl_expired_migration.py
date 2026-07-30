"""Migration 059 + the `ttl_expired` close_reason.

Follow-up to #1544's panel review: TTL-expiry was reusing `auto_resolved`, so the
DB could not distinguish "we OBSERVED recovery" from "we stopped hearing anything
and gave up waiting". That conflation poisons MTTR/postmortem queries and hides
the very blind spot the TTL sweep exists to bound. Sequenced after #1550's
migration 058 (two migrations rooted at 057 would give alembic multiple heads).

These assert the SQL the migration EMITS, captured by stubbing ``op.execute`` —
not the file's source text. An earlier version of this test grepped the source and
failed against a correct migration purely because the constraint name is
f-string-interpolated; asserting emitted SQL tests what actually runs.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# Same convention as test_incident_p1a_migration_chain: loading a migration
# module executes `from alembic import op`, and alembic sits behind the optional
# `db` extra which the CI `test` matrix does not install.
pytest.importorskip("alembic")

_MIGRATION = Path("migrations/versions/059_incidents_ttl_expired_close_reason.py")
_ORIGINAL_REASONS = ("auto_resolved", "operator_resolved", "superseded")


def _load(p: Path):
    spec = importlib.util.spec_from_file_location(p.stem, p)
    m = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(m)
    return m


def _emitted(direction: str) -> list[str]:
    """Run upgrade()/downgrade() with op.execute stubbed; return the SQL emitted."""
    m = _load(_MIGRATION)
    statements: list[str] = []
    m.op = type("_Op", (), {"execute": staticmethod(lambda sql: statements.append(str(sql)))})()
    getattr(m, direction)()
    return statements


def test_059_chains_off_058():
    m = _load(_MIGRATION)
    assert m.revision == "059"
    assert m.down_revision == "058", "must chain off #1550's 058, not 057 (multiple heads)"
    assert callable(m.upgrade) and callable(m.downgrade)


def test_059_upgrade_rebuilds_the_check_with_ttl_expired():
    """Postgres cannot ALTER a CHECK in place — it must be dropped and re-added,
    and every pre-existing value must survive or historical rows go invalid."""
    sql = " ".join(_emitted("upgrade"))
    assert "DROP CONSTRAINT IF EXISTS incidents_close_reason_check" in sql
    assert "ADD CONSTRAINT incidents_close_reason_check" in sql
    assert "ttl_expired" in sql
    for existing in _ORIGINAL_REASONS:
        assert existing in sql, f"{existing} dropped from the rebuilt CHECK"


def test_059_upgrade_sets_a_lock_timeout():
    """A bare ALTER TABLE on a live table can queue behind a long transaction."""
    assert any("lock_timeout" in s for s in _emitted("upgrade"))


def test_059_downgrade_folds_ttl_rows_back_before_narrowing_the_check():
    """Rows already stamped `ttl_expired` would violate the narrower constraint,
    so they must be rewritten BEFORE it is re-added — otherwise the downgrade
    fails on any box that ran a TTL close."""
    statements = _emitted("downgrade")
    sql = " ".join(statements)
    assert "ttl_expired" not in _constraint_clause(statements), (
        "downgrade must not re-add ttl_expired to the CHECK"
    )
    update_idx = next(i for i, s in enumerate(statements) if s.strip().upper().startswith("UPDATE"))
    add_idx = next(i for i, s in enumerate(statements) if "ADD CONSTRAINT" in s)
    assert update_idx < add_idx, "must fold rows BEFORE narrowing the constraint"
    assert "auto_resolved" in sql


def _constraint_clause(statements: list[str]) -> str:
    return " ".join(s for s in statements if "ADD CONSTRAINT" in s)
