"""Alembic environment configuration for Sibyl.

Reads DATABASE_URL from environment variables, falling back to the
default in alembic.ini.  Since Sibyl uses raw psycopg2 (not the
SQLAlchemy ORM), all migrations use ``op.execute()`` with raw SQL.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

# Alembic Config object — provides access to values in alembic.ini
config = context.config

# Set up loggers from the .ini file
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# No SQLAlchemy MetaData — Sibyl does not use the ORM
target_metadata = None


def _get_url() -> str:
    """Return the database URL.

    Resolution order (first match wins):
      1. Explicit ``DATABASE_URL`` env var (highest priority — operator override)
      2. ``SibylDatabaseConfig.from_env().to_url()`` — split DB_* vars,
         same source the application reads from. This is what unifies
         alembic and the app: if .env sets DB_PORT=5433, both alembic
         and the app connect to 5433, full stop.
      3. ``sqlalchemy.url`` in alembic.ini (last resort default).

    Without unification, alembic could silently fall back to its default
    (port 5432) while the app connected to .env's port, sending
    migrations to a different DB than the one festina_runs writes to.
    """
    explicit = os.environ.get("DATABASE_URL")
    if explicit:
        return explicit

    # Try the application's env-resolution path. Catch any import/config
    # failure and fall through to the alembic.ini default — alembic
    # commands shouldn't hard-fail just because Sibyl's package layout
    # changes.
    try:
        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig.from_env()
        # `from_env` always succeeds with defaults; only return its URL
        # if at least one DB_* var was explicitly set (otherwise we'd
        # mask the alembic.ini default).
        if any(os.environ.get(k) for k in ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER")):
            return cfg.to_url()
    except Exception:  # noqa: BLE001 — env discovery is best-effort
        pass

    return config.get_main_option(
        "sqlalchemy.url",
        "postgresql://sibyl:sibyl@localhost:5432/sibyl",
    )


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    Generates SQL to stdout without connecting to the database.
    Useful for generating migration scripts for DBA review.

    Usage:
        alembic -c migrations/alembic.ini upgrade head --sql
    """
    url = _get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode — connects to the database."""
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _get_url()

    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
