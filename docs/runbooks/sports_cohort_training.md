# Sports cohort training runbook — S1 (NFL), S2 (MLB), S3 (NHL)

Consolidates the operator-driven training + soak steps for the three
sports cohorts. Each cohort is structurally identical to the crypto
v17 cohort (see `docs/runbooks/v17_cohort_deploy.md`): a seed step
registers `ChallengerSpec` rows for the domain's models, a shadow
daemon writes per-game predictions to validator outcomes, and the
tournament leaderboard scores them on a rolling walk-forward IC.

Substrate already shipped: per-domain `seed_*.py` + `run_*_cohort_shadow.py`
scripts (PR series #299–#354 W5.1 cohort activation). What's pending
is the operator-driven training + soak per sport.

## Pattern (apply per sport, replace `<sport>` with `nfl` / `mlb` / `nhl`)

### Step 1 — Train the candidate model(s)

The baseline (production) model already exists; train any additional
candidates the cohort declares.

```bash
ssh gmk
cd /home/sibyl/sibyl && git pull
# NFL: nfl_v4 candidate (92-feature reduced set)
.venv/bin/python -m sibyl.domains.nfl.trainer --config configs/paper_nfl.toml
# MLB / NHL: see scripts/seed_<sport>_cohort.py for the declared cohort members
```

### Step 2 — Seed the tournament

Registers a `ChallengerSpec` per cohort member so the leaderboard has
rows to populate. Idempotent — safe to re-run.

```bash
.venv/bin/python scripts/seed_<sport>_cohort.py
# or per-member:
.venv/bin/python scripts/seed_<sport>_cohort.py --member <model_id>
```

### Step 3 — Verify the cohort daemon is running

The systemd unit name is `sibyl-paper-<sport>-cohort.service`. Each
unit's `Restart=always` means an idle exit (no config / no data) just
burns a restart credit, NOT a crash:

```bash
systemctl --user status sibyl-paper-<sport>-cohort.service
systemctl --user list-timers sibyl-paper-<sport>-cohort.timer
journalctl --user -u sibyl-paper-<sport>-cohort.service -f
```

If idle, enable + start manually:

```bash
systemctl --user enable --now sibyl-paper-<sport>-cohort.timer
```

### Step 4 — Watch the leaderboard fill

The tournament writes per-challenger walk-forward IC rows to
`tournament_runs` (PG). Dashboard panels in `pages/sports.html` render
the leaderboard once rows are non-empty. Expected fill time depends on
the sport's settlement cadence:

| Sport | Settlement cadence | Time to first leaderboard row |
|---|---|---|
| NFL | weekly (Thu–Mon) | ~7d |
| MLB | daily | ~1d |
| NHL | daily | ~1d |

## Acceptance criteria (per sport)

A cohort is "trained + soaking" when:

1. `seed_<sport>_cohort.py --dry-run` reports all members already
   present (idempotency confirms seed succeeded).
2. `sibyl-paper-<sport>-cohort.service` has run at least 5 cycles
   without unhandled exceptions in `journalctl`.
3. `tournament_runs` table contains ≥ 5 non-stub rows per challenger
   tagged with that domain.
4. The dashboard sports page renders the cohort's leaderboard without
   "no data" placeholders.

A cohort is "ready to promote a challenger to live" when, additionally:

5. Walk-forward rank IC over the last 30 settled events is ≥ the
   baseline's IC on the same window (per-domain registry-gate criterion).
6. Operator has reviewed the cohort's drift monitor (PSI, ECE) and
   confirmed no breached gates.

Promotion itself is `/promote_from_shadow <model_id>` via the chatops
UI — same path the equities + crypto cohorts use.

## Cross-references

- Crypto template: `docs/runbooks/v17_cohort_deploy.md` (S1/S2/S3 mirror
  this structure)
- ChallengerSpec API: `src/sibyl/research/tournament.py`
- Shadow runner ABC: `src/sibyl/domains/<sport>/cohort_shadow.py` (per
  domain — `model_id_filter` scopes leaderboard rows to that model's
  inference)
- ADR-004 §7 — per-domain promotion criteria

## Status (2026-05-25)

All substrate is shipped. The pending action is operator-driven training
+ soak on gmk per the steps above. Each sport's "S<N>" task in TODOS.md
closes when its acceptance criteria are met.
