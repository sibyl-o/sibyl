# Sibyl Claude Routines

Daily Claude Code routines that monitor the Sibyl system on GMK. Each
routine burns one of the 15 daily Anthropic subscription routine slots.

## Routine schedule

| Routine | Cadence | Purpose | Slack? |
|---|---|---|---|
| 01-morning-health | Mon-Sat 06:00 ET | Overnight system audit, anomaly detection | only on anomaly |
| 02-pre-festina-check | Tue 08:30 ET | Pre-cadence readiness gate | always |
| 03-post-execute-review | Tue 11:00 ET | What fired, slippage analysis, drift | always |
| 04-eod-pnl | Mon-Fri 16:30 ET | PnL across all paper books, GREEN/YELLOW/RED | always |
| 05-weekly-meta-review | Sat 10:00 ET | Deep IC realization analysis + suggestions | always |

Total: 5 routines/day on Tuesdays (heaviest day), 1-2 routines/day otherwise.
Well within the 15/day subscription cap.

## Setup on GMK

Prerequisite: Claude CLI installed at `/home/sibyl/.local/bin/claude`.

```bash
# 1. Install Claude (operator one-time):
ssh gmk
curl -fsSL https://claude.ai/install.sh | bash
# OR: sudo apt install -y nodejs npm && sudo npm install -g @anthropic-ai/claude-code

# 2. Authenticate (interactive, one-time):
claude /login

# 3. Make routine scripts executable + add to crontab:
chmod +x /home/sibyl/sibyl/deploy/claude-routines/*.sh
crontab /home/sibyl/sibyl/deploy/claude-routines/crontab.txt
crontab -l  # verify
```

Optional Slack integration:
```bash
echo 'SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...' | sudo tee -a /etc/sibyl/env
```

## Logs

All routine output: `/home/sibyl/claude-routines/logs/<routine>-<date>.log`

Quick recent: `tail -f ~/claude-routines/logs/$(ls -t ~/claude-routines/logs | head -1)`

## Why cron, not systemd?

Each routine is a single-shot Claude invocation. systemd timers would
work but cron's `crontab -l` is the canonical place ops folks look for
scheduled user jobs, and the routine cadences are simpler than what
systemd's OnCalendar grammar gives you (e.g. "Mon-Sat 06:00" is one
cron line, two systemd lines). The trading-critical timers
(festina-run, festina-backfill, festina-execute) stay on systemd
because they need OnCalendar's Timezone= directive and dependency
chaining (sibyl-festina-execute After=sibyl-festina-run).

## Online learning loop

The 05-weekly-meta-review routine produces concrete, actionable
suggestions every Saturday:

> ## Specific suggestions for next week
> - Source `dark_pool` IC has been negative for 3 weeks; consider
>   running `sibyl festina weights --autofit data/festina/autofit_observations.jsonl --persist-stats` to refit.
> - QCOM has been TRIM'd 2 weeks running but still shows up in top 10
>   composites; investigate whether v7 fundamentals data is stale.
> - Risk gate cash-floor blocked execute on Tue; capital is now $4,200,
>   max-position 0.10 → max position $420; below typical bid spread.
>   Either deposit funds or lower max-positions to 8.

These are surfaced to the operator via Slack; the operator decides
which to act on (and may prompt Claude Code interactively to implement
them on the next dev session).

## Auto-commit helper

`auto_commit.sh` lets routines (or systemd services) commit + push
artifacts to `origin/main` under a distinct `sibyl-bot` git identity.
Safety rails built in:

- Only commits explicitly-listed paths (no `git add -A`).
- Refuses to commit if the staged diff contains what looks like an
  API key (ALPACA/PUBLIC/POLYGON/etc. pattern).
- Refuses to push if HEAD is >10 commits ahead of origin (runaway
  loop detector).
- `git pull --rebase --autostash` before push keeps history linear.

Usage from a routine or systemd `ExecStartPost`:

```bash
/home/sibyl/sibyl/deploy/claude-routines/auto_commit.sh \
    "Automated: refit festina source weights from this week's autofit" \
    data/festina/source_weights.json
```

Intended callers (today, all manual — wire up as needed):

| Caller | What it commits |
|--------|-----------------|
| Weekly meta-review (when actionable) | Updated source weights, universe trims |
| Model retrain cron | New `models/<domain>_v<n>/` artifacts + registry.json |
| Ingest drift detector | `data/equities/<ticker>/outliers.json` |

Operator commits remain `dro <doldham@gmail.com>`; automation commits
are `sibyl-bot <sibyl-bot@gmk.local>` with `[auto]` prefix in the
subject. `git log --grep='\[auto\]'` filters them out of release notes.
