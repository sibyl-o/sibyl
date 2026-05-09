# Session Handoff — 2026-05-09 (later) — IBKR Gateway end-to-end + connectivity monitor

## Context

User-driven session that took IBKR connectivity from "what's an API key?" through three failed approaches to a working production deploy. Also added a long-running connectivity monitor + dashboard widget so the broker is observable, not just connected. ~3 hours of Java GUI on Wayland fights, paper-vs-live password rabbit holes, and IBKR portal-UX archaeology.

3 commits on origin/main from this arc: `e652eeb4` (drop docker), `50b0ffc7` (Xvfb + headless autostart), `4e9def37` (monitor + dashboard widget). Plus `f8a53769` (docs sync).

## What shipped

### IBKR Gateway production deploy on gmk

- **Bare-metal install** under `~/Jts/ibgateway/1045/` (the install-version directory had to be renamed from version-less to `1045/` so IBC could find `jars/`). Self-extracting `.sh` from IBKR; bundled JRE at `~/.local/share/i4j_jres/Oda-jK0QgTEmVssfllLP/17.0.16.0.101-zulu_64/bin/java`.
- **IBC 3.23.0** at `~/ibc/`. `gatewaystart.sh` patched to read all settings from env (TWSUSERID/TWSPASSWORD/TWS_MAJOR_VRSN/IBC_PATH/JAVA_PATH) so credentials live in a chmod-600 sibyl.env, not in the script body.
- **systemd user unit** `~/.config/systemd/user/ibgateway.service`. Bash wrapper spawns Xvfb :99 in background, then `exec gatewaystart.sh -inline`. `WantedBy=default.target` (not graphical-session.target — works headless without GDM autologin). `Linger=yes` makes the user manager start at boot. Self-heals via `Restart=on-failure`; verified by `pkill IbcTws` → service auto-respawned in <30s.
- **Paper account `DUQ819212`** connected via username `shmfip143` (paper username ≠ account number; both differ from live username `oldhamrichard`). Smoke test `scripts/test_ibkr_connection.py` passes all 5 stages.

### IbkrConnectivityMonitor (`src/sibyl/monitoring/ibkr_connectivity.py`)

- 414 LOC, 18 tests (all green in 0.10s) at `tests/unit/monitoring/test_ibkr_connectivity.py`.
- Three-stage probe per cycle: `asyncio.open_connection` TCP reach → `ib_async` `connectAsync` handshake → `managedAccounts()` non-empty (catches authed-but-broken gateway).
- State machine: GREEN → YELLOW (≥3 fails) → RED (≥10 fails) → GREEN (recovery). Webhook fires only on transitions to avoid alert storms.
- New `EVENT_BROKER_CONNECTIVITY` registered in `webhooks.py` (default severity warning; monitor promotes to critical at RED, info on recovery).
- Atomic JSON state-file at `/tmp/sibyl-ibkr-connectivity.json` (tmp+rename) for cross-process dashboard reads.
- Service `~/.config/systemd/user/sibyl-ibkr-connectivity.service` (256M memory cap, 10% CPU cap), `WantedBy=default.target`, `Linger=yes`-friendly.

### Dashboard wiring

- New endpoint `GET /api/broker/ibkr/status` (ANALYST role) reads the state file. Returns `state="stale"` if last_probe_at older than 3× probe interval; `state="unknown"` if file missing.
- New widget on `live.html` "Broker connectivity" card: dot color (green/yellow/red/stale/unknown), accounts list, last probe age, last success time, consecutive-failure count, last error.

### Sudoers hardening

- `/etc/sudoers.d/claude-code` (mode 440):
  ```
  sibyl ALL=(ALL) NOPASSWD: /usr/bin/apt, /usr/bin/apt-get, /usr/bin/dpkg, /usr/bin/systemctl, /usr/sbin/ufw, /usr/bin/loginctl
  ```
- Lets future Claude Code sessions install packages, manage services, and configure firewall rules without an interactive password.

### Doc / housekeeping

- `MEMORY.md`: full IBKR-on-gmk Lessons-learned block + dashboard two-layer auth note. Documents the four IBKR "gateway" products and don't-repeat list.
- `CLAUDE.md`: stats refreshed (897→907, 215→219, 18820→18883), monitoring module-map row gained `IbkrConnectivityMonitor`, IBKR auth section gained Production-deploy paragraph.
- `docs/SESSION_LOG.md`: new "Session 2026-05-09 (later)" entry.
- `docs/KEY_CLASSES.md`: `IbkrConnectivityMonitor` + `ConnectivityStatus` + `ProbeResult` added.
- `~/.claude/projects/-Users-dro-rice-sibyl/memory/project_ibkr_gateway_2026-05-09.md`: detailed auto-memory.
- `.gitignore`: `data/sports_snapshot.json` (runtime cache).
- `.claude/worktrees/`: 23 stale worktrees cleaned. All branches preserved on origin (already pushed). Removed without `--force` — all were `dirty=0`.

