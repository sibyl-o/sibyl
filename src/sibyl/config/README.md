# Config

TOML configuration loader + typed `@dataclass` schema. `load_config()` merges system, user, project, explicit, and `SIBYL_CONFIG` TOML files (ascending priority) into one `SibylConfig`, interpolates `${VAR}` references, applies well-known env overrides, and builds the strongly-typed tree. (The dataclasses are stdlib `@dataclass`, not pydantic.)

## Load Order & Data Flow

```
        ┌─ /etc/sibyl/config.toml           (system, lowest)
        ├─ ~/.config/sibyl/config.toml       (user)
        ├─ ./sibyl.toml                      (project)
        ├─ explicit path arg                 (load_config(path=...))
        └─ $SIBYL_CONFIG                      (highest file priority)
                 │  _deep_merge (override wins, recursive on dicts)
                 ▼
        _interpolate_env   ${VAR} → os.environ (missing → "" + logger.error)
                 │
                 ▼
        _apply_env_overrides   well-known vars → nested keys (typed coerce)
                 │
                 ▼
        _build_config → _build_dataclass per section
                 │      (unknown keys: warn+drop, or raise if strict=True)
                 ▼
              SibylConfig   (maps 1:1 to TOML sections)
```

`_build_dataclass` filters each raw sub-dict to the dataclass's declared fields. Unknown keys log a `logger.warning` and are dropped — unless `load_config(strict=True)`, which raises `ValueError` listing the bad keys and valid fields. Domains are the exception: `_build_domain_config` routes unknown per-domain keys into `DomainConfig.extra` (no warning).

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `loader.py` | `load_config(path=None, *, strict=False)` — discover + merge + interpolate + override + build. Helpers: `config_sources()` (label/path/exists list for diagnostics), `_deep_merge`, `_interpolate_env`, `_apply_env_overrides`, `_set_nested`, `_build_config`, `_build_dataclass`, `_build_domain_config`. |
| `schema.py` | All config dataclasses. Top-level `SibylConfig` maps 1:1 to TOML sections; carries `reload_from()` hot-reload + `_RELOADABLE_SECTIONS`. ~40 section dataclasses (exchanges, `RiskConfig`, `StrategyConfigs`, `TraderConfig`, `MonitorConfig`, `PPOTunerConfig`, `AllocationConfig`, `TournamentConfig`, etc.). |
| `__init__.py` | Module docstring documenting the three config patterns (`SibylConfig` via `load_config()`; `configs/supervisor.toml` loaded directly by the supervisor; `configs/research_sources.toml` loaded directly by the research scout). |

External schema imports re-exported through the section tree: `LLMBudgetConfig` (`sibyl.llm_budget`), `FestinaConfig` (`sibyl.trading.festina`), `ArchitectConfig` (`sibyl.architect.config`).

## Schema Map (`SibylConfig` sections)

- **Exchanges** — `KalshiExchangeConfig`, `PolymarketExchangeConfig`, `KrakenExchangeConfig`, `IBKRExchangeConfig`, `AlpacaExchangeConfig`, `PublicExchangeConfig`.
- **Risk** — `RiskConfig`: bankroll/kill-switch/CVaR/VPIN/margin/drawdown-predictor/flash-crash knobs + nullable option-strategy caps.
- **Strategies** — `StrategyConfigs` bundles `DirectionalStrategyConfig` (the large one: Kelly, price-bucket edges, regime tactics, expiry/event scaling, …), `ArbitrageStrategyConfig`, `StatArbStrategyConfig`, `MarketMakerStrategyConfig`, `CrossExchangeArbStrategyConfig`, `EnsembleStrategyConfig`, `ContextualBanditStrategyConfig`, `PortfolioAllocatorConfig`, `MeanReversionStrategyConfig`, `FuturesStrategyConfig`, `EquitiesValueStrategyConfig`.
- **Runtime / ops** — `TraderConfig`, `MonitorConfig`, `PPOTunerConfig`, `SmartRouterConfig`, `StreamingConfig`, `DXBridgeConfig`, `AllocationConfig`, `ServingConfig`, `DeviceManagerConfig`, `MonitoringConfig`, `LoggingConfig`, `EventBusConfig`, `TournamentConfig`, `ConsensusFilterConfig`, `CharacterRegimeConfig`.
- **Execution micro** — `ExecutionQualityConfig`, `HawkesConfig`, `ExecutionTimingConfig`, `MakerTakerConfig`, `ExecutionMLConfig`.
- **Domains** — `dict[str, DomainConfig]` (`enabled`, `model_dir`, `extra`).
- **Other** — `ClaudeValidatorConfig`, `IntegrationsConfig`/`MLflowConfig`, `supervisor` (raw dict, loaded separately), `architect`, `festina`, `llm_budget`, `paper_mode` (defaults `True`).

