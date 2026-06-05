---
paths:
  - "deploy/**"
  - "scripts/deploy-local.sh"
  - "scripts/restart_stale_daemons.sh"
  - "scripts/cleanup_models.py"
  - "scripts/audit_unit_drift.py"
  - "scripts/sync_user_units.sh"
---

# Deployment & systemd unit management

This surface is the densest cluster of production incidents in the project history.
Each rule below is a past gmk outage. Honor them when editing units or deploy scripts.

## Scope must match scope (the #317 class)

- A `.timer` can only trigger a `.service` **at the same systemd scope**. A
  system-scope timer cannot fire a user-scope service, and vice versa — #317
  silently broke a scheduler this way. When you move/rename a unit, move the
  timer **and** its service together, same scope.
- A unit installed at **both** user and system scope **double-fires**.
  `check_unit_drift.sh` is single-scope and misses this; run
  `scripts/audit_unit_drift.py` (catches cross-scope drift) after any unit change.

## Persistent daemons run stale code after `git pull`

- The long-running daemons (`sibyl-dispatch-listener`, `sibyl-dashboard`, every
  `sibyl-paper-*`, options/spot/ibkr) import the `sibyl` package **once at
  startup**. A bare `git pull` leaves them on old code until restarted.
  Restart via `scripts/restart_stale_daemons.sh` (soak-safe — soak is measured
  from durable PG state, not process uptime). `sibyl-dashboard` in particular
  never auto-reloads; `portal_routes.py`/`PAGES` edits need a manual
  `systemctl --user restart sibyl-dashboard.service`.

## IPC producers must survive reboot

- gmk's `/tmp` is tmpfs — a reboot wipes `/tmp/sibyl-dx/`. IPC producers need
  `systemctl enable` (not merely timer-enable) to re-fire at boot, or downstream
  consumers read stale/absent JSON.

## Glob blast radius & root env

- `cleanup_models` must glob **`models/` only, never `data/`** — an over-broad
  glob wiped `data/futures/*.parquet` and zeroed TSMOM (rebuild via
  `build_futures_continuous_parquet.py` + restart `sibyl-paper-futures`).
- System-scope services run as **root with no `$HOME`**. Guard with
  `: "${HOME:=/home/sibyl}"` before anything that reads `$HOME`.

## Config single-source-of-truth

- `pyproject.toml`'s `prod` extra is canonical. `deploy.conf` must be
  `EXTRAS=(--extra prod)` only — never enumerate packages. Run `uv lock` after
  any `prod` edit.

## Deploying to gmk

- Full path: `scripts/deploy-local.sh` (runs ON gmk: smoke → migrate → restart).
  `--full` cascade-restarts all `sibyl-*` user units (version-skew fix).
- Surgical single installed unit: `git show origin/main:<unit> | sudo cp /dev/stdin /etc/systemd/...`
  then `sudo systemctl daemon-reload`. User-scope units: `scripts/sync_user_units.sh`.
  Repo-read-in-place code still needs a real `git pull` — a single-unit copy
  does not update the daemons' imported `sibyl`.
