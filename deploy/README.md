# Deploy

Production deployment infrastructure for Sibyl. 3 bootstrap strategies, 57 systemd units (39 services + 18 timers, including the full Festina stack + Alpaca fill reconciler + NHL daily ingest), PostgreSQL tuning, and a git-based deploy pipeline with atomic symlink swaps and rollback.

## Deployment Architecture

```
  Developer Machine                          Production Mini PC
  ─────────────────                          ──────────────────
  git push prod main ──────────────▶  /opt/sibyl/repo.git
                                              │
                                      post-receive hook
                                              │
                                              ▼
                                      /opt/sibyl/releases/<timestamp>/
                                              │
                                      uv sync + smoke tests
                                              │
                                              ▼
                                      /opt/sibyl/current  →  (atomic symlink swap)
                                              │
                                      systemctl restart sibyl-trader
```

```
  /opt/sibyl/
  ├── repo.git/                ← Bare git repo (push target)
  ├── current -> releases/…    ← Atomic symlink to active release
  ├── releases/
  │   ├── 20260220-143000/     ← Timestamped release dirs
  │   └── 20260219-090000/     ← Previous (rollback target)
  ├── shared/
  │   ├── logs/                ← Persistent trade logs
  │   ├── models/              ← Trained model artifacts
  │   └── state/               ← Checkpoint files
  └── deploy.log               ← Deploy/rollback audit trail
```

## Bootstrap Strategies

Three bootstrap scripts for different deployment scenarios:

| Script | OS | Components | Use Case |
|--------|-----|-----------|----------|
| `bootstrap.sh` | Arch Linux | Python, PostgreSQL, R, ufw, systemd | Full stack (NFL + crypto + all domains) |
| `bootstrap-crypto.sh` | Arch Linux | Python, ufw, systemd | Crypto-only paper trading (no PG, no R) |
| `bootstrap-crypto-debian.sh` | Debian 12 | Python, ufw, systemd | Crypto-only on Debian/Ubuntu VPS |

All bootstraps:
1. Install system packages
2. Create `sibyl` user + `/opt/sibyl` directory structure
3. Install `uv` (Python package manager)
4. Configure `ufw` firewall (SSH only)
5. Install sudoers for password-less service restart
6. Set up bare git repo with post-receive hook

## Component Table

| File | Purpose |
|------|---------|
| **Bootstrap** | |
| `bootstrap.sh` | Full Arch Linux setup (PG + R + Python + systemd) |
| `bootstrap-crypto.sh` | Crypto-only Arch setup (no PG, no R) |
| `bootstrap-crypto-debian.sh` | Crypto-only Debian/Ubuntu setup |
| **Deploy Pipeline** | |
| `post-receive` | Git hook: checkout → install deps → smoke test → symlink swap → restart |
| `rollback.sh` | Interactive rollback: list releases, swap symlink, restart |
| **Config Templates** | |
| `config.prod.toml` | Production live trading config (NFL + crypto, Kalshi + Polymarket) |
| `config.paper-crypto.toml` | Production paper trading config (crypto-only on mini PC) |
| **Database Tuning** | |
| `postgresql-sibyl.conf` | PG config: 16GB shared_buffers, NVMe-tuned, aggressive autovacuum |
| `sysctl-postgresql.conf` | Kernel sysctl: 8448 huge pages for 16GB shared_buffers |
| **System** | |
| `sudoers-sibyl` | Allow `sibyl` user to restart/status trader service without password |
| **Helper Scripts** | |
| `scripts/ingest-odds-smart.sh` | Game-day-aware odds ingestion (skip off-season, throttle non-game days) |

## Systemd Units

45 units (33 services + 12 timers) across 8 categories:

