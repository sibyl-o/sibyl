# Sibyl

Domain-agnostic prediction market trading system.

## Install

```bash
uv pip install -e ".[dev]"
```

## Usage

```bash
sibyl run --strategy directional --domain nfl --paper
sibyl run --strategy arbitrage --exchange kalshi
sibyl monitor --dashboard
sibyl config --show
```

## Architecture

Sibyl supports multiple prediction domains (NFL, crypto, politics) via a plugin system, and multiple exchanges (Kalshi, with Polymarket planned) via an exchange abstraction layer.

```
Contract → DomainRegistry → PredictionModel → Strategy → RiskManager → Exchange
```

See [CLAUDE.md](CLAUDE.md) for full architecture documentation.
