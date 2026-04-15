# Session Handoff

## Last Completed (Maximum Alpha Push, 2026-04-12 to 2026-04-13)

### Equities v8 Alpha Push (17 items implemented)
- Phase 1: Target residualization (FF5+Mom), rank norm, meta-features, options NaN, quality gate, PBO gate
- Phase 2: VRP harvest deployment, PEADOptionsStrategy
- Phase 3: RecessionProbDetector, regime-conditional covariance, regime-conditional IC, earnings season
- Phase 4: AlphaOrthogonalizer, CostAwareRebalancer (GP 2013)
- Phase 5: Crypto cost_aware target mode
- Phase 6: Deflated Sharpe standalone

### v8 Ablation Results (6 controlled experiments)
- v8c (residualization only) is production candidate: IC=0.112, IR=1.106, hit=89.2%, mono=0.90, PBO=0.0
- Rank norm, quality gate, meta-features, options NaN all hurt or neutral when added individually
- Key finding: residualization improves IC IR by 30% and monotonicity by 28%

### Deployment Configs Created
- `configs/paper_equities_v8c.toml` — v8c soak alongside v7
- `deploy/systemd/sibyl-equities-v8c-paper.service`
- `deploy/systemd/sibyl-paper-vrp.service`
- `scripts/soak_status.sh` updated with v8c + VRP monitoring

## What's Next
1. Deploy v8c + VRP to nucbox (configs ready, systemd units created)
2. Monitor v8c vs v7 A/B soak for 2 weeks
3. Phase 1F stacking (LightGBM+CatBoost+ElasticNet) — only if v8c soak validates
4. Phase 2C skew arbitrage — after VRP validates options pipeline
5. Phase 5B crypto market impact model

## Branch State
- On `main`, all pushed
- 15,669 unit + 292 integration tests passing
- Key commits: 0f9e78d3, e4473329, 877e07b8, 7acf1d49, 3065b33f