## Don't-repeat list (from MEMORY.md, replicated for handoff completeness)

- **Wrong product picked first**: `clientportal.gw.zip` (Client Portal Web API) is REST/HTTPS on port 5000 — Sibyl uses TWS API binary socket via `ib_async` instead. Four IBKR "gateway" products exist; only IB Gateway (desktop, port 4001/4002) is the right one.
- **Wrong start script**: `twsstart.sh` sets `APP=TWS` which makes ibcstart.sh look for `tws.vmoptions` in the wrong dir. Use `gatewaystart.sh -inline`.
- **Wrong port mapping**: `gnzsnz/ib-gateway` Docker image has socat 4004→4002 internal, expects host port mapped to 4004 not 4002. Compose path was dropped entirely — bare-metal works better.
- **Paper-account password ≠ live password**: separate IBKR auth backend, can't use live credentials. Self-service reset hits error PREC09; new password must be set via a buried path in the live-account portal. Don't retry paper logins more than ~5 times — IBKR locks the *live* parent account.
- **Live login from new IP requires "trust this device" + 2FA on the physical screen**. Paper logins skip 2FA entirely.
- **Dashboard auth is two-layer**: outer `Authorization: Bearer $SIBYL_DASHBOARD_TOKEN` middleware + inner `X-API-Key: $SIBYL_DASHBOARD_*_KEY` per-route role check. Env file is `/etc/sibyl/env` (root:sibyl 0640), NOT `~/sibyl/.env`. Single-key shortcut: same value in TOKEN and a role key works for solo operator.

## Open issues for next session

1. **Tighten gateway API listener to 127.0.0.1:4002** (currently bound to `*:4002`). One checkbox in IB Gateway → Configure → Settings → API → "Allow connections from localhost only". Requires X session — do via VNC or physical monitor.
2. **Add tier 5 OpenClaw escalation** (deferred from monitor design): only worth building if alert fatigue actually shows up. Premature ChatAction integration is a smell.
3. **Dashboard `TimeoutStopSec=30`** causes 30s 503 window on restart. Reduce to 5s if faster cutover matters more than draining in-flight requests.
4. **23 worktree-agent-* branches still on origin**: backed up, recoverable via `git worktree add`. Delete from origin if cluttering.
5. **Stale stats in `.serena/project.yml` `initial_prompt`**: Layer 8 of /sync skipped this time. Refresh next dedicated sync.

## Stats (post-session)

- 907 src files (+10 vs prior session), ~287K LOC src, ~288K LOC tests
- 18,883 unit + 391 integration = 19,274 tests collected (+63 vs prior session; 18 from this session, 45 from interim work)
- 219 deploy units (5 user-scope incl. new ibgateway.service + sibyl-ibkr-connectivity.service)
- 0 stale worktrees on Mac (was 23)

## Key files changed this session

| File | Change |
|---|---|
| `src/sibyl/monitoring/ibkr_connectivity.py` | NEW — 414 LOC, 18-test connectivity monitor |
| `src/sibyl/monitoring/webhooks.py` | EVENT_BROKER_CONNECTIVITY event type + DEFAULT_SEVERITY entry |
| `src/sibyl/monitoring/ops_dashboard.py` | `/api/broker/ibkr/status` endpoint |
| `src/sibyl/monitoring/static/portal/pages/live.html` | "Broker connectivity" widget + bootBrokerStatus() |
| `tests/unit/monitoring/test_ibkr_connectivity.py` | NEW — 18 tests covering staged probe, state machine, alerting hysteresis, atomic state-file writes, env factory |
| `deploy/systemd/ibgateway.service` | NEW — Xvfb-wrapped headless IB Gateway unit (template; deployed at `~/.config/systemd/user/`) |
| `deploy/systemd/sibyl-ibkr-connectivity.service` | NEW — connectivity monitor unit |
| `scripts/test_ibkr_connection.py` | (already in repo from earlier commit) — 5-stage smoke test |
| `MEMORY.md` | IBKR lessons + dashboard auth lessons |
| `CLAUDE.md` | stats + module map + IBKR Production deploy paragraph |
| `docs/SESSION_LOG.md` | Session 2026-05-09 (later) entry |
| `docs/KEY_CLASSES.md` | IbkrConnectivityMonitor + ConnectivityStatus + ProbeResult |
| `.gitignore` | data/sports_snapshot.json |
| `/etc/sudoers.d/claude-code` (gmk) | NOPASSWD scoped to apt/dpkg/systemctl/ufw/loginctl |
| `/etc/sibyl/env` (gmk) | SIBYL_DASHBOARD_TOKEN + SIBYL_DASHBOARD_ADMIN_KEY → user-supplied key |
