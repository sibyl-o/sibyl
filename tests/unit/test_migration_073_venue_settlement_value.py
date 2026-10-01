"""Migration 073 (venue_determination.venue_settlement_value) up/down shape test (#2393).

``alembic.op`` is stubbed through ``sys.modules`` (CI's unit job has no alembic; never
importorskip), as ``test_migration_045_operator_override_audit.py`` does. The live round
trip on Postgres is ``tests/integration/test_venue_determination_settlement_value.py``.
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
    / "073_venue_determination_settlement_value.py"
)


def _load_migration() -> tuple[object, MagicMock]:
    op_mock = MagicMock()
    saved = sys.modules.get("alembic")
    fake = types.ModuleType("alembic")
    fake.op = op_mock  # type: ignore[attr-defined]
    sys.modules["alembic"] = fake
    try:
        spec = importlib.util.spec_from_file_location("mig073", MIG_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)
    return mod, op_mock


def _statements(op_mock: MagicMock) -> list[str]:
    return [" ".join(str(c.args[0]).split()) for c in op_mock.execute.call_args_list]


def test_revision_chain() -> None:
    mod, _ = _load_migration()
    assert (mod.revision, mod.down_revision) == ("073", "072")


def test_upgrade_adds_one_nullable_text_column_and_nothing_else() -> None:
    mod, op_mock = _load_migration()
    mod.upgrade()
    assert _statements(op_mock) == [
        "SET lock_timeout = '10s'",
        "ALTER TABLE venue_determination ADD COLUMN IF NOT EXISTS venue_settlement_value TEXT",
    ]


def test_downgrade_drops_exactly_that_column() -> None:
    mod, op_mock = _load_migration()
    mod.downgrade()
    assert _statements(op_mock) == [
        "ALTER TABLE venue_determination DROP COLUMN IF EXISTS venue_settlement_value"
    ]


def test_the_round_trip_restores_the_shape() -> None:
    """Upgrade then downgrade touches the same one column, both ways idempotent."""
    mod, op_mock = _load_migration()
    mod.upgrade()
    mod.downgrade()
    sql = _statements(op_mock)
    added = [s for s in sql if "ADD COLUMN IF NOT EXISTS venue_settlement_value" in s]
    dropped = [s for s in sql if "DROP COLUMN IF EXISTS venue_settlement_value" in s]
    assert (len(added), len(dropped)) == (1, 1)
    assert not any("UPDATE" in s or "DEFAULT" in s or "NOT NULL" in s for s in sql)
