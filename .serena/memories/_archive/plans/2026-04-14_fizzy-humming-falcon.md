# Maximum Alpha Push: COMPLETE

## Final Results

### v8 Ablation (6 experiments, Apr 13, 2026)

| Run | Lever | IC | IC IR | Hit% | Mono | Verdict |
|-----|-------|-----|-------|------|------|---------|
| v8b | baseline (retrain) | 0.111 | 0.847 | 87.2% | 0.70 | — |
| **v8c** | **+ residualize** | **0.112** | **1.106** | **89.2%** | **0.90** | **WINNER** |
| v8d | + rank norm | 0.104 | 0.881 | 75.7% | 0.90 | Hurts |
| v8e | + quality 20% | 0.084 | 0.720 | 71.6% | 1.00 | Hurts IC, perfect mono |
| v8f | + meta-features | 0.113 | 0.967 | 82.4% | 0.70 | Neutral/hurts |
| v8g | + options NaN | 0.112 | 1.105 | 89.2% | 0.90 | No-op |

### Conclusion
v8c (residualization only) is the production candidate. Deploy to nucbox soak.

## Deployed (ready for nucbox)
- `configs/paper_equities_v8c.toml` — soak config
- `deploy/systemd/sibyl-equities-v8c-paper.service` — systemd unit
- `deploy/systemd/sibyl-paper-vrp.service` — VRP harvest unit
- `scripts/soak_status.sh` — updated with v8c + VRP monitoring

## All Code Completed (17 items)
All implementation, testing, training, and deployment configs are done and pushed.
