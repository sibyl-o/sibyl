# Deploy v8h DL Stacker to gmk

Operational runbook for the Slice 3 / Stage 3 autonomous flywheel work
(PRs #34 → #35 → #36 → #37 → #38 → #39). Deploys the
`sibyl-retrain-dl-experts-equities` user-scope timer and verifies the
first end-to-end run.

## Prerequisites

All 6 PRs merged to `main`:

- [ ] #34 `feat(routines): 21-settlement-stream-health + session log`
- [ ] #35 `feat(equities): 5 DL expert trainers + shared scaffold (Slice A+B)`
- [ ] #36 `feat(equities): EquitiesDLStacker + EquitiesPredictionModel integration (Slice C)`
- [ ] #37 `feat(equities): train_all orchestrator + systemd weekly retrain + equities_v8h candidate (Slice D)`
- [ ] #38 `feat(equities/trainer): dump training panel parquet for DL-expert orchestrator (Slice E1)`
- [ ] #39 `feat(equities/plugin): plumb feature_sequence into prediction context (Slice E2)`

After merge, **wait for the next v7 autopilot retrain** (Sun 02:00 UTC via
`sibyl-autopilot-retrain.timer`) so `data/equities/training_panel.parquet`
gets produced. Without that file, the DL retrain timer's first run fails
with a clear `panel parquet not found` error.

Verify panel exists before deploying:

```bash
ssh gmk 'ls -la /home/sibyl/sibyl/data/equities/training_panel.parquet'
# Expected: file present, size > 1MB, mtime within last 7 days
```

## Deploy steps

### 1. Pull latest on gmk

```bash
ssh gmk 'cd /home/sibyl/sibyl && git pull --ff-only origin main'
```

Verify the new files landed:

```bash
ssh gmk 'ls -la /home/sibyl/sibyl/deploy/systemd-user/sibyl-retrain-dl-experts-equities.{service,timer}'
ssh gmk 'ls -la /home/sibyl/sibyl/models/equities_v8h/'
ssh gmk 'ls -la /home/sibyl/sibyl/src/sibyl/domains/equities/dl_experts/'
```

### 2. Sync user units + daemon reload

```bash
ssh gmk 'cd /home/sibyl/sibyl && bash scripts/sync_user_units.sh'
```

`sync_user_units.sh` is idempotent — it copies any changed `.service`/`.timer`
files into `~/.config/systemd/user/` and runs `systemctl --user daemon-reload`
once if anything changed.

### 3. Enable the timer

```bash
ssh gmk 'systemctl --user enable --now sibyl-retrain-dl-experts-equities.timer'
ssh gmk 'systemctl --user list-timers | grep dl-experts-equities'
```

Expected output: timer registered, next firing time = next Sunday 02:00 CT.

### 4. Manually trigger the first run

Don't wait for Sunday — trigger immediately to validate end-to-end before
the production cron fires:

```bash
ssh gmk 'systemctl --user start sibyl-retrain-dl-experts-equities.service'

# Monitor — this takes 30-90 minutes on ROCm depending on data volume.
ssh gmk 'journalctl --user -u sibyl-retrain-dl-experts-equities.service -f'
```

Watch for:

- `train_all_experts: panel=<rows>, <N> sequences` — orchestrator started
- 5 lines `<expert> training succeeded in <s>s (val_rank_ic=<ic>)` — one per
  expert (sequential, ~10-30min each)
- `EquitiesDLStacker fitted: 5 experts, weights={...}` — stacker fit succeeded
- `train_all_experts done: 5/5 experts succeeded, stacker_fitted=True`

### 5. Verify v8h artifacts on disk

```bash
ssh gmk 'ls -la /home/sibyl/sibyl/models/equities_v8h/{tft,patch_tst,mamba,kan,chronos_lite}/{config.json,model.pt}'
ssh gmk 'ls -la /home/sibyl/sibyl/models/equities_v8h/dl_stacker.json'
ssh gmk 'cat /home/sibyl/sibyl/models/equities_v8h/train_all_summary.json | jq ".stacker_fitted, .stacker_weights, [.experts[] | {expert_id, success, val_rank_ic}]"'
```

Expected:

- 5 expert directories each with `config.json` + `model.pt`
- `dl_stacker.json` with `fitted: true` and per-expert weights
- `train_all_summary.json` with all 5 experts `success: true` and finite `val_rank_ic`

### 6. Verify v7 baseline path is unaffected

The DL stacker is fail-closed. Production should still be running v7 baseline
behavior unless `feature_sequence` is being assembled successfully:

```bash
ssh gmk 'systemctl --user status sibyl-paper-equities | head -20'
# Expected: active (running), no errors loading v7
```

To confirm the stacker is engaging on production prediction calls (post-deploy
end-to-end), tail the paper-trading log and watch for `stacker_weights` keys
in prediction outputs. The first time the paper trader runs after deploy,
it should pick up the panel parquet + load the v8h overlay automatically.

### 7. Soak

The next 4 weeks of paper trading are the natural soak window. v8h is registered
as `status=experimental`. The tournament's auto-promote gate will only flip
v8h to `shadow_production` when:

- Walk-forward IC > baseline (0.139 + 0.01 delta) for ≥ 4 consecutive rounds
- DSR ≥ 0.5
- (Other gates per `tournament.py:auto_promote_eligible`)

**Do NOT manually promote until the gate passes.** That's the whole point
of the autonomous flywheel.

## Rollback

If anything goes wrong:

```bash
# Stop + disable the timer (prevents future runs).
ssh gmk 'systemctl --user disable --now sibyl-retrain-dl-experts-equities.timer'

# Remove the v8h artifacts (forces production to fall back to v7 baseline).
# Production paper trader uses models/equities_v7 as primary; v8h is only loaded
# when EquitiesPredictionModel(model_dir="models/equities_v8h") is constructed
# explicitly — which nothing in production currently does (it's experimental).
# So the rollback effectively just freezes v8h development.
ssh gmk 'mv /home/sibyl/sibyl/models/equities_v8h /home/sibyl/sibyl/models/equities_v8h.disabled'

# Optional: revert the merge commits on main if any of the 6 PRs introduced a regression.
```

## Failure modes + diagnostics

| Symptom | Likely cause | Fix |
|---|---|---|
| `panel parquet not found` | v7 hasn't retrained since merge | Wait for `sibyl-autopilot-retrain.timer` to fire |
| `Only N sequences (need >= 10)` | Panel too small | Increase `--n-rows` budget on v7 trainer or reduce `--lookback` |
| Per-expert failure but others succeed | One trainer crashed (OOM, ROCm bug) | Check `train_all_summary.json` for the error; re-run `train_all` for that expert in isolation |
| All 5 experts fail | torch import / ROCm misconfigured | `ssh gmk 'systemctl --user status sibyl-retrain-dl-experts-equities.service'` for full traceback |
| `stacker_fitted: false` | All experts failed | Same as above |
| Paper trader not engaging stacker | `feature_sequence` not assembling (panel mismatch / insufficient history) | Set `panel_parquet` config to a fresher path, or check feature_names.json matches panel columns |
