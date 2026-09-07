# equities_v9_metafeats — 4-week shadow soak (F2 / #44 follow-up)

> ⚠ **OBSOLETE (2026-09-01):** the soak object is label VOID (2026-09-01): the registered IC 0.158 / IR 1.221 / PBO 0.0 were measured on the RETIRED per-ticker-phase basis (ADR-028; `n_periods=148` is that basis's signature, `pbo_n_splits=0` makes the PBO vacuous), and the artifact `models/equities_v8_use_meta_features_2026-05-31` is MISSING from gmk and every surviving borg archive — unrecoverable, never re-scorable. Operator action pending: demote to `deprecated`. Corrected-basis question → `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md` (pre-registered paired retrain; never a promotion). and the kill gates below (IC ≥ 0.1391, IR ≥ 0.70, hit ≥ 0.75) are the ADR-028-RETIRED bar. Kept for provenance only.

The PR-2.E3 lever ablation (#403) showed `use_meta_features` lifts rank IC
by +21.6% vs v7 — the largest single-lever lift any v8 variant has produced.
But it degrades IR (−14%) and hit rate (−9%). This runbook codifies the
4-week soak procedure that resolves whether the IC lift survives out-of-
sample and whether the IR/hit-rate cost is structural or sample-size noise.

The decision rule + kill-switches are also encoded in
`scripts/check_v9_metafeats_soak.py` — exit-code-driven so cron / chatops /
autopilot can enforce automatically.

## Model identifier

`equities_v9_metafeats_<YYYY-MM-DD>` where `<YYYY-MM-DD>` is the training date
on gmk. As of 2026-05-25 the canonical id is `equities_v9_metafeats_2026-05-25`.

## Soak gate (kill-switches)

| Condition | Action | Rationale |
|---|---|---|
| Realized IR over the window < 0.70 | **REJECT** | Static IR=0.908 was best-case; ≥30% deeper than v7's 1.06 is structural failure |
| Hit rate < 0.75 | **REJECT** | Operationally too noisy; Kelly sizing breaks down |
| Realized rank IC < 0.1391 (v7's level) | **REJECT** | The lift was a backtest artifact |
| All three thresholds pass + ≥ 4 weeks of data | **PROMOTE to canonical** | Soak validated the lift |
| One threshold borderline (within 5% of the cut) | **EXTEND soak 4 more weeks** | Need more samples |
| Two or more thresholds fail | **REJECT + document** | Real degradation, not sample noise |

## Operator action — register on gmk

The ablation script writes the model to `models/equities_v9_metafeats_<date>/`
and an entry to `models/registry.json` with `status=experimental`. The
cleanup job reaps experimental dirs aggressively (see the cleanup-policy
issue tracked below), so the operator must promote the entry to
`shadow_production` BEFORE the next cleanup cycle (daily at 00:03 EDT):

```bash
ssh gmk
cd /home/sibyl/sibyl
.venv/bin/python -c "
import json, datetime
reg_path = 'models/registry.json'
reg = json.load(open(reg_path))
date = '2026-05-25'  # update if re-trained on a different date
src_id = f'equities_v8_use_meta_features_{date}'
dst_id = f'equities_v9_metafeats_{date}'
assert src_id in reg, f'{src_id} not in registry — re-train first'
entry = dict(reg[src_id])
entry['status'] = 'shadow_production'
entry['notes'] = (entry.get('notes', '') +
  ' | F2 soak from ' + datetime.date.today().isoformat() +
  ' per docs/runbooks/equities_v9_metafeats_soak.md')
entry['soak_started_at'] = datetime.datetime.now(datetime.UTC).isoformat()
entry['soak_kill_switches'] = {
    'min_ir':        0.70,
    'min_hit_rate':  0.75,
    'min_rank_ic':   0.1391,
    'borderline_margin_pct': 0.05,
}
reg[dst_id] = entry
del reg[src_id]
json.dump(reg, open(reg_path, 'w'), indent=2)
print(f'registered {dst_id} as shadow_production')
"
# Also: move the model dir so cleanup leaves it alone
mv models/equities_v8_use_meta_features_2026-05-25 \
   models/equities_v9_metafeats_2026-05-25
```

## Monitoring during the soak

Every cycle (the Festina executor runs Tue 10:45 ET weekly), the v9 model
runs in parallel with v7 and writes its predictions + realized outcomes
to the validator. Aggregate metrics live in
`data/equities_v9_metafeats_soak.json` (written by the autopilot when it
sees the `shadow_production` status).

Daily cron (or operator on-demand) runs the soak gate:

```bash
ssh gmk
.venv/bin/python scripts/check_v9_metafeats_soak.py \
  --model-id equities_v9_metafeats_2026-05-25
# Exit 0 → continue soaking
# Exit 1 → still warming up (< 4 weeks data)
# Exit 2 → REJECT (one or more hard kill-switches tripped)
# Exit 3 → BORDERLINE (extend soak)
# Exit 4 → READY TO PROMOTE
```

## Stratified analysis (recommended but not gated)

The static IC/IR/hit metrics are aggregates. The questions only stratified
data answers — capture these during the soak so the promotion decision
is informed:

- **Hit rate by conviction tier** — is the model wrong specifically on
  top-decile picks (bad) or near-median picks (Kelly downsizes anyway)?
- **IR by HMM regime** — does fragility cluster in state 2 (high-corr)
  or distribute evenly? Regime-conditional fragility is fixable;
  structural fragility isn't.
- **IC by sector** — is the lift concentrated in tech/momentum (consistent
  with meta-features being trend derivatives) or broad-based?

The soak-gate script does NOT enforce these — they're for operator
interpretation when one of the hard gates is borderline.

## Cross-references

- Ablation result: `data/equities_v8_lever_ablation_use_meta_features.json`
- Forensic write-up: `docs/audits/equities_v8_levers_forensic.md` §"PR-2.E3"
- Substrate PR: #380 (training script), #399 (forensic template),
  #403 (filled-in results + this decision)
- ADR-005 §"Autonomous promotion" — the 4-week soak protocol
- Tracking: TODOS #44 follow-up F2

## Known issue

The 2026-05-25 ablation run had its model dirs + experimental registry
entries reaped by `sibyl-cleanup-models.timer` within 30 minutes of
training completion (the "Keep last 5 experimental per domain" rule
fired immediately because equities already had 8+ experimental entries).
A separate ticket should add a 24h grace period to the cleanup policy
so manually-run ablations have time to be promoted to `shadow_production`
before reaping.

Workaround in the registration block above: rename the dir + flip status
in the same operator session.
