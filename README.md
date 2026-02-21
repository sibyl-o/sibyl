# Sibyl

<p align="center">
  <img src="https://upload.wikimedia.org/wikipedia/commons/1/19/DelphicSibylByMichelangelo.jpg" width="300" alt="Delphic Sibyl by Michelangelo">
</p>

Domain-agnostic prediction market trading system.

## Install

```bash
uv pip install -e ".[dev]"
```

## Usage

```bash
sibyl run --strategy directional --domain nfl --paper
sibyl run --strategy arbitrage --exchange kalshi
sibyl train nfl --seasons 2022,2023,2024 --val-season 2025
sibyl validate '{"contract_id":"KXNFL-26-WIN-KC","price_cents":55}'
sibyl monitor --dashboard
sibyl config --show
sibyl markets scan --demo              # Discover live NFL markets on Kalshi
sibyl markets event KXSB-26 --demo     # Inspect a specific event
sibyl ingest nfl pbp --season 2024
sibyl ingest nfl bulk --seasons 2022,2023,2024  # rosters, snap counts, PFR stats, combine, etc.
sibyl ingest nfl injuries --seasons 2021,2022,2023,2024,2025
sibyl ingest crypto prices                        # Fetch BTC+ETH OHLCV from Binance
sibyl fetch-data --assets BTC,ETH --start 2020-01-01  # Fetch OHLCV + derivatives + IV + macro
sibyl train crypto --data-dir data/crypto --val-season 2025
sibyl train crypto --tune --mlflow --experiment my-exp  # Hyperparameter search + MLflow tracking
sibyl backtest crypto --start-year 2022 --end-year 2025   # Crypto walk-forward
sibyl backtest nfl --train-start 2022 --start-year 2024  # NFL walk-forward
sibyl flow crypto-data --assets BTC,ETH                 # Prefect: parallel data fetch with retries
sibyl flow crypto-train --val-year 2025                 # Prefect: fetch → train → evaluate
sibyl flow crypto-daily                                 # Prefect: daily fetch + conditional retrain
sibyl report --config configs/paper_crypto.toml    # Generate performance report
sibyl soak --config configs/paper_crypto.toml      # Run soak test (paper trading validation)
sibyl markets scan --domain crypto                # Discover live crypto markets on Kalshi
sibyl run --paper --config configs/paper_multi.toml --domain nfl,crypto
sibyl db status
```

## Architecture

Sibyl supports multiple prediction domains (NFL, crypto, economics, MLB, NHL) via a plugin system, and multiple exchanges (Kalshi, Polymarket) via an exchange abstraction layer.

```
Contract → DomainRegistry → PredictionModel → Strategy → RiskManager → Exchange
```

See [CLAUDE.md](CLAUDE.md) for full architecture documentation.
