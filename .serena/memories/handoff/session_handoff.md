# Session Handoff — 2026-04-25 (research-loop deployment + OpenClaw + GMK audit)

## Context

Single mega-session, three workstreams:
1. **OpenClaw deploy** on NucBox (Telegram bot @sibyl_gmk_bot routes to claude CLI via $100/mo Max plan; workspace=/home/sibyl/sibyl)
2. **NucBox audit + deploy.conf consolidation** — closed the prod-extras-drift footgun that had crashed sibyl-ingest-nhl
3. **Idle-compute research loop** — full closed-loop factory live on NucBox: queue → producer → claude routines → tournament walk-forward → digest

11 commits on origin/main from this session. ~1,500 LOC added across `src/sibyl/research/`, `deploy/claude-routines/`, `tests/unit/research/`. 393/393 research tests green.

## What shipped — by workstream

### OpenClaw on NucBox (operational state, not in repo)
- Node 24.15.0 via nvm git-clone, `@anthropic-ai/claude-code` + `openclaw` via npm
- `--auth-choice anthropic-cli` (Max plan auth, no API charges); model `claude-cli/claude-opus-4-7` (1M ctx)
- Telegram bot allowFrom=[5528870359], dmPolicy=pairing, groupPolicy=allowlist
- Workspace=/home/sibyl/sibyl auto-loads CLAUDE.md
- systemd user unit + ipv4-only.conf drop-in (NucBox IPv6 → api.telegram.org timeouts)
- **Critical gotcha**: clear `~/.openclaw/agents/<agent>/sessions/sessions.json` after workspace changes — claude --resume fails silently otherwise

### NucBox audit + deploy.conf single-source-of-truth
- Tightened perms: .env (644→600), 6 /etc/sibyl/*.toml files (644→640 root:sibyl), gh-runner credentials (664→600)
- Reset 3 stuck failed services
- Manual NHL ingest after the morning's psycopg2 crash
- **`f1f52fa4`** (parallel) + **`6539c67b`** + **`1c0a0c3f`** + **`72f2e4b4`** — pyproject.toml `prod` extra now bundles 16 runtime extras. deploy.conf becomes `EXTRAS=(--extra prod)`. scripts/check-deploy-extras.sh enforces.

### Research-loop factory (PRs 1-5 + integration)
- **`ed7b45ab`** PR1: queue substrate + migration 008 (PG table, 6 ticket kinds)
- **`63f1931a`** PR2: 07-audit + 08-hypothesis routines + queue CLI
- **`c45faca4`** PR3: tournament harness (DSR, leaderboard, 4-gate promotion)
- **`a782f40c`** PR4+5: producer + digest renderer + /promote command
- **`e879c9b5`** digest cron line
- **`eacf0bbf`** digest delivery via OpenClaw (correct flags + Telegram fallback)
- **`c4b03b6d`** real walk-forward IC in 09 (`score_round_for_challenger` reuses ValueScorer + EquityDataStore)
- **`ecd3f23b`** producer arxiv discovery — fetch+parse query URLs (was filtering wrong field)

End-to-end smoke test passed:
- producer queued 10 AUDIT + 5 HYPOTHESIS (real arxiv papers) + 1 TOURNAMENT_RUN
- tournament ran real 252-day walk-forward over 437 tickers, IC=0.065 in 7 seconds
- digest delivered to Telegram via OpenClaw

## Loop schedule (cron, ET)

| When | Routine | What |
|---|---|---|
| Sun 22:00 | 10-producer audit | drops 10 AUDIT tickets |
| Mon 02:00 | 07-audit | drains AUDIT (claude → domain-auditor → auto-PR low-risk) |
| Mon 06:00 | 10-producer hypothesis | drops ≤5 HYPOTHESIS tickets from arxiv-fin |
| Tue/Thu 03:00 | 08-hypothesis | drains HYPOTHESIS (claude → feature-engineer → spawn TOURNAMENT_RUN) |
| Sat 08:00 | 10-producer tournament | drops 1 TOURNAMENT_RUN per active challenger |
| Sat 10:00 | 09-tournament | walks each challenger, computes real IC, updates leaderboard |
| Daily 08:00 | 11-digest | Telegram digest of last 24h activity |

## Open issues for next session

1. **Sudo `(ALL) NOPASSWD: ALL`** combined with OpenClaw chat-to-shell = single-credential pipeline (Telegram → root). Telegram 2FA recommended.
2. **`sibyl-paper-equities`** was SIGKILL'd 4/24 10:24, status reset but not restarted.
3. **`sibyl-paper-weather`** has zero journal entries.
4. **`sibyl-mlflow`** Docker container reports unhealthy (cosmetic).
5. **Mutation engine for tournament** — all challengers currently reuse parent_model_id's model_dir, so all variants get the same IC initially. Real differentiation needs feature-additions to train modified models. Future PR.
6. **Adversarial validation gate + Trader-Explainer** are designed in the plan but not implemented.

## Stats (post-session)

- 807 src files, ~256K LOC src, ~257K LOC tests
- 17,375 unit tests + 310 integration (17,685 total), CI green
- 80 registered models (7 prod / 1 shadow / 25 experimental / 47 deprecated)
- 148 systemd units (91 services + 57 timers)
- 0 open Dependabot alerts
- 0 failed user systemd units on NucBox

## Key files changed this session

- `src/sibyl/research/queue.py`, `tournament.py`, `digest_renderer.py` — NEW
- `src/sibyl/cli/research_cli.py`, `cli/__init__.py` — added queue + promote subcommands
- `migrations/versions/008_research_queue.py` — NEW
- `deploy/claude-routines/07..11-research-*.sh` — NEW (5 routines)
- `deploy/claude-routines/crontab.txt` — 5 new cron lines
- `pyproject.toml` `prod` extra — bundle 16 runtime extras (was [nfl,claude])
- `deploy/deploy.conf.example` — `EXTRAS=(--extra prod)` one-liner
- `scripts/check-deploy-extras.sh` — NEW drift detector
- `scripts/research_digest.py` — thin CLI wrapper
- `~/.zshrc` (Mac) — `ulimit -n 65536`
- (NucBox) `/etc/sibyl/deploy.conf`, `~/.openclaw/openclaw.json`, `~/.config/systemd/user/openclaw-gateway.service*`
- Docker → OrbStack migration on Mac (12 volumes, 5 images, sibyl-db-1 healthy on port 5433)

## Plan file

`~/.claude/plans/make-a-plan-to-wondrous-lamport.md` — comprehensive 5-PR plan for the research loop. Approved + implemented this session.
