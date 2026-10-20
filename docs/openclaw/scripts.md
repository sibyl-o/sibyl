# OpenClaw script wiring

Every `scripts/openclaw_*` is reachable. This file is the canonical map
between scripts and the systemd unit / runbook that invokes them — kept
here so future audits don't reproduce the "orphaned" claim from
2026-05-15 (which incorrectly flagged four already-wired scripts).

When auditing, grep this file first. If a script is missing from the
table, that's the orphan — open a PR to either wire it or move to
`scripts/_archive/`.

| Script | Invoked by | Cadence | Notes |
|---|---|---|---|
| `scripts/openclaw_autoupdate.sh` | `deploy/systemd-user/openclaw-autoupdate.{service,timer}` | daily 05:00 ET | `npm install -g openclaw`; re-applies `openclaw_patch.sh` if its sed-targets reappear. |
| `scripts/openclaw_healthcheck.sh` | `deploy/systemd-user/openclaw-healthcheck.{service,timer}` | every 2 min | Unit state, HTTP probe to `127.0.0.1:18789`, plugin count/errors from `openclaw plugins list --json` / `plugins doctor --json` (unreadable output = "healthcheck broken", exit 6), and repeated agent-heartbeat failures in the gateway journal (alerted once per state change, 1 h cool-down, exit 7; the state is recorded only once the alert is delivered, and a journal read with no gateway lines is exit 6). Telegram red-alert on three consecutive fails, 1 h suppress. |
| `scripts/openclaw_patch.sh` | manual + chained from `openclaw_autoupdate.sh` | post-upgrade | Idempotent sed to broaden the inner-claude `--allowedTools` glob from `mcp__openclaw__*` to `mcp__*` so the Sibyl ops-portal MCP server is callable from OpenClaw sessions. Reverts naturally on `npm install -g openclaw` — re-apply each upgrade. |
| `scripts/openclaw_cron_cadence_recommender.py` | `deploy/systemd-user/sibyl-cron-cadence-recommender.service` | weekly | Reads 7d of `lessons` rows, recommends cron-cadence adjustments per routine. Writes a `kind='synthesis'` lesson tagged `auto:cadence-tuner`; advisory only — no auto-edit of unit files. |
| `scripts/_archive/openclaw_raise_turn_limit.sh` | **archived** | n/a | Pre-2026.4.x bandwidth patch (256KB→1MB stdout, 5000→20000 turn lines). Modern OpenClaw ships higher defaults; keep archived for git-history search. Do not invoke. |

## OpenClaw config files

| Path | Purpose |
|---|---|
| `~/.openclaw/openclaw.json` | Pairing + gateway config (Tailscale-only). |
| `~/.openclaw/agents/main/agent/auth-state.json` | Anthropic OAuth auth state — re-issued via `claude /login` on gmk. |
| `~/.openclaw/extensions/sibyl/` | Local MCP-extension registration pointing at `python -m sibyl.mcp.server`. Patched by `openclaw_patch.sh`. |
| `deploy/systemd-user/openclaw-gateway.service.d/repin-model.conf` | Drop-in override pinning `OPENCLAW_MODEL_PRIMARY` so the gateway uses the project's chosen Claude tier (separately from the operator's `/login` selection). |

## Audit reminder

The `configs/audit.yml` programmatic checks already cover:

- `openclaw.json` existence + `openclaw_model_primary` set
- Gateway service active + healthcheck recent
- MCP extension registered

If any of those breaks, the daily audit fires; no need to re-grep
manually.
