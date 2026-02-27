# Tests

Test suite for Sibyl. 288 unit test files + 10 integration test files, covering 6499 unit tests and 50 integration tests.

## Stats

```
  5213 Unit Tests       ████████████████████████████████████████  99%
    50 Integration      █░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   1%
  ─────────────────────────────────────────────────────────────────
  5263 Total Tests       254 unit files, 10 integration files
                         All passing, 0 ruff errors
```

## Directory Structure

```
  tests/
  ├── integration/                    Require external services (opt-in)
  │   ├── conftest.py                 DB + crypto data fixtures
  │   ├── test_crypto_trainer.py      Crypto trainer with real parquet
  │   ├── test_futures.py             NFL futures model E2E
  │   ├── test_nfl_features.py        NFL feature extraction from DB
  │   ├── test_nfl_pipeline.py        Full NFL prediction pipeline
  │   ├── test_paper_trading.py       Paper trading async loop
  │   ├── test_schema.py              DB schema validation
  │   ├── test_temporal_safety.py     Temporal leakage checks
  │   └── test_training.py            NFL training pipeline
  │
  └── unit/                           Self-contained, no external deps
      ├── agents/                     Trading validator, portfolio monitor, auditor
      ├── cli/                        Factory, CLI commands, soak tests
      ├── config/                     TOML config loader
      ├── domains/                    All 6 domain plugins
      │   ├── crypto/                 31 files (model, parser, features, data, cross-exchange)
      │   │   └── data/               Fetcher tests (derivatives, IV, macro, fear & greed)
      │   ├── economics/              4 files (model, parser, features, plugin)
      │   ├── mlb/                    17 files (model, trainer, 6 sub-extractors, DB, API)
      │   ├── nfl/                    14 files + features/ + futures/ + ingestion/
      │   │   ├── features/           8 sub-extractor tests
      │   │   ├── futures/            Elo ratings, MC simulator, futures model
      │   │   └── ingestion/          R ingestion pipeline
      │   ├── nhl/                    10 files + features/
      │   │   └── features/           8 sub-extractor tests
      │   ├── shared/                 CPCV, Glicko-2, target permutation, TailGAN
      │   └── weather/                4 files (model, parser, fetcher, plugin)
      ├── exchanges/                  Kalshi + Polymarket client tests
      │   ├── kalshi/
      │   └── polymarket/
      ├── execution/                  Live trader, trade executor, arb, microprice
      ├── integrations/               MLflow, DuckDB, Prefect
      ├── learning/                   15 files (calibration, drift, stacking, ensemble)
      ├── markets/                    ABC, paper client, market router
      ├── models/                     Model registry
      ├── monitoring/                 PnL, alerts, calibration, trade logger, SHAP
      ├── research/                   Research registry
      ├── risk/                       11 files (6-layer risk hierarchy)
      ├── trading/                    18 files (strategies, Kelly, ensemble, selectors)
      ├── test_cache.py               TTLCache utility
      ├── test_domain_plugin_audit.py DomainRegistry routing hardening
      ├── test_log_config.py          structlog configuration
      └── test_production_audit.py    Production readiness checks
```

## Running Tests

```bash
# Unit tests only (default — integration excluded via addopts)
uv run pytest tests/ -q

# All tests (unit + integration, requires devdb01)
uv run pytest tests/ -o "addopts=" -q

# Integration tests only
uv run pytest -m integration -v

# Specific module
uv run pytest tests/unit/risk/ -q
uv run pytest tests/unit/trading/ -q
uv run pytest tests/unit/domains/crypto/ -q

# Single test file
uv run pytest tests/unit/trading/test_directional.py -q

# With verbose output
uv run pytest tests/unit/learning/ -v
```

## Configuration

From `pyproject.toml`:

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
addopts = "-m 'not integration'"
timeout = 30
markers = [
    "integration: requires devdb01 PostgreSQL (deselect with '-m not integration')",
]
```

Key settings:
- `asyncio_mode = "auto"` -- async test functions automatically detected
- `addopts = "-m 'not integration'"` -- integration tests excluded by default
- `timeout = 30` -- per-test timeout (pytest-timeout)

## Integration Test Requirements

Integration tests require external services and are opt-in:

| Test File | Requires |
|-----------|----------|
| `test_nfl_features.py` | PostgreSQL devdb01 at localhost:5544 |
| `test_nfl_pipeline.py` | PostgreSQL devdb01 |
| `test_schema.py` | PostgreSQL devdb01 |
| `test_temporal_safety.py` | PostgreSQL devdb01 |
| `test_training.py` | PostgreSQL devdb01 |
| `test_futures.py` | PostgreSQL devdb01 |
| `test_crypto_trainer.py` | Parquet data in `data/crypto/` |
| `test_paper_trading.py` | No external deps (async loop test) |

### Integration Fixtures (`integration/conftest.py`)

```python
@pytest.fixture(scope="session")
def db():
    """Session-scoped DB connection. Skips when unreachable."""

@pytest.fixture(scope="session")
def crypto_data_dir():
    """Path to crypto parquet data. Skips if missing."""
```

Both fixtures skip gracefully when their dependencies are unavailable.

## Test Organization Conventions

- **Unit tests** are fully self-contained -- all external dependencies are mocked
- **Domain tests** mirror source structure: `tests/unit/domains/<domain>/` matches `src/sibyl/domains/<domain>/`
- **Feature sub-extractors** each get their own test file (MLB 6, NFL 8, NHL 8)
- **Session-named tests** (e.g., `test_c4_strategy_improvements.py`) track implementation sessions and cover cross-cutting changes
- **Stress tests** in `test_risk_stress.py` run boundary condition scenarios (previously integration, reclassified to unit in D7)

## Test Count by Module

| Module | Test Files | Approximate Tests |
|--------|:----------:|:-----------------:|
| domains/crypto | 40 | ~970 |
| domains/nfl | 14 + features(8) + futures(3) + ingestion(1) | ~600 |
| domains/nhl | 10 + features(8) | ~490 |
| domains/mlb | 17 | ~330 |
| trading | 19 | ~435 |
| risk | 12 | ~340 |
| execution | 9 | ~290 |
| learning | 16 | ~285 |
| monitoring | 11 | ~240 |
| Other (cli, agents, markets, etc.) | ~20 | ~445 |
