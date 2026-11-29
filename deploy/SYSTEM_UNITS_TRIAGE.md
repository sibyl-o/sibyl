# System-scope unit triage (2026-05-20)

After running `sudo bash scripts/sync_system_units.sh` to copy unit files
to `/etc/systemd/system/`, the operator must explicitly enable each
timer/service. The 2026-05-20 audit found **51 unit files in repo but
not on gmk** — most should run, some shouldn't, a few need config first.

This file is the authoritative triage. Update it (not memory) when a
unit's status changes.

---

## Batch 1 — Enable now (production substrate, no config needed)

These are load-bearing units with all their env/auth already in
`/etc/sibyl/env`. Enable in this order; each batch independent.

```bash
# Reconciliation + health monitoring (low-risk, foundational)
sudo systemctl enable --now sibyl-daily-reconciler.timer
sudo systemctl enable --now sibyl-fill-reconciler.timer
sudo systemctl enable --now sibyl-heartbeat-watcher.timer
sudo systemctl enable --now sibyl-ipc-staleness.timer
sudo systemctl enable --now sibyl-data-freshness-alert.timer
sudo systemctl enable --now sibyl-service-failure-digest.timer
sudo systemctl enable --now sibyl-service-watchdog.timer
sudo systemctl enable --now sibyl-supervisor-digest.timer
sudo systemctl enable --now sibyl-dashboard-audit-hourly.timer
```

```bash
# Festina pipeline (UW unit excluded — needs API key, see Batch 3)
sudo systemctl enable --now sibyl-festina-run.timer
sudo systemctl enable --now sibyl-festina-v7-bootstrap.timer
sudo systemctl enable --now sibyl-festina-execute.timer
sudo systemctl enable --now sibyl-festina-nightly.timer
sudo systemctl enable --now sibyl-festina-ic-alert.timer
```

```bash
# Autonomous-loop substrate (the flywheel)
sudo systemctl enable --now sibyl-alpha-decay-watcher.timer       # PR #184 publisher had no scheduler
sudo systemctl enable --now sibyl-walkforward-snapshot.timer
sudo systemctl enable --now sibyl-hypothesis-to-tournament.timer
sudo systemctl enable --now sibyl-multidomain-correlation.timer
# The six per-domain sibyl-tournament-{crypto,economics,mlb,nfl,nhl,weather}.timer
# lines that were here are LEGACY (see "Skip" below): the weekly rounds are the
# user-scope sibyl-tournament-round@<domain>.timer units.
```

```bash
# Domain ingest (data freshness)
sudo systemctl enable --now sibyl-ingest-crypto-daily.timer
sudo systemctl enable --now sibyl-ingest-crypto-mev.timer
sudo systemctl enable --now sibyl-ingest-equities.timer
sudo systemctl enable --now sibyl-ingest-news.timer
sudo systemctl enable --now sibyl-ingest-nhl.timer
sudo systemctl enable --now sibyl-ingest-nhl-edge.timer
sudo systemctl enable --now sibyl-ingest-odds.timer
sudo systemctl enable --now sibyl-mlb-ingest.timer
sudo systemctl enable --now sibyl-altdata-equities.timer
```

```bash
# Pretrain + retrain cadence (autonomous learning)
sudo systemctl enable --now sibyl-pretrain-crypto.timer
sudo systemctl enable --now sibyl-pretrain-economics.timer
sudo systemctl enable --now sibyl-pretrain-equities.timer
sudo systemctl enable --now sibyl-pretrain-mlb.timer
sudo systemctl enable --now sibyl-pretrain-nfl.timer
sudo systemctl enable --now sibyl-pretrain-nhl.timer
sudo systemctl enable --now sibyl-pretrain-weather.timer
sudo systemctl enable --now sibyl-retrain-dl-experts.timer
sudo systemctl enable --now sibyl-retrain-equities.timer
# sibyl-retrain-{mlb,nhl}: RETIRED 2026-11-28, see the Skip table.
sudo systemctl enable --now sibyl-train.timer
# sibyl-backtest-sweep.timer: safe to enable unconfigured — the sweep is opt-in.
# With SIBYL_SWEEP_CONFIG unset in /etc/sibyl/env the nightly run is a clean no-op
# (exit 0, --skip-if-unset), NOT a failure. Set SIBYL_SWEEP_CONFIG (and optionally
# SIBYL_SWEEP_OUTPUT_DIR) to point at a configs/sweeps/*.yaml to actually run sweeps.
sudo systemctl enable --now sibyl-backtest-sweep.timer
```

