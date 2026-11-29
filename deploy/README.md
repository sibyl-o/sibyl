# Deploy

Production deployment infrastructure for Sibyl. 3 bootstrap strategies, 512 systemd unit files (237 system-scope under `deploy/systemd/` + 273 user-scope under `deploy/systemd-user/` — 510 `.service`/`.timer` plus 2 slice files, `sibyl-ci.slice` and `sibyl-research.slice`), including the previously gmk-only `ibgateway.service` checked in after the 2026-06-09 audit). User-scope is the active growth lane — newly added per-domain ingest timers, allocate timer (PR #84 follow-up), zombie-check timer (PM #13), paper-trader unit guards (PM #14), Festina stack, fill reconciler, freshness alerter, IBKR Gateway + connectivity probe, file-ownership drift sweep, `sibyl-options-sleeves.{service,timer}` (per-strategy options sleeve-NAV attribution, #1199/#1201), the Phase-4/5 strategy-sleeve family — templated `sibyl-strat@.service` (10 OCaml options arms), `sibyl-strat-returns.{service,timer}`, `sibyl-benchmark-putwrite.{service,timer}` (#1223/#1224/#1225), and the wave-3 pair `sibyl-fill-calibration.{service,timer}` (Fri 23:05 UTC, protocol §6) + `sibyl-dispatch-draft-sweep.{service,timer}` (daily 13:10 UTC) (#1239/#1241), plus the paper-only always-on `sibyl-crypto-rv-soak.service` (crypto RV-overlay Phase-C shadow-proof soak daemon, #1422) and its daily scorer `sibyl-crypto-rv-soak-score.{service,timer}` (STOP/GO threshold alerter — Telegram at milestone/verdict-flip decision points, #1443), plus the daily broker-oracle audit pair `sibyl-account-binding-audit.{service,timer}` (08:30 ET, `Persistent=true`, #1582), the repo-checked-in `sibyl-paper-mlb.service` (#1615), the weekly `sibyl-price-cache-seam-audit.{service,timer}` (Sun 02:00 UTC, split-vs-crash scale-seam signature, #1635), the daily `sibyl-playbook-resolver.{service,timer}` (16:15 UTC, pending → succeeded/failed ahead of Sunday's playbook synthesis, #1704), and the NFL player-prop observer pair (Phase 0, record-only, spec 2026-08-29): hourly `sibyl-nfl-props-capture.{service,timer}` (real bid/ask into `nfl_prop_ladder_snapshots`, exit 2 on an empty write) and weekly `sibyl-nfl-props-backfill.{service,timer}` (Tue 10:00 UTC, `--resume` required — without it a fully-caught-up re-run trips the same exit-2 detection every time), and the RSI verdict-shepherd stack (design doc `docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md`, M1): `sibyl-research.slice` (`CPUWeight=500` — RSI compute outranks CI, bootstrap B-6) now holds both `sibyl-verdict-collect.service` (joined via `Slice=` + a new `OnFailure=sibyl-alert@%N.service`, B-9 — the collector's own failure now pages, the one gap nothing downstream would otherwise notice) and the new `sibyl-verdict-shepherd.{service,timer}` pair (15-min cadence, `--allowlist a7,a8` — M1's live scope is effectively RSI-A7 only, A8 has no verdict-ledger row on gmk yet; `SuccessExitStatus=42` blessed detection — a PR staged, a confirmed page, or a parse-error row — deliberately distinct from a clean `0` per the A7 board-#2010 lesson; `TimeoutStartSec=1500`; `MemoryMax=768M`, sized from the first live tick's measured 345 MiB peak (#2068; n=1 floor, re-pin after a week)), and the daily `sibyl-nfl-realized-value.{service,timer}` pair (06:20 America/New_York, `--domain nfl --apply`) that makes `scripts/backfill_realized_value.py` recurring for the NFL book — the column had been filled once by hand on 2026-09-17 and then drifted (measured on gmk 2026-09-20: 208 of 244 settled non-backtest rows valued, and none of the 36 that settled afterwards). Idempotent, so the daily cadence is cheap: already-valued rows are skipped and the UPDATE is `IS NULL`-guarded, so a caught-up run writes nothing and exits 0. Exit 2 — our recorded `outcome` contradicts the ESPN box score — is a unit failure that pages via `OnFailure=sibyl-alert@%N.service`, and it clears on the next run rather than latching, because the disagreeing row's margin is written in the same pass that reports it. All user-scope units installed via `scripts/sync_user_units.sh` after `git pull`. PostgreSQL tuning + git-based deploy pipeline with atomic symlink swaps + rollback. `deploy.conf` references only `--extra prod` (single source of truth in `pyproject.toml`); validate with `scripts/check-deploy-extras.sh`.

## Actual deploy path (gmk) — START HERE

> Audit 2026-05-29 (DEP-1): the `/opt/sibyl` push-deploy pipeline diagrammed
> below is **NOT what runs in production**. Every one of the ~239 systemd
> units uses `WorkingDirectory=/home/sibyl/sibyl` + `ExecStart=/home/sibyl/
> sibyl/.venv/bin/...`; nothing reads `/opt/sibyl/current`. The legacy
> pipeline is kept (with its logic bugs fixed) but is dormant.

**To deploy the live host:**

```bash
ssh gmk
cd /home/sibyl/sibyl
git pull
scripts/sync_user_units.sh          # install/refresh user-scope units + daemon-reload
./scripts/deploy-local.sh           # smoke → alembic upgrade heads → restart crypto + dashboard
# or, when a shared library / schema change affects more than crypto:
./scripts/deploy-local.sh --full    # also cascade-restart all sibyl-* user units (avoid version skew)
```

`deploy-local.sh` now runs (in order): an **advisory CI-green check** on HEAD
(`SIBYL_DEPLOY_REQUIRE_CI=1` to make it blocking), smoke tests, `uv sync`,
**`alembic upgrade heads`** (skip with `SIBYL_DEPLOY_SKIP_MIGRATE=1`), then
the service restarts.

### Auto-restart on bare `git pull` (post-merge hook)

The footgun this closes: the ~28 **persistent** user daemons (`sibyl-dispatch-listener`,
`sibyl-dashboard`, every `sibyl-paper-*` trader, the options/spot/ibkr services, …) import
the `sibyl` package **once at startup**, so a bare `git pull` that skips `deploy-local.sh`
leaves them silently running **stale code** until restarted. (The retired oneshot dispatch
timer re-exec'd the venv each fire and never had this problem — the event-driven listener and
every other daemon do.)

Install once on the daemon host:

```bash
ssh gmk && cd /home/sibyl/sibyl && scripts/install_post_merge_hook.sh
```

After that, any `git pull` that changes daemon code runs
`scripts/restart_stale_daemons.sh` (detached, staggered) and restarts the stale daemons.
It is a **lightweight complement** to `deploy-local.sh`, not a replacement:

- **Defers to `deploy-local.sh` when the pull brings migrations** — it will NOT auto-restart
  onto a possibly-un-migrated schema; it prints a note to run `deploy-local.sh` (which
  migrates first). For pure code/config pulls it just restarts.
- **Soak-safe** — restarting a `sibyl-paper-*` trader does **not** reset ADR-004 soak
  progress: soak is wall-clock since the model's `registered_at` (registry) + the settlement
  count (Postgres), both durable across restarts (`src/sibyl/monitoring/paper_soak.py`);
  positions/PnL reload from PG. A restart costs only a brief trading gap (dx-paper ~12 min for
  its OCaml IPC re-handshake), reconciled cleanly on startup.
- Run it by hand anytime: `scripts/restart_stale_daemons.sh --all --dry-run` (preview),
  `--all` (restart all regardless of diff). Progress when hook-triggered: `/tmp/sibyl-redeploy.log`.

**To roll back the live host:** there are no release dirs on the live path —
roll back by git revision:

```bash
cd /home/sibyl/sibyl
git log --oneline -10                # find the last-good <sha>
git reset --hard <sha>               # (or: git revert <bad-sha> for a forward fix)
# If the bad deploy ran a migration, downgrade FIRST (see docs/runbooks/rollback.md):
#   (cd migrations && uv run --project .. alembic downgrade <rev>)
./scripts/deploy-local.sh --full
```

## Deployment Architecture (LEGACY — /opt push pipeline, dormant)

> Kept for reference; not the live path (see "Actual deploy path" above).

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
                                      uv sync + alembic + smoke tests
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
| `config.prod.toml` | Production live trading config (crypto, Kalshi + Polymarket; `[domains.nfl]` disabled) |
| `config.paper-crypto.toml` | Production paper trading config (crypto-only on mini PC) |
| **Unit EnvironmentFiles** | |
| `env/dispatch-pilot.env` | Dispatch-pilot knobs, read by BOTH dispatch driver units via an `EnvironmentFile=` line placed AFTER `/etc/sibyl/env` — `systemd.exec(5)`: *"Settings from these files override settings made with `Environment=`"*, so a unit `Environment=` line could not have flipped `SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL` (already set in `/etc/sibyl/env`). Ships PAUSED (`SIBYL_AUTODEV_PILOT_CLASSES=`); the operator edits it and restarts the listener to start the pilot. See `src/sibyl/dispatch/README.md` § Pilot mode. |
| **Database Tuning** | |
| `postgresql-sibyl.conf` | PG config: 16GB shared_buffers, NVMe-tuned, aggressive autovacuum |
| `sysctl-postgresql.conf` | Kernel sysctl: 8448 huge pages for 16GB shared_buffers |
| **System** | |
| `sudoers-sibyl` | Allow `sibyl` user to restart/status trader service without password |
| **Helper Scripts** | |
| `scripts/ingest-odds-smart.sh` | Game-day-aware odds ingestion (skip off-season, throttle non-game days) |

## Systemd Units

A curated, representative subset (64 units across 12 categories below) — **not exhaustive**: the fleet has grown to 512 unit files total (the breakdown is in the summary at the top of this file, which counts them one way; this line used to restate it with a different definition of "unit file" and the two drifted apart); newer additions (per-domain flywheel timers, options sleeves, the R-strategy suite, dispatch/reconcile daemons, etc.) are tracked in their owning subsystem's docs, not restated here.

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
| `sibyl-paper-futures.service` | simple | always-on | CME futures paper trader (TSMOM overlay, ADR-003 Phase 1). Shipped in PR #153. |
| `sibyl-paper-futures.timer` | timer | `Mon..Fri 14:30 UTC` | Re-kicks the futures trader at 09:30 ET cash-open if it's been stopped. |
| **Derivatives (OCaml)** | | | |
| `sibyl-dx-live.service` | notify | always-on | OCaml derivatives engine (live) |
| `sibyl-dx-paper.service` | notify | always-on | OCaml derivatives engine (paper) |
| `sibyl-dx-kernel.service` | simple | always-on | Shared quant-kernel daemon (ADR-007 A2): one warm engine serving JSON-RPC pricing/Greeks/NN over `unix:/tmp/sibyl-dx/kernel.sock`. Off the hot path until the fleet opts in — see "Shared quant-kernel activation" below. |
| **Copy Trading** | | | |
| `sibyl-copy-trader.service` | simple | always-on | Copy trader: monitor Polymarket wallets + execute (paper) |
| **Monitoring** | | | |
| `sibyl-monitor.service` | oneshot | timer-triggered | Paper trading monitor (collect→evaluate→execute) |
| `sibyl-monitor.timer` | timer | `*:0/30` | Every 30 minutes (autonomous parameter tuning) |
| `sibyl-unit-sweeper.service` | oneshot | timer-triggered | Unit-liveness sweeper: failed units + `sibyl-*` timer drift in BOTH scopes + user-manager reachability; delta-based webhook alerts (state `data/unit_sweeper_state.json`, status `data/unit_sweeper_status.json`) |
| `sibyl-unit-sweeper.timer` | timer | `*:0/15` | Every 15 min; system scope deliberately so the sweep survives user-manager death |
| `sibyl-alert@.service` | oneshot template | `OnFailure=`-triggered | Instant unit-failure pager: `systemctl status %i -n 15` → webhook (event "system", critical). Instance `%i` = the failing unit's `%N` (bare name, no type suffix). One template per scope (`deploy/systemd/` + `deploy/systemd-user/`, the user twin passes `--user`) because `OnFailure=` only references same-scope units. Fail-soft: always exits 0, per-unit cooldown `SIBYL_UNIT_ALERT_COOLDOWN_S` (default 1800s, mtime stamps in `/tmp/sibyl-alert-cooldown/`) — see "OnFailure instant-alert pattern" below |
| `sibyl-flip-write-watch.service` | oneshot | timer-triggered | User scope (#2427, `scripts/flip_write_watch.py`): pages `flip_write_failed` (critical) when a domain's streak of failed flip-into-shadow rounds reaches 2, and again on each NEW failure, never on a standing streak; decides from the incident store alone. Exits 42 when it pages (`SuccessExitStatus=0 42`); exit 1 (the watch itself broke, nothing sent) pages through `OnFailure=sibyl-alert@%N.service` |
| `sibyl-flip-write-watch.timer` | timer | `05:00 America/New_York` daily | After Monday's 02:30 tournament rounds; daily so a manual re-run of a round on another day is covered. `Persistent=true` |
| **Supervisor** | | | |
| `sibyl-supervisor-watch.service` | simple | always-on | Supervisor watcher (5-min scan, settlement replay) |
| `sibyl-supervisor-watch.timer` | timer | periodic | Supervisor watch schedule |
| `sibyl-supervisor-digest.service` | oneshot | timer-triggered | Daily Claude Haiku diagnosis |
| `sibyl-supervisor-digest.timer` | timer | daily | Daily digest trigger |
| **Training** | | | |
| `sibyl-train.service` | oneshot | timer-triggered | NFL model retraining |
| `sibyl-train.timer` | timer | `Tue 04:00` | Weekly Tuesday retrain trigger |
| **Agents & Proxies** | | | |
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
| `sibyl-v4-forward-capture.service` | oneshot | timer-triggered | User scope, RESEARCH only (#2445/#2472, `scripts/weather_v4_capture.py daily`): the v4-next Kalshi-free forward capture of IEM NWS CLI + full-day METARs + the AFOS CLI list for the 20 KXHIGH stations, joined to a read-only `venue_determination` read, under `data/v4_forward/capture/`. IEM only, ≥ 10 s between requests, no `Restart=`; any non-200 writes `STOPPED`, which blocks every later run until a human removes it. A tripwire on the two weather books' journals stops it (exit 5 when it is blind). `TimeoutStartSec=4800`, `MemoryMax=512M` |
| `sibyl-v4-forward-capture.timer` | timer | `13:17 America/New_York` daily | After day D's readiness instant (D+1 17:00Z) in both DST states; `Persistent=false`, so a missed day is recovered by the script's own 10-day catch-up, not by a boot-time fire |
| `sibyl-v4-metar-receipt.service` | simple | long-running | User scope, RESEARCH only (the dead-bracket precondition, `scripts/weather_v4_metar_receipt.py`): every 30 s ONE GET to aviationweather.gov's METAR API naming the 20 KXHIGH stations; each new METAR/SPECI is appended with OUR first-seen receipt time (monotonic-anchored), its valid time, the feed's own receiptTime and the lens's T-group / main / 6-hour readings to `data/v4_forward/metar_receipt/<UTC date>/receipts.jsonl`. The first poll after a start is marked `backfill`. Backoff 60-900 s (or a longer `Retry-After`) on 429/5xx/network errors. No Kalshi, no credentials, no `EnvironmentFile`. Per-station median/p90 lag: `scripts/weather_v4_metar_receipt_summary.py`. `Restart=always`, `MemoryMax=256M` |
| `sibyl-v4-weather-determinations.service` | oneshot | timer-triggered | User scope, research coverage (0c wx20, ruling B, `scripts/weather_v4_capture_determinations.py --lookback-days 7`): asks Kalshi's public market endpoint (archive after a live 404) for the determination of every leg of the 20 v4 KXHIGH series whose event day is in the last 7 days, before the station's local today, and not already FINAL in `weather_research_determination` (migration 076, #2676 PM ruling B: a schema clone of `venue_determination`, which this unit never reads or writes). Tickers from the v4 recorder's parquet; writes only via `fetch_determinations` + `DeterminationStore(table=weather_research_determination).record_many`. Single-flight: a non-blocking `flock` on `data/v4_forward/v4_weather_determinations.lock`, shared with hand runs (exit 5 when held). ≥ 0.15 s between GETs; refuses a plan over 2,500 (exit 2), stops at 2,500 GETs (exit 4), breaker after 5 transient failures in a row (exit 3). No `Restart=`, no `[Install]`. `TimeoutStartSec=7200`, `MemoryMax=512M` |
| `sibyl-v4-weather-determinations.timer` | timer | `18:30 America/New_York` daily | NOT enabled by its PR (enable by hand). After the last hour a first `finalized` capture was seen (07-16 ET over 14 days, the PM's 10-23 measurement); `Persistent=true` |
| `sibyl-hunt-forward-look.service` | oneshot | timer-triggered | User scope, the hunt's daily forward look (tau 2026-10-23, audit gap 10; `scripts/hunt/forward_look_daily.py --ledger gmk --ssh-host local`; `--ledger` is required, `dev` runs it against a Mac copy; `--data-ssh-host gmk` then reads the look's data, and the v4 extract, from gmk while the ledger stays on the copy). For every weather `forward_charge` with no `forward` verdict: its committed registration bundle (`data/hunt/forward/<fp>.json`, sha256 == the charge's `registration_bundle_sha256`) or UNRUNNABLE; a v4 charge's fresh `wx20_book_extract.py --local` extract in a private temp dir (deleted after); `run_spec.py --forward-look --dry-run` (outcome-blind), then the ONE real look only when `hunt_forward.ready_to_look` holds (settled clusters >= the charged n). gmk's own `sibyl-db-1` by `docker exec` (reads READ ONLY, the verdict through `hunt_ledger.GmkLedger`). One JSON line per charge; exit 1 on any UNRUNNABLE/ERROR (the failed-unit alert); `flock` on `data/hunt/forward_look_daily.lock` (exit 5 when held). `After=sibyl-v4-weather-determinations.service`, no `[Install]`. `TimeoutStartSec=7200`, `MemoryMax=2G` |
| `sibyl-hunt-forward-look.timer` | timer | `21:00 America/New_York` daily | NOT enabled by its PR (enable by hand after a hand dry run). 2.5 h after the 18:30 determinations capture (bounded at 2 h); `Persistent=true` |
| **Data-quality audits** (user scope) | | | |
| `sibyl-price-cache-seam-audit.service` | oneshot | timer-triggered | Equity price-cache **scale-seam** audit (`scripts/price_cache_seam_watch.py`). Exits 42 on a finding (`SuccessExitStatus=0 42`; was `0 1` until 2026-08-26, which also blessed Python's crash status) and fires `price_cache_seam` → Slack `#ops` + a deduped GitHub incident; artifact `data/price_cache_seam_audit.json`. Repair: `docs/runbooks/price_cache_seam_repair.md` |
| `sibyl-price-cache-seam-audit.timer` | timer | `Sun 02:00 UTC` | Weekly, deliberately **1 h before `sibyl-r-strategies.timer`** (Sun 03:00 UTC) — the panel run the auditor exists to gate. Ordering is pinned by `tests/unit/deploy/test_price_cache_seam_audit_unit.py` |
| `sibyl-weather-straddle.service` | oneshot | timer-triggered | Weather-round **straddle tripwire** (#2436, `scripts/weather_straddle_check.py`): pages when the round would score an event in two rounds (F1 then skips one). Its reads run in one READ ONLY transaction (no unit-wide `PGOPTIONS`, which would also refuse the page's incident record); exits 42 on a finding paged (`SuccessExitStatus=0 42`), 1 when it could not read, refused (inside the round's firing window, while the round runs, when this week's round has not fired, or with the timer's last trigger unknown outside the pre-round hours), found the recorded rounds unreadable, or a page was not delivered. No `[Install]`: timer-triggered only. |
| `sibyl-weather-straddle.timer` | timer | `Sun 20:00`, `Mon 01:30`, `Mon 04:00` America/New_York | Before the round (time to act; an hour before its earliest fire, 02:30) and after its latest fire (03:00 + slack, when the round has recorded its paired events), against `sibyl-tournament-round@.timer`; the orderings are pinned. Each run pages what it finds, so an unresolved event is paged again by design. Deploy: `scripts/sync_user_units.sh`, then `systemctl --user enable --now sibyl-weather-straddle.timer`. |
| `sibyl-venue-rules.service` | oneshot | timer-triggered | Weather v4 R4 **venue-rules reality contact** (ADR-031, #2453): `scripts/doctor_probe_alert.py --probe venue_rules` asks the venue for each daily-HIGH series' settlement station and source and pages (`doctor_probe` webhook) when one moved. Runs alone rather than inside the doctor digest, whose worst-of exit lets one probe's ERROR mask another's CRITICAL. Exit 0 clean / 42 found and paged (`SuccessExitStatus=0 42`) / 1 broken. `TimeoutStartSec=1500` |
| `sibyl-venue-rules.timer` | timer | `05:40 America/New_York` daily | `Persistent=true` |
| `sibyl-venue-rules-captured.service` | oneshot | timer-triggered | The captured half (R4 B9, #2397; migration 074): `doctor_probe_alert.py --probe venue_rules_captured --no-alert` reads back every clean capture's rules text against itself and the station table. Database only, no venue request. `--no-alert` is a baseline: a finding exits 42 into the journal without a page, until arming it (deleting `--no-alert`) after about 7 days of runs |
| `sibyl-venue-rules-captured.timer` | timer | `06:10 America/New_York` daily | `Persistent=true` |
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
| **Festina source producers** (enable ALL — see note below) | | | |
| `sibyl-festina-v7-bootstrap.timer` | timer | `Mon 22:00 CT` | Equities v7 scores → `data/festina/equities_v7.json` |
| `sibyl-festina-uw-scoring.timer` | timer | `daily 21:00` | UW insider/dark-pool/options-flow → `{insider,dark_pool,options_flow}.json` |
| `sibyl-festina-ocaml-scoring.timer` | timer | `daily 21:30 CT` | OCaml vol-term/vrp/stress-headroom → `{vol_term,vrp,stress_headroom}.json` (when `FESTINA_OCAML_MODE` set) |
| `sibyl-festina-accumulation.timer` | timer | `daily 02:30 UTC` | A/D institutional-flow → `accumulation.json` (#43.1) |
| `sibyl-festina-analyst.timer` | timer | `daily 02:45 UTC` | Analyst revision-momentum → `analyst.json` (#43.2) |
| `sibyl-festina-fundamentals.timer` | timer | `Sun 06:00 UTC` | FMP value/quality → `fundamentals.json` (#43.3) |

> **Festina source producers must be enabled on gmk.** `sibyl-festina-run.service` reads one `data/festina/<source>.json` artifact per source in `DEFAULT_WEIGHTS` (10 sources). `sync_system_units.sh` installs the unit files but **never enables timers** — and only prints an `enable --now` hint for units it installs *for the first time* (newly-installed timers, and daemonized services with their own `[Install]` section), so a producer copied in an earlier sync but never enabled stays silently off. A missing artifact isn't fatal (the composite's `missing_source_policy='redistribute'` silently rescales that source's weight across the others) — so a dead producer degrades signal **without any error**. After a sync, enable the full set:
>
> ```bash
> for u in v7-bootstrap uw-scoring ocaml-scoring accumulation analyst fundamentals; do
>   sudo systemctl enable --now "sibyl-festina-$u.timer"
> done
> systemctl list-timers 'sibyl-festina-*'   # verify all six are scheduled
> ```
>
> (accumulation/analyst/fundamentals were wired into `festina-run` in PR #726 — before that their 0.35 combined weight was redistributed away every run.)

### Every `OnCalendar=` names its zone (#2129, completed in #2117)

systemd evaluates a **bare** `OnCalendar=` in the **host's** zone. gmk is
`America/New_York`, so a unit documented as UTC fires four or five hours from
where its own comment says — and moves by an hour twice a year, in a system
whose settlement and session boundaries are the thing being scheduled around.

Measured 2026-09-05: of 189 units with `OnCalendar=`, **93 carried no zone
token**, and 32 of those named a zone in their own text that the schedule did
not. Exactly one unit did it correctly.

Re-measured 2026-09-16 (#2117): **42 of 189 still carried none** — the same 42
that carried none at the moment #2129 merged, whose commit message said "189 of
189". Not a regression: they were never covered, because the missing-zone
finding sat behind a `--strict` flag that nothing passed, and because the script
was wired into neither `just pre-push` nor CI while the line below claimed it
was. All 42 are fixed and both holes are closed.

**No shape exception.** `daily` is `*-*-* 00:00:00`, a civil-day boundary;
`hourly` and `*:0/N` are cadences. All of them were excused for containing no
`H:MM`, and 17 of the 42 were invisible for exactly that reason.

Rules for authoring a timer:

* A market/session rule takes the **IANA zone**, never a UTC approximation —
  `09:30 ET ≈ 14:30 UTC` is true for part of the year only.
* A venue-anchored instant takes `UTC` (e.g. `funding-harvest`: Bybit settles
  funding at 00:00/08:00/16:00 UTC, so the venue's clock is the anchor).
* A **cadence** (`hourly`, `*:0/15`, `*-*-* *:07:00`) takes `UTC`, and not as a
  formality. Measured on gmk with `systemd-analyze calendar` across 2026-11-01:
  a host-local `*:0/1` jumps 05:59 UTC → 07:00 UTC at fall-back, skipping the
  repeated local hour — sixty real minutes in which the kill-switch monitor does
  not run. The `UTC` form covers that hour; at spring-forward the two are
  identical (both 01:59 EST → 03:00 EDT). One-way improvement, not a trade.
* A cycle whose **period does not divide 24h evenly** (`00/2:15:00`) is
  phase-sensitive: `UTC` and `America/New_York` agree under EDT (−4, even) and
  disagree by an hour under EST (−5). Pick the zone the job means; do not read
  agreement in September as agreement.
* Re-zoning an existing unit converts the **INSTANT**, never the wall-clock
  digits. Keeping "09:45" and swapping `America/Chicago` → `America/New_York`
  moves the job an hour, silently.
* A zone claim in the paired **`.service`** counts as this unit's prose and is
  checked. Three units documented UTC there, and only there, and fired ET.
* **`Timezone=` is not a systemd directive.** Verified on gmk, systemd 257:
  `systemd-analyze verify` prints ``Unknown key 'Timezone' in section [Timer],
  ignoring`` — systemd drops it and the schedule runs host-local. The gate used
  to accept one as satisfying the zone requirement for the whole file; it is now
  a finding. No shipped unit uses it.
* The named zone must **exist in the tz database**. `America/New_Yrok` is worse
  than no zone at all: systemd cannot parse the spec, so the timer never fires,
  and a presence-only check calls it correct.
* Cannot resolve one yet? Use an **expiring** waiver, not prose:
  `# TZ-DEFERRED(2026-10-15): upstream feed timing unmeasured`. It suppresses
  the finding until that date and then stops, so a hold cannot be forgotten.

Enforced by `scripts/check_timer_timezones.py`, in `just pre-push` **and** in
the `lint` job of `.github/workflows/test.yml`. The ratchet is
`scripts/timer_zone_baseline.txt` — one content fingerprint per line (rule + the
path RELATIVE to the scanned root + the spec text), empty by construction because
all 42 were fixed rather than recorded.

A scan that covers **no** units exits 1 (BROKEN), not 0. Panel review found that
walking only the top level — every unit lives in `deploy/systemd*/` — left the
whole test suite green while the gate printed "all 210 timer files ... every
OnCalendar names a zone" over zero files, because the count was computed by a
second, independent walk. One walk now feeds both.

**Two traps recorded here because both cost real time:**

1. **A unit can be accidentally correct.** `sibyl-futures-continuous` was
   "corrected" from a bare `22:00` to its documented `22:00 UTC` — but its
   comment also promised yfinance "~6 hours to ingest the day's settle", and
   CME pit close is ~21:00 UTC. Only the accidental host-local reading (22:00 ET
   = 02:00 UTC) satisfies that. The fix was reverted. When a comment contradicts
   itself, the **functional invariant** outranks the literal time.
2. **A stale `Description=` is a live lie.** PR #305 moved `Timezone=` inline for
   31 units and updated the comments but not the Descriptions, so `put-write`
   said "Monday 10:00 ET" while firing 11:00 ET for months.

### OnFailure instant-alert pattern

The 2026-07 liveness audit found **zero `OnFailure=` directives fleet-wide** — systemd itself could never page anyone. Two complementary layers now exist:

- **Broad, 15-min latency**: `sibyl-unit-sweeper.{service,timer}` (PR #1372) sweeps `systemctl --failed` in BOTH scopes — every unit is covered by default, no per-unit wiring. It pages (critical) only when the failing set GROWS or a page was never delivered; a standing set re-alerts in Slack at warning every `SIBYL_UNIT_SWEEPER_REALERT_S`. The incident is recorded separately, at the FINDING severity, on every 15-min sweep (Slack sends go out with the webhook stack's incident hook disabled), so a failing unit keeps one open critical incident for the 9am digest whatever the reminder interval: the 72 h incident TTL cannot close it while it fails (2026-11-28).
- **Instant, curated**: add `OnFailure=sibyl-alert@%N.service` to a unit's `[Unit]` section and systemd fires `scripts/unit_failure_alert.py` the moment the unit fails. `%N` (unit name minus type suffix) keeps the instance clean — `sibyl-alert@sibyl-borg-backup`, no double `.service`; `systemctl status` appends `.service` to the bare name when the script queries it. All wired units are timer-fired oneshots, so the script carries a per-unit cooldown (`SIBYL_UNIT_ALERT_COOLDOWN_S`, default 1800s) — a persistently failing unit pages once per cooldown window, not at its timer cadence.

**When to wire a unit**: critical + otherwise pagerless — i.e. its failure has consequences within minutes AND no watchdog/alerter already pages for it, AND exit non-zero means genuine failure (a script that exits non-zero as its normal "alert raised" path would page on every legitimate alert). Do NOT wire the whole fleet; the sweeper covers the rest at 15-min latency. Currently wired (12; `rg -l '^OnFailure=sibyl-alert@' deploy/` lists them): `sibyl-borg-backup`, `sibyl-unit-sweeper` (who watches the watchman), `sibyl-data-freshness-alert`, `sibyl-service-watchdog` (system scope); `sibyl-paper-watchdog`, `sibyl-equities-revalidate`, `sibyl-nfl-props-capture`, `sibyl-nfl-props-backfill`, `sibyl-nfl-realized-value`, `sibyl-verdict-collect`, `sibyl-verdict-shepherd`, `sibyl-flip-write-watch` (user scope). NOT wired: `sibyl-process-watchdog` — it exits 1 as its normal "alert raised" breadcrumb (`SuccessExitStatus=2`), so OnFailure would page on every legitimate flap alert; its genuine crashes fall to the sweeper. Wired units audited 2026-07-16: exit non-zero = genuine failure only (paper_daemon_watchdog.py returns 0 always; data_freshness_alert.sh and borg_backup.sh exit 0 on all alert/no-op paths under `set -euo pipefail`; service_watchdog.py's typer entrypoint has no deliberate non-zero exit; unit_liveness_sweeper.py exits 1 only when systemd itself is unqueryable — which deserves the page).

**Scope rule**: `OnFailure=` can only reference units in the SAME systemd scope — that is why the template exists twice (`deploy/systemd/sibyl-alert@.service` and `deploy/systemd-user/sibyl-alert@.service`; the user twin passes `--user` so the script queries the right manager). The alert helper is fail-soft (always exits 0) so it can never crash-loop into `--failed` noise itself.

### Boot race: units that need Postgres

At user scope `After=network-online.target` orders nothing, and a user unit cannot order itself after the system `docker.service`, so at boot a PG-dependent user unit can run before the `sibyl-db-1` container accepts connections (2026-11-28: host up 09:40:31, user units failing with `127.0.0.1:5432 ... Connection refused` from 09:40:44, container started 09:40:53). Such a unit carries `ExecStartPre=/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/wait_for_pg.py` (the app's own DSN, bounded at 180 s, exit 1 on timeout), after any cwd zombie guard. A non-oneshot unit with it needs `TimeoutStartSec=` above 180 s (the manager default is 90 s); a oneshot's start timeout is off unless set. `tests/unit/deploy/test_wait_for_pg_units.py` lists the units.

### Percent signs in unit files

systemd expands `%X` specifiers in almost every directive, shell snippets included, before the shell runs: `date +%u` became `date +sibyl` (`%u` is the user name) and skipped `sibyl-ibgateway-pre-restart` every day until 2026-11-28. Write a literal percent as `%%`. Resource-control values (`CPUQuota=50%`, `MemoryMax=`) are not expanded and keep a single `%`. `tests/unit/deploy/test_unit_percent_specifiers.py` enforces it with an allowlist of the specifiers used on purpose (`%h %i %I %n %N %t`).

### Drop-ins (`<unit>.d/*.conf`)

A unit is amended without forking it by a tracked drop-in directory beside it: `deploy/systemd-user/<unit>.d/<name>.conf` (user scope) or `deploy/systemd/<unit>.d/<name>.conf` (system scope). `scripts/sync_user_units.sh` installs user-scope drop-ins into `~/.config/systemd/user/<unit>.d/` and daemon-reloads when anything changed. System-scope drop-ins need `sudo cp` + `daemon-reload`, like their units. The directory name may be a single INSTANCE of a template: `sibyl-tournament-round@weather.service.d/rsi-weather-family.conf` (RSI PR-5, #2344) changes ONLY the weather instance's `ExecStart` (an empty `ExecStart=` then the full command), adding the two family-registration flags (the registration flag and an absolute `--models-root`; read them in the drop-in itself). The other six domains keep the template's line, and `tests/unit/research/test_weather_family.py` pins the rest of the command byte-identical to the template's, and pins that no OTHER file under `deploy/` carries the registration flag, so docs here must not quote it literally. A drop-in is only live after sync + reload. Verify with `systemctl --user show -p ExecStart sibyl-tournament-round@weather.service`, not `systemctl cat`. Current tracked drop-ins: `openclaw-gateway`, `sibyl-dx-kernel`, `sibyl-dx-paper`, `sibyl-options-proxy`, `sibyl-strat@` (template-wide) and `sibyl-tournament-round@weather` (user); `sibyl-dx-live` and `sibyl-dx-paper-covered-call` (system).

### Trader Service Hardening

Both trader services include:
- `WatchdogSec=60` -- LiveTrader sends sd_notify heartbeats
- `MemoryMax=2G` -- OOM protection
- `ProtectSystem=strict` + `ProtectHome=yes` + `NoNewPrivileges=yes`
- `ReadWritePaths` limited to `/opt/sibyl/shared/{logs,models,state}`
- Restart on failure with backoff (`RestartSec=10`)

### Batch-job CPU priority (`Nice=`) — a ceiling is not a priority

Batch/oneshot units are niced (23 at `Nice=10`, 4 at `Nice=15`, 4 at `Nice=5`,
and **1 at `Nice=0`**, from `grep -h '^Nice=' deploy/systemd*/*` on 2026-11-28). The
one exception is the gotcha: `sibyl-retrain-nfl.service` sits at `Nice=0` (#1852's
precedent). It was set first on `sibyl-retrain-mlb.service` (`Nice=0`,
`TimeoutStartSec=14400`), which was retired on 2026-11-28.

On 2026-08-16 that retrain hit its 2h `TimeoutStartSec` having consumed only
1h46m CPU across the 2h wall — 88% of ONE core — because 12 RSI null shards were
running at the SAME `Nice=10`. At equal priority, one job against twelve on
twelve cores gets roughly one core's worth, and XGBoost (no `n_jobs` set, so it
wants every core) never reached its parallel fits. Raising the ceiling alone
would not have helped: the job was starved, not slow.

The rule this encodes: **when a release-gating job shares a box with a research
suite, fix the priority, not the timeout.** The MLB retrain accrues the ADR-026
M4 candidates and is release-gating; the null suite is not, and is
work-conserving — it gives back exactly what the retrain uses. `TimeoutStartSec`
still moved 7200 → 14400, but as a seatbelt (a job that dies at its ceiling
produces nothing at all), not as the fix.

### Shared quant-kernel activation (ADR-007 A2)

`sibyl-dx-kernel.service` runs ONE warm OCaml engine and serves pricing /
Greeks / NN-forward over a Unix-domain socket (thread per connection). Python
reaches it through `sibyl.ocaml.kernel.DxKernel`, which connects to the socket
in `$SIBYL_DX_KERNEL_SOCK` and **falls back to spawning a private `serve`
subprocess** if the daemon is down — so deploying the daemon is safe and inert
until the fleet opts in, and an operator can roll back by just stopping it.

The daemon ships **off the hot path**: it listens, but nothing connects until
`SIBYL_DX_KERNEL_SOCK` is present in a consumer's environment. Two-step rollout:

```bash
# 1. Install + start the daemon (it listens on /tmp/sibyl-dx/kernel.sock).
ssh gmk
cd /home/sibyl/sibyl && git pull
# Build OCaml if needed — the deploy hook does NOT (the unit's ExecStartPre
# `test -x main.exe` fails fast + StartLimit backs off if you skip this).
deploy/scripts/build_ocaml_dx.sh        # or: cd ocaml && dune build bin/main.exe
scripts/sync_user_units.sh
systemctl --user enable --now sibyl-dx-kernel.service
systemctl --user status sibyl-dx-kernel.service          # "listening on unix:..." in the journal
# Smoke it without touching any consumer:
SIBYL_DX_KERNEL_SOCK=/tmp/sibyl-dx/kernel.sock \
  uv run python -c "from sibyl.ocaml.kernel import DxKernel; print(DxKernel().ping())"

# 2. Opt the fleet in (deliberate cutover). Add ONE line to the shared env, then
#    restart the consumers so they read it. Any service that does NOT read
#    /etc/sibyl/env keeps spawning its own private daemon — no regression.
echo 'SIBYL_DX_KERNEL_SOCK=/tmp/sibyl-dx/kernel.sock' | sudo tee -a /etc/sibyl/env
systemctl --user restart sibyl-paper-crypto-dx.service   # … and other DxKernel consumers
```

Rollback: `sudo sed -i '/^SIBYL_DX_KERNEL_SOCK=/d' /etc/sibyl/env` + restart the
consumers (they revert to spawn-per-client), then `systemctl --user disable
--now sibyl-dx-kernel.service`. Note `/tmp` is tmpfs on gmk (wiped on reboot);
the unit's `ExecStartPre=mkdir -p /tmp/sibyl-dx` recreates the dir, and the
daemon unlinks any stale socket before binding.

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

## GitHub Actions runner pool

The 16-core gmk box runs **8 self-hosted GH Actions runners** (`gmk-nucbox`, `gmk-nucbox-2..8`) so PR CI runs in parallel. With one runner, a 7-job PR queues sequentially (~13 min wall time); with 8, every job lands on its own runner (~3 min). Cost: $0 GH-hosted minutes consumed (all `runs-on: self-hosted`).

| Runner | Working dir | Service unit |
|---|---|---|
| `gmk-nucbox`   | `/home/sibyl/gh-runner/`   | `deploy/systemd-user/gh-runner.service`   |
| `gmk-nucbox-2` | `/home/sibyl/gh-runner-2/` | `deploy/systemd-user/gh-runner-2.service` |
| `gmk-nucbox-3` | `/home/sibyl/gh-runner-3/` | `deploy/systemd-user/gh-runner-3.service` |
| `gmk-nucbox-4` | `/home/sibyl/gh-runner-4/` | `deploy/systemd-user/gh-runner-4.service` |
| `gmk-nucbox-5` | `/home/sibyl/gh-runner-5/` | `deploy/systemd-user/gh-runner-5.service` |
| `gmk-nucbox-6` | `/home/sibyl/gh-runner-6/` | `deploy/systemd-user/gh-runner-6.service` |
| `gmk-nucbox-7` | `/home/sibyl/gh-runner-7/` | `deploy/systemd-user/gh-runner-7.service` |
| `gmk-nucbox-8` | `/home/sibyl/gh-runner-8/` | `deploy/systemd-user/gh-runner-8.service` |

### Initial setup / re-spin after reimage

After installing the original runner per [GH docs](https://docs.github.com/en/actions/hosting-your-own-runners/about-self-hosted-runners) at `/home/sibyl/gh-runner/`, generate a registration token from any box with `gh` CLI auth and run the bootstrap script:

```bash
# Local box (one-time, generates a 1-hour-TTL token):
gh api -X POST repos/sibyl-o/sibyl/actions/runners/registration-token --jq .token

# On gmk:
export RUNNER_TOKEN='AABBCCDD...'   # paste output above
bash scripts/setup_gh_runner_pool.sh        # default: 8 runners total
```

The script is idempotent — skips runners whose directory already exists. Service units sync via `scripts/sync_user_units.sh` on every `git pull`.

### CI cache notes

`.github/workflows/ci.yml` and `test.yml` scope `actions/cache@v4` keys per-runner via `runner.name`. **Do not undo this** — without it, runner N restoring runner 1's `.venv` cache breaks `uv run pytest` because `.venv/bin/pytest` shebangs reference runner 1's `_work` path. Same pattern for opam (`cache-prefix: v3-${{ runner.name }}`) and dune `_build`. See PR #74.

### Runner prerequisites

The `integration:` job in `ci.yml` uses `services: postgres:` (a sibling docker container managed by the runner). The `sibyl` user must be in the `docker` group on each runner host, OR the runner service must launch with supplementary group 115 (`docker`) in its execution environment.

Verify on a fresh runner enrollment:

```bash
# Effective groups on the runner process (not just `id sibyl`):
sudo cat /proc/$(systemctl --user show gh-runner.service -p MainPID --value)/status | grep Groups
# 115 must be in the list. If missing:
sudo usermod -aG docker sibyl
for n in '' -2 -3 -4 -5 -6 -7 -8; do systemctl --user restart "gh-runner${n}.service"; done
```

Smoke test from the runner's working dir:

```bash
sudo -u sibyl bash -c "cd /home/sibyl/gh-runner/_work && docker run --rm hello-world"
```

---

## Self-hosted services (GMK NucBox)

Three supporting services run on the GMK NucBox (Debian 13) alongside the trader, TimescaleDB (port 5432), dashboard (port 8271), and the GitHub Actions runner. All bind to `127.0.0.1` only — external access is provided by Cloudflare Tunnel or Tailscale and is configured out-of-band.

| Service | Compose file | Port (loopback) | Data dir | Purpose |
|---------|--------------|-----------------|----------|---------|
| Docker registry (T2.3) | `deploy/docker-compose.registry.yml` | 5000 | `/home/sibyl/data/registry` | Private container image storage |
| Forgejo (T2.4) | `deploy/docker-compose.forgejo.yml` | 3000 (web), 2222 (ssh) | `/home/sibyl/data/forgejo` | Git mirror of github.com/sibyl-o/sibyl |
| Uptime Kuma (T3.3) | `deploy/docker-compose.uptime-kuma.yml` | 3001 | `/home/sibyl/data/uptime-kuma` | External uptime monitoring |

### Start / stop

```bash
# Start (detached)
docker compose -f deploy/docker-compose.registry.yml    up -d
docker compose -f deploy/docker-compose.forgejo.yml     up -d
docker compose -f deploy/docker-compose.uptime-kuma.yml up -d

# Logs / status
docker compose -f deploy/docker-compose.registry.yml ps
docker compose -f deploy/docker-compose.registry.yml logs -f

# Stop (preserves volumes)
docker compose -f deploy/docker-compose.registry.yml    down
docker compose -f deploy/docker-compose.forgejo.yml     down
docker compose -f deploy/docker-compose.uptime-kuma.yml down
```

Data dirs must exist on the host with ownership matching `FORGEJO_USER_UID`/`FORGEJO_USER_GID` (default 1000) before the first `up -d`:

```bash
sudo install -d -o sibyl -g sibyl /home/sibyl/data/registry
sudo install -d -o sibyl -g sibyl /home/sibyl/data/forgejo
sudo install -d -o sibyl -g sibyl /home/sibyl/data/uptime-kuma
sudo install -d -o sibyl -g sibyl /home/sibyl/data/forgejo-mirror
```

### Docker registry (T2.3)

Push/pull against `127.0.0.1:5000` (only loopback is allowed):

```bash
docker tag sibyl-trader:latest 127.0.0.1:5000/sibyl-trader:latest
docker push 127.0.0.1:5000/sibyl-trader:latest
curl -s http://127.0.0.1:5000/v2/_catalog | jq
```

Delete-by-digest is enabled via `REGISTRY_STORAGE_DELETE_ENABLED=true`; run `registry garbage-collect` inside the container to reclaim blob storage.

### Forgejo (T2.4) — one-time bootstrap

The mirror sync script assumes an empty `sibyl-o/sibyl` repo exists on Forgejo. On a fresh volume:

1. `docker compose -f deploy/docker-compose.forgejo.yml up -d`
2. Browse to `http://127.0.0.1:3000` (via Tailscale / tunnel) and complete the installer. Keep defaults for the internal SQLite database — the data lives in `/home/sibyl/data/forgejo`.
3. Create the admin user on the last step of the installer. Record the credentials in the operator password manager — do not commit them.
4. Log in. Under **Settings → Applications**, generate a personal access token with `repo:write` scope. Write it to `/etc/sibyl/forgejo.env` on the host:
   ```
   FORGEJO_TOKEN=<token>
   # Optional overrides:
   # FORGEJO_USER=raold
   # FORGEJO_REPO=sibyl
   # FORGEJO_URL=http://localhost:3000
   ```
   Restrict the file: `sudo chown sibyl:sibyl /etc/sibyl/forgejo.env && sudo chmod 0600 /etc/sibyl/forgejo.env`.
5. Create a new repository named `sibyl` under the `raold` user/org. Leave every auto-init checkbox **off** — the mirror push will populate it.
6. Install the systemd units and wire the env file in via a drop-in:
   ```bash
   sudo cp deploy/systemd/sibyl-forgejo-sync.service /etc/systemd/system/
   sudo cp deploy/systemd/sibyl-forgejo-sync.timer   /etc/systemd/system/
   sudo systemctl edit sibyl-forgejo-sync.service
   # In the editor:
   # [Service]
   # EnvironmentFile=/etc/sibyl/forgejo.env
   sudo systemctl daemon-reload
   sudo systemctl enable --now sibyl-forgejo-sync.timer
   ```
7. Verify the first run: `sudo systemctl start sibyl-forgejo-sync.service && journalctl -u sibyl-forgejo-sync -n 40`. Subsequent runs fire every 15 minutes (`OnCalendar=*:0/15`, `Persistent=true`).

The sync script (`scripts/forgejo_mirror_sync.sh`) is idempotent: first run does `git clone --mirror` from GitHub into `/home/sibyl/data/forgejo-mirror/sibyl.git`, later runs do `git remote update --prune` followed by `git push --mirror` to Forgejo.

### Uptime Kuma (T3.3)

1. `docker compose -f deploy/docker-compose.uptime-kuma.yml up -d`
2. Browse to `http://127.0.0.1:3001`, create the admin user.
3. Seed the monitors from `deploy/uptime-kuma/monitors.json`. The file follows the [`kuma-backup`](https://github.com/louislam/uptime-kuma/wiki) export schema and covers:
   - `sibyl-dashboard` (`https://sibyl.oldham.io/health`)
   - `sibyl-strategies` (`https://sibyl.oldham.io/api/strategies`)
   - `bybit`, `kraken`, `alpaca`, `polymarket`, `public`, `github` public status endpoints
   Each monitor is HTTP, 60s interval, 2 retries, 20s timeout. Some upstreams return 401/403/404 for unauthenticated root requests; the JSON already whitelists those codes so the probe measures reachability rather than auth.
4. Configure notifications (Slack / Discord / webhook) in the UI after import — notification channels are intentionally not committed.

### Security notes

- Every port is bound to `127.0.0.1` in the compose files. Do not change this; external exposure must go through Cloudflare Tunnel or Tailscale where auth/ACLs are enforced.
- Secrets (`FORGEJO_TOKEN`, Uptime Kuma admin password, notification webhooks) are **never** committed. They live only in `/etc/sibyl/*.env` (mode 0600) or inside the Kuma SQLite database.
- `FORGEJO_USER_UID`/`FORGEJO_USER_GID` default to 1000. If the `sibyl` host user uses a different UID, export them (or put them in a `.env` next to the compose file — not committed) before `docker compose up`.

## Observability (Prometheus + Grafana, T2.1)

Historical visualization for the ops dashboard. Prometheus scrapes `/metrics`
on the running dashboard (127.0.0.1:8271) every 30s; Grafana reads from
Prometheus and renders the provisioned **Sibyl Overview** dashboard
(per-strategy P&L, kill switches, LLM budget, heartbeat ages, open positions).

### Files

- `deploy/docker-compose.observability.yml` — Prometheus + Grafana services.
- `deploy/observability/prometheus.yml` — scrape config.
- `deploy/observability/grafana/provisioning/` — datasource + dashboard providers.
- `deploy/observability/grafana/dashboards/sibyl-overview.json` — starter panels.
- `/metrics` endpoint on the dashboard (exempt from bearer auth — scraped
  over localhost only).

### Bootstrap

1. Export the Grafana admin password **before** the first `up` — the compose
   file refuses to start without it:
   ```bash
   export GF_SECURITY_ADMIN_PASSWORD='use-a-real-password-not-this-one'
   # optional: export GF_SECURITY_ADMIN_USER=admin
   ```
   Do **not** write the password into the compose file or into any file in the
   repo. Keep it in your local shell env (or `/etc/sibyl/grafana.env` with mode
   0600 on the host).

2. Start the stack:
   ```bash
   docker compose -f deploy/docker-compose.observability.yml up -d
   ```

3. Restart the dashboard so Prometheus has a fresh `/metrics` endpoint to
   scrape (if it was running from before this change):
   ```bash
   systemctl --user restart sibyl-dashboard
   ```

4. Verify:
   - Prometheus UI: http://127.0.0.1:9090 (check **Status → Targets** — the
     `sibyl_dashboard` target should be UP).
   - Grafana UI: http://127.0.0.1:3000 (log in as `admin` / your env password,
     open the **Sibyl → Sibyl Overview** dashboard).
   - Raw metrics: `curl http://127.0.0.1:8271/metrics | head` (no auth).

### Retention

Prometheus retains 30 days of samples on a named Docker volume
(`sibyl-prometheus-data`). Grafana state (users, ad-hoc dashboards, alerts)
lives on `sibyl-grafana-data`. Both survive container recreation; removing
the volumes wipes history.

### TODO

- `node_exporter` scrape job is scaffolded but commented in
  `deploy/observability/prometheus.yml` — ship `node_exporter` on the host
  (NucBox + dev box) bound to `127.0.0.1:9100`, then uncomment.


## Deep hedger weights (T1.3)

The deep hedger trains a CVaR-minimizing MLP policy on simulated Heston paths
(Bühler et al. 2019) and exports weights that `ocaml/lib/deep_hedger/` can load
at runtime. Training runs on GMK (Radeon 780M, ROCm 6.4) — do NOT run it on the
Mac development machine.

Three-step operator workflow:

1. **Train** on GMK. Produces a PyTorch `state_dict`:
   ```bash
   uv run python scripts/train_deep_hedger.py train \
       --underlying SPX --epochs 500 --batch 4096 \
       --output models/deep_hedger/v1/weights.pt
   ```

2. **Evaluate** NN-path CVaR vs analytical BS-delta CVaR on fresh paths.
   Writes `models/deep_hedger/v1/eval.json`:
   ```bash
   uv run python scripts/train_deep_hedger.py evaluate \
       --weights models/deep_hedger/v1/weights.pt \
       --n-paths 10000
   ```

3. **Export** to the OCaml binary format (`SBDH` magic + v1 layer headers +
   row-major float32 weights/biases — see the module docstring at the top of
   `scripts/train_deep_hedger.py` and `ocaml/lib/deep_hedger/weights_loader.mli`
   for the exact format):
   ```bash
   uv run python scripts/train_deep_hedger.py export-ocaml \
       --weights models/deep_hedger/v1/weights.pt \
       --output ocaml/data/deep_hedger_weights.bin
   ```

4. **Validate** the OCaml loader can read the binary:
   ```bash
   cd ocaml && eval $(opam env) && dune test --only-test test_weights_loader
   ```

Expected training time on GMK's Radeon 780M: ~45-90 minutes for 500 epochs at
batch 4096. The `.pt` and `.bin` artifacts are intentionally not committed to
the repo — regenerate per release.

The integration harness
`tests/integration/test_deep_hedger_nn_vs_analytical.py` is skipped unless the
env var `SIBYL_DEEP_HEDGER_WEIGHTS` points at an exported `.bin`; when present
it asserts NN-path CVaR_95 is at least 5% better than analytical delta hedging
(the Bühler 2019 canonical result).

## Prefect orchestrator (T3.2)

Scaffolding for a Prefect 2.x-style workflow orchestrator running **alongside** — not instead of — the existing 18 systemd timers. Three low-risk flows are wired up as a proof-of-concept before any critical-path job migrates.

### Bring up the server

```bash
# Start the Prefect server (SQLite-backed, 127.0.0.1:4200):
docker compose -f deploy/docker-compose.prefect.yml up -d

# Install the Python extra (one-time):
uv sync --extra orchestration

# Register the three deployments with cron schedules matching systemd:
export PREFECT_API_URL="http://127.0.0.1:4200/api"
uv run python scripts/prefect_deploy.py

# Prefect UI:
open http://127.0.0.1:4200
```

### Initial deployments

| Flow | Tags | Cron (UTC) | Matches systemd |
|------|------|------------|-----------------|
| `research-scout/hourly` | research, hourly | `0 * * * *` | hourly scout sweep |
| `backtest-sweep/nightly` | backtest, nightly | `0 2 * * *` | `sibyl-backtest-sweep.timer` |
| `supervisor-digest/daily` | supervisor, daily | `0 6 * * *` | `sibyl-supervisor-digest.timer` |

### Migration plan

1. **Keep systemd timers enabled.** Prefect runs the same jobs in parallel for two weeks.
2. **Compare logs** between `journalctl -u sibyl-backtest-sweep` and `prefect flow-run ls` side-by-side. Watch for divergence in exit codes, wall-clock, and output artefacts.
3. **Disable the systemd timer only after** two clean weeks of matching results: `sudo systemctl disable --now sibyl-<job>.timer`. Never disable without at least one parallel run showing identical output.
4. **Rollback path**: if Prefect misbehaves, `prefect deployment delete <name>` and re-enable the systemd timer — no code changes required.

### Storage

- **Default**: SQLite at `/home/sibyl/data/prefect/prefect.db` (mounted from the container). Survives restarts. Fine for < ~50 concurrent flow runs.
- **Future Postgres**: when we outgrow SQLite, uncomment the `PREFECT_API_DATABASE_CONNECTION_URL` line in `docker-compose.prefect.yml` and point it at the existing `sibyl-db-1` container (create a dedicated `prefect` database). No flow-code changes needed.

### Caveats

- **Keep systemd for critical-path jobs** (Festina run/execute/backfill, put-write, funding-harvest, DX paper, copy-trader). Prefect adds a Python scheduler process plus a SQLite file — neither has the uptime track record of systemd on this box.
- **No worker pool yet**: the current scaffolding assumes flows run in whatever process executes them (dev-box or CI). When we're ready to move workload off the dev machine, add a `prefect worker start -p default` unit and register the flows against that pool.
- **No agent/notification wiring**: Prefect's notification system is unconfigured — alerts still flow through the existing `WebhookNotifier` / Uptime Kuma stack. Revisit once we have > 1 week of clean Prefect runs.
- **Port 4200 is bound to 127.0.0.1** per the repo-wide rule. Expose via Cloudflare Tunnel or Tailscale if remote access is needed; never open the port directly.
- **Prefect version**: the `orchestration` extra pins `prefect>=2.20` (the 2.x API surface). The compose file uses `prefecthq/prefect:3-latest` because 3.x is fully backwards-compatible with 2.x flow decorators (`@flow`, `@task`) and `PREFECT_API_URL`. Pin down to `prefecthq/prefect:2-latest` if you want strict 2.x runtime parity.

## Backup & DR (borgbackup, item 5)

Daily encrypted backup of working data (`data/`, `models/`, `configs/`, `~/.config/sibyl`, `~/.claude`) plus a fresh `pg_dump -Fc` of the `sibyl` database from the `sibyl-db-1` Docker container. Retention: **7 daily + 4 weekly + 6 monthly**. Soft cap at **50 GB** (warns above `BACKUP_SIZE_WARN_GB`, default 45).

### One-time setup (GMK, Debian 13)

```bash
# 1. Install borg.
sudo apt-get install -y borgbackup

# 2. Initialise the repo with an encryption key stored IN the repo
#    (sealed by a passphrase). The `borg init` command will prompt you
#    for a passphrase twice.
sudo -u sibyl mkdir -p /home/sibyl/backups
sudo -u sibyl borg init --encryption=repokey /home/sibyl/backups/borg-repo

# 3. Write the env file the script reads. Mode 0600, NEVER commit it.
sudo install -o root -g root -m 0600 /dev/null /etc/sibyl/borg.env
sudo tee /etc/sibyl/borg.env >/dev/null <<'EOF'
BORG_REPO=/home/sibyl/backups/borg-repo
BORG_PASSPHRASE=<paste-the-passphrase-from-step-2>
BACKUP_SIZE_WARN_GB=45
EOF

# 4. Dry-run sanity check — lists source paths and estimated sizes,
#    does NOT call borg or pg_dump.
bash scripts/borg_backup.sh --dry-run

# 5. Install + enable the daily timer (03:30 local, +/- 5m jitter).
sudo cp deploy/systemd/sibyl-borg-backup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sibyl-borg-backup.timer
systemctl list-timers sibyl-borg-backup.timer
```

### Daily verification

```bash
journalctl -u sibyl-borg-backup.service --since "24 hours ago"
tail -n 5 /var/log/sibyl-borg-backup.jsonl
```

### Restore

See `docs/runbooks/restore_from_borg.md` for per-data-class extracts
(just-models, just-data, just-configs, just-pg-dump), the `pg_restore`
command against `sibyl-db-1`, and the full disaster-recovery flow
("GMK disk failed").

### WARNING — passphrase is not recoverable

If `/etc/sibyl/borg.env` is lost AND the passphrase is lost, **every
existing archive in the repo is permanently unreadable**. Borg's
`repokey` encryption does not have a backdoor. Store the passphrase
somewhere durable:

- A password manager (1Password, Bitwarden, KeePass).
- A printed copy in a fireproof safe.
- **Not** in the Sibyl repo. **Not** in any `.env.example`.

### Offsite mirror (future)

The repo currently lives on the GMK's local ext4 disk, which is a
single point of failure (fire/theft/SSD death). The runbook's "Offsite
Migration" section documents how to add an `ssh://backup@offsite/...`
repo and sibling timer once a target host is available.

## RL execution training (T1.3 weights-format convention reused)

Scaffolding for training the numpy-PPO `RLExecutionAgent` on the LOB corpus
captured by `sibyl.ingestion.lob_capture` (T1.4). Trained weights are
exported in the same SBDH binary format introduced by T1.3 deep hedger
so the OCaml DX loader can consume them without changes.

### Corpus prerequisite

Training is **gated** on `>= 30` distinct UTC days of book parquets in
`data/lob/**/*_book.parquet`. Enable the LOB capture service (T1.4) and
let it run for ~5 weeks before enabling this timer. The CLI command will
exit with a readiness error until the corpus catches up. `--force`
bypasses the gate for smoke testing only; **never** promote weights
trained on an incomplete corpus to OCaml DX.

### CLI workflow

```bash
# Smoke test (local, small corpus):
sibyl rl-train train --corpus-dir data/lob --symbols BTC,ETH --epochs 1 --force \
  --output models/rl_execution/v1/weights.bin

# Production train (requires full corpus):
sibyl rl-train train --corpus-dir data/lob --symbols BTC,ETH --epochs 50 \
  --output models/rl_execution/v1/weights.bin

# Evaluate against TWAP baseline on last 7 days:
sibyl rl-train eval --weights models/rl_execution/v1/weights.bin \
  --corpus-dir data/lob --holdout-days 7
```

The eval command writes `models/rl_execution/v1/eval.json` alongside the
weights — check it before promoting (or rolling back, see below).

### Systemd

| Unit | Cadence | Default state |
|------|---------|---------------|
| `sibyl-rl-train.service` | oneshot, run by timer | enabled via timer |
| `sibyl-rl-train.timer` | `OnCalendar=Sun 04:00 UTC` | **DISABLED by default** |

The timer must **not** be enabled until the corpus is ready. After
verifying `>= 30` days of `data/lob/**/*_book.parquet`, enable with:

```bash
systemctl --user enable --now sibyl-rl-train.timer
```

### Rollback

Weights artefacts are versioned under `models/rl_execution/v<N>/`. To
roll back after a bad training run:

1. Keep the previous version directory (`models/rl_execution/v<N-1>/`) intact.
2. Re-point the OCaml DX loader config at the older version.
3. Confirm by re-running `sibyl rl-train eval --weights <older>.bin` and
   inspecting `eval.json` for baseline performance.

Each successful training run should bump the version dir rather than
overwriting — the trainer's `--output` flag makes this explicit.