| Unit | Type | Schedule | Purpose |
|------|------|----------|---------|
| **Trading** | | | |
| `sibyl-trader.service` | notify | always-on | Main trading loop (Arch, watchdog=60s) |
| `sibyl-trader-debian.service` | notify | always-on | Main trading loop (Debian variant) |
| `sibyl-paper-crypto.service` | notify | always-on | Crypto paper trading (v6 default) |
| `sibyl-paper-crypto-v7.service` | notify | always-on | Crypto paper trading (v7 A/B experiment) |
| `sibyl-paper-crypto-v9.service` | notify | always-on | Crypto paper trading (v9: CUSUM+uniqueness+denoise) |
| `sibyl-paper-mlb.service` | notify | always-on | MLB paper trading |
| `sibyl-equities-paper.service` | notify | always-on | Equities paper trading (XGBoost+Claude+Bayesian) |
| `sibyl-equities-v8c-paper.service` | notify | always-on | Equities v8c A/B soak (residualized target) |
| `sibyl-paper-weather.service` | notify | always-on | Weather paper trading |
| `sibyl-paper-vrp.service` | notify | always-on | VRP harvest paper trading |
| **Derivatives (OCaml)** | | | |
| `sibyl-dx-live.service` | notify | always-on | OCaml derivatives engine (live) |
| `sibyl-dx-paper.service` | notify | always-on | OCaml derivatives engine (paper) |
| **Copy Trading** | | | |
| `sibyl-copy-trader.service` | simple | always-on | Copy trader: monitor Polymarket wallets + execute (paper) |
| **Monitoring** | | | |
| `sibyl-monitor.service` | oneshot | timer-triggered | Paper trading monitor (collect→evaluate→execute) |
| `sibyl-monitor.timer` | timer | `*:0/30` | Every 30 minutes (autonomous parameter tuning) |
| **Supervisor** | | | |
| `sibyl-supervisor-watch.service` | simple | always-on | Supervisor watcher (5-min scan, settlement replay) |
| `sibyl-supervisor-watch.timer` | timer | periodic | Supervisor watch schedule |
| `sibyl-supervisor-digest.service` | oneshot | timer-triggered | Daily Claude Haiku diagnosis |
| `sibyl-supervisor-digest.timer` | timer | daily | Daily digest trigger |
| **Training** | | | |
| `sibyl-train.service` | oneshot | timer-triggered | NFL model retraining |
| `sibyl-train.timer` | timer | `Tue 04:00` | Weekly Tuesday retrain trigger |
| **Serving** | | | |
| `sibyl-model-server.service` | notify | always-on | gRPC model serving (load/predict/health) |
| `sibyl-architect.service` | notify | always-on | Architecture/research agent |
| `sibyl-options-proxy.service` | notify | always-on | Options data proxy |
| **Ingestion** | | | |
| `sibyl-ingest-odds.service` | oneshot | timer-triggered | NFL odds ingestion |
| `sibyl-ingest-odds.timer` | timer | `*:0/15` | Every 15 minutes (smart gating in script) |
| `sibyl-ingest-news.service` | oneshot | timer-triggered | NFL news/injury ingestion |
| `sibyl-ingest-news.timer` | timer | periodic | News feed pull |
| `sibyl-ingest-bulk.service` | oneshot | manual | Bulk NFL data ingestion |
| `sibyl-ingest-equities.service` | oneshot | timer-triggered | Equities data ingestion |
| `sibyl-ingest-equities.timer` | timer | periodic | Equities ingestion schedule |
| `sibyl-mlb-ingest.service` | oneshot | timer-triggered | MLB data ingestion |
| `sibyl-mlb-ingest.timer` | timer | periodic | MLB ingestion schedule |
| **Equities Scheduling** | | | |
| `sibyl-equities-rebalance.service` | oneshot | timer-triggered | Monthly equities portfolio rebalance |
| `sibyl-equities-rebalance.timer` | timer | monthly | Rebalance trigger |
| `sibyl-equities-snapshot.service` | oneshot | timer-triggered | Equities portfolio snapshot |
| `sibyl-equities-snapshot.timer` | timer | periodic | Snapshot schedule |
| **Festina (ADR-002)** | | | |
| `sibyl-festina-run.service` | oneshot | timer-triggered | Weekly conviction-composite run + shadow portfolio |
| `sibyl-festina-run.timer` | timer | `Tue 09:00 ET` | Weekly Festina cadence |
| `sibyl-festina-backfill.service` | oneshot | timer-triggered | 18-month autofit backfill + persist source-stats |
| `sibyl-festina-backfill.timer` | timer | `Tue 02:00 ET` | Fires 7h ahead of festina-run so source-stats are fresh |