```bash
# Equities operations (paper + rebalance)
sudo systemctl enable --now sibyl-equities-paper.service        # daemon, no timer
sudo systemctl enable --now sibyl-equities-v8c-paper.service    # daemon, no timer
sudo systemctl enable --now sibyl-equities-rebalance.timer
sudo systemctl enable --now sibyl-equities-snapshot.timer
# sudo systemctl enable --now sibyl-funding-harvest.timer  [DORMANT — do not enable: Bybit US geo-blocked + creds never provisioned; sibyl-basis-harvest.timer (Batch 3) is the successor. Unit files kept; removal is a separate operator decision.]
sudo systemctl enable --now sibyl-put-write.timer
```

```bash
# Misc paper traders + ops surfaces
sudo systemctl enable --now sibyl-paper-crypto-v7.service
sudo systemctl enable --now sibyl-paper-crypto-v9.service
sudo systemctl enable --now sibyl-paper-econ-mm.service
sudo systemctl enable --now sibyl-paper-mlb.service
sudo systemctl enable --now sibyl-paper-vrp.service
sudo systemctl enable --now sibyl-paper-weather-fx.service
sudo systemctl enable --now sibyl-operator-brief.timer
```

```bash
# Daemons (no timer, run continuously)
sudo systemctl enable --now sibyl-options-chain.service
sudo systemctl enable --now sibyl-options-data.service
sudo systemctl enable --now sibyl-spot-prices-service.service  # already running per /tmp/spot_prices.json mtimes
sudo systemctl enable --now sibyl-ibkr-connectivity.service
# sibyl-edge-scanner.service: do NOT enable standalone — it is consumer-coupled
# (PartOf= + the consumer's Wants=) and starts on-demand with
# sibyl-dx-deribit-paper.service. Enabling it standalone burned ~3.3 cores for
# ~10 days re-pricing the full Kalshi universe with no live consumer (2026-06-11).
```

---

## Batch 2 — Operator review before enabling (situational)

These run but may consume resources or interfere with concurrent work
on gmk. Enable only after confirming the context fits.

