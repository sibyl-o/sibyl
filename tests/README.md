# Tests

Test suite for Sibyl. 1710 `.py` files under `tests/` (1616 `test_*.py`) across the core trading stack (domains/risk/trading/cli/monitoring/execution/research/chat_ops/learning).

## Stats

```
~28.6K Unit Tests       ████████████████████████████████████████  97%
   802 Integration      █░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   3%
  ─────────────────────────────────────────────────────────────────
~29.4K Total Tests      1616 `test_*.py` (1710 .py total) — collected, CI green
```

> These counts are NOT covered by `just stats` — `scripts/sync_stats.py` syncs only
> `CLAUDE.md` and `README.md`, and deliberately does not track test-suite counts. So
> this file drifts silently and has to be refreshed by hand at `/sync` time. The same
> applies to `deploy/README.md`'s unit count and `models/README.md`'s directory count.

## Directory Structure

```
  tests/
  ├── integration/                    Require external services (opt-in)
  │   ├── conftest.py                 DB + crypto data + shared factories
  │   ├── execution/                  Execution integration tests
  │   │   └── test_copy_trade_e2e.py  Copy trade full pipeline E2E
  │   ├── test_chaos.py               Chaos/fault injection tests
  │   ├── test_config_wiring.py       TOML → create_live_trader() assembly
  │   ├── test_crypto_money_path.py   Crypto money path E2E
  │   ├── test_crypto_trainer.py      Crypto trainer with real parquet
  │   ├── test_deployment_configs.py  Deployment config validation
  │   ├── test_economics_fetchers.py  Economics fetcher endpoints
  │   ├── test_economics_pipeline.py  Economics prediction pipeline
  │   ├── test_equities_v5b_pipeline.py  Equities v5b pipeline
  │   ├── test_execution_modules_wiring.py  Execution module wiring
  │   ├── test_execution_monitoring.py  Executor → TCA → PnL → DataQuality
  │   ├── test_final11_integrity.py   Final 11 integrity checks
  │   ├── test_full_money_path.py     Full money path E2E
  │   ├── test_futures.py             NFL futures model E2E
  │   ├── test_nfl_features.py        NFL feature extraction from DB
  │   ├── test_nfl_pipeline.py        Full NFL prediction pipeline
  │   ├── test_options_e2e.py         Options pipeline E2E
  │   ├── test_paper_equities_pipeline.py  Equities paper trading (63 tests)
  │   ├── test_paper_trading.py       Paper trading async loop
  │   ├── test_risk_cascade.py        6-layer risk hierarchy wired stack
  │   ├── test_schema.py              DB schema validation
  │   ├── test_settlement_loop.py     SettlementBus → online learning loop
  │   ├── test_temporal_safety.py     Temporal leakage checks
  │   └── test_training.py            NFL training pipeline
  │
  └── unit/                           Self-contained, no external deps
      ├── agents/                     Trading validator, portfolio monitor, auditor
      ├── cli/                        Factory, CLI commands, soak tests
      ├── config/                     TOML config loader
      ├── doctor/                     Probe contract + units/capacity/ledger probes (#1609)
      ├── domains/                    All 7 domain plugins
      │   ├── crypto/                 59 files (model, parser, features, data, cross-exchange)
      │   │   └── data/               Fetcher tests (derivatives, IV, macro, fear & greed)
      │   ├── economics/              6 files (model, parser, features, plugin, bayesian, backtest)
      │   ├── mlb/                    17 files (model, trainer, 6 sub-extractors, DB, API)
      │   ├── nfl/                    14 files + features/ + futures/ + ingestion/
      │   │   ├── features/           8 sub-extractor tests
      │   │   ├── futures/            Elo ratings, MC simulator, futures model
      │   │   └── ingestion/          R ingestion pipeline
      │   ├── nhl/                    10 files + features/
      │   │   └── features/           8 sub-extractor tests
      │   ├── equities/               12 files (model, trainer, plugin, features, data, backtest)
      │   ├── shared/                 CPCV, Glicko-2, target permutation, TailGAN
      │   └── weather/                7 files (model, parser, fetcher, plugin, bayesian, forecastex_scanner)
      ├── exchanges/                  Kalshi + Polymarket + Alpaca + Kraken + IBKR client tests
      │   ├── kalshi/
      │   ├── polymarket/
      │   ├── alpaca/
      │   ├── kraken/
      │   └── ibkr/
      ├── execution/                  64 files (live trader, executor, arb, microprice, robustness)
      ├── integrations/               MLflow, DuckDB, Prefect
      ├── learning/                   94 files (calibration, drift, stacking, ensemble, bayesian)
      ├── markets/                    ABC, paper client, market router
      ├── models/                     Model registry
      ├── monitoring/                 PnL, alerts, calibration, trade logger, SHAP
      ├── research/                   Research registry
      ├── risk/                       25 files (6-layer risk hierarchy)
      ├── trading/                    106 files (strategies, Kelly, ensemble, selectors)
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
| `test_settlement_loop.py` | No external deps (in-process pub/sub) |
| `test_config_wiring.py` | No external deps (TOML config parsing) |
| `test_risk_cascade.py` | No external deps (risk hierarchy wiring) |
| `test_execution_monitoring.py` | No external deps (PaperClient + parquet) |
| `test_paper_equities_pipeline.py` | No external deps (paper equities pipeline, 63 tests) |

### Integration Fixtures (`integration/conftest.py`)

```python
@pytest.fixture(scope="session")
def db():
    """Session-scoped DB connection. Skips when unreachable."""

@pytest.fixture(scope="session")
def crypto_data_dir():
    """Path to crypto parquet data. Skips if missing."""

# Shared factories (not fixtures — called directly in tests)
make_settlement_event()    # SettlementEvent with sensible defaults
make_paper_client()        # PaperMarketClient with registered contracts
make_signal()              # Signal with sensible defaults
make_ohlcv()               # Synthetic BTC OHLCV DataFrame
```

Both session fixtures skip gracefully when their dependencies are unavailable.
The factory functions require no external services and are used across all 4 new test files.

## Test Organization Conventions

- **Unit tests** are fully self-contained -- all external dependencies are mocked
- **Domain tests** mirror source structure: `tests/unit/domains/<domain>/` matches `src/sibyl/domains/<domain>/`
- **Feature sub-extractors** each get their own test file (MLB 6, NFL 8, NHL 8)
- **Session-named tests** (e.g., `test_c4_strategy_improvements.py`) track implementation sessions and cover cross-cutting changes
- **Stress tests** in `test_risk_stress.py` run boundary condition scenarios (previously integration, reclassified to unit in D7)

## Test Count by Module

| Module | Test Files | Approx. `def test_` |
|--------|:----------:|:-----------------:|
| trading | 166 | ~2810 |
| monitoring | 178 | ~2780 |
| domains/crypto | 140 | ~2540 |
| domains/equities | 126 | ~2430 |
| learning | 113 | ~2120 |
| execution | 96 | ~1870 |
| risk | 38 | ~880 |
| domains/mlb | 41 | ~800 |
| domains/nhl | 34 | ~760 |
| domains/weather | 37 | ~600 |
| domains/nfl | 32 | ~570 |
| domains/economics | 26 | ~510 |
| Other (cli, research, agents, markets, exchanges, scripts, doctor, etc.) | ~751 | ~7000 |

> Basis: `test_*.py` files under `tests/unit/` only (1554 total; integration tests, conftest and fixture modules sit outside the table). Named rows are exact; Other is the computed residual, so the rows sum to the unit total by construction.
