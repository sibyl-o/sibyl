"""Integration test fixtures — requires devdb01 PostgreSQL at localhost:5544."""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

# Test constants (KC vs DEN, 2024 Week 10 — known to have data)
TEST_SEASON = 2024
TEST_WEEK = 10
TEST_HOME = "KC"
TEST_AWAY = "DEN"


@pytest.fixture(scope="session")
def db_config() -> NFLDatabaseConfig:
    """Database config from environment (defaults to devdb01)."""
    return NFLDatabaseConfig.from_env()


@pytest.fixture(scope="session")
def db(db_config: NFLDatabaseConfig) -> NFLDatabase:
    """Session-scoped database connection pool."""
    database = NFLDatabase(db_config)
    yield database
    database.close()


@pytest.fixture(autouse=True)
def skip_if_no_db(db: NFLDatabase) -> None:
    """Auto-skip integration tests when DB is unreachable."""
    try:
        result = db.fetch_one("SELECT 1")
        if result is None or result[0] != 1:
            pytest.skip("devdb01 returned unexpected result")
    except Exception as exc:
        pytest.skip(f"devdb01 not available: {exc}")
