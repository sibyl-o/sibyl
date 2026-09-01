# Deploy the v17 crypto cohort to gmk

Operational runbook for the v17 cohort autonomous-learning loop
(plan: `.serena/memories/plans/2026-05-17_v17-cohort-training.md`).
Trains five deep-learning architectures (TFT, Mamba, iTransformer, KAN,
WaveNet) and ships them in shadow alongside the production
`sibyl-paper-crypto` trader so the tournament leaderboard's
per-challenger Brier-skill numbers start accumulating against real
settlements.

After all seven substrate PRs land, this runbook is the playbook for
moving the v17 cohort from "merged code" to "live shadow learners."

## Prerequisites

### PRs landed on `main`

- [ ] **#158** — tournament `model_id_filter` substrate (already merged 2026-05-17 — verify)
- [ ] **#168** — `FeatureHistoryBuffer` refactor
- [ ] **#163** — Phase 1: `cohort_training.train_and_register` + `scripts/train_crypto_v17_cohort.py`
- [ ] **#164** — Phase 2: `SingleExpertPredictor`
- [ ] **#166** — Phase 3a: `CohortShadowRunner` + `configs/paper_crypto_v17_cohort.toml`
- [ ] **#169** — Phase 3b: `CohortShadowDaemon` + `scripts/run_crypto_v17_cohort_shadow.py` + systemd unit
- [ ] **#173** — Phase 4: integration test

Quick check:

```bash
ssh gmk 'cd /home/sibyl/sibyl && git log --oneline main -25 | grep -iE "v17 cohort|FeatureHistoryBuffer|model_id_filter"'
```

Expect 6–7 commits matching the substrate work.

### Data prerequisites

