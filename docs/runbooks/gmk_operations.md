# gmk Production Operations Runbook

Last reviewed: 2026-06-27 (post health-audit)

Operator runbook for the **gmk** NucBox (the Sibyl production host:
AMD Ryzen 9 8945HS / 16T / 58 GiB, Debian 13 trixie, also the self-hosted
CI fleet). Reach it at `ssh gmk` (LAN `192.168.1.5`) or `ssh gmk-ts`
(Tailscale `100.77.241.4`). All monetary state is paper/shadow unless an
explicit `/promote_from_shadow` has put a domain live.

> **Audience:** the operator (single user). Commands assume the `sibyl`
> user, which has passwordless `sudo`. gmk's login shell is **zsh** — when
> scripting over `ssh gmk '...'`, pipe to `bash -s` for predictable
> word-splitting/array semantics.

---

## 0. Connectivity gotchas

- **Cold ARP:** the first `ssh gmk` after the Mac has been idle can fail
  with `No route to host` while `ping` works — the Mac just has no ARP
  entry yet. Retry once; it resolves. Not a server fault.
- **Tailscale fallback:** `ssh gmk-ts` only works while Tailscale is **up on
  the client**. If it times out, check the *client* first (`tailscale status`
  → `tailscale up`); gmk's `tailscaled` is almost always fine. Diagnose a
  tunnel from both ends — the dead node is usually the sleeping client.

---

## 1. Deploy & the stale-daemon refresh

gmk pulls from GitHub via plain `git pull`; a `post-merge` git hook
(`scripts/install_post_merge_hook.sh`) backgrounds
`scripts/restart_stale_daemons.sh`. **Persistent daemons import `sibyl`
once at startup**, so a bare pull leaves them on stale code until restarted.

- **Both scopes are refreshed** as of the 2026-06-27 fix
  (`restart_stale_daemons.sh` now does user *and* system scope; system
  scope uses `sudo -n` and `sibyl` has full NOPASSWD, so it runs
  automatically). Before that fix, **only user-scope** daemons were
  refreshed and ~10 system-scope daemons silently ran 25-day-old code.
- **Manual full refresh** (after a pull, or to be sure):
  ```bash
  ssh gmk 'cd ~/sibyl && scripts/restart_stale_daemons.sh --all'
  # dry-run preview:
  ssh gmk 'cd ~/sibyl && scripts/restart_stale_daemons.sh --all --dry-run'
  ```
- **Verify a daemon is on current code** — its start timestamp must be
  *after* HEAD's commit time:
  ```bash
  ssh gmk 'cd ~/sibyl && git log -1 --format="HEAD %h %ci"'
  ssh gmk 'systemctl show sibyl-equities-paper -p ExecMainStartTimestamp --value'
  ```
- **Restarting many slow units:** `systemctl restart` *blocks* until each
  unit finishes starting (traders load models — seconds each). Restarting
  a dozen over a time-boxed SSH session will time out. Use `--no-block` to
  enqueue and return, then verify by timestamp:
  ```bash
  ssh gmk 'bash -s' <<'EOF'
  for u in sibyl-options-chain sibyl-options-data sibyl-spot-prices-service; do
    sudo systemctl restart --no-block "$u"; sleep 1
  done
  EOF
  ```
- Restarting a paper trader is **soak-safe**: soak is measured from durable
  PG state (`registered_at`, settlement counts, persisted positions/PnL),
  not process uptime. A restart costs only a brief, PG-reconciled gap.
- **Migrations / deps:** `restart_stale_daemons.sh` deliberately *refuses*
  to auto-restart if the pull changed `migrations/` or `pyproject.toml`/
  `uv.lock`. Run `scripts/deploy-local.sh` instead (smoke → `uv sync` →
  `alembic upgrade heads` → restart).
- **Surgical single unit:** `git show origin/main:<unit> | sudo cp /dev/stdin
  /etc/systemd/...` then `sudo systemctl daemon-reload`. A unit copy does
  **not** update the daemons' imported `sibyl` — that still needs a real pull.

---

## 2. Security updates + maintenance reboot

`unattended-upgrades` is enabled, but security updates (incl. kernel and the
Xvfb/Xorg stack that **IB Gateway** runs under) sometimes sit unapplied and
need a manual pass + a reboot to load a new kernel. A reboot **takes trading
down** — schedule an after-hours / weekend window.

```bash
ssh gmk 'sudo apt-get update && apt-get -s upgrade | tail -3'   # preview
ssh gmk 'sudo apt-get upgrade -y'
ssh gmk 'cat /var/run/reboot-required 2>/dev/null && echo ">> reboot needed"'

# --- in the maintenance window ---
ssh gmk 'sudo systemctl reboot'

# --- after boot: verify kernel + IB Gateway came back under Xvfb :99 ---
ssh gmk 'uname -r'                                              # expect the new version
ssh gmk 'systemctl --user status ibgateway.service --no-pager | head -5'
ssh gmk 'cat /tmp/sibyl-ibkr-connectivity.json'                # expect "state":"green"
```

