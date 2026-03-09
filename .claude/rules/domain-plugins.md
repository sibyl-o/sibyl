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
2. `plugin.py` — `<Name>DomainPlugin(DomainPlugin)` with `name`, `can_handle()`, `get_model()`, `get_parser()`
3. `parser.py` — `<Name>ContractParser(ContractParser)` with `can_handle(contract_id)` regex
4. `model.py` — `<Name>PredictionModel(PredictionModel)` with `predict()` returning cents (1-99)
5. `__init__.py` — register plugin
6. `cli/factory.py:create_domain_plugin()` — add `elif domain == "<name>"`
7. `tests/unit/domains/<name>/` — tests

## Existing Domains
| Domain | Model Type | Data Source | Features |
|--------|-----------|-------------|----------|
| NFL | XGBoost | PostgreSQL | 418 |
| Crypto | XGBoost+BS+Dirichlet | Parquet | 170+ |
| Economics | Rule-based + Bayesian | FRED API | 57 |
| MLB | XGBoost | PostgreSQL + Statcast | 151 |
| NHL | XGBoost | PostgreSQL + NHL API | 80+ |
| Weather | GFS+XGBoost | Open-Meteo + NWS + GFS | 42 |
| Equities | XGBoost+Claude LLM | Polygon/FMP/SEC | 123 |

## Key ABCs (in `src/sibyl/domains/base.py`)
- `DomainPlugin` — abstract base, line ~127
- `PredictionModel` — `predict(contract_id, market_data) -> PredictionResult`
- `ContractParser` — `can_handle(contract_id) -> bool`, `parse(contract_id) -> ContractInfo`

## Bayesian Experts
All 7 domains have optional `BayesianExpert` subclass for R/Stan posterior integration.
Base class: `src/sibyl/learning/bayesian_expert.py`
