---
name: add-domain-plugin
description: Use when adding a new prediction-market domain plugin to Sibyl (e.g. politics, entertainment) - the required files, registration points, and reference implementations to copy from.
---

# Adding a Domain Plugin

Eight domain plugins are registered: NFL, crypto, economics, MLB, NHL, weather,
equities, and futures (CME futures, ADR-003; not a prediction market, so CLAUDE.md
counts seven). To add another (example: `politics`):

1. Create `src/sibyl/domains/politics/`
2. Implement `PoliticsDomainPlugin(DomainPlugin)` in `plugin.py`
3. Implement `PoliticsContractParser(ContractParser)` in `parser.py`
4. Implement `PoliticsPredictionModel(PredictionModel)` in `model.py`
5. Register in `__init__.py`
6. Add an `if domain == "politics":` branch in `cli/factory.py:create_domain_plugin()`
   (one `if` per domain, each returning its plugin)
7. Add tests in `tests/unit/domains/politics/`

## Which reference implementation to copy

| If the new domain is… | Copy from | Why |
|---|---|---|
| ML-model driven | `crypto` | XGBoost + calibration + feature extractor |
| Rule-based / low-data | `economics` | rule-based + Bayesian hybrid, no heavy training |
| A full sports pipeline | `mlb` or `nhl` | DB tables + features + trainer + market scanner |

## Gotchas

- Step 6 is the one that is easy to miss — a plugin that is implemented and
  registered in `__init__.py` but absent from `cli/factory.py` silently never
  routes.
- If the domain lists binary contests (two contracts per event), wire
  `dedupe_binary_pairs` into its `contract_generator.py` — see
  `.claude/rules/kalshi-betting.md` for the correlated-bet trap. Scanners are
  intentionally raw and emit both sides.
- Scalar-bracket domains (crypto/weather style partitions) are a DIFFERENT
  case: multiple legs are legal, but the whole ladder is one exposure unit.
