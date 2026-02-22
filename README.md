# Sibyl

<p align="center">
  <img src="https://upload.wikimedia.org/wikipedia/commons/1/19/DelphicSibylByMichelangelo.jpg" width="300" alt="Delphic Sibyl by Michelangelo">
</p>

Domain-agnostic prediction market trading system.

## Install

```bash
uv pip install -e ".[dev]"
```

## Quick Start

```bash
sibyl run --strategy directional --domain crypto --paper   # Paper trade crypto
sibyl compare --asset BTC --min-diff 3                     # Cross-exchange price comparison
sibyl train crypto --data-dir data/crypto --val-season 2025
sibyl backtest crypto --start-year 2022 --end-year 2025
sibyl model list                                           # Browse trained models
```

## CLI Reference

### Trading

```bash
sibyl run --strategy directional --domain nfl --paper
sibyl run --strategy arbitrage --exchange kalshi
sibyl run --paper --config configs/paper_multi.toml --domain nfl,crypto
sibyl run --log-level DEBUG --log-format json --paper     # Structured logging options
sibyl arb --paper --scan-interval 15           # Cross-exchange arbitrage (Kalshi + Polymarket)
sibyl monitor --dashboard
sibyl validate '{"contract_id":"KXNFL-26-WIN-KC","price_cents":55}'
sibyl compare --asset BTC --min-diff 3 -o results.json     # Kalshi vs Polymarket prices
sibyl calibrate crypto                                     # Calibration audit (Brier decomposition)
sibyl calibrate nfl --output audit.json                    # Save audit for regime gate
```

### Data & Training

```bash
sibyl fetch-data --assets BTC,ETH --start 2020-01-01       # OHLCV + derivatives + IV + macro
sibyl ingest nfl pbp --season 2024
sibyl ingest nfl bulk --seasons 2022,2023,2024
sibyl ingest crypto prices
sibyl ingest mlb all --seasons 2023,2024
sibyl ingest nhl all --seasons 2023,2024
sibyl train nfl --seasons 2022,2023,2024 --val-season 2025
sibyl train crypto --data-dir data/crypto --val-season 2025
sibyl train crypto --tune --mlflow --experiment my-exp
sibyl train mlb --seasons 2022,2023,2024 --val-season 2025
sibyl train nhl --seasons 2022,2023,2024 --val-season 2025
sibyl backtest crypto --start-year 2022 --end-year 2025
sibyl backtest nfl --train-start 2022 --start-year 2024
```

### Market Discovery

```bash
sibyl markets scan --domain nfl                # Discover live NFL markets on Kalshi
sibyl markets scan --domain crypto             # Discover live crypto markets
sibyl markets event --event KXSB-26            # Inspect a specific event
```

### Model Registry

```bash
sibyl model list                               # List all registered models
sibyl model show crypto_v6                     # Show model details + metrics
sibyl model compare crypto_v5 crypto_v6        # Side-by-side comparison
sibyl model promote crypto_v6 --to-status production
sibyl model scan --models-dir models           # Discover unregistered models
```

### Research Registry

```bash
sibyl research list                            # List all research items
sibyl research show adaptive-kelly             # Show item details + dependencies
sibyl research roadmap                         # Priority-grouped roadmap
sibyl research status adaptive-kelly implementing
sibyl research benchmark adaptive-kelly brier=0.18 auc=0.72
```

### Workflows & Reports

```bash
sibyl flow crypto-data --assets BTC,ETH        # Prefect: parallel data fetch
sibyl flow crypto-train --val-year 2025        # Prefect: fetch → train → evaluate
sibyl flow crypto-daily                        # Prefect: daily fetch + conditional retrain
sibyl report --checkpoint data/paper_state.json
sibyl soak --config configs/paper_crypto.toml --duration-hours 24
```

### Logs & Observability

```bash
sibyl logs signals --limit 50                  # Recent signals from JSONL trade logs
sibyl logs fills --since 2026-02-20            # Fills since date
sibyl logs trace <trace_id>                    # Full lifecycle for a trace ID
sibyl logs latency                             # Poll cycle latency percentiles
sibyl logs query "SELECT * FROM logs WHERE ..."  # Raw DuckDB SQL on JSONL
```

### System

```bash
sibyl config --show
sibyl db status
sibyl version
```

## Domains

| Domain | Model | Data Source |
|--------|-------|------------|
| NFL | XGBoost ensemble (418 features) | nflfastR → PostgreSQL |
| Crypto | XGBoost + BS + DirichletStacker (80→36 features) | Binance/Deribit/FRED → Parquet |
| Economics | Rule-based (17 features) | FRED API |
| MLB | XGBoost win/spread/total (~80 features) | MLB Stats API → PostgreSQL |
| NHL | XGBoost win/puck_line/total (~80 features) | NHL Stats API → PostgreSQL |
| Weather | Bias-corrected GFS (normal CDF) | Open-Meteo + NWS APIs |

## Architecture

Sibyl supports multiple prediction domains via a plugin system, and multiple exchanges (Kalshi, Polymarket) via an exchange abstraction layer.

```
Contract → DomainRegistry → PredictionModel → Strategy → RiskManager → Exchange
```

See [CLAUDE.md](CLAUDE.md) for full architecture documentation.

## Development

```bash
uv run pytest tests/ -q                                    # Unit tests
uv run pytest tests/ -o "addopts=" -q                      # Unit + integration
uv run ruff check src/ tests/                              # Lint
uv run mypy src/sibyl/ --ignore-missing-imports            # Type check
```
