"""Integration test fixtures.

DB fixtures require devdb01 PostgreSQL at localhost:5544.
Crypto fixtures require parquet data in data/crypto/.
"""

from __future__ import annotations

from pathlib import Path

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
    """Session-scoped database connection pool.  Skips when unreachable."""
    database = NFLDatabase(db_config)
    try:
        result = database.fetch_one("SELECT 1")
        if result is None or result[0] != 1:
            pytest.skip("devdb01 returned unexpected result")
    except Exception as exc:
        pytest.skip(f"devdb01 not available: {exc}")
    yield database
    database.close()


# ------------------------------------------------------------------
# Crypto fixtures
# ------------------------------------------------------------------

CRYPTO_DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "crypto"


@pytest.fixture(scope="session")
def crypto_data_dir() -> Path:
    """Path to crypto parquet data.  Skips if missing.

    Currently points at parquet files.  When crypto migrates to TimescaleDB,
    this fixture would instead return a connection config / temp schema —
    test bodies stay unchanged since they go through CryptoModelTrainer.
    """
    if not CRYPTO_DATA_DIR.exists() or not any(CRYPTO_DATA_DIR.glob("*_1d.parquet")):
        pytest.skip("Crypto data not available (parquet files missing)")
    return CRYPTO_DATA_DIR
