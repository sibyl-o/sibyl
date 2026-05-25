# E2 — Equities multi-horizon shadow (scoping)

Per TODOS.md `[E2]`: train a v8-family sibling at a different horizon than
v7's 252d default, register as `candidate`, run 4-week paper soak. Opens
a new alpha dimension — no live equity model trades anything other than
v7's 252d horizon today.

## Operator decision: which horizon

The substrate ships only after the operator picks **one** of:

| Horizon | Name | Why |
|---|---|---|
| 5d | Weekly | High turnover, captures earnings + news drift; risk: dominated by execution cost |
| 21d | Monthly | The MOP 1m horizon, well-studied — empirically the strongest standalone TSMOM band on equities |
| 63d | Quarterly | The MOP 3m horizon, less crowded than monthly; aligns with reporting cadence |

Recommended starting point: **21d**. Three reasons:
1. **Empirical evidence** — MOP (2012) Table III shows 1m TSMOM as the largest individual contributor across asset classes; equities is no exception
2. **Existing substrate** — PR #298 added `--horizon` to the trainer; 21d is exercised once in `models/equities_v7_5d` (proves the pipeline works at non-252d)
3. **Soak window match** — 4-week soak gives ~4 IC observations at 21d, vs only ~2 at 63d; statistical power matters for the gate

## Acceptance criteria

A v8 monthly-horizon sibling is "soaked + ready to evaluate" when:

1. Model registered as `equities_v8_h21_<date>` with `status=candidate`
2. Paper soak running ≥ 4 weeks against the validator's monthly-horizon
   buckets
3. At least 4 walk-forward rank IC observations recorded
4. Comparison row written to `data/equities_v8_h21_soak.json` matching
   the format of `data/equities_v8_lever_ablation_*.json`

Promotion gate (after the soak):

| Metric | Threshold | Source |
|---|---|---|
| rank IC | ≥ v7's 252d IC × 0.85 | horizon dilution discount — shorter horizons typically have lower per-period IC but more periods, so ratio matters more than absolute |
| rank IC IR | ≥ 0.80 | independent of horizon; below this the signal is too noisy to size |
| hit rate | ≥ 0.55 | weaker than v7's 0.90 because 21d has more sign-flips, but anything below random+5% is unacceptable |

If all three pass → promote to `shadow_production`, then ADR-005 4-week
soak before live routing.

## What this PR does NOT ship

- The actual training run (operator-driven on gmk)
- The shadow-soak systemd service (one-time wire after operator picks
  the horizon)
- The PortfolioOrchestrator multi-horizon allocation logic (separate
  follow-up — currently the orchestrator is horizon-agnostic at the
  domain level)

## Files touched when E2 ships

| Path | Change |
|---|---|
| `configs/paper_equities_h21.toml` | NEW — config mirroring `paper_equities.toml` with `horizon_days=21` |
| `deploy/systemd-user/sibyl-paper-equities-h21.service` | NEW — paper daemon |
| `models/registry.json` | NEW entry `equities_v8_h21_<date>` |
| `data/equities_v8_h21_soak.json` | NEW — soak metrics accumulated by the validator pipeline |
| `docs/audits/equities_v8_h21_soak.md` | NEW — forensic write-up after the soak |

## Operator command sequence (when ready)

```bash
# 1. Train the model (~30min on gmk, mirrors PR-2.E3 ablation runtime)
ssh gmk
cd /home/sibyl/sibyl
.venv/bin/python -m sibyl.domains.equities.trainer \
  --horizon 21 \
  --output-dir models/equities_v8_h21_$(date -u +%Y%m%d)

# 2. Register
# (the trainer does this automatically with status=experimental; the
# operator promotes to candidate by editing models/registry.json after
# eyeballing the in-sample metrics)

# 3. Wire the paper daemon
cp deploy/systemd-user/sibyl-paper-equities-h21.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sibyl-paper-equities-h21.service

# 4. Watch the soak metrics
ls -la data/equities_v8_h21_soak.json  # populated by the validator
```

## Cross-references

- TODOS.md `[E2]`
- ADR-005 §"Autonomous promotion"
- Trainer horizon flag: PR #298
- Single-horizon precedent: `models/equities_v7_5d/` (deprecated; proved pipeline works)
- Multi-horizon TSMOM substrate (futures parallel): PR #406 (MOP signal computer — same shape)
