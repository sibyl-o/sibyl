# Candidate Backtest CI — F4 / A13 Runbook

PR-gated backtest of registry candidates vs frozen production baseline.

## What it does

When a PR modifies `models/registry.json`, the `candidate-backtest.yml` workflow:

1. **Detects** added or status-modified models (`scripts/detect_candidate_changes.py`).
2. **Backtests** each candidate via `WalkForwardLiveBacktester` against the same 252-day window as the frozen baseline (`scripts/ci_backtest_candidate.py`).
3. **Compares** via `autopilot.promotion_gate.decide` (canary gate) + `overfitting_gate.check_overfitting` (PBO/DSR sub-gate).
4. **Comments** a per-candidate verdict table on the PR.

Until a baseline JSON exists for a domain, the verdict is `NO_BASELINE` (warning, not CI block).

## One-time bootstrap (operator, per domain)

```bash
ssh gmk
cd /home/sibyl/sibyl
set -a && . .env && set +a

# Per-domain — pick the ones with a production model in the registry
for d in equities crypto nfl mlb nhl weather; do
  uv run python scripts/freeze_baseline.py --domain "$d" || echo "FAIL $d"
done

git add data/backtests/
git commit -m "data(backtests): freeze production baselines (F4)"
git push
```

Each baseline JSON looks like (the `ic` / `sharpe` values are illustrative and
pre-ADR-028 — v7's rebaselined figures are 0.0474 / IR 1.331):

```json
{
  "model_id": "equities_v7",
  "domain": "equities",
  "window_days": 252,
  "computed_at": "2026-05-20T18:00:00+00:00",
  "metrics": {
    "ic": 0.139,
    "sharpe": 1.056,
    "hit_rate": 0.572
  }
}
```

## Re-baselining

The baseline is **immutable on purpose**. Only re-baseline when:

- A new model is officially promoted to production (e.g. v7 → v9 after gate clears).
- The backtest window definition changes (rare; both `freeze_baseline.py` and `ci_backtest_candidate.py` must update `BACKTEST_WINDOW_DAYS` in lockstep).

Re-baseline run replaces the JSON; commit as part of the promotion PR.

## Verdict shapes

| Verdict | Emoji | Meaning | CI exit |
|---|---|---|---|
| `GO` | ✅ | Gate passed; candidate beats production within threshold | 0 |
| `PARTIAL` | ⚠️ | Some metric improved, but gate rejected | 0 |
| `NO_GO` | ❌ | Gate rejected; all metrics regressed or flat | 0 |
| `NO_BASELINE` | ⏸️ | No baseline file for this domain — run `freeze_baseline.py` | 0 |
| `INCOMPATIBLE_FEATURES` | 🤷 | Candidate feature set incompatible with baseline | 0 |
| `MISSING_MODEL_ARTIFACT` | 📁 | Registry entry missing path or path doesn't exist on runner | 0 |
| `BACKTEST_FAILED` | 💥 | Backtest crashed or returned NaN | **1** (blocks merge) |

Only `BACKTEST_FAILED` blocks CI — `NO_GO` / `NO_BASELINE` are *informational* so operators decide whether to merge.

## Manual verification

Open a test PR that flips `equities_v8c` `shadow_production` → `candidate` (revert before merge) (v8c was demoted 2026-05-31 and the successor shadow label is VOID — use a synthetic candidate id for this walkthrough). CI should:

1. Detect 1 modified model in domain `equities`.
2. Load `data/backtests/equities_production_baseline.json`.
3. Run walk-forward for the v8c candidate.
4. Comment a delta table comparing v8c vs v7.
5. Verdict should be `GO` (historical claim — v8c was the challenger soaking against v7 at the time; see the note above).

## Force a deliberate `BACKTEST_FAILED`

Open a test PR that adds a model entry with a path pointing at a non-pickle file (e.g. `path: "/etc/passwd"`). CI should:

1. Detect 1 added model.
2. Attempt backtest → exception during model load.
3. Verdict `BACKTEST_FAILED`, CI exit 1, merge blocked.

## Cross-references

- ADR-002 §5 (promotion gate threshold rationale)
- ADR-005 §"Autonomous learning" (where this fits in the loop)
- `src/sibyl/autopilot/retrain_loop.py:_run_walk_forward` (per-domain backtest helper)
- `src/sibyl/autopilot/promotion_gate.py:decide` (gate logic)
- `src/sibyl/autopilot/overfitting_gate.py:check_overfitting` (PBO/DSR sub-gate)