### Trader Service Hardening

Both trader services include:
- `WatchdogSec=60` -- LiveTrader sends sd_notify heartbeats
- `MemoryMax=2G` -- OOM protection
- `ProtectSystem=strict` + `ProtectHome=yes` + `NoNewPrivileges=yes`
- `ReadWritePaths` limited to `/opt/sibyl/shared/{logs,models,state}`
- Restart on failure with backoff (`RestartSec=10`)

## PostgreSQL Tuning

Optimized for 64GB RAM mini PC with NVMe and a small (<5GB) dataset:

| Parameter | Value | Rationale |
|-----------|-------|-----------|
| `shared_buffers` | 16GB | Entire dataset fits in buffer cache |
| `effective_cache_size` | 48GB | 75% of RAM for planner hints |
| `work_mem` | 256MB | Feature extraction JOIN performance |
| `random_page_cost` | 1.1 | NVMe: random ~= sequential |
| `synchronous_commit` | off | Exchange is source of truth |
| `autovacuum_vacuum_scale_factor` | 0.05 | Tuned for delete-season-insert pattern |

Kernel tuning (`sysctl-postgresql.conf`):
- `vm.nr_hugepages = 8448` -- pre-allocated 2MB pages for 16GB shared_buffers
- `kernel.shmmax = 17179869184` -- shared memory >= shared_buffers

## Deploy Workflow

### Initial Setup

```bash
# On production mini PC (as root):
sudo ./bootstrap-crypto.sh          # Or bootstrap.sh for full stack

# On developer machine:
git remote add prod sibyl@<mini-pc-ip>:/opt/sibyl/repo.git
```

### Deploy

```bash
git push prod main                   # Triggers post-receive hook
```

The post-receive hook:
1. Checks out `main` into `/opt/sibyl/releases/<timestamp>/`
2. Runs `uv sync` (reads optional extras from `/etc/sibyl/deploy.conf`)
3. Runs smoke tests (`uv run python -c "from sibyl.cli import app"`)
4. Symlinks shared dirs (logs, models, state)
5. Atomically swaps `/opt/sibyl/current` symlink
6. Restarts `sibyl-trader.service`
7. Prunes old releases (keeps last 5)

### Rollback

```bash
# Interactive (lists releases, picks previous):
./rollback.sh

# Explicit target:
./rollback.sh 20260219-090000

# Manual:
ln -sfn /opt/sibyl/releases/20260219-090000 /opt/sibyl/current
sudo systemctl restart sibyl-trader.service
```

### Monitoring

```bash
# Service status
systemctl status sibyl-trader
journalctl -u sibyl-trader -f

# Deploy history
cat /opt/sibyl/deploy.log

# Check active release
readlink /opt/sibyl/current
```

## Local Development Services

On the dev machine, the Ops Dashboard runs as a **systemd user service** (not a production deploy unit):

| Service | Location | Port | Command |
|---------|----------|------|---------|
| `sibyl-dashboard` | `~/.config/systemd/user/sibyl-dashboard.service` | 8271 | `uvicorn sibyl.monitoring.ops_dashboard:_bg_app_factory --factory` |

```bash
systemctl --user status sibyl-dashboard    # Check status
systemctl --user restart sibyl-dashboard   # Restart after code changes
journalctl --user -u sibyl-dashboard -f    # Tail logs
```

Enabled at login (`WantedBy=default.target`), auto-restarts on failure. Access at `http://127.0.0.1:8271`.
