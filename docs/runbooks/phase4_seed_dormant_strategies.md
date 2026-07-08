# Runbook — Phase-4 Seed Wave (dormant strategies → measured paper sleeves)

12 pre-registered strategies (10 OCaml options arms + 2 Python challengers) at
$10k micro size, 1/N, PSR/sim series. Pre-registration record:
`configs/strategy_manifest.toml` (fail-closed loader
`src/sibyl/trading/sleeves/manifest.py`). NO registry involvement; NO live
routing; the surface stays 100% paper.

## Deploy (gmk)

```bash
ssh gmk
cd /home/sibyl/sibyl
git pull

# Retire the superseded system-scope dx-paper units BEFORE the seeder runs.
# These three pre-existing units (sibyl-dx-paper-{iron-condor,vol-arb,
# earnings-straddle}.service) run `paper-alpaca` against the SAME
# configs/paper_alpaca_{iron_condor,vol_arb,earnings_straddle}.toml files
# the new sibyl-strat@{iron_condor,vol_arb,earnings_straddle} user-scope
# instances read. Co-running both would put two engines on one checkpoint
# file (atomic-rename clobbering) and duplicate positions on the shared
# Alpaca paper account. They were also previously NEUTERED by a multi-line
# instruments parse bug (traded a bogus "[" instrument) — this branch's
# config fix would otherwise ACTIVATE them at their next restart, so they
# must be disabled, not merely left alone.
sudo systemctl disable --now sibyl-dx-paper-iron-condor.service sibyl-dx-paper-vol-arb.service sibyl-dx-paper-earnings-straddle.service || true   # ignore not-found if never enabled
sudo systemctl daemon-reload

scripts/sync_user_units.sh                  # installs sibyl-strat@.service + sibyl-strat-returns.{service,timer}
./scripts/deploy-local.sh                   # smoke -> alembic upgrade heads (051) -> restarts
cd ocaml && eval $(opam env) && dune build && cd ..   # Trade_log tap is IN the binary — rebuild REQUIRED
systemctl --user enable --now sibyl-strat-returns.timer

# Seed (dry-run first, ALWAYS):
export PATH=$HOME/.local/bin:$PATH          # uv is not on the non-interactive PATH on gmk
/home/sibyl/sibyl/.venv/bin/python scripts/seed_strategy_sleeves.py --dry-run
/home/sibyl/sibyl/.venv/bin/python scripts/seed_strategy_sleeves.py
```

Notes:
* `main.exe` + `sibyl-strat@.service` deploy TOGETHER (Type=notify needs the
  sd_notify build — same coupling as sibyl-dx-paper.service).
* The seeder is idempotent: re-runs re-enable units (no-op) and seed-trial
  inserts are ON CONFLICT DO NOTHING.
* `sync_user_units.sh` may print a harmless enable error for the BARE
  `sibyl-strat@.service` template (instances are enabled by the seeder).

## Verify (hard state, not logs)

1. **12 processes**: `systemctl --user list-units 'sibyl-strat@*' --no-legend`
   → 10 instances `active (running)`; plus `sibyl-paper-vrp` (system scope) and
   the `sibyl-strat-returns.timer` for the 2 Python rows.
2. **No startup halts**: `journalctl --user -u 'sibyl-strat@*' --since -15min |
   grep -E 'HALTED|adr002'` → only `operator override engaged
   (reason=shadow-soak)` lines; NO `Pre-flight : HALTED`.
3. **Trade log tap live**: after the first fills,
   `jq -r .strategy data/options_trades.jsonl | sort | uniq -c` shows the new
   arm names.
4. **12 isolated series accruing** (day 2+): `ls data/sleeves/history_*.jsonl`
   → one per OCaml arm + `history_vrp_harvest_paper.jsonl`;
   `data/research/futures_mop_returns.jsonl` accruing daily rows.
5. **Scoreboard withholds below n=30**: `model_performance_series` has NO rows
   for `ocaml_<arm>:sim` / `vrp_harvest_paper:sim` / `futures_tsmom_mop:sim`
   until ~6 weeks of dailies accrue (that is the honesty gate working, not a
   bug). Tournament state (`data/research/...state`) accrues rounds meanwhile.
6. **n_trials**: `SELECT strategy, domain, registered_at FROM strategy_trials
   ORDER BY trial_id` → 12 seed rows; COUNT(*) = 12.
7. **CSP-wheel-unchanged guarantee**: `grep -c SIBYL_DX_TRADE_LOG /etc/sibyl/env
   || true` must be `0` — the trade-log tap is env-gated per-unit
   (`Environment=SIBYL_DX_TRADE_LOG=...` on the `sibyl-strat@` template only),
   so it must NOT be defined globally in `/etc/sibyl/env`; a global definition
   would silently flip the legacy `sibyl-dx-paper.service` (CSP) wheel's
   behavior too.

