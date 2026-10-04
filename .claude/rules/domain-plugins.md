---
paths:
  - "src/sibyl/domains/**"
---

# Domain Plugin Development

## Architecture
```
Contract ID -> DomainRegistry -> ContractParser.can_handle() -> DomainPlugin
                                                                    |
                                                            PredictionModel.predict()
```

## Adding a New Domain
1. Create `src/sibyl/domains/<name>/`
2. `plugin.py` — `<Name>DomainPlugin(DomainPlugin)` with `name`, `get_model()`, `get_parser()`
3. `parser.py` — `<Name>ContractParser(ContractParser)` with `can_handle(contract_id)` regex + `parse(contract_id)`
4. `model.py` — `<Name>PredictionModel(PredictionModel)` overriding `predict_full()`, which returns a dict with at minimum `probability` and `confidence` (both 0.0-1.0); the base `predict()` extracts the probability
5. `__init__.py` — register plugin
6. `cli/factory.py:create_domain_plugin()` — add `elif domain == "<name>"`
7. `tests/unit/domains/<name>/` — tests

## Existing Domains
| Domain | Model Type | Data Source | Production features |
|--------|-----------|-------------|----------|
| NFL | XGBoost (`nfl_lf4_20260711`, gmk-only artifact) | PostgreSQL | 88 |
| Crypto | XGBoost+BS+Dirichlet (`crypto_v16b`) | Parquet | 53 (of 104) |
| Economics | Rule-based + Bayesian (`economics_bayesian_v3`) | FRED API | 15 (+ per-indicator CPI/GDP/PAYROLLS) |
| MLB | XGBoost (no production model since 2026-08-08) | PostgreSQL + Statcast | ~151 |
| NHL | XGBoost (`nhl_honest_20260711`, gmk-only artifact) | PostgreSQL + NHL API | — (gmk-only) |
| Weather | GFS+XGBoost (`weather_v2`) | Open-Meteo + NWS + GFS | 34 (of 58) |
| Equities | LightGBM LambdaRank (`equities_v7`) | Polygon/FMP/SEC EDGAR/UW | 97 (of 497) |
| Futures | 0.5 placeholder stub; TSMOM / beta-hedge emit signals directly (ADR-003 Phase 1) | CME / CBOT | — |

Model names + feature counts are a snapshot of `models/README.md`'s Production Roster
(2026-09-25); live status is `sibyl model list` on gmk. `nfl_props` is a record-only observer,
deliberately NOT a plugin (no `plugin.py`, no `cli/factory.py` entry — see its README).

## Key ABCs (in `src/sibyl/domains/base.py`)
- `DomainPlugin` — abstract base, line ~127
- `PredictionModel` — `predict(contract_id, metadata: ContractMetadata, **context) -> float` (probability 0.0-1.0; delegates to the abstract `predict_full(contract_id, metadata, **context) -> dict[str, Any]`)
- `ContractParser` — `can_handle(contract_id) -> bool`, `parse(contract_id) -> ContractMetadata | None`

## Bayesian Experts
The 7 prediction-market/equity domains have an optional `BayesianExpert` subclass (futures has none: its model is a placeholder) for R/Stan posterior integration.
Base class: `src/sibyl/learning/bayesian_expert.py`
