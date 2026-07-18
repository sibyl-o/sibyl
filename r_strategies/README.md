# R Strategy Suite

R-authored continuous-PnL strategies that enter the autonomous **flywheel** as
tournament challengers. Each `*.R` is a self-contained, point-in-time
walk-forward backtest that emits a daily fractional-return series; the Python
harness scores that series into the `rstrat` `StrategyTournament` (PSR/DSR),
recomputes the leaderboard, and — best-effort — considers the winners for
auto-promotion to a `shadow_production` registry label.

**Paper / research only. Nothing here routes capital.** The `rstrat` tournament
is a *synthetic measurement domain*, not one of the seven trading domains. A
"promotion" flips a registry label that no live order path reads (the ADR-021
"$0 by construction" flywheel-honesty truth). This suite exists so R stops being
a fit-sidecar and becomes a first-class, self-scoring strategy *entrant* —
letting the flywheel rank R edges alongside everything else.

The wire contract these scripts obey lives in [`CONTRACT.md`](CONTRACT.md) — read
it before adding or editing a strategy.

## Components

| File | Edge | Specialist package |
|------|------|--------------------|
| `_common.R` | Shared helpers: arg parsing, PIT price loading (`date <= as_of`), universe listing, equal-weight market index, JSONL writing. **Source this; keep each strategy to its signal logic.** | `nanoparquet`, `jsonlite` |
| `reference_xsec_reversal.R` | Short-horizon cross-sectional reversal (the reference implementation) | none (base R) |
| `cointegration_basket.R` | Johansen cointegrating-basket mean-reversion | `urca` |
| `kalman_trend.R` | State-space local-linear-trend following | `KFAS` |
| `evt_tail_managed.R` | EVT (GPD/POT) tail-managed trend | `extRemes` |
| `garch_vol_target.R` | eGARCH vol-targeted time-series momentum | `rugarch` |
| `var_leadlag.R` | VAR cross-asset lead-lag forecast | `vars` |
| `CONTRACT.md` | The invocation/output/exit-code contract every strategy must satisfy | — |

## Data Flow

```
r_strategies/<strategy>.R  ──Rscript──▶  data/research/r_strategy_returns/<name>.jsonl
        │  (--as-of / --data-dir / --out)          (daily {"date","return"} JSONL)
        │
        ▼
sibyl.research.r_strategy_runner.score_r_strategy   ← the LOUD-FAIL adapter
        │  • invokes the script (600s timeout, RENV_CONFIG_AUTOLOADER_ENABLED=FALSE)
        │  • non-zero exit / missing package / timeout / <2 returns → ok=False → round SKIPPED
        │  • never scores a failed/empty run as a zero round
        ▼
scripts/run_r_strategies.py::run                    ← the weekly orchestrator
        │  • discover_strategies() — every *.R except _-prefixed helpers
        │  • score_round_for_strategy_pnl → RoundResult (ic = PSR)
        │  • StrategyTournament(domain="rstrat").record_round()
        │  • compute_leaderboard()  +  best-effort _ensure_registry_entry / auto_promote
        ▼
data/research/tournament_state_rstrat.json          ← accumulating PSR/DSR leaderboard
        │
        ▼
(auto-promote gate) ──▶ registry `shadow_production` label  ← research-only; routes NO capital
```

Driven weekly by **`deploy/systemd-user/sibyl-r-strategies.{service,timer}`**
(Sunday 03:00 UTC, after the week's price-cache ingest).

## Status (2026-07-17)

- **Shipped & stable.** #1036 (harness + contract + reference) → #1037 (the four
  specialists + tournament runner) → #1045 (read parquet via `nanoparquet`, not
  `arrow`) → #1098 (auto-promote winners to shadow). No open work.
- **Live on gmk.** `sibyl-r-strategies.timer` is `enabled` + `active`; last run
  **2026-07-11, exit 0**, wrote all six fresh return series (46–57 KB each, ~1200–1500
  daily observations). The `rstrat` tournament holds **53 accumulated rounds**.
- **Current PSR leaderboard** (last round, higher = better):
  `kalman_trend 0.96` · `reference_xsec_reversal 0.94` · `evt_tail_managed 0.72` ·
  `cointegration_basket 0.57` · `garch_vol_target 0.50` · `var_leadlag 0.33`.
- **No promotions.** The model registry currently holds **0 `rstrat_` entries and
  0 shadow promotions** — the tournament is accumulating rounds, but no strategy
  has cleared the strict shadow-soak gate (and a promotion would only flip a
  research label regardless).

## Operative Thresholds & Gotchas

- **Loud failure is the contract.** A missing package or a data error MUST exit
  non-zero — never write a degenerate series and exit 0 (that masquerades as a
  no-edge strategy the PSR scorer can't distinguish). `run_r_strategy` special-cases
  `"there is no package called"` into an explicit "missing R package" error.
- **`MIN_SCOREABLE_RETURNS = 2`** (`r_strategy_runner.py`) — a run with fewer
  returns is treated as *no signal* (round skipped), distinct from *failure*. An
  empty output file is a valid no-signal result, not an error.
- **PIT discipline.** Every weight on day *t* uses only data through *t-1* (or *t*
  for that day's realized return). `_common.R::rstrat_load_prices` enforces
  `date <= as_of`; don't defeat it.
- **Specialist packages must be provisioned on the host** via
  [`scripts/install_r_worker_deps.sh`](../scripts/install_r_worker_deps.sh)
  (`urca`, `extRemes`, `KFAS`, `vars`, `rugarch`, `nanoparquet` — all version-pinned).
  A host missing one skips that strategy's round loudly; it never silently degrades.
  Verify with [`scripts/verify_r_worker_libs.py`](../scripts/verify_r_worker_libs.py).
- **`nanoparquet`, not `arrow`.** `arrow`'s libarrow C++ source build is a fragile
  20–30 min provision on a fresh host; `nanoparquet` (pure C) reads the
  pyarrow-written price parquets in seconds. Do not reintroduce `arrow`.
- **Price cache is the input SoT** — `data/equities/prices/<TICKER>.parquet`
  (the `EquityDataStore` layout: `date, open, high, low, close, volume, vwap`).
  Absent on the mac dev box (0 files); populated on gmk. To dry-run locally you
  must ingest the equities price cache first.
- **`--skip-promote`** on `run_r_strategies.py` scores rounds + recomputes the
  leaderboard but skips the auto-promotion step (useful for a read-only backtest).
- **Adding a strategy:** drop `<name>.R` in this dir, `source("_common.R")`, obey
  `CONTRACT.md`, add its package to `install_r_worker_deps.sh` + the CONTRACT table.
  `discover_strategies()` picks it up automatically on the next weekly run — no
  Python change needed. Prefix helper files with `_` to exclude them.

## See Also

- [`CONTRACT.md`](CONTRACT.md) — the strategy wire contract (invocation, output, rules)
- `src/sibyl/research/r_strategy_runner.py` — the loud-fail subprocess adapter
- `scripts/run_r_strategies.py` — the weekly orchestrator (discover → score → promote)
- `src/sibyl/research/strategy_tournament.py` — PSR/DSR `StrategyTournament`
- `deploy/systemd-user/sibyl-r-strategies.{service,timer}` — the weekly driver
- `scripts/install_r_worker_deps.sh` · `scripts/verify_r_worker_libs.py` — R package provisioning
- `docs/adr/021-measurement-first-flywheel.md` — why "shadow promotion" routes no capital
