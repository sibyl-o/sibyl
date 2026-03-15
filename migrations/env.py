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
    """Return the database URL, preferring the DATABASE_URL env var."""
    return os.environ.get(
        "DATABASE_URL",
        config.get_main_option("sqlalchemy.url", "postgresql://sibyl:sibyl@localhost:5544/devdb01"),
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