- [ ] `data/crypto/BTC_1h.parquet` + `data/crypto/ETH_1h.parquet` present and refreshed
      within the last 24h (the cohort daemon's price service consumes these)
- [ ] `models/registry.json` writable by the `sibyl` user
- [ ] `data/validator_decisions.jsonl` directory exists (the existing
      production crypto paper trader already writes here, so this is normally
      a given — verify with `ls -la /home/sibyl/sibyl/data/validator_decisions.jsonl`)

### Compute prerequisites

- [ ] `pip install 'sibyl[deep]'` installed on gmk so torch is importable
- [ ] `python -c "import torch; print(torch.cuda.is_available())"` returns
      `True` on the M4 / `False` on the gmk Xeon — both are fine, CPU
      fallback adds ~6× wall-clock per architecture but otherwise works
      end-to-end

## Step 1 — Pull latest on gmk

```bash
ssh gmk 'cd /home/sibyl/sibyl && git pull --ff-only origin main'
```

Verify the substrate files landed:

```bash
ssh gmk 'ls -la /home/sibyl/sibyl/src/sibyl/domains/crypto/{cohort_training,cohort_shadow,cohort_shadow_daemon,single_expert_predictor,feature_history}.py'
ssh gmk 'ls -la /home/sibyl/sibyl/scripts/{train_crypto_v17_cohort,run_crypto_v17_cohort_shadow,seed_crypto_v17_cohort}.py'
ssh gmk 'ls -la /home/sibyl/sibyl/deploy/systemd-user/sibyl-paper-crypto-v17-cohort.service'
ssh gmk 'ls -la /home/sibyl/sibyl/configs/paper_crypto_v17_cohort.toml'
```

All eight files should be present.

## Step 2 — Seed the tournament challenger specs

This is cheap (registers 5 `ChallengerSpec` rows in the crypto
tournament; no model load, no training). Idempotent — re-running is a
no-op for already-seeded entries.

```bash
ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python scripts/seed_crypto_v17_cohort.py --json'
```

Expected stdout:

```
seeded:tft=crypto_tft_v17@data/research/tournament_state_crypto.json
seeded:mamba=crypto_mamba_v17@data/research/tournament_state_crypto.json
seeded:itransformer=crypto_itransformer_v17@data/research/tournament_state_crypto.json
seeded:kan=crypto_kan_v17@data/research/tournament_state_crypto.json
seeded:wavenet=crypto_wavenet_v17@data/research/tournament_state_crypto.json
{"dry_run": false, "architectures": [...], "results": [...], "n_seeded": 5, "n_already": 0, "n_skipped": 0}
```

If you see `already-seeded:` instead of `seeded:` for some architectures,
that's fine — partial reruns are expected to be no-ops.

## Step 3 — Train the 5 architectures

The longest step.

> **Updated timing 2026-05-20** (post-H18 measurement; replaces the
> earlier ~90 min/arch GPU estimate). On gmk's AMD/ROCm box, the
> production GPU path **silently falls back to CPU** for every
> architecture (the libdrm probe failure is logged at WARN and
> training continues on CPU). Real wall-clock measurements during the
> 2026-05-19 cohort run:
>
> | Stage                                  | gmk CPU (1h interval)     |
> |----------------------------------------|---------------------------|
> | Sample-gen (BTC, full strikes×expiries)| **3.0 hours**             |
> | Sample-gen (ETH, full strikes×expiries)| **3.1 hours**             |
> | Sequence-build (lookback=24, 872k rows)| ~12 sec                   |
> | One DL architecture train (CPU)        | **8–14 hours per arch**   |
> | Peak memory (full sample set, no cap)  | **54 GB + 37 GB swap**    |
>
> Net: a full BTC+ETH × 5-arch run is **12–15 hours per asset pair**
> on the current hardware, and risks OOM (see 2026-05-19 incident:
> killed at iTransformer start, 54 GB peak).
>
> **Operational implications:**
> 1. **Always use a transient systemd unit, not bare tmux.** A tmux
>    session dies when its server is reaped; the long sample-gen +
>    training run loses ~7+ hours of progress. Use
>    ``systemd-run --user --unit=v17-cohort-train.service --property=MemoryMax=30G``
>    (the MemoryMax cap turns silent OOM-kill into a clean exit you
>    can detect).
> 2. **Run one architecture at a time** during initial validation —
>    a single arch with `--asset BTC --strike-pct 1.0 --expiry-days 7
>    --n-epochs 10` finishes in ~30 min on capped data and exercises
>    the full path including the Phase E12 calibrator sidecar.
> 3. **Plan the day around it.** Kick off mid-morning; expect rolling
>    completions over 16–24 hours; reserve the next-day morning for
>    Step 3c verification + Step 4 deploy.

### 3a. Dry-run first

```bash
ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python scripts/train_crypto_v17_cohort.py --dry-run --json'
```

Expected: one `would-train:` line per architecture + a JSON summary.
If the script errors at this stage (`config not found`, `data dir
missing`, etc.), fix before proceeding — the actual training run is
expensive and you don't want to fail 60 minutes in.

### 3b. Real training (one architecture per transient unit)

The previous bare-tmux pattern lost a 7-hour run during the
2026-05-19 incident — tmux server died, SIGHUP killed the python
process. Use a transient systemd-run unit instead, one per
architecture so an OOM in one arch doesn't cascade:

```bash
ssh gmk
# Launch one arch — repeat with --arch mamba/itransformer/kan/wavenet
# as each completes (the registry is idempotent, so re-running a
# completed arch is a no-op).
# sibyl: no-exit-contract (trainer, not a detector — plain 0/non-zero semantics;
# see src/sibyl/monitoring/exit_contract.py)
systemd-run --user --unit=v17-train-tft.service \
  --working-directory=/home/sibyl/sibyl \
  --setenv=PYTHONUNBUFFERED=1 \
  --property=MemoryMax=30G \
  --description="v17 TFT training" \
  bash -c '/home/sibyl/sibyl/.venv/bin/python scripts/train_crypto_v17_cohort.py --arch tft 2>&1 | tee logs/v17_tft_$(date -u +%Y%m%d_%H%M%SZ).log'

# Monitor
systemctl --user status v17-train-tft.service
journalctl --user -u v17-train-tft.service -f
```

The `MemoryMax=30G` cap is conservative for the 64 GB gmk box and
turns silent OOM-kill into a clean exit (the service goes to
`failed` state instead of trashing memory + swap).

If you want a faster validation run before committing to the full
6-hour sample-gen, pass scope-reduction flags:

```bash
# ~30 min on capped data: BTC only, ATM only, 7d expiry only.
... scripts/train_crypto_v17_cohort.py --arch tft --asset BTC \
    --strike-pct 1.0 --expiry-days 7 --n-epochs 10
```

Per-architecture progress is logged via the standard `INFO` cadence
(`Trainer.train` logs every 10 epochs).

### 3c. Verify all 5 models registered

```bash
ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python -c "
from sibyl.models.registry import ModelRegistry
r = ModelRegistry()
for arch in (\"tft\", \"mamba\", \"itransformer\", \"kan\", \"wavenet\"):
    e = r.get(f\"crypto_{arch}_v17\")
    print(arch, e.status if e else \"MISSING\", e.path if e else \"-\")
"'
```

Expected: 5 rows, each `experimental`, paths pointing at
`models/crypto_<arch>_v17`.

### 3d. Spot-check artifact directories

```bash
ssh gmk 'ls -la /home/sibyl/sibyl/models/crypto_{tft,mamba,itransformer,kan,wavenet}_v17/*/'
```

Each subdir contains:
- `config.json` (model hyperparams)
- The architecture's `.pt` or `.bin` state-dict
- `train_meta.json` (sidecar from `cohort_training.train_and_register`,
  read by `SingleExpertPredictor`)

If `train_meta.json` is missing in any subdir, the daemon will fall back
to model_id parsing — works but indicates the training driver wasn't
the producer. Investigate via `journalctl --user -u <train-unit>` (if
you set up a unit) or the tee'd log.

## Step 4 — Deploy the cohort shadow systemd unit

### 4a. Install user units + reload

```bash
ssh gmk 'cd /home/sibyl/sibyl && bash scripts/sync_user_units.sh'
ssh gmk 'systemctl --user daemon-reload'
```

### 4b. Copy config into operator-owned path

The systemd unit's `ExecStart` reads `/etc/sibyl/paper-crypto-v17-cohort.toml`
(operator-owned, separate from the in-repo example at
`configs/paper_crypto_v17_cohort.toml`):

```bash
ssh gmk 'sudo cp /home/sibyl/sibyl/configs/paper_crypto_v17_cohort.toml /etc/sibyl/paper-crypto-v17-cohort.toml'
ssh gmk 'sudo chown sibyl:sibyl /etc/sibyl/paper-crypto-v17-cohort.toml'
ssh gmk 'sudo chmod 0640 /etc/sibyl/paper-crypto-v17-cohort.toml'
```

(The 0640 perm matches `/etc/sibyl/env` per the 2026-05-13 outage
post-mortem.)

### 4c. Enable + start

```bash
ssh gmk 'systemctl --user enable --now sibyl-paper-crypto-v17-cohort'
ssh gmk 'systemctl --user status sibyl-paper-crypto-v17-cohort'
```

Expect `Active: active (running)` and a recent cycle-summary line in
the log.

## Step 5 — Monitor accumulation

### 5a. Live journal tail

```bash
ssh gmk 'journalctl --user -u sibyl-paper-crypto-v17-cohort -f --since "5 min ago"'
```

Per-cycle summary lines look like:

```
2026-05-18 14:32:01 INFO cohort daemon started: version=v17 cycle=60s predictors=5 decisions=data/validator_decisions.jsonl
2026-05-18 14:32:01 INFO cohort cycle 1: contracts=12 extracted=12 recorded=0 skipped=60 buffer=12
2026-05-18 14:33:02 INFO cohort cycle 2: contracts=12 extracted=12 recorded=60 skipped=0 buffer=30
```

The first few cycles will show `recorded=0` — buffer warmup. Once
`buffer ≥ 60` (WaveNet's lookback) all five predictors record per
cycle (`5 × n_contracts`).

### 5b. Decision-row accumulation

```bash
ssh gmk 'wc -l /home/sibyl/sibyl/data/validator_decisions.jsonl'
```

Should grow by `~60/min × 60 min × 24h = ~86k rows/day` (each cycle
emits 5 predictors × ~12 contracts = 60 rows). The number's not load-
bearing — what matters is the model_id mix:

```bash
ssh gmk 'tail -1000 /home/sibyl/sibyl/data/validator_decisions.jsonl | jq -r ".signal.model_id" | sort | uniq -c | sort -rn'
```

Expect ~200 rows per cohort `model_id` + a chunk for the production
ensemble's `model_id` (which is whatever `crypto_v16b` etc. tag it carries).
Five cohort lines should all appear.

### 5c. Outcomes accumulation

Outcomes lag decisions by the settlement cadence (Kalshi crypto
contracts settle on expiry, so hourly or daily depending on the
contract series):

```bash
ssh gmk 'wc -l /home/sibyl/sibyl/data/validator_outcomes.jsonl'
ssh gmk 'tail -1000 /home/sibyl/sibyl/data/validator_outcomes.jsonl | jq -r ".model_id // empty" | sort | uniq -c'
```

After ~30 settled contracts per cohort member, the tournament will
produce statistically meaningful Brier-skill numbers. At paper-crypto's
current volume that's ~1 week of accumulation.

## Step 6 — First leaderboard review

After ~7 days of accumulation, score the tournament:

```bash
ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python scripts/tournament_round.py --domain crypto --as-of $(date -u +%Y-%m-%dT%H:%M:%SZ) --window-days 30'
ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python scripts/tournament_rank.py --domain crypto'
```

Expected output: a 5-row leaderboard with `mean_ic` (== 1 - brier),
`std_ic`, `ic_ir`, `deflated_sharpe`, `consecutive_lead_rounds` per
challenger. Plus the baseline `crypto_v16b_baseline` from the seed
script (already on the leaderboard from previous runs).

What to look for:

* **One cohort member dominates** (`mean_ic > 0.80`, others ~0.5-0.7):
  promising; track for the 4-week consecutive-lead streak.
* **All five cluster near 0.5** (Brier ~0.25): not differentiated, the
  training didn't extract enough signal. Investigate sample quality or
  retrain with longer `n_epochs` / more diverse features.
* **One is near-degenerate** (`mean_ic` close to 0 or 1, very small
  std): likely a calibration issue. Run a Platt/Beta calibration pass —
  this is plan §Risks #1.
* **None record any rounds** (`n_observations < 2`): the cohort daemon
  isn't emitting rows with the expected `model_id` strings. Check
  Step 5b — the `signal.model_id` column should match
  `crypto_<arch>_v17` exactly. If it doesn't, the daemon may be using a
  different cohort version (verify
  `/etc/sibyl/paper-crypto-v17-cohort.toml`'s `cohort_version`).

## Step 7 — Graduation criteria

Auto-promote (no operator action) is gated on
`Tournament.is_auto_promotable`:

1. `mean_ic >= baseline_ic + 0.02` (Brier-skill ≥ 0.77 for crypto)
2. `consecutive_lead_rounds >= 4`
3. `deflated_sharpe >= 0.6`

When all three pass, the autopilot calls
`registry.promote(model_id, "shadow_production")` — see PR #158's
auto-promote test for the contract. After auto-promote, the model is
in shadow_production status but **not yet routing live orders**.

Live routing requires explicit operator approval via the autonomous
loop's `/promote_from_shadow` flow (ADR-004 §7). The criteria:

- 4-week paper soak in `shadow_production` ✓
- 100+ settled-contract events in the soak window ✓
- Manual reconciliation: operator reviews leaderboard + drift +
  Brier-skill consistency ✓
- `/promote_from_shadow <model_id>` via the chat-ops portal

## Rollback

Per the design memo, cohort runs as its own systemd unit. To stop it
without touching production:

```bash
ssh gmk 'systemctl --user stop sibyl-paper-crypto-v17-cohort'
ssh gmk 'systemctl --user disable sibyl-paper-crypto-v17-cohort'
```

Decision rows already written to `validator_decisions.jsonl` are not
deleted — they remain available for future tournament rounds and the
SSL summarizer (which excludes them by `reasoning == "shadow_record"`,
so they don't pollute production validator stats).

To fully unwind (e.g. for a v18 cohort cut):

```bash
# 1. Stop the unit (above).
# 2. Deprecate the v17 cohort entries in the model registry.
ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python -c "
from sibyl.models.registry import ModelRegistry
r = ModelRegistry()
for arch in (\"tft\", \"mamba\", \"itransformer\", \"kan\", \"wavenet\"):
    r.deprecate(f\"crypto_{arch}_v17\")
"'
# 3. Deactivate the v17 challengers in the tournament.
ssh gmk 'cd /home/sibyl/sibyl && /home/sibyl/sibyl/.venv/bin/python -c "
from sibyl.research.tournament_registry import get_tournament
t = get_tournament(\"crypto\")
for arch in (\"tft\", \"mamba\", \"itransformer\", \"kan\", \"wavenet\"):
    name = f\"crypto_{arch}_v17\"
    if name in t.state.challengers:
        t.deactivate_challenger(name)
"'
```

Models on disk are kept; only registry status changes.

## Troubleshooting

### Systemd unit restart-storms then enters `start-limit-hit`

The `StartLimitBurst=5` ceiling fires within 600s on repeat failures.
Common causes:

* **Missing trained models** — `SingleExpertPredictor.__init__` raises
  `FileNotFoundError`. Fix: complete Step 3 before enabling the unit.
* **Missing config at `/etc/sibyl/paper-crypto-v17-cohort.toml`** —
  Fix: complete Step 4b.
* **`torch` not installed** — `pip install 'sibyl[deep]'` on gmk.

Diagnose:

```bash
ssh gmk 'journalctl --user -u sibyl-paper-crypto-v17-cohort --since "10 min ago" --no-pager'
ssh gmk 'systemctl --user reset-failed sibyl-paper-crypto-v17-cohort'
```

After fixing the root cause, `reset-failed` clears the throttle and
`systemctl --user start` brings it back.

### Daemon runs but `recorded=0` indefinitely

Buffer never reaches WaveNet's lookback (60). Two causes:

* **Spot service returns empty DataFrames** — no fresh price data.
  Check: `journalctl --user -u sibyl-ingest-crypto-intraday --since "30 min ago"`.
* **`generate_paper_contracts` returns empty list** — spot prices
  parsed but rounded to zero strikes. Check the daemon's first cycle
  log line: `contracts=0` means the contract generator no-op'd.

### Cohort members all score identically

The per-challenger filter isn't matching. Verify:

```bash
ssh gmk 'tail -100 /home/sibyl/sibyl/data/validator_outcomes.jsonl | jq -r ".model_id"'
```

If you see `null` or the production model's id instead of
`crypto_<arch>_v17`, the daemon's signal-stamping path broke. Check
the daemon process is actually the v17-cohort daemon and not the
production `sibyl-paper-crypto.service` writing rows with the
production model_id.

### Tournament's `compute_leaderboard` returns < 5 entries

A cohort member has no `validator_outcomes.jsonl` rows yet. Either
(a) it's still in warmup (buffer < that predictor's lookback), or
(b) `predict_single` raised during the cycle and the runner caught it
(check `runner.stats.errors_by_model[<model_id>]`). The daemon
surfaces this through the per-cycle `errors_by_contract` map in
log lines.
