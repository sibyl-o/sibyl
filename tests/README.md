# Tests

Test suite for Sibyl. 1912 `.py` files under `tests/` (1806 `test_*.py`; snapshot 2026-09-05) across the core trading stack (domains/risk/trading/cli/monitoring/execution/research/chat_ops/learning).

## Stats

```
 30,474 Unit Tests      ████████████████████████████████████████  97%
    818 Integration     █░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   3%
  ─────────────────────────────────────────────────────────────────
 31,292 Total Tests     1671 `test_*.py` (1771 .py total) — collected, CI green
```

> These counts are NOT covered by `just stats` — `scripts/sync_stats.py` syncs only
> `CLAUDE.md` and `README.md`, and deliberately does not track test-suite counts. So
> this file drifts silently and has to be refreshed by hand at `/sync` time. The same
> applies to `deploy/README.md`'s unit count and `models/README.md`'s directory count.

## Directory Structure

Counts below are `test_*.py` files. A directory's own count is its **top level**;
nested subpackages are listed separately (so `trading/` reads 93 here and 166 in
the module table, which is recursive).

```
  tests/
  ├── integration/                    50 files — require external services (opt-in, `-m integration`)
  │   ├── conftest.py                 DB + crypto-data fixtures + shared factories
  │   ├── _fakes.py                   Shared fake clients/brokers
  │   ├── broker/               1     IBKR probe state machine
  │   ├── dashboard/            2     Endpoint smoke + public health endpoint
  │   ├── data/                 2     Heartbeat writer + `.last_check` sidecar
  │   ├── execution/            1     Copy-trade full-pipeline E2E
  │   ├── monitoring/           1     Incident store against real PG
  │   ├── ops/                  1     `/etc/sibyl/env` readability
  │   ├── risk/                 1     Kill-switch recovery
  │   ├── scripts/              1     Session-guard regression
  │   ├── settlement/           5     Scoreboard (equities/crypto/pairs) + settlement-stream health
  │   └── test_*.py            35     Money path · festina pipeline+smoke · learning-loop E2E ·
  │                                   kill-switch-investigator E2E · migrations 042-044 ·
  │                                   MCP contract · deribit/options/v17-cohort · schema ·
  │                                   temporal safety · risk cascade · deployment configs
  │
  └── unit/                        1740 files — self-contained, no external deps
      ├── scripts/            196     Script-level guards, audits, sync/roster tooling
      ├── monitoring/         190     PnL, alerts, calibration, portal routes, incidents, scoreboard
      │   └── opportunities/    9
      ├── learning/           116     Calibration, drift, stacking, alpha ledger, playbooks
      ├── domains/              2     (registry + routing health) + the 8 plugin dirs below
      │   ├── crypto/         121     Model, parser, features, cross-exchange, v18 density
      │   │   ├── data/        11     Fetchers (derivatives, IV, macro, fear & greed)
      │   │   ├── models/       4 · diagnostics/ 2 · training/ 2
      │   ├── equities/       120     Model, trainer, plugin, features, feature catalog
      │   │   ├── data/         5 · dl_experts/ 4 · festina/ 4
      │   ├── mlb/             41     Model, trainer, sub-extractors, DB, API
      │   ├── weather/         39     Model, parser, fetcher, ladder cache, ForecastEx scanner
      │   ├── shared/          36     CPCV, Glicko-2, target permutation, TailGAN, Hawkes
      │   ├── nhl/             23     + features/ 11 (sub-extractors)
      │   ├── economics/       22     Model, parser, features, plugin, bayesian, backtest
      │   ├── nfl/             16     + features/ 12 · futures/ 3 · ingestion/ 3
      │   └── futures/          1     Contract parser + stub model (ADR-003)
      ├── trading/             93     Strategies, Kelly, allocators, regime tactics
      │   ├── hedging/         18 · festina/ 17 · basis/ 11 · futures/ 11
      │   ├── crypto_rv_overlay/ 9 · sleeves/ 8
      ├── execution/           85     Live trader, executor, arb, microprice, robustness
      │   └── csp_executor/    13
      ├── research/            70     Registry, scout, tournament, digest
      │   └── rsi_experiment/  21     A6/A7/A9 collector/derivation/corpus/seam/stats/artifacts suites + canary-instrument + harness/conftest-timeout
      ├── cli/                 49     Factory, CLI sub-modules, soak tests
      ├── risk/                38     6-layer risk hierarchy + Greeks/multi-leg limits
      ├── exchanges/           28     kalshi · polymarket · alpaca · kraken · ibkr ·
      │                               ironbeam · public · tradier · bybit
      ├── autopilot/ 19 · optim/ 16 · positions/ 16 · markets/ 14 · ipc/ 12
      ├── backtesting/ 11 · supervisor/ 11 · architect/ 10 · deploy/ 12 · dispatch/ 10
      ├── config/ 8 · models/ 7 · chat_ops/ 7 · ingestion/ 6 · doctor/ 5 · agents/ 4
      ├── llm/ 4 · security/ 4 · integrations/ 3 · pricing/ 3 · auditing/ 2 · ci/ 1
      ├── compat/ 1 · orchestration/ 1 · push/ 1 · serving/ 1 · tracking/ 1
      └── test_*.py            21     Cache · db + db-write guard · build/version ·
                                      production audit · property-based · observability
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
addopts = "-m 'not integration' -n 4 --dist worksteal --disable-socket --allow-unix-socket"
timeout = 60
markers = [
    "integration: requires devdb01 PostgreSQL (deselect with '-m not integration')",
    "slow: trainer tests that fit XGBoost models (skip with '-m not slow')",
    "enable_socket: opt this unit test back in to real network access (rare; integration tests use -m integration instead)",
    "serial: must run in a single worker — has process-level state (env vars, singletons, cwd) that contaminates xdist neighbors. See docs/plans/test-ordering-flakiness.md (A11).",
]
```

