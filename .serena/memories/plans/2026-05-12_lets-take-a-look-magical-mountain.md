# NucBox gmk — "Always-On" Resilience Plan

## Context

gmk is the money-maker. Today's session shipped one resilience layer (PR #48: systemd hardening + Saturday-only reboot + scanner fast-retry; PR #51/52: Claude API circuit breaker + Ollama fallback) but a full audit reveals more brittleness vectors specific to the Debian/NucBox stack:

**Hardware/OS survey (2026-05-12 04:10 UTC):**
- NucBox K11, 16 cores, **58 GB RAM** (47 GB free), single Crucial 1TB NVMe (`/dev/nvme0n1`)
- **`/` partition: 71% full — 15 GB free of 54 GB** ← imminent disk-fill risk
- `/home`: 18% full (130G / 790G) — plenty of room

**Where the 36 GB on `/` actually went** (deep-drill after the user's "71% seems crazy" prompt):

| Path | Size | Notes |
|---|---|---|
| **`/usr/share/ollama/.ollama`** | **9.2 GB** | Ollama model blobs (qwen2.5:7b etc.). Default install location; **relocatable to `/home`** via `OLLAMA_MODELS=`. Biggest single win. |
| **`/usr/local/lib/ollama`** | **7.4 GB** | Ollama binary + bundled CUDA/ROCm runtime libs. Leave alone — reinstall risk outweighs ~7G recovery. |
| **`/opt/docker.OLD`** | **7.0 GB** | Orphaned overlay2 + pgdata volume from the April Docker data-root migration. Last file mtime 2026-04-30 (12 days ago). **Safe to delete**. |
| `/usr/lib/x86_64-linux-gnu/rocblas` | 1.8 GB | ROCm BLAS for the AMD GPU (per CLAUDE.md torch ROCm 6.4). Required. |
| `/var/cache/apt/archives` | 581 MB | `apt clean` reclaims. |
| `/usr/share/locale` | 503 MB | Locale data; leave (touching this is fragile). |
| journald | 175 MB | Currently uncapped — will keep growing. Tier 0 caps at 500 MB. |
| `/usr/share/icons` + `/usr/share/help` + `/usr/share/doc` | ~570 MB | System docs / icons. Leave. |
| Two old kernels in `/boot` + `/usr/lib/modules` | ~200 MB | `apt autoremove --purge` reclaims. |

**Total clean reclaim potential: ~17 GB**, taking `/` from 71% → ~38%.
- **Hardware watchdog at `/dev/watchdog0` exists but no daemon is using it**
- borg installed, pg_dump installed, but **no scheduled backups** anywhere
- **smartmontools NOT installed** — SSD failure would be discovered after the fact
- **systemd-oomd / earlyoom NOT installed** — OOM cascades take the box down hard
- node_exporter / Prometheus exporter NOT installed (Grafana exists per session memory but has nothing to scrape from this host)
- etckeeper / aide / debsums / restic NOT installed
- Networked UPS exists; **nut not configured**
- TrueNAS reachable via Tailscale (`ssh truenas`) — has ZFS, perfect backup target

**Repo cruft survey:**
- Main CI is green post-PR #50 (17 lint + 7 typecheck → 0); one historical run failed on a cache-service 400 (infra flake, not code)
- 6 local `alpha/*` branches stale >7 days, all archive-grade
- 48 deprecated entries in `models/registry.json`, many >30 days old
- `models/CLEANUP_POLICY.md` defines retention but `scripts/model_cleanup_audit.py` referenced in it **does not exist** — policy is words without enforcement
- 15 Serena plan files in `.serena/memories/plans/` with no retention
- Working tree clean locally (no uncommitted code)

**The intended outcome:** five independently shippable tiers, executable from top to bottom. After all five land, gmk has hardware-failure prediction, OOM protection, watchdog reboot on kernel hang, daily backups to TrueNAS, UPS-driven graceful shutdown, real-time monitoring on Grafana, and a clean repo.

User answers from intake:
- **Backups → TrueNAS** via Tailscale (borg over SSH)
- **UPS = networked** (nut as netclient)
- **Cleanup = aggressive** (7 GB docker.OLD + apt clean + autoremove + model audit + branch prune)

---

## Tier 0 — Emergency disk hygiene (SSH-only, ~45 min, no PR)

Reclaims **~17 GB of `/`** in four steps. Highest priority because every other tier presumes there's room to install packages.

```bash
ssh gmk

# 1a. Delete the Docker data-root legacy directory (saves 7.0 GB).
#     Last mtime in there is 2026-04-30 — orphan confirmed.
sudo find /opt/docker.OLD -maxdepth 2 -type f -mtime -7 | head -5  # expect 0 results
sudo rm -rf /opt/docker.OLD

# 1b. Relocate Ollama models from /usr/share to /home (saves 9.2 GB on /).
#     Ollama exposes only HTTP on :11434, so callers (claude_print_invoker.call_ollama)
#     don't care where the blobs live.
sudo systemctl stop ollama
sudo mkdir -p /home/ollama-models
sudo mv /usr/share/ollama/.ollama/* /home/ollama-models/
sudo chown -R ollama:ollama /home/ollama-models

# Persist via systemd drop-in so the env survives package upgrades.
sudo install -m 0644 /dev/stdin /etc/systemd/system/ollama.service.d/sibyl-models-path.conf <<'EOF'
[Service]
Environment="OLLAMA_MODELS=/home/ollama-models"
EOF
sudo systemctl daemon-reload
sudo systemctl start ollama
# Verify models still listed
ollama list

# 1c. Clear apt cache + autoremove old kernels (saves ~780 MB).
sudo apt clean
sudo apt autoremove --purge -y

# 1d. Cap journald disk usage at 500 MB so logs can't fill /.
sudo install -m 0644 /dev/stdin /etc/systemd/journald.conf.d/50-sibyl-cap.conf <<'EOF'
[Journal]
SystemMaxUse=500M
SystemKeepFree=2G
SystemMaxFileSize=50M
EOF
sudo systemctl restart systemd-journald
journalctl --vacuum-size=400M

# 2. Verify
df -h /
ollama list  # should still work, blobs now on /home
```

**Expected post-state:** `/` at ~38% (down from 71%), ~33 GB free, Ollama still serving on :11434, journald capped going forward.

**Safety notes:**
- Ollama relocation is non-destructive: models move (`mv`, not `cp`+`rm`), so atomicity is preserved per-file at the filesystem level. If the move is interrupted, partial files remain in `/home/ollama-models` and the original directory still exists; the systemd Env override won't take effect until daemon-reload + start.
- `/opt/docker.OLD` rm: if you're nervous, `mv /opt/docker.OLD /home/docker.OLD.tombstone` first and verify Docker still runs for 24h before deleting from `/home`.

---

## Tier 1 — Hardware health & watchdog (~45 min)

### 1a. SMART monitoring (predict NVMe failure)

```bash
ssh gmk
sudo apt install -y smartmontools

# Smoke test the disk
sudo smartctl -i /dev/nvme0n1 | head -20
sudo smartctl -a /dev/nvme0n1 | grep -E "Critical|Available Spare|Percentage Used|Power_On_Hours"

# Enable scheduled SMART self-tests + email-on-failure (operator gets a webhook)
sudo install -m 0644 /dev/stdin /etc/smartmontools/smartd.conf <<'EOF'
# Run short test daily, long test weekly. Alert via /usr/local/bin/sibyl-smart-alert.
/dev/nvme0n1 -d nvme -a -o on -S on -s (S/../.././02|L/../../6/03) -m root -M exec /usr/local/bin/sibyl-smart-alert
EOF

# Alert hook that posts to the existing Sibyl webhook
sudo install -m 0755 /dev/stdin /usr/local/bin/sibyl-smart-alert <<'EOF'
#!/usr/bin/env bash
. /etc/sibyl/env
curl -fsS -X POST -H 'Content-Type: application/json' \
  --max-time 10 \
  -d "{\"text\":\"⚠️ SMART alert on $(hostname): $SMARTD_MESSAGE — device=$SMARTD_DEVICE\"}" \
  "${SIBYL_WEBHOOK_URL:-http://127.0.0.1:8271/webhook/smart}" || true
EOF

sudo systemctl enable --now smartd
```

### 1b. Hardware watchdog (auto-reboot on kernel hang)

The NucBox already exposes `/dev/watchdog0`. Wire it into systemd so a kernel hang triggers reboot within 60s instead of requiring manual power-cycle.

```bash
sudo install -m 0644 /dev/stdin /etc/systemd/system.conf.d/50-sibyl-watchdog.conf <<'EOF'
[Manager]
RuntimeWatchdogSec=30s
RebootWatchdogSec=10min
EOF
sudo systemctl daemon-reexec
# Verify
systemctl show | grep -i watchdog
```

**Verification:** `cat /sys/class/watchdog/watchdog0/state` should report "active" after reboot. The kernel pings the hardware every 15s; if userspace freezes (e.g., OOM cascade locks the system), the watchdog auto-reboots in ≤30s.

---

## Tier 2 — OOM resilience (~15 min)

The box has 58 GB RAM but trains DL experts that can balloon. A single OOM event can SIGKILL a paper trader mid-cycle, mid-fill, leaving Kalshi positions un-reconciled. `systemd-oomd` is the userspace OOM killer (PSI-aware, kills processes BEFORE the kernel does, with smarter selection):

```bash
sudo apt install -y systemd-oomd
sudo install -m 0644 /dev/stdin /etc/systemd/oomd.conf.d/50-sibyl.conf <<'EOF'
[OOM]
SwapUsedLimit=80%
DefaultMemoryPressureLimit=60%
DefaultMemoryPressureDurationSec=20s
EOF
sudo systemctl enable --now systemd-oomd

# Mark paper-* services as "willing to be killed" before infrastructure
for s in sibyl-paper-mlb sibyl-paper-crypto sibyl-paper-economics sibyl-paper-weather sibyl-paper-nhl sibyl-paper-equities; do
  systemctl --user set-property "$s" ManagedOOMMemoryPressure=kill 2>&1
done
```

Paper traders restart cleanly post-OOM thanks to PR #48's `Restart=always`. Infrastructure services (Postgres, IB Gateway, OpenClaw) stay protected because they have no `ManagedOOMMemoryPressure=kill` annotation.

**Verification:** `systemd-oomd-monitor` ships some basic introspection; or check `journalctl -u systemd-oomd -n 20` after the next training run.

---

## Tier 3 — Network resilience (~30 min)

The 2026-05-11 cold-boot DNS failure (paper-mlb hit `Temporary failure in name resolution` at 04:02) was symptomatic of `systemd-resolved` not having warm caches at boot. Install `unbound` as a local recursive resolver — it caches DNS responses across reboots and provides resilience against upstream DNS hiccups.

```bash
sudo apt install -y unbound
sudo install -m 0644 /dev/stdin /etc/unbound/unbound.conf.d/sibyl.conf <<'EOF'
server:
    interface: 127.0.0.1
    port: 53
    do-ip6: no
    cache-min-ttl: 300
    cache-max-ttl: 86400
    prefetch: yes
    serve-expired: yes
    serve-expired-ttl: 86400
forward-zone:
    name: "."
    forward-addr: 1.1.1.1
    forward-addr: 8.8.8.8
EOF
sudo systemctl restart unbound

# Point systemd-resolved at unbound. Keep 1.1.1.1 as upstream fallback.
sudo install -m 0644 /dev/stdin /etc/systemd/resolved.conf.d/sibyl.conf <<'EOF'
[Resolve]
DNS=127.0.0.1
FallbackDNS=1.1.1.1 8.8.8.8
DNSStubListener=no
EOF
sudo systemctl restart systemd-resolved
```

**Verification:** `dig kalshi.com @127.0.0.1` returns within ~50ms after first query. Reboot the box; first DNS query post-reboot should resolve in <100ms (was timing out for ~30s before).

---

## Tier 4 — PostgreSQL backups to TrueNAS (~2 hours)

Largest tier. Three parts: borg init on TrueNAS, nightly cron, restore drill.

### 4a. Borg repo init on TrueNAS

```bash
ssh truenas 'mkdir -p /mnt/<pool>/backups/sibyl-gmk'
ssh gmk

# Generate a dedicated SSH keypair for backup-only access (no shell)
sudo -u sibyl ssh-keygen -t ed25519 -N '' -f /home/sibyl/.ssh/borg_backup -C 'sibyl-gmk-borg'
cat /home/sibyl/.ssh/borg_backup.pub
# Add this pub key to truenas:~/.ssh/authorized_keys with command="borg serve --restrict-to-path /mnt/<pool>/backups/sibyl-gmk" prefix

# Init the repo (run once)
BORG_RSH='ssh -i /home/sibyl/.ssh/borg_backup' \
  borg init --encryption=repokey-blake2 truenas:/mnt/<pool>/backups/sibyl-gmk
# Store the passphrase somewhere durable (Bitwarden, paper, etc.)
```

### 4b. Backup script + systemd timer

```bash
sudo install -m 0755 /dev/stdin /usr/local/bin/sibyl-backup <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
. /etc/sibyl/env  # provides BORG_PASSPHRASE
export BORG_RSH='ssh -i /home/sibyl/.ssh/borg_backup'
export BORG_REPO='truenas:/mnt/<pool>/backups/sibyl-gmk'

# 1. Postgres logical dump (pg_dump produces a portable file)
DUMP=/home/sibyl/backups/pg-$(date -u +%FT%H%M).sql.gz
mkdir -p /home/sibyl/backups
pg_dump --host=127.0.0.1 --port=5432 --username=sibyl --no-owner --no-acl sibyl | gzip > "$DUMP"

# 2. Borg archive: DB dump + models + data + configs
borg create --stats --compression zstd,6 \
  ::"gmk-$(date -u +%FT%H%M)" \
  /home/sibyl/backups \
  /home/sibyl/sibyl/models \
  /home/sibyl/sibyl/data \
  /etc/sibyl \
  /etc/systemd/system

# 3. Retain: 7 daily + 4 weekly + 6 monthly
borg prune --stats \
  --keep-daily=7 --keep-weekly=4 --keep-monthly=6

# 4. Verify (cheap consistency check)
borg check --repository-only

# 5. Local hygiene — keep last 3 pg_dumps on /home, rest only in borg
ls -t /home/sibyl/backups/pg-*.sql.gz | tail -n +4 | xargs -r rm

# 6. Emit lesson row
/home/sibyl/sibyl/.venv/bin/sibyl lessons emit \
  --source gmk:sibyl-backup --kind routine_outcome \
  --summary "borg backup complete: $(borg list --short --last 1)" \
  --domain meta || true
EOF

# systemd timer — daily 03:00 UTC (before unattended-upgrades' Saturday 04:00 reboot)
sudo install -m 0644 /dev/stdin /etc/systemd/system/sibyl-backup.service <<'EOF'
[Unit]
Description=Sibyl gmk backup to TrueNAS
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
User=sibyl
ExecStart=/usr/local/bin/sibyl-backup
EOF

sudo install -m 0644 /dev/stdin /etc/systemd/system/sibyl-backup.timer <<'EOF'
[Unit]
Description=Daily sibyl backup
[Timer]
OnCalendar=*-*-* 03:00:00 UTC
RandomizedDelaySec=10min
Persistent=true
[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now sibyl-backup.timer
```

### 4c. Quarterly restore drill (REQUIRED — untested backups are not backups)

```bash
# On a fresh tmp directory, restore the LAST archive and verify pg_dump replays
borg extract ::"$(borg list --short --last 1)" --target /tmp/restore-test
gzip -cd /tmp/restore-test/home/sibyl/backups/pg-*.sql.gz | head -50
# (Optional: pg_restore into a throwaway DB on a Docker container)
```

**Verification:** `borg list` shows archives growing daily; `borg info ::<archive>` reports the size. Restore drill must run quarterly — add a calendar reminder.

### 4d. Repo addition

Track the backup script + timer in repo:
- `deploy/scripts/install_sibyl_backup.sh` (one-time installer)
- `deploy/systemd/sibyl-backup.{service,timer}` (system-scope, not user-scope, because pg_dump needs the system pg socket)
- `docs/runbooks/restore-from-backup.md` (restore drill steps)

---

## Tier 5 — Networked UPS (~30 min)

```bash
sudo apt install -y nut-client
sudo install -m 0640 /dev/stdin /etc/nut/upsmon.conf <<'EOF'
# Replace <ups_controller_ip> with the IP of the UPS controller
MONITOR ups@<ups_controller_ip> 1 monuser <password_from_controller> slave
# Send SIGTERM to all paper traders + flush Postgres + shut down when battery <15%
SHUTDOWNCMD "/usr/local/bin/sibyl-graceful-shutdown"
POLLFREQ 5
POLLFREQALERT 5
EOF

sudo install -m 0755 /dev/stdin /usr/local/bin/sibyl-graceful-shutdown <<'EOF'
#!/usr/bin/env bash
# Order matters: stop paper traders → flush PnL state → checkpoint
# Postgres → halt OpenClaw → power off.
set -euo pipefail
logger "sibyl-graceful-shutdown: UPS triggered, beginning shutdown"

# 1. Stop paper traders gracefully (SIGTERM, they checkpoint on exit)
for s in sibyl-paper-mlb sibyl-paper-crypto sibyl-paper-economics sibyl-paper-weather sibyl-paper-nhl sibyl-paper-equities; do
  sudo -u sibyl systemctl --user stop "$s" || true
done
sleep 10

# 2. Snapshot Postgres (NOT a full backup — just a fast CHECKPOINT)
sudo -u sibyl psql -h 127.0.0.1 -d sibyl -c "CHECKPOINT;" || true

# 3. Stop OpenClaw + dashboard
sudo -u sibyl systemctl --user stop openclaw-gateway sibyl-dashboard || true

# 4. Standard system shutdown (Docker handles its own SIGTERM cascade)
/sbin/shutdown -h now "sibyl: UPS battery low — graceful shutdown"
EOF

sudo systemctl enable --now nut-client
```

**Verification:** `upsc ups@<ups_controller_ip>` returns battery percentage. Simulate a low-battery event with the UPS's "test" mode and confirm the shutdown sequence completes without leaving paper traders running.

---

## Tier 6 — Monitoring via existing Grafana (~45 min)

Grafana is already running per the 2026-05-01/02 audit memory. It's currently not scraping the gmk host. Adding `node_exporter` gives it CPU, memory, disk, network, systemd unit state visibility — the data behind every Tier 0-5 health check.

```bash
sudo apt install -y prometheus-node-exporter
sudo systemctl enable --now prometheus-node-exporter
# Defaults to listening on 0.0.0.0:9100 — Tailscale-only since gmk has no public ingress

# Add a scrape config to the Prometheus that feeds Grafana.
# Location depends on where Prometheus is running. If it's on gmk:
sudo install -m 0644 /dev/stdin /etc/prometheus/prometheus.yml.d/sibyl-host.yml <<'EOF'
scrape_configs:
  - job_name: 'gmk-host'
    static_configs:
      - targets: ['127.0.0.1:9100']
EOF
sudo systemctl reload prometheus
```

**Repo addition:** import a stock node_exporter dashboard JSON into `dashboards/grafana/gmk-host.json` so disk%, RAM%, systemd unit health, and watchdog state are visible at a glance.

---

## Tier 7 — Repo & local cruft cleanup (~1 hour)

### 7a. Delete stale local branches

```bash
cd /Users/dro/rice/sibyl
git branch -D alpha/equities-altdata alpha/feature-genesis alpha/nhl-edge \
  alpha/observability alpha/trainer-fs-hop alpha/visual-audit-hardening
git fetch --prune origin gmk
```

### 7b. Implement `scripts/model_cleanup_audit.py`

`models/CLEANUP_POLICY.md` lists rules but `scripts/model_cleanup_audit.py` doesn't exist. Implement it:

- Walk `models/registry.json`
- For each `status=deprecated` entry with `trained_at > 90 days ago`: move artifact dir to `models/_archive/<YYYY-MM>/` (or print proposal in `--dry-run`)
- For each `status=experimental` keep only top 5 per domain by `trained_at`
- For each `status=failed` older than 30 days: delete
- Default dry-run; `--execute` to apply; idempotent
- Tests in `tests/unit/scripts/test_model_cleanup_audit.py`
- Wire to monthly systemd-user timer + emit lesson row

### 7c. Serena plan retention

Add to `.serena/memories/plans/_index.md`: "Plans older than 90 days move to `.serena/memories/plans/_archive/<YYYY>/`." Implement as `scripts/serena_plan_cleanup.py`, also monthly.

### 7d. etckeeper for `/etc`

```bash
ssh gmk
sudo apt install -y etckeeper
sudo etckeeper init
sudo etckeeper commit "initial — post-Tier-0-to-6 baseline"
# Future apt installs/removes auto-commit /etc changes
```

Gives git history on `/etc` so a sudo-edit-typo at 3am is recoverable.

### 7e. Working-tree drift on local Mac

The local checkout has had untracked `src/sibyl/domains/equities/dl_experts/` and `tests/unit/domains/equities/dl_experts/` appearing intermittently — parallel sessions leaving partial work. Reconcile with the parallel-session operator (or `git clean -fd` if confirmed orphaned) before next Sibyl-internal PR.

---

## Tier 8 — CI baseline maintenance (passive)

PR #50 zeroed the lint+typecheck baseline. To keep it green:

- Watch the next 5 main-branch CI runs (`gh run list --branch main --workflow=CI --limit 5`)
- If `lint` or `typecheck` ever turns FAILURE on main, treat as P1 (fix within the next commit)
- If `cache-service` 400 errors recur (we saw one historical failure), pin `actions/cache@v4` to a specific SHA and/or add `continue-on-error: true` on the restore step
- Consider adding a `path-filtered` CI mode that skips lint/typecheck for docs-only PRs (saves runner time)

---

## Critical files to modify

| File | Tier | Purpose |
|---|---|---|
| `deploy/scripts/install_sibyl_backup.sh` (NEW) | 4 | Idempotent installer for backup service + timer |
| `deploy/systemd/sibyl-backup.{service,timer}` (NEW) | 4 | Daily borg-to-TrueNAS |
| `docs/runbooks/restore-from-backup.md` (NEW) | 4 | Quarterly restore drill steps |
| `deploy/scripts/install_smartd.sh` (NEW) | 1a | smartmontools config + alert hook |
| `deploy/scripts/install_systemd_oomd.sh` (NEW) | 2 | oomd config + paper-service annotations |
| `deploy/scripts/install_unbound.sh` (NEW) | 3 | unbound + resolved override |
| `deploy/scripts/install_nut_client.sh` (NEW) | 5 | nut-client + graceful-shutdown script |
| `deploy/scripts/install_node_exporter.sh` (NEW) | 6 | node_exporter + scrape config |
| `scripts/model_cleanup_audit.py` (NEW) | 7b | Walk registry, archive deprecated, prune experimental |
| `tests/unit/scripts/test_model_cleanup_audit.py` (NEW) | 7b | Dry-run idempotency, archival logic |
| `scripts/serena_plan_cleanup.py` (NEW) | 7c | Monthly Serena plan archive |
| `models/CLEANUP_POLICY.md` (EDIT) | 7b | Reference the now-existing script |
| `dashboards/grafana/gmk-host.json` (NEW) | 6 | Host-level monitoring panel |

## Verification end-to-end

```bash
# 1. Disk pressure relieved
ssh gmk 'df -h /'                                    # / under 60%
ssh gmk 'systemctl --no-pager status systemd-oomd'   # active
ssh gmk 'systemctl --no-pager status smartd'         # active

# 2. Watchdog armed
ssh gmk 'systemctl show | grep -i watchdog'          # RuntimeWatchdogSec=30s
ssh gmk 'cat /sys/class/watchdog/watchdog0/state'    # active

# 3. DNS resilience
ssh gmk 'systemctl status unbound'                   # active
ssh gmk 'dig kalshi.com @127.0.0.1 +time=2'          # <100ms

# 4. Backups
ssh gmk 'systemctl list-timers sibyl-backup'         # next fire shown
ssh gmk 'sudo -u sibyl BORG_RSH="..." borg list ::"" | tail -5'  # archives present
ssh truenas 'ls -lh /mnt/<pool>/backups/sibyl-gmk/'  # repo files present

# 5. UPS
ssh gmk 'upsc ups@<controller_ip> | grep battery'    # battery.charge reported
ssh gmk 'systemctl status nut-client'                # active

# 6. Monitoring
curl -s http://gmk:9100/metrics | head -5            # node_exporter responding
# Grafana: open the gmk-host dashboard, confirm all panels populated

# 7. Cruft
ssh gmk 'du -sh /opt/docker.OLD 2>/dev/null || echo "gone"'   # gone
cd /Users/dro/rice/sibyl && git branch | grep alpha/         # no output
uv run python scripts/model_cleanup_audit.py --dry-run       # shows N candidates
ssh gmk 'cd /etc && sudo etckeeper vcs log | head -5'        # git history present

# 8. CI
gh run list --branch main --workflow=CI --limit 5            # all SUCCESS
```

## Out of scope (explicit deferrals)

- **AppArmor/SELinux profiles** for sibyl services — defense-in-depth, low value on a Tailscale-only box. Revisit if a public ingress is ever added.
- **aide / debsums** filesystem integrity — same reason; the box has no public attack surface.
- **kdump** for kernel crash dumps — kdump needs reserved RAM and crashes are rare enough that journald + watchdog reboot is sufficient.
- **PostgreSQL WAL archiving for PITR** — pg_dump nightly is sufficient for paper-trading; revisit if/when live capital flows.
- **fail2ban** — Tailscale-only means no public ssh exposure.
- **PostgreSQL replica** on TrueNAS — backups are sufficient for current scale; replica would need a second pg instance + replication tuning. Tier 4 covers the failure modes that matter today.

## Sequencing recommendation

Ship as **6 PRs over ~3 evenings**, in this order so each builds on a cleaner base:

1. **Tier 0** — SSH-only, no PR. Run tonight. ~30 min.
2. **PR A** — Tier 1 (smartd + watchdog) + Tier 2 (oomd). Single PR; both are "install package + drop config + enable". ~90 min including tests.
3. **PR B** — Tier 3 (unbound). Single PR. ~30 min.
4. **PR C** — Tier 4 (backups). Biggest PR; deserves its own review surface. Don't ship without the restore drill. ~2-3 hours.
5. **PR D** — Tier 5 (UPS) + Tier 6 (node_exporter). Single PR. ~1 hour.
6. **PR E** — Tier 7 (cleanup) — `model_cleanup_audit.py` + `serena_plan_cleanup.py` + branch deletion. ~1.5 hours.

Tier 8 is passive — track CI signal over the week; ship a fix PR only if something fails.