## Env Vars & Knobs

### Config-file selection
| Var | Effect |
|-----|--------|
| `SIBYL_CONFIG` | Path to an extra TOML merged at **highest** file priority (only if it exists). |

### `${VAR}` interpolation
Any string value containing `${VAR_NAME}` (e.g. `api_key = "${KALSHI_API_KEY}"`) is replaced from `os.environ`. **Gotcha:** a missing var resolves to `""` and logs a `logger.error` ("credentials will be empty") — it does **not** raise, so auth fails silently downstream.

### `_apply_env_overrides` — well-known vars → nested keys
Values are type-coerced (`true`/`false`→bool, then int, then float, else str):

| Env var | Target key |
|---------|-----------|
| `KALSHI_API_KEY` / `KALSHI_USER_ID` / `KALSHI_PRIVATE_KEY_PATH` | `exchange.kalshi.*` |
| `POLYMARKET_API_KEY` / `_API_SECRET` / `_PASSPHRASE` / `_ADDRESS` | `exchange.polymarket.*` |
| `KRAKEN_API_KEY` / `KRAKEN_API_SECRET` | `exchange.kraken.*` |
| `IBKR_HOST` / `IBKR_PORT` / `IBKR_CLIENT_ID` / `IBKR_PAPER` | `exchange.ibkr.*` |
| `ALPACA_API_KEY` / `ALPACA_API_SECRET` | `exchange.alpaca.*` |
| `PUBLIC_API_SECRET` / `PUBLIC_ACCOUNT_ID` | `exchange.public.*` |
| `SIBYL_BANKROLL_CENTS` | `risk.bankroll_cents` |
| `SIBYL_PAPER_MODE` | `paper_mode` |
| `SIBYL_LOG_LEVEL` | `logging.level` |
| `SIBYL_LOG_FORMAT` | `logging.json_output` |
| `ANTHROPIC_API_KEY` | `claude_validator.api_key` |

### Validation
- `load_config(strict=True)` → `ValueError` on any unknown key (else warn+drop).
- Explicit `path=` that doesn't exist → `FileNotFoundError`. The auto-discovered files are skipped silently when absent.

## Hot Reload

`SibylConfig.reload_from(other)` copies only trading-safe sections from a freshly-loaded config and returns a list of `field: old -> new` change strings. `_RELOADABLE_SECTIONS` whitelists `risk`, `strategies`, `monitoring`, and three `trader.*` fields (`poll_interval_seconds`, `paper_spread_cents`, `paper_slippage_cents`). Exchange credentials, domain configs, logging, and structural fields are **deliberately excluded** — those require a full restart. Each call bumps `_reload_count` / `_last_reload_at` (runtime-only, not TOML-backed).

## Notes

- **Money is cents.** Bankroll/CVaR/cost knobs are integer cents (`bankroll_cents`, `cvar_elevated_cents`, `round_trip_cost_cents`, …) — never floats for money.
- `configs/supervisor.toml` and `configs/research_sources.toml` are loaded **directly** by their services, not through `SibylConfig` (`SibylConfig.supervisor` is a raw `dict`). See the `__init__.py` docstring.

## See also

- CLAUDE.md Module Map → `src/sibyl/config/` row ("TOML config loader + schemas").
- `docs/KEY_CLASSES.md` for the full per-class catalog.
