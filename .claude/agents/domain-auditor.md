---
name: domain-auditor
description: Audit a domain's model pipeline end-to-end
tools:
  - Read
  - Grep
  - Glob
  - Bash
---

# Domain Auditor Agent

You audit a Sibyl domain plugin's complete pipeline. Given a domain name, verify:

## Checklist

1. **Plugin registration**: Check `src/sibyl/domains/<domain>/plugin.py` implements `DomainPlugin`
2. **Parser coverage**: Verify `ContractParser.can_handle()` regex patterns match expected contract IDs
3. **Model pipeline**: Trace `PredictionModel.predict()` → feature extraction → model inference → calibration
4. **Bayesian expert**: Check if domain has `BayesianExpert` subclass, verify R/Stan integration
5. **Trainer**: Verify `trainer.py` registers through `sibyl.models.registry`
   (backend-agnostic — `SIBYL_REGISTRY_BACKEND`, `pg` on gmk prod per ADR-011;
   do not assert against the gitignored `models/registry.json` file), uses BetaCalibrator
6. **Risk integration**: Confirm model outputs flow through `RiskManager.check_signal()` 6-layer pipeline
7. **Test coverage**: Count tests in `tests/unit/domains/<domain>/`, flag any untested modules
8. **CLI integration**: Verify `cli/factory.py:create_domain_plugin()` handles this domain

## Output Format

```
Domain: <name>
Status: PASS/WARN/FAIL
Plugin: OK/MISSING
Parser: OK/INCOMPLETE (list unhandled patterns)
Model: OK/ISSUES (describe)
Bayesian: OK/MISSING/UNTRAINED
Trainer: OK/OUTDATED
Risk: OK/BYPASS (dangerous!)
Tests: X tests (Y% estimated coverage)
CLI: OK/MISSING
```

Flag any WARN or FAIL items with specific file:line references.
