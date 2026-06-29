"""Migration 045 (operator_override_audit) up/down shape test (ADR-021 PR-D).

A live up/down round-trip needs devdb01 (the integration path). This unit-level
test exercises ``upgrade()`` / ``downgrade()`` against a mocked ``alembic.op``
(injected into ``sys.modules`` so the suite needs no alembic install — mirroring how
``test_migration_health.py`` stays dependency-free), pinning: the revision chain
(045 → 044), that upgrade creates the table + the non-empty-justification CHECK +
index, and that downgrade drops it.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

MIG_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "045_operator_override_audit.py"
)


def _load_migration() -> tuple[object, MagicMock]:
    """Load the migration with a fake ``alembic.op``; returns (module, op_mock)."""
    op_mock = MagicMock()
    saved = sys.modules.get("alembic")
    fake = types.ModuleType("alembic")
    fake.op = op_mock  # type: ignore[attr-defined]
    sys.modules["alembic"] = fake
    try:
        spec = importlib.util.spec_from_file_location("mig045", MIG_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)
    return mod, op_mock


def _executed_sql(op_mock: MagicMock) -> str:
    return " ".join(str(c.args[0]) for c in op_mock.execute.call_args_list)


def test_revision_chain() -> None:
    mod, _ = _load_migration()
    assert mod.revision == "045"
    assert mod.down_revision == "044"


def test_upgrade_creates_table_with_check() -> None:
    mod, op_mock = _load_migration()
    mod.upgrade()
    sql = _executed_sql(op_mock)
    assert "CREATE TABLE IF NOT EXISTS operator_override_audit" in sql
    assert "justification" in sql
    assert "CHECK" in sql  # non-empty justification enforced at the DB layer
    assert "ix_ooa_domain_model" in sql


def test_downgrade_drops_table() -> None:
    mod, op_mock = _load_migration()
    mod.downgrade()
    sql = _executed_sql(op_mock)
    assert "DROP TABLE IF EXISTS operator_override_audit" in sql
