# DirichletStacker re-enable runbook (B1 / ADR-005)

The crypto `DirichletStacker` was trained on a 16-expert input vector
but production only feeds it `{ml, bs}` (0/15 DL experts have shipped
to live inference). Engaging the stacker today would feed a deficient
input shape with re-normalised weights but drifted calibration — false
confidence in either direction.

This runbook covers the operator-side activation now that the v17
cohort (`crypto_{tft,mamba,itransformer,kan,wavenet}_v17`) is
shadow-running on gmk and accumulating Brier-skill against the
production `crypto_v16b` baseline in the tournament leaderboard.

## Decision tree

```
SIBYL_CRYPTO_STACKER_ENABLED unset?            → stacker DISABLED  (reason=flag_off)
SIBYL_CRYPTO_STACKER_BYPASS_GATE=1?            → stacker ENABLED   (reason=bypassed)
No tournament leaderboard?                      → stacker DISABLED  (reason=no_leaderboard)
No cohort members in leaderboard?               → stacker DISABLED  (reason=no_cohort_members)
All cohort members under min_settled (30 obs)?  → stacker DISABLED  (reason=insufficient_samples)
All cohort members ≤ baseline_ic + 0.0?         → stacker DISABLED  (reason=below_brier_threshold)
At least one cohort member passes both checks?  → stacker ENABLED   (reason=passed)
```

Decisions cache for 15 minutes per-process — flipping the env mid-process
takes effect within that window without a restart.

## Step 1 — Confirm the v17 cohort is producing leaderboard rows

```bash
ssh gmk
ls -la /home/sibyl/sibyl/data/tournament/crypto*.json
uv run python -c "
from sibyl.research.tournament import CryptoTournament
t = CryptoTournament()
for e in t.compute_leaderboard():
    if 'v17' in e.challenger_name:
        n = sum(r.n_observations for r in t.rounds_for(e.challenger_name) if r.ic is not None)
        print(f'{e.challenger_name:30s} mean_ic={e.mean_ic} n_obs={n} ic_ir={e.ic_ir}')
"
```

If no v17 rows yet → cohort still warming up. Wait for
`scripts/tournament_rank.py --domain crypto` (weekly cron) to settle
≥30 contracts per architecture. Substrate already in place per PR #169
(cohort daemon) + PR #173 (integration test) + PR #348 (cache flag).

## Step 2 — Activate the safe-flag

```bash
ssh gmk
echo 'SIBYL_CRYPTO_STACKER_ENABLED=1' | sudo tee -a /etc/sibyl/env
sudo systemctl --user restart sibyl-paper-crypto.service
```

Inspect the next prediction cycle to confirm:

```bash
journalctl --user -u sibyl-paper-crypto.service --since "5 minutes ago" | \
   grep -E "stacker|brier gate"
```

You should see one of:

* `crypto stacker engaged for <contract>: n_inputs=K combined=P.PPPP ...`
  — gate passed, stacker is now influencing decisions.
* `stacker_disabled_reason=insufficient_samples` / `below_brier_threshold`
  — cohort hasn't earned the re-enable yet; stacker stays off; no
  action needed (the gate will re-check every 15 min).

## Step 3 — Soak vs disabled baseline (~2 weeks)

Compare paper-crypto outcomes with the stacker on vs the prior month
with it off. Hit-rate or Brier improvement of ≥2pp over 30+ settled
contracts is the keep-it threshold; degradation in either direction is
the flip-back trigger.

```bash
ssh gmk
# Quick eyeball over the last 30 days vs the prior 30 days.
uv run python -c "
import json
from pathlib import Path
log = Path('/home/sibyl/sibyl/data/validator_outcomes.jsonl')
rows = [json.loads(line) for line in log.read_text().splitlines()[-200:]]
hit = sum(1 for r in rows if r.get('correct'))
print(f'last_n=200 hit_rate={hit/len(rows):.3f}')
"
```

## Step 4 — Decision

**(a) Keep enabled** — stacker beats disabled baseline. Leave the env
var set; no further action.

**(b) Disable** — performance regressed.

```bash
ssh gmk
sudo sed -i '/^SIBYL_CRYPTO_STACKER_ENABLED=/d' /etc/sibyl/env
sudo systemctl --user restart sibyl-paper-crypto.service
```

## Operator escape hatch

For an offline experiment that needs the stacker regardless of the
Brier-skill gate (e.g. an A/B regression test against a known fixture):

```bash
SIBYL_CRYPTO_STACKER_ENABLED=1 SIBYL_CRYPTO_STACKER_BYPASS_GATE=1 \
  uv run sibyl run --paper --config configs/paper_crypto.toml --dry-run
```

Never set `SIBYL_CRYPTO_STACKER_BYPASS_GATE=1` in `/etc/sibyl/env` for
production paper trading — it defeats the entire safety guarantee.

## Implementation references

- Gate logic: `src/sibyl/domains/crypto/stacker_gate.py`
- Predict-time wiring: `src/sibyl/domains/crypto/model.py` (`_check_stacker_brier_gate`)
- Tests: `tests/unit/domains/crypto/test_stacker_gate.py`
- Planning context: `~/.claude/plans/system-reminder-you-re-running-in-gentle-wirth.md` (2026-05-23 substrate-activation cascade, Track 3)
