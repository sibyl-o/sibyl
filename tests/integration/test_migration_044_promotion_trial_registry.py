"""Real-PG up/down round-trip for migration 044 (promotion_trial_registry, PR-C).

Hermetic: runs the migration's ``upgrade()`` then ``downgrade()`` inside ONE
transaction that is rolled back, so the shared dev DB is left untouched regardless
of its starting alembic revision. Asserts the round-trip property — the
``promotion_trial_registry`` table is PRESENT after upgrade and ABSENT after
downgrade — catching a typo'd CREATE/DROP or a non-reversible migration before deploy.

Skips cleanly when devdb / sqlalchemy / alembic are unavailable.

Run: ``uv run --extra db --extra dev pytest \
  tests/integration/test_migration_044_promotion_trial_registry.py -m integration -o "addopts=" -q``
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.db]

_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "044_promotion_trial_registry.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("mig044_rt", _MIGRATION)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def sa_connection():
    sa = pytest.importorskip("sqlalchemy")
    pytest.importorskip("alembic")
    try:
        from sibyl.db import SibylDatabaseConfig
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {e}")

    cfg = SibylDatabaseConfig.from_env()
    url = sa.URL.create(
        "postgresql+psycopg2",
        username=cfg.user,
        password=cfg.password,
        host=cfg.host,
        port=cfg.port,
        database=cfg.dbname,
    )
    try:
        engine = sa.create_engine(url)
        conn = engine.connect()
        conn.execute(sa.text("SELECT 1"))
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {e}")
    try:
        yield conn
    finally:
        conn.close()
        engine.dispose()


def _table_present(conn) -> bool:
    import sqlalchemy as sa

    return (
        conn.execute(sa.text("SELECT to_regclass('public.promotion_trial_registry')")).scalar()
        is not None
    )


def test_migration_044_up_down_round_trip(sa_connection):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    conn = sa_connection
    mig = _load_migration()
    try:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
            assert _table_present(conn), "promotion_trial_registry absent after upgrade()"
            mig.downgrade()
            assert not _table_present(conn), "promotion_trial_registry present after downgrade()"
    finally:
        conn.rollback()


def test_migration_044_revision_metadata():
    mig = _load_migration()
    assert mig.revision == "044"
    assert mig.down_revision == "043"
