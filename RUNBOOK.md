# Sibyl Operational Runbook

**Last refreshed:** 2026-05-18 (post-v1.0 GA via PR #188)

This file is the **dispatcher**. Detailed procedures live under
[`docs/runbooks/`](docs/runbooks/) — added in PR #188 (v1.0 GA) when the
single-file runbook outgrew itself. Start here when something is on fire,
follow the link for the scenario, then come back to record what changed.

---

## First 60 seconds

```bash
ssh gmk                                              # 192.168.1.5, user sibyl

systemctl --user --failed                            # paper traders, dashboard, runners
systemctl --failed                                   # docker, postgres, IB Gateway
curl -fsS http://127.0.0.1:8271/health && echo OK    # local dashboard
curl -fsS https://sibyl.oldham.io/health && echo OK  # external (Cloudflare Tunnel)
journalctl --user --since '-1 hour' --priority=err --no-pager | head -50
```

If `systemctl --user --failed` is empty *and* `/health` returns 200, infra is
fine — the problem is data freshness, model staleness, or business logic.
Jump to [`generic_outage_recovery.md §6`](docs/runbooks/generic_outage_recovery.md#6).

---

## Scenario index

| Symptom | Runbook |
|---|---|
| Dashboard dark, multiple units failed, can't tell what broke first | [`generic_outage_recovery.md`](docs/runbooks/generic_outage_recovery.md) |
| Reboot scenario, services not coming back up | [`gmk-resilience.md`](docs/runbooks/gmk-resilience.md) |
| External monitor pages | [`external-uptime-monitoring.md`](docs/runbooks/external-uptime-monitoring.md) |
| `/etc/sibyl/env` permission drift (PR #65-class) | [`generic_outage_recovery.md §2`](docs/runbooks/generic_outage_recovery.md#2-env-perms-check-catches-pr-65-class-drift) |
| Paper trader halt won't clear | [`generic_outage_recovery.md §4`](docs/runbooks/generic_outage_recovery.md#4-paper-trader-halt-clear) |
| IB Gateway down, IBKR shows red on dashboard | [`generic_outage_recovery.md §6`](docs/runbooks/generic_outage_recovery.md#6-ibkr--ib-gateway) + see "IBKR" below |
| Data loss / need to restore from backup | [`restore-from-backup.md`](docs/runbooks/restore-from-backup.md) ·  [`restore_from_borg.md`](docs/runbooks/restore_from_borg.md) |
| Stand up Cloudflare Access for ops portal | [`cloudflare_access_sibyl_portal.md`](docs/runbooks/cloudflare_access_sibyl_portal.md) |
| Stand up Slack alert app | [`slack_app_first_run.md`](docs/runbooks/slack_app_first_run.md) |
| Stand up JupyterHub for research | [`jupyterhub_first_run.md`](docs/runbooks/jupyterhub_first_run.md) |
| Deploy a new DL stacker (v8h-class) | [`deploy_dl_stacker_v8h.md`](docs/runbooks/deploy_dl_stacker_v8h.md) |
| Deploy v17 crypto cohort | [`v17_cohort_deploy.md`](docs/runbooks/v17_cohort_deploy.md) |
| Set up R toolchain on a new host | [`r_setup.md`](docs/runbooks/r_setup.md) |
| Set up remote GPU box | [`remote_gpu_setup.md`](docs/runbooks/remote_gpu_setup.md) |
| Activate Polymarket once US access lands | [`polymarket_setup.md`](docs/runbooks/polymarket_setup.md) |
| Activate Deribit paper trading | [`deribit_paper_activation.md`](docs/runbooks/deribit_paper_activation.md) |

---

## Quick reference

### Hosts

| Host | Alias | Role |
|---|---|---|
| Mac M4 | (local) | development checkout, Claude Code, Mac OpenClaw |
| NucBox | `gmk` (`192.168.1.5`, user `sibyl`) | all production services + IB Gateway |

### Production services on gmk (user-scope)

```bash
systemctl --user status sibyl-dashboard               # ops portal on :8271
systemctl --user status sibyl-paper-crypto            # crypto v16b paper trader
systemctl --user status sibyl-paper-equities          # equities v7 (Festina) paper trader
systemctl --user status sibyl-paper-{mlb,nhl,nfl,economics,weather,futures}
systemctl --user status sibyl-ibkr-connectivity       # IBKR health probe (60s)
systemctl --user status ibgateway                     # IB Gateway 10.45 + IBC 3.23.0
systemctl --user status sibyl-spot-prices             # Alpaca quotes → IPC for OCaml DX
```

All paper trader services have `Restart=on-failure` with `RestartSec=5`. The
ops dashboard auto-restarts and runs under `EnvironmentFile=/etc/sibyl/env`.

### Postgres

| | |
|---|---|
| Container | `sibyl-db-1` (TimescaleDB `latest-pg16`) |
| Port | 5432 (override via `DB_PORT_EXTERNAL` in `.env`) |
| Start | `docker compose up -d db` from repo root |
| Status | `sibyl db status` (shows configured connection + alembic revision) |
| Migrate | `sibyl db migrate` or `uv run alembic upgrade head` |
| Pool | `src/sibyl/db.py` `SibylDatabase` (max 5 connections) |

### Dashboard

| | |
|---|---|
| Local | http://127.0.0.1:8271 |
| External | https://sibyl.oldham.io (Cloudflare Tunnel) |
| Health probe | `/health` (no auth — for external uptime monitors) |
| API auth | **two layers**: `Authorization: Bearer $SIBYL_DASHBOARD_TOKEN` *and* `X-API-Key: $SIBYL_DASHBOARD_ADMIN_KEY` |
| Env file | `/etc/sibyl/env` (root:sibyl 0640 — **must not be 0600**) |

Debug curl:

```bash
curl -sS \
  -H "Authorization: Bearer $SIBYL_DASHBOARD_TOKEN" \
  -H "X-API-Key: $SIBYL_DASHBOARD_ADMIN_KEY" \
  http://127.0.0.1:8271/api/risk | jq .kill_switch
```

### Exchanges in production

| Exchange | Role | Auth |
|---|---|---|
| Kalshi | sports + economics binary contracts (live, ~$100) | RSA-PSS via `KALSHI_KEY_ID` + `KALSHI_PRIVATE_KEY` |
| Public.com | primary equities brokerage (commission-free) | Bearer via `PUBLIC_API_SECRET` + `PUBLIC_ACCOUNT_ID` |
| IBKR | equities + CME futures + ForecastEx | TWS-API socket via IB Gateway on 4002 (paper) |
| Alpaca | equities + options paper trading | API key |
| Kraken | crypto | HMAC-SHA512 nonce |
| Polymarket | wait-listed for US access | HMAC-SHA256 (configured, not live) |

### Recovery scripts in `scripts/`

| Script | Purpose |
|---|---|
| `recover_2026-05-13_outage.sh` | Worked example of multi-domain outage recovery; generalized into `docs/runbooks/generic_outage_recovery.md` |
| `clear_shutdown_halt.sh` | Auto-clears `halt.json` deadlock on shutdown (wired as `ExecStartPre`) |
| `zombie_check.sh` | Detects stray paper-trader PIDs from old `/opt/sibyl/current/` |
| `paper_killswitch_daily_reset.py` | Daily kill-switch counter reset (timer-driven) |
| `outage_snapshot.sh` | Snapshot system state for postmortem |
| `test_ibkr_connection.py` | 5-stage smoke test for IB Gateway + `ib_async` |

---

## Routine operations

### Daily check (morning)

A timer-driven version of this runs as `01-morning-health.sh` (added in PR #188).
It surfaces `ENV_PERMS_DRIFT`, `TIMER_FAILS`, `STALE_ARTIFACTS`, `LLM_BUDGET_WARN`
into the dashboard. The manual version:

```bash
ssh gmk
systemctl --user --failed
curl -sS -H "Authorization: Bearer $TOK" -H "X-API-Key: $KEY" \
  http://127.0.0.1:8271/api/equity | jq '{equity: .total_equity_cents, realized: .realized_pnl_cents}'
journalctl --user --since yesterday | grep -c "kill_switch_triggered"
uv run sibyl freshness                              # data freshness across all domains
df -h /home/sibyl/sibyl/data/
```

### Weekly check

```bash
uv run sibyl calibrate crypto --recent 7d
uv run sibyl calibrate equities --recent 7d
journalctl --user --since "7 days ago" | grep -cE "drift|stale|degraded"
journalctl --user --since "7 days ago" | grep -c "reconciliation.*ISSUES"
```

### Deploying changes

The standard path is `git push origin main` from the Mac (CI gate runs on
the gmk runner pool, 8 self-hosted runners) → systemd post-receive hook on
gmk pulls + redeploys. Manual fallback:

```bash
ssh gmk
cd /home/sibyl/sibyl
git pull
uv sync --extra prod                                # if deps changed
scripts/sync_user_units.sh                          # if deploy/systemd-user/ changed
systemctl --user daemon-reload
systemctl --user restart sibyl-paper-<domain>
journalctl --user -u sibyl-paper-<domain> -f
```

### Model promotion

Per **ADR-005** the paper → shadow promotion is autonomous (settlement →
anomaly → tournament → leaderboard → auto-promote). Only **shadow → live**
requires the operator gate. See ADR-004 §7 for the criteria (4-week paper
soak, 100+ settlement events, manual reconciliation).

```bash
# Inspect current candidates
uv run sibyl model list --status shadow
uv run sibyl model show <model_id>

# Promote shadow → live (operator-only)
/promote_from_shadow <model_id>                     # via ChatOps Telegram bot, or:
uv run sibyl model promote <model_id> --to-status production
```

---

## Configuration reference

### Kill switch (vol-scaled + velocity-triggered as of audit R-P0-1)

| Parameter | Default | Meaning |
|---|---|---|
| `max_daily_loss_pct` | 0.10 | Halt at 10% daily loss |
| `max_drawdown_pct` | 0.20 | Halt at 20% peak-to-trough |
| `max_consecutive_errors` | 10 | Halt after 10 API failures (was 5 pre-2026-05-13 audit) |
| velocity trigger | per-domain | Halt on too-fast drawdown rate |
| persistence | `sibyl_events` table | Survives process restart (audit R-P0-1) |

Re-arm via the dashboard chatops page or:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $TOK" -H "X-API-Key: $KEY" \
  http://127.0.0.1:8271/api/portal/halts/clear \
  -d '{"halt_id":"...", "reason":"investigated, model-degradation false positive"}'
```

### Position limits (Layer 2 of the 7-layer hierarchy)

| Parameter | Default | Meaning |
|---|---|---|
| Single position | 5% of bankroll | Layer 2a |
| Total exposure | 25% | Layer 2b |
| Correlation cap | 10% | Layer 2c |
| Cash reserve | 50% minimum | Layer 2d |

These are the canonical numbers in the risk hierarchy diagram in `README.md`.

### Kalshi correlated-bet trap

**Do not** open both sides of the same binary contest — `NO on team A` is
mathematically identical to `YES on team B`. Scanners now dedup at two
layers (`contract_generator.py` + `factory.py`), but ad-hoc CLI calls
bypass them. See [`.claude/rules/kalshi-betting.md`](.claude/rules/kalshi-betting.md)
for the full pattern.

---

## When things go really wrong

If the dashboard is dark, paper traders are wedged, AND you can't reach
`/health` externally:

1. **Don't restart anything yet.** Take a snapshot for postmortem:
   `ssh gmk && scripts/outage_snapshot.sh > /tmp/outage-$(date +%s).txt`
2. Open `docs/runbooks/generic_outage_recovery.md` and work the triage
   checklist. The 2026-05-13 multi-domain outage is the worked example.
3. **Trust the exchange over local state.** If positions diverge,
   reconcile against the exchange via:
   ```bash
   uv run sibyl reconcile --exchange ibkr --account paper:ibkr
   uv run sibyl reconcile --exchange public --account live:public
   ```
4. Write the postmortem at `docs/postmortems/YYYY-MM-DD-<slug>.md` and
   convert the failure mode into an audit check in `src/sibyl/auditing/`
   so the next instance is caught early. The 2026-05-13 postmortem is the
   template.

---

## Contacts

- **Owner:** doldham@gmail.com
- **Repo:** https://github.com/raold/sibyl
- **Dashboard:** https://sibyl.oldham.io
- **Exchanges:** support@kalshi.com · support@public.com · ibkr support
