"""Real-PG up/down round-trip for migration 043 (low_sample, ADR-021 PR-B).

Hermetic: runs the migration's ``upgrade()`` then ``downgrade()`` inside ONE
transaction that is rolled back, so the shared dev DB is left untouched regardless
of its starting alembic revision. Asserts the round-trip property — the
``low_sample`` column is PRESENT after upgrade and ABSENT after downgrade — which
catches a typo'd ADD/DROP or a non-reversible migration before deploy.

Skips cleanly when devdb / sqlalchemy / alembic are unavailable.

Run: ``uv run --extra db --extra dev pytest tests/integration/test_migration_043_low_sample.py \
  -m integration -o "addopts=" -q``
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.db]

_MIGRATION = (
    Path(__file__).resolve().parents[2] / "migrations" / "versions" / "043_scoreboard_low_sample.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("mig043_rt", _MIGRATION)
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


def _low_sample_present(conn) -> bool:
    import sqlalchemy as sa

    row = conn.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'model_performance_series' AND column_name = 'low_sample'"
        )
    ).fetchone()
    return row is not None


def test_migration_043_up_down_round_trip(sa_connection):
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    conn = sa_connection
    mig = _load_migration()

    table_present = conn.execute(
        sa.text("SELECT to_regclass('public.model_performance_series')")
    ).scalar()
    if not table_present:
        pytest.skip("model_performance_series missing — run `sibyl db migrate` to >= 042")

    # Run the DDL inside the implicit transaction and roll the WHOLE thing back so
    # the shared DB is untouched (the column's real state is whatever
    # `sibyl db migrate` last set).
    try:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
            assert _low_sample_present(conn), "low_sample absent after upgrade()"
            mig.downgrade()
            assert not _low_sample_present(conn), "low_sample present after downgrade()"
    finally:
        conn.rollback()


def test_migration_043_revision_metadata():
    mig = _load_migration()
    assert mig.revision == "043"
    assert mig.down_revision == "042"
