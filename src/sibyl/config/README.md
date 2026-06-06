# config

Typed TOML configuration for the Sibyl trading system. `load_config()` merges built-in dataclass defaults, user config (`~/.config/sibyl/config.toml`), project config (`./sibyl.toml`), and environment-variable overrides into a single `SibylConfig` that maps 1:1 to the TOML structure. Secrets are kept out of source via `${VAR_NAME}` interpolation.

## Components

| Module | Purpose |
|--------|---------|
| `loader.py` | `load_config(path?, strict?)` — discovers + deep-merges config sources in priority order (defaults → user → project → env), runs `${VAR}` interpolation, and builds the `SibylConfig` dataclass tree. `config_sources()` reports the resolved precedence list. |
| `schema.py` | All config dataclasses. Top-level `SibylConfig` aggregates per-exchange configs (Kalshi/Polymarket/Kraken/IBKR/Alpaca/Public), `RiskConfig`, `StrategyConfigs`, `MonitoringConfig`, `MonitorConfig`, `TraderConfig`, `PPOTunerConfig`, `AllocationConfig`, execution/router configs, per-domain `DomainConfig`s, and the `IntegrationsConfig`. |

## Notes

- Merge precedence (lowest→highest): dataclass defaults, `~/.config/sibyl/config.toml`, `./sibyl.toml`, env-var overrides for specific fields.
- Any string value containing `${VAR_NAME}` is replaced with the corresponding environment variable — used for API keys/secrets.
- Three config files live OUTSIDE this schema and are loaded directly by their owners: `configs/supervisor.toml` (supervisor service) and `configs/research_sources.toml` (research scout) — see `__init__.py`.
- `TraderConfig` is the live-trader runtime surface (`mode`, `domain`, `model_id` override, polling/reconciliation cadences, paper spread/slippage cost model, IPC heartbeat) and maps to `[trader]` in TOML.