IB Gateway gotchas (full saga in Serena `handoff/_archive/…ibkr-gateway`):
bare-metal IB Gateway + IBC under `~/.config/systemd/user/ibgateway.service`,
headless via Xvfb :99, `gatewaystart.sh -inline`. **Paper password ≠ live
password; do not retry paper logins >3–4× (locks the live parent).**
If updates keep stalling, check `apt-daily-upgrade.timer` and
`/var/log/unattended-upgrades/`.

---

## 3. Service hygiene

- **Failed units:** `systemctl --failed` should be clean. Expected noise on a
  NucBox: `openipmi.service` (no BMC hardware) — mask it:
  `sudo systemctl mask openipmi.service`. `etckeeper.service` autocommit
  failures are benign (git identity/lock in `/etc`), not trading-path.
- **Crash loops masked by `Restart=always`:** a unit can show
  `SubState=running` while exiting non-zero every few minutes (the burst
  limiter never trips because failures are minutes apart). Check
  `NRestarts`:
  ```bash
  ssh gmk 'systemctl show <unit> -p NRestarts,Restart,Result'
  ```
  If a soak can't run cleanly, **stop + disable** it rather than let it flap:
  `sudo systemctl stop <unit> && sudo systemctl disable <unit>` (reversible).

---

## 4. DX / options sleeves depend on live Alpaca market data

The OCaml DX sleeves (`sibyl-dx-paper`, `sibyl-dx-paper-covered-call`) and any
options data path fetch quotes from `data.alpaca.markets/v2/stocks/.../quotes/
latest`. When that endpoint hard-fails (`Max retries (3) exceeded` for *all*
symbols → `signals_generated=0`), the covered-call OCaml monitor raises on a
`connection attempt timeout` and exits 1 → respawns → crash loop.

This is a **data/credential issue, not a code bug** — a restart won't fix it.
Diagnose:
```bash
ssh gmk 'journalctl -u sibyl-dx-paper -n 30 --no-pager | grep -i alpaca'
# check the data-API key/feed entitlement: Alpaca's free/paper data tier does
# NOT include SIP quotes — the request may need feed=iex, or the key/secret
# for data.alpaca.markets is wrong/expired (distinct from the trading key).
ssh gmk 'grep -i ALPACA ~/sibyl/.env | sed "s/=.*/=<redacted>/"'
```
Until data is restored, stop the flapping covered-call soak (§3); re-enable
once quotes return.

---

## 5. Health checks (is the system actually working?)

```bash
# deploy current?
ssh gmk 'cd ~/sibyl && git fetch -q origin && git rev-list --count HEAD..origin/main'  # want 0
# dashboard up? (port 8271, LAN/Tailscale-scoped by ufw)
ssh gmk 'curl -s -o /dev/null -w "%{http_code} %{time_total}s\n" http://localhost:8271/'
# any kill-switch halts?
ssh gmk '~/sibyl/.venv/bin/sibyl kill-switches list'        # want "no strategies halted"
# is festina producing gate-clearing runs (not dormant)?
ssh gmk '~/sibyl/.venv/bin/sibyl festina dormancy-check'
# claude CLI auth (the 401 gotcha degrades 8 flywheel scripts to ollama):
ssh gmk 'echo test | ~/.local/bin/claude --print "reply OK"'   # want "OK", not 401
# backups ran? (daily borg local + external incl pg_dump, monthly restore drill)
ssh gmk 'systemctl list-timers "sibyl-borg-*" --no-pager'
```

> **PATH gotcha:** non-login SSH shells lack `~/.local/bin`, so bare `claude`/
> `sibyl` may be `command not found`. Use the absolute paths above (the
> `sibyl` *alias* on gmk is `cd ~/sibyl && git status`, not the CLI).

---

## Standing knobs & references

- Stale-daemon refresh: `scripts/restart_stale_daemons.sh`
  (`--no-system`, `SIBYL_RESTART_SYSTEM_SCOPE=0` to scope it).
- Deploy gate: `scripts/deploy-local.sh`; unit-drift audit:
  `scripts/audit_unit_drift.py` (cross-scope, run after any unit change).
- Deployment incident rules: `.claude/rules/deployment.md`.
- Backups: `sibyl-borg-backup{,-external}.service` (daily),
  `sibyl-borg-restore-drill{,-external}.timer` (monthly).
- Connectivity probe: `sibyl-ibkr-connectivity.service` →
  `/tmp/sibyl-ibkr-connectivity.json`.