## Caveats (accepted by the settled design — document, don't "fix")

* **Aggregate account-wide kill-switch is conservative and acceptable**: all
  arms share ONE Alpaca paper account, and each engine's kill-switch reads the
  ACCOUNT balance (checkpoint.ml `balance.total_equity_cents`) — one arm's bad
  day can vol-trip siblings. Also `/tmp/sibyl-dx/halt.json` is SHARED: an
  operator halt stops every arm at its next cycle read. Accepted for the seed
  wave; per-sleeve risk isolation is a Phase-5+ concern.
* **Shared-account buying power is one pool**: all arms draw on ONE Alpaca
  paper balance (~$99k), so CSP-style collateral posted by an early arm can
  starve later arms' orders. Rejected orders are NOT booked (the trade-log tap
  drops Rejected), so a buying-power rejection is a SILENT measurement gap,
  not a losing trade — check `journalctl --user -u 'sibyl-strat@*'` for
  rejection warnings during week 1.
* **PSR family n_trials jumps to 11 on deploy — intended pre-registration
  semantics**: the family is DOMAIN-scoped (`manifest.family_size` — the
  active hypotheses competing in the same tournament), so both options
  writers deflate over the 11-arm options family (10 OCaml arms +
  `vrp_harvest_paper`) from the FIRST post-deploy oneshot run, before any arm
  has traded (`write_options_sleeve_returns.py` uses `n_trials = max(1,
  len(states), family_size)` — the manifest family can only RAISE the
  deflation; the lone `futures_tsmom_mop` challenger deflates over the 1-arm
  futures family). That is the point: trials are counted when the hypothesis
  is registered, not when it succeeds (anti-forking-paths). A sudden
  family-size jump in the series is pre-registration working, not a bug. Same
  semantics for the PG `strategy_trials` counter (12 seed rows on seed day,
  monotonic forever).
* **Limit-price booking** (manifest cost_model): placements book at the signal
  limit; a shutdown cancel-all can leave phantom entries. The mirror bias also
  exists: a `Partially_filled` placement response books only the reported
  partial qty and the later remainder fill is never re-observed (no OCaml
  FillTracker polls to completion) — an under-book (trade_log.ml docstring).
  Both directions superseded by the Phase-5 fill simulator.
* **Deribit-free — these arms are Alpaca-only**: every seed unit runs
  `main.exe paper-alpaca -config configs/paper_alpaca_<arm>.toml` against the
  Alpaca paper account (US-listed equity/ETF options). No Deribit leg exists
  in the seed wave — do not read Deribit crypto-options state (or its IV
  plumbing) into any sleeve's results.
* **Alpaca rate limits**: the paper API budget is ≈200 req/min account-wide;
  10 engines at 60-300s ticks are well under it in steady state, and the
  seeder enables units SEQUENTIALLY (each waits for Type=notify readiness),
  which naturally staggers the startup burst (RestartSec=20 +
  RandomizedDelaySec on the timers cover restarts). If 429s appear in
  journals, re-seed with pauses between instances.
* **Engine checkpoints are NOT per-strategy PnL** (shared-account equity) —
  never build attribution on `data/dx_paper_alpaca_<arm>_checkpoint.json`;
  the sleeve ledger (`data/sleeves/options_<arm>.json`) is the measurement SoT.
* **Kill criteria** are manifest text, enforced by the OPERATOR for the seed
  wave (check the scoreboard weekly); automated demotion is Phase 5.
* **Known follow-up (N1, accepted for the seed wave)**: the 22:15 sleeves
  timer (`write_options_sleeve_returns.py`) and the 22:30 strat-returns timer
  (`write_python_strat_returns.py`) both read-modify-write the same options
  `StrategyTournament` state JSON. The ~13-minute gap between them makes a
  concurrent-write race unlikely in practice, and PG remains the source of
  truth for `strategy_trials`, so no fix is required now — follow-up: add
  serialization (a lock file, or move the write onto a single timer) if a
  lost round is ever actually observed.

## Rollback

`systemctl --user disable --now 'sibyl-strat@*'` stops the wave; sleeves/series
freeze in place (withheld points, no fake zeros). The manifest rows stay as the
pre-registration record — flip `status` to `excluded` with a `reason` rather
than deleting rows. `strategy_trials` rows are NEVER deleted (the counter is
monotonic by design).

**Sleeve-state pairing invariant (Phase-5 W1-A, net-of-cost booking):** the
sleeve checkpoints (`data/sleeves/options_*.json`) and their NAV histories
(`data/sleeves/history_*.jsonl`) must be reset TOGETHER — never delete one
without the other. Deleting only a checkpoint makes the next run re-replay the
whole trade log net-of-cost from scratch and upsert fully-net NAVs against a
gross-era history, fabricating one large spurious negative return that poisons
PSR/DSR/paired-test/kill-drawdown for that sleeve.
