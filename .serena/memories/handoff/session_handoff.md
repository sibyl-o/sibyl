# Session Handoff — 2026-04-25 (OpenClaw deploy + GMK audit + deploy.conf consolidation)

## Context

Picked up after 4/23 rounds-9-11 audit + GMK soak. Session was operator-driven: deploy OpenClaw on NucBox alongside Sibyl, comprehensive box audit, then close the deploy.conf footgun that crashed `sibyl-ingest-nhl` at 07:06 today. Three commits on origin/main, plus extensive non-tracked operational state on NucBox.

## What shipped

### OpenClaw on NucBox (operational state on gmk only — no repo commits)
- Installed Node 24.15.0 via nvm (git-clone path not curl-bash; auditable)
- `npm i -g @anthropic-ai/claude-code openclaw` under sibyl user
- Configured Claude CLI provider (`--auth-choice anthropic-cli`, model `claude-cli/claude-opus-4-7`, 1M ctx, Max plan auth — no API charges)
- Telegram bot `@sibyl_gmk_bot` polling, `allowFrom=[5528870359]`, `dmPolicy=pairing`, `groupPolicy=allowlist`
- Workspace = `/home/sibyl/sibyl` (full repo access, auto-loads CLAUDE.md)
- systemd user unit `openclaw-gateway.service` + drop-in `ipv4-only.conf` (NucBox IPv6 → api.telegram.org times out otherwise; 15s startup penalty)
- **Critical gotcha**: when changing `agents.defaults.workspace`, must clear `~/.openclaw/agents/<agent>/sessions/sessions.json` — claude `--resume <id>` fails silently when session metadata cwd differs from current workspace

### NucBox audit + immediate fixes (host state only)
- `chmod 600` on `/home/sibyl/sibyl/.env` (was 644 — exchange API keys exposed to any local process)
- `chmod 640 root:sibyl` on 6 files in `/etc/sibyl/` that were 644 (paper_equities, paper_mlb, paper_nhl, paper_weather, paper_copy_trader, deploy.conf)
- `chmod 600` on gh-runner `.credentials` + `.env` (were 664)
- `systemctl --user reset-failed` on 3 stuck units (festina-backfill, paper-equities, paper-weather)
- Triggered `sibyl-ingest-nhl` manually (1426 games + 1907 players ingested) after psycopg2 was reinstalled

### deploy.conf consolidation (commits)
- **`f1f52fa4`** (parallel session, earlier today) — `prod = ["sibyl[claude,nfl,mlb,fomc-nlp,dashboard,crypto-ml,deep,ibkr,public,db,duckdb,rl,serving,rag,prefect]"]` in pyproject.toml; deploy.conf.example → `EXTRAS=(--extra prod)`
- **`6539c67b deploy: consolidate prod extra`** — `scripts/check-deploy-extras.sh` drift detector. Also `.gitignore` adds `.openclaw/`.
- **`1c0a0c3f deploy: add ops extra to prod`** — slack_bolt imported by `monitoring/slack_app.py`; ops extra added to prod (16 total)
- **`72f2e4b4 uv.lock: refresh prod extras list`** — regenerate lockfile so `uv sync --frozen --extra prod` actually installs ops deps
- **NucBox**: rewrote `/etc/sibyl/deploy.conf` to `EXTRAS=(--extra prod)`. Sync installed prometheus-api-client, slack-bolt, slack-sdk. All 16 marker imports verified.

## Why deploy consolidation matters

The NHL ingest crash on 2026-04-25 07:06 (psycopg2 missing) was the third drift incident in two weeks. Pattern: deploy.conf and pyproject.toml's prod extra disagreed → uv sync stripped required packages on every redeploy. Now: one place to edit (`prod` in pyproject.toml), one automated guard (`scripts/check-deploy-extras.sh`).

## Current state (2026-04-25 09:30)

- 0 failed user systemd units on NucBox
- 0 open Dependabot alerts (verified via `gh api .../dependabot/alerts`)
- 16 runtime extras in prod, every one imported by ≥1 file under `src/sibyl/`
- All exchange keys at restrictive perms (600/640)
- OpenClaw chat-to-shell pipeline working end-to-end via Telegram

## Open issues for next session

1. **Sudo `(ALL) NOPASSWD: ALL` for sibyl** — combined with OpenClaw + Telegram, a single Telegram credential = root on prod. Telegram 2FA strongly recommended; consider tightening sudo to a NOPASSWD allowlist for `systemctl`/`apt update`/etc only.
2. **`sibyl-paper-equities` was SIGKILL'd 2026-04-24 10:24** after stop-timeout — service status reset but not auto-started. User should `systemctl --user start sibyl-paper-equities` if intended to run.
3. **`sibyl-paper-weather` has zero journal entries** — never ran or no logs; investigate.
4. **`sibyl-mlflow` Docker container reports unhealthy** but gunicorn is up and serving. Cosmetic healthcheck mismatch.

## Tests

17,224 unit tests + 310 integration tests collected (17,534 total). Crypto suite has 2 pre-existing xdist-worker flakes (`test_har_model::test_params_are_positive`, `test_polymarket_wallet_monitor::test_seen_trade_ids_dedup`) — both pass in isolation, fail under parallel execution; not introduced this session.

## Key files changed this session

- `pyproject.toml` — prod extra now bundles 16 extras (added `ops`)
- `deploy/deploy.conf.example` — one-liner template
- `scripts/check-deploy-extras.sh` — NEW, drift detector
- `.gitignore` — added `.openclaw/`
- `uv.lock` — refreshed prod resolution
- (NucBox) `/etc/sibyl/deploy.conf` — rewrite
- (NucBox) `~/.openclaw/openclaw.json` + `~/.config/systemd/user/openclaw-gateway.service*`
