"""Integration test fixtures.

DB fixtures require devdb01 PostgreSQL at localhost:5544.
Crypto fixtures require parquet data in data/crypto/.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest
from unit.reality import r4_xfail

from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.trading.signal import Signal

#: ADR-026 R4's runtime xfail check; it acts only on the R4 files' items (R4_PATHS).
pytest_runtest_makereport = r4_xfail.pytest_runtest_makereport


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Auto-apply the ``integration`` marker to every test in this directory.

    Without this hook, files in ``tests/integration/`` that omit an explicit
    ``@pytest.mark.integration`` slip past the default ``-m 'not integration'``
    filter and run in CI even when the integration substrate (devdb01,
    Alpaca creds, dashboard token) is absent. Module location is the
    ground truth for "this is an integration test" — let the conftest
    enforce it instead of relying on per-file marker discipline.
    """
    integration = pytest.mark.integration
    for item in items:
        if "tests/integration/" in str(item.fspath):
            item.add_marker(integration)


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


# ------------------------------------------------------------------
# Shared factories for new integration tests
# ------------------------------------------------------------------


def make_ohlcv(n: int = 120, base_price: float = 95_000.0) -> pd.DataFrame:
    """Create realistic BTC OHLCV DataFrame for integration tests."""
    dates = pd.date_range("2025-09-01", periods=n, freq="h", tz=UTC)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": [base_price + i * 50 for i in range(n)],
            "high": [base_price + i * 50 + 500 for i in range(n)],
            "low": [base_price + i * 50 - 500 for i in range(n)],
            "close": [base_price + i * 50 + 100 for i in range(n)],
            "volume": [5000.0 + i * 10 for i in range(n)],
        }
    )


def make_settlement_event(  # noqa: PLR0913
    *,
    contract_id: str = "KXBTC-260615-T100000",
    predicted_prob: float = 0.75,
    outcome: bool = True,
    realized_pnl_cents: int = 250,
    side: str = "yes",
    domain: str = "crypto",
) -> SettlementEvent:
    """Factory for SettlementEvent with sensible defaults."""
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=realized_pnl_cents,
        side=side,
        domain=domain,
        settled_at=datetime.now(UTC),
    )


def make_paper_client(
    bankroll_cents: int = 100_000,
    contract_ids: list[str] | None = None,
    mid_prices: dict[str, int] | None = None,
) -> PaperMarketClient:
    """Create a PaperMarketClient with pre-registered contracts."""
    client = PaperMarketClient(
        initial_balance_cents=bankroll_cents,
        default_spread_cents=2,
    )
    contract_ids = contract_ids or ["KXBTC-260615-T100000"]
    mid_prices = mid_prices or {}
    for cid in contract_ids:
        client.register_contract(cid, mid_price_cents=mid_prices.get(cid, 50))
    return client


def make_signal(
    contract_id: str = "KXBTC-260615-T100000",
    side: Side = Side.YES,
    quantity: int = 10,
    price_cents: int = 55,
    edge_cents: int = 7,
    model_prob: float = 0.62,
    strategy: str = "directional",
    domain: str = "crypto",
    **kwargs: object,
) -> Signal:
    """Factory for Signal with sensible defaults."""
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=model_prob,
        confidence=0.80,
        strategy=strategy,
        domain=domain,
        **kwargs,  # type: ignore[arg-type]
    )
