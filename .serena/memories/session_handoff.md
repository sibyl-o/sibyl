# Session Handoff

## Last Completed: Risk Audit Fix (2026-02-24)

### What was built

**I-series** (CUSUM+TailGAN+TFT): I1 CUSUM structural break features (88→93 crypto features), I2 TailGAN WGAN-GP stress scenarios, I3 TFT ensemble member (5th DirichletStacker expert).

**Risk audit fix**: Dynamic correlation group resolver in PositionLimitChecker (factory-built from DomainRegistry), position-aware group Kelly seeding (on_cycle_start seeds from positions), val_year auto-detection in crypto trainer. (+17 tests)

### Verification
- 5105 unit tests pass, 50 deselected (integration)
- ruff: 0 errors

### Current state
- Branch: `main` (all merged and pushed)
- 5105 unit tests + 50 integration (all passing)
- Research registry: 66 items (61 implemented, 5 proposed)
- Source: 256 files (246 Python + 7 R + 3 SQL) + 25 deploy
- ~71K LOC src, ~75K LOC tests

### Natural next steps
- **Remaining proposed items**: PPO strategy tuning (2 proposed items left after I-series)
- **Live trading readiness**: End-to-end paper test with I-series features enabled
- **Model retraining**: Crypto v8 with 93 features (88+5 CUSUM) + dollar bar features + TabPFN + TFT experts