| Unit | Why situational |
|---|---|
| `sibyl-dx-paper.service` | OCaml DX engine paper trader. Conflict-check vs current options pipeline. (`sibyl-dx-live.service` is **not** here — it's ADR-002-deprecated; see "Skip" below.) **`sibyl-dx-paper.service` is user-scope** (`deploy/systemd-user/`); a system-scope unit must NOT reference it via **any** directive — neither a strong dep (`Wants=`/`Requires=`) nor an *ordering* dep (`Before=`/`After=`). A cross-manager reference never resolves yet still leaves a `LoadState=not-found` phantom the service-failure digest tickets: strong deps caused this in OPS #1736, and the three leftover `Before=sibyl-dx-paper.service` ordering lines recurred it in OPS #1755 — ordering is **not** the inert no-op #1736 assumed (systemd loads every named unit, ordering included). DX/options flow over file IPC (`/tmp/sibyl-dx`), so no cross-scope unit ordering is needed; `tests/unit/deploy/test_no_cross_scope_phantom_deps.py` enforces this for both directive classes. |
| `sibyl-dx-paper-{iron-condor,covered-call,vol-arb,earnings-straddle}.service` (+ `sibyl-earnings-calendar.{service,timer}` producer for the straddle) | OCaml DX per-strategy paper books, all on the one Alpaca paper account (added after this triage, PR #762). Enable the ones you want soaking with `sudo systemctl enable --now <unit>` — **use `--now`**: a plain `systemctl enable` (no `--now`) leaves the unit `enabled` but `inactive (dead)`, and the digest then tickets it as a down daemon you opted into but never started (OPS #1735). They need `sibyl-options-chain` + `sibyl-options-data` up. **Leaving one disabled is fine** — the service-failure digest only tickets *enabled* units, so a synced-but-unenabled book no longer files a spurious OPS_TICKET (#1448). |
| `sibyl-lob-capture-{alpaca,kraken}.service` | LOB capture writes ~GB/day per exchange. Disk first. (`sibyl-lob-capture-bybit.service` was RETIRED — see the Skip table.) |
| `sibyl-paper-kraken.service` | Needs KRAKEN_API_KEY (not in /etc/sibyl/env on gmk). |
| `sibyl-copy-trader.service` | Polymarket copy-trader; needs POLYMARKET_* creds. |
| `sibyl-funding-harvest.timer` | **DORMANT — do not enable.** Bybit US geo-blocked + creds never provisioned; `sibyl-basis-harvest.timer` (Batch 3) is the successor. Unit files + planner kept (clean self-skip); removal is a separate operator decision. |
| `sibyl-promtail.service` | Loki log shipping; needs Loki backend configured. |
| `sibyl-forgejo-sync.timer` | gitops mirror; needs Forgejo server + env setup. |
| `sibyl-duckdb.service` | DuckDB analytics server; opt-in for ad-hoc queries. |
| `sibyl-gh-metrics.timer`, `sibyl-gh-runner-log-rotate.timer` | CI infra; opt-in. |
| `sibyl-options-proxy.service` | Options data proxy; check if redundant with `sibyl-options-chain`. |

---

## Batch 3 — Needs config before enabling

The unit file installs fine but the service is gated on environment
variables that aren't set on gmk yet.

```bash
# sibyl-festina-uw-scoring needs:
#   - UW_API_KEY=...           (Unusual Whales API token)
#   - FESTINA_UW_MODE=--live   (or --stub for dev)
# Without these, the unit exits 0 immediately (fail-closed per ADR-002).
# Operator action: add to /etc/sibyl/env, then:
sudo systemctl enable --now sibyl-festina-uw-scoring.timer
```

```bash
# sibyl-basis-harvest.timer — hourly CME cash-and-carry basis harvest (PAPER sleeve)
# Needs:
#   - IBKR paper gateway running (ibgateway.service + IBC, headless via Xvfb :99)
#   - Kraken LOB capture running (sibyl-lob-capture-kraken.service in Batch 2)
#   - BRR feed accessible (CME Bitcoin Reference Rate, fetched via HTTP)
#   - DTB3 FRED series accessible (3-month T-bill, FRED API)
# The command exits 0 on any missing input (fail-closed); the timer never
# loops red — starvation surfaces via model_performance_series
# basis_harvest_paper_book:sim skip counters on the measurement scoreboard.
# Operator action: ensure IBKR paper gateway + kraken LOB capture are active, then:
sudo systemctl enable --now sibyl-basis-harvest.timer
```

```bash
# sibyl-coinbase-funding.timer — hourly Coinbase CFTC perp-style funding recorder
# Measurement-only — no execution path exists; public keyless endpoint.
# Keeps BIP-*-CDE (nano BTC perp) and EIP-*-CDE (nano ETH perp) products from:
#   GET https://api.coinbase.com/api/v3/brokerage/market/products?product_type=FUTURE
# Appends to data/coinbase_funding/YYYY-MM-DD.jsonl (append-only, no interpolation).
# The script exits 0 on any fetch/parse failure — the timer never loops red.
# No env vars required (public endpoint, no auth).
# Operator action: enable the timer; no other dependencies needed:
sudo systemctl enable --now sibyl-coinbase-funding.timer
```

---

## Skip — not for gmk production

Decommissioned, dev-only, or duplicate.

| Unit | Reason |
|---|---|
| `sibyl-lob-capture-bybit.service` | **RETIRED** (unit file git-removed 2026-07-04). Bybit is US geo-blocked; the Bybit funding/basis track it fed was superseded by `sibyl-basis-harvest.timer` (CME cash-and-carry, PAPER sleeve). The live LOB successor is `sibyl-lob-capture-kraken.service` (Batch 2), which exists and runs. Do not re-add. |
| `sibyl-spot-prices.service` (user scope) | **RETIRED** (unit file git-removed 2026-08-14, #1801), but never disabled on gmk: on 2026-11-28T10:51-05:00 `~/.config/systemd/user/sibyl-spot-prices.service` still read `active`/`running` and `enabled`, beside the canonical system-scope `sibyl-spot-prices-service.service` (Batch 1, also running). Both run `scripts/spot_prices_service.py` at the 300 s default into the same `/tmp/sibyl-dx/spot_prices.json`, so the fleet polls Alpaca's data API twice. The system unit is the canonical one: it is the tracked unit and carries `Before=sibyl-dx-festina-writer.service`. Operator: `systemctl --user disable --now sibyl-spot-prices.service && rm ~/.config/systemd/user/sibyl-spot-prices.service && systemctl --user daemon-reload`. `scripts/sync_user_units.sh` installs units but never removes one, so a retired user unit has to be removed by hand. Do not re-add. |
| `sibyl-retrain-mlb.{service,timer}`, `sibyl-retrain-nhl.{service,timer}` (system scope), `sibyl-{mlb,nhl}-on-completion.{service,timer}` (user scope) | **RETIRED** (unit files git-removed 2026-11-28, operator decision: stop the blind model generation; the MLB and NHL paper books were retired with them, `scripts/paper_daemon_watchdog.py` `RETIRED_UNITS`). They ran `retrain_sports_weekly.sh mlb/nhl` and the hourly `retrain_{mlb,nhl}_on_completion.sh`. `sibyl train mlb/nhl` now also refuses out of season (`sibyl.autopilot.season_gate`). `sibyl-retrain-nfl` is NOT retired. Do not re-add. |
| `sibyl-codeserver.service` | Interactive dev IDE (code-server). Operator runs manually if needed. |
| `sibyl-tmux.service` | Interactive tmux for ad-hoc ops. Operator-attached only. |
| `sibyl-architect.service` | Legacy supervisor daemon, superseded by per-component digests. |
| `sibyl-trader.service`, `sibyl-trader-debian.service` | Monolithic trader. Replaced by per-domain paper-* services. ADR-002-deprecated: no `[Install]` block, so `UnitFileState=static` — cannot be `systemctl enable`d. |
| `sibyl-dx-live.service` | OCaml DX engine **live** trader (Deribit/Kalshi/Polymarket). ADR-002-deprecated — prediction markets are not a sanctioned production destination. No `[Install]` block (`static`), so it cannot be enabled; it stays `inactive (dead)` by design. The service-failure digest skips `static` inactive units, so this no longer files a spurious OPS_TICKET (#1734, same class as the #1448 fix for synced-but-unenabled units). |
| `sibyl-openclaw-poller.service` | Installed user-scope as `openclaw-poller`. The system-scope copy is obsolete. |
| `sibyl-ingest-bulk.service` | One-shot bulk-ingest helper, operator-triggered. |
| `sibyl-pretrain-{crypto,...}.service` paired-with-timer entries above | Service files only run via their timer; no need to enable directly. |
| `sibyl-tournament-{crypto,economics,mlb,nfl,nhl,weather}.{service,timer}` (system scope) | **LEGACY, and not in the repo.** #667 (`6ba3fe186`, 2026-06-03) replaced these daily ticket-mode runners (`tournament_round.py --domain <d> --max-tickets 10`) with the weekly user-scope `sibyl-tournament-round@<domain>.timer` (`--all-active`; all seven enabled on gmk, 2026-09-27T14:29Z) and removed their files. gmk kept its `/etc/systemd/system` copies. **`sibyl-tournament-weather.{service,timer}` was DISABLED by the operator on 2026-09-27.** Weather has never had a TOURNAMENT_RUN ticket, yet its 05:20 UTC run (e.g. 2026-09-27 01:21 EDT) recorded the family matrix, pruned, measured R2 and ran the promote step against the v3 state the weekly round scores. `scripts/tournament_round.py` now REFUSES weather ticket mode outright (rc 2, before anything is read or written): re-enabled, this unit fails visibly instead. The other five fired on 2026-09-27 between 01:01 and 01:26 EDT (crypto and economics, read: 0 tickets processed, and the promote step still evaluated 10 entries and 1). The operator stopped and disabled all five at 2026-09-27T12:39:15-04:00 (`systemctl disable --now`, gmk journal); on 2026-09-30T02:07:33Z all six legacy timers read inactive and disabled. |
| `sibyl-kill-switch.timer` | Investigate — sounds load-bearing but a service running an old kill_switch reset path may collide with `KillSwitchReset` cron in `sibyl/ops/kill_switch_daily_reset.py`. Verify before enabling. |

---

## A `static` `.service` is idle by design — don't open an OPS_TICKET for it

`systemctl --failed` and the service-failure digest scan `.service` units. A
`.service` with **no `[Install]` block** reports `UnitFileState=static`: it
*cannot* be `systemctl enable`d and runs only when fired by a sibling `.timer`,
pulled in as a dependency, or started by hand. Between those events it sits
`inactive (dead)` with an empty journal — its **intended idle state**, not a
failure. Three populations are `static` + `inactive` on purpose:

1. **Timer-driven oneshots** — the dominant class (~19 units). The `.timer`
   carries the `[Install]` (that's what Batch 1 enables); the `.service` is left
   `static`. Examples: `sibyl-festina-run.service` (weekly, fired by
   `sibyl-festina-run.timer`), `sibyl-festina-backfill.service`,
   `sibyl-equities-rebalance.service` (monthly), plus most of the
   `sibyl-ingest-*` / `sibyl-pretrain-*` / `sibyl-train` families.
2. **Operator-triggered (manual) oneshots** — `static` oneshots with **no
   sibling `.timer`**, run only by hand (`systemctl start`) or pulled in as a
   dependency. `sibyl-ingest-bulk.service` (NFL bulk R ingest, `Conflicts=` the
   scheduled ingest units) is the lone example: it lives under the
   `sibyl-ingest-*` prefix but, unlike its siblings, is deliberately timer-less.
   `inactive` is correct and there is **no timer to check** (OPS #1740).
3. **ADR-002-deprecated daemons** left deliberately `[Install]`-less —
   `sibyl-dx-live`, `sibyl-trader[-debian]` (see the Skip table above).

The digest's `is_failure` skips `static` + `inactive` (PR #908), so on current
code these never file a ticket. **An OPS_TICKET for one of these units —
payload `{sub_state: dead, active_state: inactive, unit_file_state: static}` —
means gmk is running pre-#908 digest code.** OPS #1734 / #1737 / #1738 / #1739 /
#1740 / #1756 were all this same class — and #1756 re-ticketed
`sibyl-equities-rebalance.service`, the very #1737 unit, which is the tell that
the deploy below still has not reached gmk. Remediation is **operational, not a
code change**:

- Deploy the merged digest fix to gmk — the operative step is a plain `git pull`
  on gmk so the venv `sibyl` source is past PR #908/#913 (those fixes changed
  `src/sibyl/research/service_failure_digest.py`, **not** the
  `sibyl-service-failure-digest.{service,timer}` files, so syncing the unit files
  does nothing for the staleness). The digest is itself a `Type=oneshot`, so it
  re-imports `sibyl` fresh on its **next** timer fire — no daemon restart needed
  *for the digest*. (`git pull` first; `scripts/deploy-local.sh` then does the
  `uv sync` + migrate + persistent-daemon restarts, but does not itself `git
  pull`.) The "restart the daemons that imported the stale `sibyl` package"
  caveat in `.claude/rules/deployment.md` is for the long-running daemons the
  digest *reports on* — dashboard, paper-*, listener — not the digest oneshot
  itself.
- Then close the ticket; the unit is healthy. To confirm a timer-oneshot is
  actually firing on schedule, check its **timer**, not the service:
  `systemctl is-enabled sibyl-festina-run.timer && systemctl list-timers sibyl-festina-run.timer`.
  (The digest scans `.service` units only — a dead *timer* is a scheduling fault
  it does not catch.) A **manual oneshot** (population 2, e.g.
  `sibyl-ingest-bulk`) has no timer — `inactive` is its normal resting state and
  nothing needs enabling; `systemctl is-enabled sibyl-ingest-bulk.timer` would
  just error, so don't chase it.

`tests/unit/deploy/test_static_timer_oneshots.py` locks the premise that the
timer-driven `.service` units (population 1) stay `static` with an enable-able
sibling `.timer`, so a future edit can't silently turn one back into a perpetual
false-positive. The manual oneshot (population 2, `sibyl-ingest-bulk`) is
deliberately *not* in that list — it has no timer — and its digest-hint
behaviour is guarded by `test_ticket_1740_shape_static_manual_oneshot` in
`tests/unit/research/test_service_failure_digest.py`.

---

## A `not-found` unit that *exists in the repo* is a cross-scope phantom

An OPS_TICKET whose payload is `{load_state: not-found, unit_file_state: "",
active_state: inactive}` for a unit that **does** exist in `deploy/` is almost
never a genuinely missing file — it's a **cross-scope phantom**. systemd's
system manager and each per-user manager are separate namespaces; when a
`deploy/systemd/` (system-scope) unit names a `deploy/systemd-user/` (user-scope)
unit — or vice versa — in *any* dependency directive, systemd materializes a
`LoadState=not-found` placeholder in the *referencing* manager that the digest
then tickets. This holds for **strong** deps (`Wants=`/`Requires=`/… — OPS #1736,
`sibyl-dx-paper.service`) **and** ordering deps (`After=`/`Before=` — OPS #1741,
`sibyl-ingest-mlb.service`, which the system-scope `sibyl-retrain-mlb.service`
ordered `After=` cross-scope; the user-scope unit never existed at system scope,
so the ordering directive was the only possible source). A **recurrence** of a
not-found ticket for a unit already fixed at HEAD (OPS #1760 re-fired #1741's
`sibyl-ingest-mlb.service` after #918 landed) is the *stale-deploy* case below,
not a new defect — confirm with `git grep <unit> deploy/systemd*` (only a comment
should remain) and `scripts/check_systemd_scope_crossing.py` (no crossing), then
just sync the live manager.

- **Triage:** the cause_hint now names this cross-scope phantom directly and
  warns against reinstalling at the wrong scope (OPS #1760 — it no longer
  bare-advises "reinstall the unit file", which this section used to tell you to
  ignore). Do **not** install the unit at the other scope. Find the **referrer**
  (the unit in the *other* scope that names it) and remove or co-scope the
  cross-scope reference. `python3 scripts/check_systemd_scope_crossing.py` lists
  every such crossing. (Correct shape: order against a *same-scope* sibling — e.g.
  `sibyl-retrain-nhl.service` → system-scope `sibyl-ingest-nhl.service` — or rely
  on the daily ingest timer's wall-clock cadence, as `sibyl-retrain-mlb.service`
  now does.)
- **Remediation after the repo fix lands:** operational — `sync_system_units.sh`
  (or `scripts/sync_user_units.sh` for the user scope) + `sudo systemctl
  daemon-reload` drops the phantom from the live manager.
- `tests/unit/deploy/test_no_cross_scope_phantom_deps.py` enforces no strong
  crossing and pins the known ordering ones.

---

## A boot-triggered oneshot is idle between boots — don't open an OPS_TICKET for it

The `static` section above covers oneshots whose `[Install]` lives on a sibling
`.timer`. A **distinct** class is the *enabled* boot-triggered oneshot: `Type=oneshot`
with its **own** `[Install] WantedBy=` a boot target (`multi-user.target` /
`default.target`) and **no timer**. The operator enables the *service* itself, and
it fires **once per boot**, then exits to `inactive (dead)` — its normal terminal
state. Examples: `sibyl-network-postboot.service` (the post-boot LAN/Tailscale/sshd
reachability probe, gmk-only via `ConditionPathExists=/etc/sibyl`), `sibyl-kill-switch`,
`sibyl-gh-metrics`, `sibyl-gh-runner-log-rotate`, `sibyl-mlflow`.

Because these are `enabled` (not `static`), the static skip does **not** catch them.
The hazard is the oneshot age grace: a oneshot that last ran more than 24h ago used
to be flagged as a stale-timer failure — but a boot-oneshot's last run is the last
*boot*, so **any box with >24h uptime perpetually re-tickets it** (OPS_TICKET #1742:
`sibyl-network-postboot`, `inactive/dead`, empty journal because the boot logs
rotated out). The same trap hits weekly/monthly *timer* oneshots if their `.service`
is itself `enabled`.

The digest's `is_failure` now decides an inactive oneshot by its last run's
**`Result`**, not its age (PR for OPS #1742): `Result=success` (the clean-exit or
never-run case) is intended idle, so it isn't ticketed; a real failure still surfaces
as `ActiveState=failed`. (For `sibyl-network-postboot` specifically, `SuccessExitStatus=0 42`
means even a probe FAIL exits `Result=success` — the `data/network_postboot.json`
record + `post_boot_sanity.sh` raise the alarm, not a unit failure, by design.)

**An OPS_TICKET for one of these — payload `{is_oneshot: true, active_state: inactive,
sub_state: dead, unit_file_state: enabled, journal_tail: []}` — means gmk is running
a pre-#1742 digest** (OPS #1761 re-ticketed `sibyl-network-postboot` this way: its
`cause_hint` was the pre-#909 "verify it's enabled" generic text, and the payload
lacked the `result` / `exec_main_status` keys PR #920 added — both tells of stale
code). Remediation is **operational, not a code change**: a plain `git pull` on gmk so
its venv `sibyl` is past the OPS #1742 fix, which changed
`src/sibyl/research/service_failure_digest.py` (Python), **not** the
`sibyl-service-failure-digest.{service,timer}` files — so syncing the unit files does
nothing for the staleness. The digest is itself a `Type=oneshot` (daily timer), so it
re-imports `sibyl` fresh on its **next** fire — no daemon restart needed *for the
digest* (the "Persistent daemons run stale code after `git pull`" rule in
`.claude/rules/deployment.md` is for the long-running daemons the digest *reports on*
— dashboard, paper-*, listener — not the digest oneshot itself). Then close the ticket
— the unit ran fine at boot.

## A `failed` `static` oneshot IS a real failure — read `Result`, not the empty journal

Do **not** mistake a *`failed`* static oneshot for the idle class above. The
idle class is `active_state: inactive` / `sub_state: dead`; a payload of
`{active_state: failed, sub_state: failed, unit_file_state: static}` means the
unit **ran and failed** — `is_failure` reports `failed` unconditionally, by
design, and that is correct (OPS_TICKET #1743/#1762: `sibyl-train.service`, the
weekly NFL retrain, exited non-zero in ~4 min — `Result=exit-code`, **not** the
`TimeoutStartSec=1800` timeout the failure-class hints might suggest; see the
NFL-retrain recurrence note at the end of this section for the real cause + its
shipped fix).

These tickets often arrive with `journal_tail: []` even though the unit really
failed: journald is size/time-capped, and a oneshot holds `failed` until its
next run (or a `systemctl reset-failed`), so a **weekly** oneshot ticketed days
after the bad run has long since had its logs rotated out. The diagnostic that
**survives rotation** is the last run's `Result=` / `ExecMainStatus=`:

```bash
systemctl show <unit> -p Result -p ExecMainStatus -p ExecMainExitTimestamp
sudo systemctl start <unit>   # re-run to capture a fresh journal
```

The digest now synthesizes the `cause_hint` from `Result` (e.g. `timeout` →
"raise `TimeoutStartSec=`", `oom-kill` → "raise `MemoryMax=`", `exit-code` →
the exit status) and carries `result` / `exec_main_status` in the ticket payload,
so the ticket is actionable even with an empty journal. Remediation is
unit-specific (fix the timeout/OOM/data issue, then re-run); after a clean run
the `failed` state clears on its own.

**The NFL-retrain recurrence (OPS #1743 / #1762 / #1791) is already fixed in
code — a fresh `sibyl-train.service` ticket is deployment-lag, not a new bug.**
Root cause: `sibyl train nfl` (the unit's `ExecStart`, no `--val-season`)
defaulted the validation holdout to the calendar year, which leads the data by a
full season during the NFL offseason (Jan–Aug; the season starts ~September). The
temporal-validation split was then empty → `ValueError: Validation set is empty`
→ **exit 1 in ~4 min, memory fine — never the 30-min timeout.** Fixed by the
`val_season` clamp in `src/sibyl/cli/training.py` (`_clamp_val_season`, PR #806),
hardened so a *transient* max-season-lookup `None` for a seasonal domain steps
back one season instead of falling back to the empty calendar year (PR #934). NFL
is covered: `nfl ∈ _COMPLETED_SEASON_QUERY` ⇒ `seasonal=True`.

**A second, distinct exit-1 cause (OPS #1891 → PR #985, fixed 2026-06-18):** the
3-way split carves the calibration holdout `X_val_cal` out of `X_val` *before* the
CV-pruning block, so when `min_feature_importance` pruning actually drops features
(2026-06-16: "CV pruning: 22/425 features survive") the model trains on the pruned
columns but is asked to `predict_proba(X_val_cal)` on the full frame → XGBoost
`feature_names mismatch` → **exit 1 at Step 5**. Fixed by reducing `X_val_cal` to
`pruned_features` inside the `n_pruned > 0` block (`src/sibyl/domains/nfl/trainer.py`),
mirroring NHL. It only fires when pruning removes ≥1 feature, so prior weeks and the
noise-feature unit tests (prune intersection collapses to "keep all") never surfaced it.

**OPS #1915 is the stuck-`failed` re-ticket of that 2026-06-16 run, not a new bug.**
A `Type=oneshot` holds `failed` until its next run (Tue 04:00) or a `systemctl
reset-failed`; its journal had aged out by the time the digest re-scanned, so the
surviving `Result=exit-code` / `ExecMainStatus=1` looked like a fresh failure and —
the prior ticket having closed — the digest fired #1915. The next scheduled run on
PR-#985 code clears the state on its own (or `systemctl reset-failed
sibyl-train.service` clears it now). The digest now appends this unit's recurrence
context to its aged-out exit-code `cause_hint` (`_KNOWN_RECURRING_ONESHOTS` in
`src/sibyl/research/service_failure_digest.py`, PR for OPS #1915) so the next
re-ticket arrives pre-triaged instead of re-paying the whole investigation.

So an OPS ticket for `sibyl-train.service` whose `cause_hint` is the bare
"No journal lines captured — inspect `systemctl status` directly" **and** whose
payload lacks the `result` / `exec_main_status` keys is a **stale pre-PR-#920
digest on gmk** reporting a **pre-PR-#934 retrain failure** — the same stale-code
tells as the `sibyl-network-postboot` / OPS #1761 case above. Remediation is
operational: confirm gmk's venv `sibyl` is past PR #934 (a plain `git pull` on
gmk; the digest is itself a oneshot and re-imports `sibyl` fresh on its next
fire), then close the ticket — the next Tuesday 04:00 retrain resolves
`val_season` to the latest completed season and succeeds, clearing the `failed`
state on its own. Only if a *fresh-code* digest (payload now carries `result` /
`exec_main_status`) still reports `sibyl-train.service` failing is it a genuinely
new cause — read `Result` per above.

---

## How to verify after enabling

```bash
sudo systemctl list-timers --all 'sibyl-*' | head -30
sudo systemctl --failed | grep sibyl-
sudo journalctl -u <unit-name> -n 20 --no-pager
```

The new `sibyl-festina-deploy-verify.service` (daily 22:45 ET) will
also catch unit-failure regressions via Check 1 + 3.
