# Domain Plugin System

Domain-agnostic plugin architecture for routing prediction market contracts to specialized models.

## Architecture

```
Contract ID ──▶ DomainRegistry ──▶ parser.can_handle()? ──▶ DomainPlugin
                     │                                          │
                     │  (first match wins)                      ├── get_parser()
                     │                                          ├── get_model()
                     ▼                                          ├── get_prediction_context()
              parse_contract()                                  └── get_feature_groups()
                     │
                     ▼
              ContractMetadata
              {domain, contract_type, raw_id, extra}
```

## Registered Domains

| Domain | Plugin | Parser Prefixes | Model Type |
|--------|--------|-----------------|------------|
| NFL | `NFLDomainPlugin` | `KXNFL`, `KXSB`, `KXAFC`, `KXNFC` | XGBoost (3 sub-models) + Elo/MC futures |
| Crypto | `CryptoDomainPlugin` | `KXBTC`, `KXETH` + Polymarket tokens | XGBoost + BS fallback + DirichletStacker |
| Economics | `EconomicsDomainPlugin` | `KXCPI`, `KXGDP`, `KXRATECUTCOUNT`, `KXPAYROLLS` | Rule-based (FRED data) |
| MLB | `MLBDomainPlugin` | `KXMLB` | XGBoost (3 sub-models) |
| NHL | `NHLDomainPlugin` | `KXNHLGAME`, `KXNHL-` | XGBoost (3 sub-models) |
| Weather | `WeatherDomainPlugin` | `KXHIGH`, `KXLOW`, `KXSNOW` | Bias-corrected GFS (normal CDF) |
| Equities | `EquitiesDomainPlugin` | Stock tickers (S&P 500) | LightGBM LambdaRank (v7, Festina production) |
| Futures | `FuturesDomainPlugin` | CME/CBOT `{ROOT}{month}{YY}` (e.g. `MESM26`), roots from `configs/futures_specs.json` | Placeholder (constant 0.5; overlay strategies `TSMOMStrategy` / `EquityIndexBetaHedge` emit signals directly) |

## ABCs (base.py)

| Class | Purpose |
|-------|---------|
| `DomainPlugin` | Bundles parser + model + context + feature groups |
| `PredictionModel` | `predict()` / `predict_full()` / `load()` / `unload()` |
| `ContractParser` | `can_handle(contract_id)` / `parse(contract_id)` |
| `ContractMetadata` | Parsed output: domain, contract_type, raw_id, extra dict |

## Registry (registry.py)

| Method | Purpose |
|--------|---------|
| `register(plugin)` | Add a domain plugin (first-match-wins ordering) |
| `add_parser(domain, parser)` | Add extra parser (e.g., Polymarket token parser) |
| `get_plugin(contract_id)` | Route contract to its domain plugin |
| `parse_contract(contract_id)` | Parse contract via correct domain parser |
| `get_model(domain)` | Lazy-load and cache domain model |
| `configure_all(config)` | Apply per-domain config from TOML |
| `status()` | Return health diagnostics dict |

### Routing Safety

- `try/except` per parser in routing loop -- one bad parser cannot crash all routing
- `can_handle()=True` + `parse()=None` falls through to next parser
- Failed model load cached as `None` sentinel (prevents infinite retry in hot loops)
- `None`/empty `contract_id` guard at entry

## Adding a New Domain

1. Create `src/sibyl/domains/{name}/`
2. Implement `{Name}DomainPlugin(DomainPlugin)` in `plugin.py`
3. Implement `{Name}ContractParser(ContractParser)` in `parser.py`
4. Implement `{Name}PredictionModel(PredictionModel)` in `model.py`
5. Export in `__init__.py`
6. Add `elif domain == "{name}"` in `src/sibyl/cli/factory.py:create_domain_plugin()`
7. Add tests in `tests/unit/domains/{name}/`
8. (Optional) Implement `get_feature_groups()` for FeatureHealthChecker integration

## Files

| File | Purpose |
|------|---------|
| `base.py` | ABC definitions: DomainPlugin, PredictionModel, ContractParser, ContractMetadata |
| `registry.py` | DomainRegistry: routing, model caching, configuration, diagnostics |
| `__init__.py` | Package init (empty) |