Key settings:
- `asyncio_mode = "auto"` -- async test functions automatically detected
- `-m 'not integration'` -- integration tests excluded by default
- `-n 4 --dist worksteal` -- xdist parallelism. A test with process-level state
  (env vars, singletons, cwd) contaminates its worker's neighbors — mark it `serial`.
- `--disable-socket --allow-unix-socket` (audit B3) -- a unit test that opens a TCP
  socket fails fast, so a network flake can't masquerade as a test failure. Opt a
  specific unit test back in with the `enable_socket` marker.
- `timeout = 60` -- per-test timeout (pytest-timeout). Raised from 30s because the
  CPU-constrained gmk runner pool competes with prod; the slowest modules (R-worker,
  Mamba) carry their own `timeout(120)` override.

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
| `test_paper_equities_pipeline.py` | No external deps (paper equities pipeline, 71 tests) |
| `settlement/*.py` | PostgreSQL — scoreboard + `model_performance_series` round-trips |
| `monitoring/test_incident_store_pg.py` | PostgreSQL — `incidents` partial-unique-index behavior |
| `test_migration_04{2,3,4}_*.py` | PostgreSQL — per-migration schema assertions |

### Integration Fixtures (`integration/conftest.py`)

```python
@pytest.fixture(scope="session")
def db_config():
    """NFLDatabaseConfig from environment (defaults to devdb01)."""

@pytest.fixture(scope="session")
def db(db_config):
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

Both session fixtures skip gracefully when their dependencies are unavailable — a
missing devdb01 is a SKIP, never a red. Shared fake clients/brokers live alongside
in `integration/_fakes.py`. The factory functions require no external services.

## Test Organization Conventions

- **Unit tests** are fully self-contained -- all external dependencies are mocked
- **Domain tests** mirror source structure: `tests/unit/domains/<domain>/` matches `src/sibyl/domains/<domain>/`
- **Feature sub-extractors** each get their own test file — NFL `features/` 12, NHL `features/` 11 (MLB's live flat in `domains/mlb/`)
- **Session-named tests** (e.g., `test_c4_strategy_improvements.py`) track implementation sessions and cover cross-cutting changes
- **Stress tests** in `test_risk_stress.py` run boundary condition scenarios (previously integration, reclassified to unit in D7)

## Test Count by Module

| Module | Test Files | Approx. `def test_` |
|--------|:----------:|:-----------------:|
| monitoring | 182 | ~3590 |
| trading | 167 | ~3060 |
| domains/crypto | 140 | ~2710 |
| domains/equities | 133 | ~2580 |
| learning | 116 | ~2320 |
| execution | 98 | ~2090 |
| risk | 38 | ~910 |
| domains/mlb | 41 | ~810 |
| domains/nhl | 34 | ~750 |
| domains/weather | 39 | ~660 |
| domains/nfl | 34 | ~650 |
| domains/economics | 30 | ~570 |
| Other (scripts, research, cli, exchanges, autopilot, optim, positions, doctor, etc.) | 556 | ~8850 |

> Basis: `test_*.py` files under `tests/unit/` only — 1740 files (snapshot 2026-09-05); raw `def test_` counts drift with it
> (integration tests, conftest and fixture modules sit outside the table; the 30,474
> *collected* unit count is higher because it expands `@pytest.mark.parametrize`).
> File counts are **recursive** per module. Named rows are exact; Other is the computed
> residual, so the rows sum to the unit total by construction.
