# Secrets — `/etc/sibyl/env`

Single source of truth for runtime secrets on the gmk production host. Every
`sibyl-*.service` unit (system-scope and user-scope) loads this file via
`EnvironmentFile=/etc/sibyl/env`.

## Required filesystem state

| Property | Value | Why |
|---|---|---|
| Owner | `root` | Operator-only writes; rotations are root-gated |
| Group | `sibyl` | `sibyl-*` systemd units run as `sibyl` and need read |
| Mode | `0640` | `0600` breaks all user-scope units (see PR #65 postmortem) |
| Path | `/etc/sibyl/env` | Hard-coded in every unit's `EnvironmentFile=` |

**Drift detection:**

- Build-time: `tests/integration/ops/test_env_file_readable.py`
- Boot-time: `deploy/systemd-user/sibyl-env-readable.service` (oneshot, `WantedBy=default.target`)
- Continuous: `deploy/systemd-user/sibyl-env-readable.timer` (`OnUnitActiveSec=6h`, A5)
- Surfaced via `01-morning-health.sh` daily routine + W1 `/tomorrow` Failed-Units panel

If perms drift, fix with:

```bash
sudo chown root:sibyl /etc/sibyl/env
sudo chmod 0640 /etc/sibyl/env
```

## Why the env split (P1-B) is deferred

The 2026-05-13 outage motivated a P1-B work item to split `/etc/sibyl/env`
into per-domain files (e.g. `/etc/sibyl/equities.env`, `/etc/sibyl/crypto.env`)
so a single chmod can't take down the whole pipeline. That refactor touches
all 71 user-scope + 31 system-scope units and is deferred to v1.1 per
ADR-006. The A5 continuous-monitoring posture is the v1.0 mitigation.

## Key inventory

The 30 keys present in `.env.example` (canonical list). Production may add
keys not in the example; the `sibyl-env-readable.service` ensures every
`EnvironmentFile=` path is readable but does not enforce a specific schema.

### Database (5 keys)

| Key | Used by | Rotates how |
|---|---|---|
| `DB_HOST` | `src/sibyl/db.py` connection pool | Static (localhost) |
| `DB_PORT` | `db.py` | Static (5432, mapped from container) |
| `DB_PORT_EXTERNAL` | `docker-compose.yml` host port mapping | Static |
| `DB_NAME` | `db.py` + alembic | Static (`sibyl`) |
| `DB_USER` | `db.py` + alembic | Static (`sibyl`) |
| `DB_PASSWORD` | `db.py` + alembic + R ingestion scripts | Rotate manually via `ALTER USER`; update env then restart `docker compose up -d db` |

### Brokerage (15 keys)

| Key | Used by | Rotates how |
|---|---|---|
| `KALSHI_KEY_ID` | `src/sibyl/exchanges/kalshi/auth.py` `KalshiAuth.from_env()` | Kalshi UI → API keys → regenerate; paste new `KEY_ID` |
| `KALSHI_PRIVATE_KEY` | Same | Inline PEM or `/path/to/key.pem`. New key on Kalshi UI; download PEM; rewrite env |
| `POLYMARKET_API_KEY` | `src/sibyl/exchanges/polymarket/auth.py` HMAC | Polymarket dashboard → API → regenerate |
| `POLYMARKET_API_SECRET` | Same | Same regen flow as `API_KEY` |
| `POLYMARKET_PASSPHRASE` | Same | Set on key creation; not user-rotatable individually |
| `POLYMARKET_ADDRESS` | Same | Wallet address; static |
| `ALPACA_API_KEY` | `src/sibyl/exchanges/alpaca/auth.py` `AlpacaAuth.from_env()` | Alpaca dashboard → API Keys → regenerate (separate paper/live keys) |
| `ALPACA_SECRET_KEY` | Same | Same regen flow |
| `KRAKEN_API_KEY` | `src/sibyl/exchanges/kraken/auth.py` `KrakenAuth.from_env()` HMAC-SHA512 | Kraken UI → API → regenerate |
| `KRAKEN_API_SECRET` | Same | Same regen flow |
| `IBKR_HOST` | `src/sibyl/exchanges/ibkr/` | Static (`localhost`) — IB Gateway runs locally |
| `IBKR_PORT` | Same | Static (`4001` live / `4002` paper) |
| `IBKR_CLIENT_ID` | Same | Static integer; pick a unique one per process |
| `IBKR_PAPER` | Same | `1` for paper, `0` for live |
| `PUBLIC_API_SECRET` | `src/sibyl/exchanges/public/` SDK | Public.com web → API → regenerate; SDK auto-refreshes within session |
| `PUBLIC_ACCOUNT_ID` | Same | Static account ID |

### Market data (6 keys)

| Key | Used by | Rotates how |
|---|---|---|
| `FRED_API_KEY` | Economics domain FRED fetcher | fred.stlouisfed.org → request new key |
| `FMP_API_KEY` | Equities fundamental data | Financial Modeling Prep dashboard → API → regenerate |
| `POLYGON_API_KEY` | Equities tick + bar data | polygon.io dashboard → regenerate |
| `ALPHAVANTAGE_API_KEY` | Equities fallback fetcher | alphavantage.co → request new key |
| `FINNHUB_API_KEY` | Equities sentiment / news | finnhub.io dashboard → regenerate |
| `CRYPTOCOMPARE_API_KEY` | Crypto news/sentiment (`domains/crypto/llm_signals/refresh.py`) — News v2 | min-api.cryptocompare.com dashboard → regenerate; free tier rate-limited (#1442) |

### LLM (1 key)

| Key | Used by | Rotates how |
|---|---|---|
| `ANTHROPIC_API_KEY` | All LLM-calling modules (`src/sibyl/llm/factory.py`) — synthesizer, daily digest, OpenClaw, architect, supervisor | console.anthropic.com → API keys → regenerate; spend governed by `src/sibyl/llm_budget.py` |

### Observability + control plane (not in `.env.example`)

These appear in `/etc/sibyl/env` on production but are intentionally absent
from the example file (would prompt the wrong "set this" instinct in dev):

| Key | Used by | Rotates how |
|---|---|---|
| `SIBYL_DASHBOARD_TOKEN` | `src/sibyl/monitoring/ops_dashboard.py:2014` Bearer middleware | `openssl rand -hex 32`; write to env; `systemctl --user restart sibyl-dashboard` |
| `SLACK_WEBHOOK_URL` | `deploy/claude-routines/*.sh` Slack notifications | Slack admin → Incoming Webhooks → regenerate; secret URL — never log it |
| `WEBHOOK_URL` | Generic structured-webhook alerts via `monitoring/webhooks.py` | Depends on receiver; rotate at receiver UI |
| `TELEGRAM_BOT_TOKEN` | `src/sibyl/chat_ops/` Telegram integration | BotFather `/revoke` then `/token` |
| `SIBYL_INCIDENTS_GH_TOKEN` | `scripts/incident_sweep.py` / `src/sibyl/monitoring/incident_github.py` | Fine-scoped GitHub PAT, single-repo `sibyl-o/sibyl` only, Issues + Pull requests write ONLY — no other repo/org scopes. GitHub → Settings → Developer settings → Fine-grained tokens → regenerate. **Never logged**: the redaction pass in `incident_redact.py` strips it from projected issue bodies before they reach GitHub. |
| `SLACK_BOT_TOKEN` | `src/sibyl/monitoring/slack_app.py` (Socket Mode bot) + `incident_slack.py` (P1c notices) | Slack app admin → OAuth & Permissions → regenerate; `systemctl --user restart sibyl-slack-app` |
| `SLACK_APP_TOKEN` | `src/sibyl/monitoring/slack_app.py` (Socket Mode connection) | Slack app admin → Basic Information → App-Level Tokens → regenerate |
| `SLACK_SIGNING_SECRET` | `src/sibyl/monitoring/slack_app.py` (request signature verification) | Slack app admin → Basic Information → regenerate |

### Misc (4 keys)

| Key | Used by | Notes |
|---|---|---|
| `SIBYL_REGISTRY_BACKEND` | `src/sibyl/models/registry.py` | `pg` or `json` — selects model registry storage |
| `SIBYL_TEST_MODE` | Test runners | `1` enables test fixtures; never set in prod |

## Rotation cadence

No automated rotation. Recommended cadence:

- **Brokerage keys** (Kalshi, Alpaca, IBKR, Public, Kraken, Polymarket): after any
  suspected compromise; otherwise quarterly during a planned maintenance window.
- **LLM key** (`ANTHROPIC_API_KEY`): rotate immediately if exposed (e.g. accidentally
  committed); otherwise low priority — spend is bounded by `llm_budget.py`.
- **Market-data keys**: only if rate-limited or compromised. Most free-tier keys
  are low-risk.
- **Dashboard token / webhooks**: rotate when an operator leaves or a webhook
  recipient changes.

After every rotation:

```bash
sudo systemctl daemon-reload                 # for any unit-file changes
sudo systemctl restart sibyl-dashboard       # picks up SIBYL_DASHBOARD_TOKEN
systemctl --user restart 'sibyl-*'           # restarts user-scope traders
```

## Related

- PR #65 — the chmod that broke everything
- `docs/postmortems/2026-05-13-multi-domain-outage.md` — postmortem
- `docs/adr/006-v1.0-ga-readiness.md` — GA criteria + P1-B deferral
- `scripts/check_env_files_readable.sh` — the validator
