# Changelog

All notable changes to Sibyl since the v0.2.0 baseline. Sibyl is a private,
closed-source prediction-market and equity trading system; SemVer here tracks
**operational stability** (production hardening, autonomous-operation guarantees)
rather than public API contracts.

Format inspired by [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Categories: **Added** / **Changed** / **Deprecated** / **Removed** / **Fixed**
/ **Security** / **Hardening** / **Infrastructure** / **Models**.

The v0.2.0 and v0.3.0 entries are backfilled from the GitHub release notes
(`gh release view v0.2.0` / `gh release view v0.3.0`) so this file is the
single source of truth going forward.

---

## [Unreleased]

### Changed

- **v1.1 ships per anchored domain, and v1.1.1 is weather** (ADR-026, Amendment
  2026-09-26, **Accepted 2026-09-27**).
  - **Who decided:** the operator rebound v1.1 to weather and set the versioning. The
    per-criterion rulings are the operator's or tau's (the PM session), as the amendment
    attributes each.
  - The M-criteria bound to options and mlb are re-bound to weather. Neither of those
    domains can anchor, so v1.1 as written could not ship at all.
  - **Weather anchors only when R1–R4 all pass.** At the 2026-09-26 look, R1 and R2 pass.
  - **M1** (tau): the newest bar-v3 weekly run judged ≥1 family θ (`judged.method` is
    `maxstat` or `bonferroni`).
    - No family θ registered and active for 2 or more completed eligible runs has zero
      scored rounds. The defect latches: such a θ FAILs even if later retired.
    - A θ active for fewer than 2 completed eligible runs is named "not yet judged", as is
      one retired, never scored, before completing 2.
    - A registered family digest missing from the run record is an M1 FAIL naming it.
  - **M2** (tau; relaxation (e)): the family matrix covers K/K digests, judged by
    `maxstat`, on ≥10 paired events. G2's unit is the event, so 10 events are 10 units of
    evidence against the old ~30 rows; an event's cells are not independent.
  - **M3** (tau): the run's K equals the registry's family trial count, ≥12.
  - **M4** (operator: no serving): a bar-v3 auto-promotion confirmed at S2′'s look-1
    (first archived record, DRIFT-checked). RSI S3 serving is not required.
  - **M5** (tau): the release domain only. Every ledger-level check folds (accounting,
    cost_accounting, stale_open). Only the scalar-basis `crps` series' series-level checks
    are left out, while that metric is VOID (R2d not PASS, or the metric names no scalar).
  - **Anti-rot** (tau): a later v1.1.x cut re-verifies R1–R4 and M5 on every domain an
    earlier v1.1.x shipped on.
  - **M6:** the release is 1.1.1.
  - **Relaxations:** the amendment names five, each with its decider and restore condition:
    - R3 leg (a) for paper;
    - M4 without serving;
    - M5 without the `crps` series;
    - M5 narrowed to the release domain;
    - M2's floor at 10 paired events.
  - **Versioning:** no v1.1.0 is cut, and later domains ship as v1.1.x, as
    `docs/RELEASE.md` now records.
  - **R3** for a paper-only domain (tau; the check is `scripts/check_r3.py`, under Added): leg (b) plus
    positions-on-finalized plus the all-history cash identity. The identity proves the
    deposit accounting and ledger/checkpoint agreement; only leg (b) proves settles.
    - PASS needs ≥60 settles on ≥7 dates in the window, with zero unrestated DISAGREE,
      UNRECONCILED or NO_VERDICT.
    - It reads the live log only, and the overall result is the worse book's.
    - Leg (a), the venue's statement, is a named NOT APPLICABLE limit, re-armed by a live
      book.
  - Open for the operator: whether a fix-only release after v1.1.1 takes the next patch
    number.
  - The `docs/ROADMAP.md` v1.1 exit is restated to match.
  - The scorecard's re-binding is the entry below.

- **`just release-check-v11` scores v1.1.1 on weather** (ADR-026 Amendment 2026-09-26).
  - **One release table** (`V11_RELEASES`), pinned to the ADR's binding table; `--release`
    picks a release.
  - **ANCHOR:** the release's domain, plus every earlier release's domain (anti-rot),
    R1–R4 PASS.
  - **M1–M3** read weather through one read-only gmk probe (`scripts/check_v111_weather.py`,
    piped from HEAD's blob). It reads a new per-run `family_run` record that each weekly
    bar-v3 run archives.
  - **M5:** the release's domain. While the `crps` metric is VOID (R2d not PASS, or the
    metric names no scalar: `SCALAR_BASIS` in `weather_crps.py`), only its series-level
    checks are left out.
  - **M6/M9:** the release's version, and the binding amendment's status line.
  - **M4** reads the same probe (the entry below).
  - The released bindings (`M1/options`, `M2/options`, `M4/mlb`) print uncounted and no
    longer run.

- **`just release-check-v11` reads M4 for weather** (ADR-026 Amendment 2026-09-26, the M4
  reader). The same read-only probe reads each bar-v3 promotion, and M4 is met by ONE
  that is confirmed forward:
  - a gate-made promotion (outcome PASS, `paired_gate.code` `paired_gate_pass`, written by
    `auto:tournament`);
  - its trial frozen at the flip, with metric `weather_event_brier_look1`;
  - its FIRST archived look-1 record reading `pass_superiority`;
  - look-1 recomputed from the ledger by S2′'s stateless `weather_live_comparison`,
    reproducing the archived window (compared as instants) and event set. A mismatch is
    DRIFT, a FAIL and never a re-decision.
  - M4 is attached to the probe's output once, outside the M1–M3 branches, so a
    refused, stale, future-dated or corrupt run still carries it.

- **`just release-check-v11` now scores ADR-026's R1–R4 reality-contact
  preconditions (#2318).** One row per criterion per domain, an `ANCHOR` row
  (v1.1 needs R1–R4 PASS on at least one domain), then M1–M9 as consequences:
  an M-criterion bound to an unanchored domain reads `VOID` — never a FAIL, and
  never a PASS, so it holds the verdict at NOT READY. R2 runs
  `docs/adr/026-r2-weather.sql` exactly as committed, read-only on production;
  R1 reads determination coverage from `check_determination_agreement.py`; R3
  and R4 have no instrument anywhere and read `NOT INSTRUMENTED`. M5 is now
  evaluated over the anchored domains only (and no longer times out at 5 s).
  Measured 2026-09-24: NOT READY — no domain anchors (weather: R2 FAIL on the
  #2325 stranded rows, R3/R4 NOT INSTRUMENTED). `sync_release_gate.py` changed
  with it: the scorecard's VERDICT line is now a ceiling on the Release Ladder
  board, and a table line it cannot parse caps the board at SKIP instead of
  vanishing — before this, the new rows would have been dropped and the board
  could read green under a NOT READY scorecard.

- **`Heston.fourier_price` now returns `None` for some deep-ITM calls that
  previously returned a number.** The no-arbitrage envelope refuses any price
  outside the static bounds, and the 32-node Gauss-Laguerre quadrature is
  inaccurate enough far from the money that it was producing prices *below*
  discounted intrinsic — a number under the floor is not a price. Measured at
  spot 100, tte 1, rate 0.05: K=10 returned 90.476 against a floor of 90.488
  and K=2 returned 98.052 against 98.098; both now refuse. **The refusal is
  non-monotonic in strike** — K=20, K=5 and K=1 still price — so a caller
  sweeping strikes sees intermittent `None` with no simple cutoff. The extent
  depends on the model parameters; the figures above are one parameter set.
  Callers already handle `option`, so this is not an API break, but a quote
  that used to exist may now be absent. The fix is quadrature accuracy, not a
  wider envelope: #2303 corrects ten wrong nodes in that table (116x-667x
  against independent oracles) and shrinks but does not eliminate the region.

### Added

- **R3/weather has an instrument** (ADR-026 §"R3 for a domain traded only on paper").
  - `scripts/check_r3.py` grades the two paper weather books on three checks:
    - leg (b), per settle, over the 30-day window (the #2358 engine);
    - positions held on markets the venue has finalized;
    - the all-history cash identity.
  - Leg (a) is NOT APPLICABLE, and is printed by name.
  - The floor is ≥60 reconciled settles on ≥7 UTC dates. A settle is reconciled when it
    AGREEs, or when it DISAGREEs and the ledger holds its keyed restatement.
  - A market that is not final counts neither way until `VENUE_SETTLEMENT_BOUND` (10 days
    after the target day ends); past it, it FAILs.
  - Positions are not windowed. A position held on a market the determination store has
    finalized (from the live or the archive endpoint) FAILs. So does one held past the bound
    with no final determination: an ADR-031 coverage failure, named (tau's ruling,
    2026-09-30).
  - The v1.1 scorecard's `R3/weather` row runs it on gmk in R1's pattern, once it is
    deployed there: the deployed copy, read-only, sourcing the env file the preflight
    checks (#1627), with the host unreachable → SKIP naming the cause and not deployed →
    NOT INSTRUMENTED (the row's reading until the deploy).
  - INSUFFICIENT prints FAIL, as R2's does. `check_r3_r4` is split into `check_r3` and
    `check_r4`; R4 stays NOT INSTRUMENTED.

- **The weather-round straddle tripwire** (#2436). An event scored in two weekly weather
  rounds costs the older one: the paired gate's F1 skips a passing round that shares an
  event with any counted round, so under bar v3 the earliest flip slides a week, and the
  round says nothing.
  - `sibyl doctor run --probe weather_straddle` (read-only, in the daily digest too) asks
    with the round's own code. CRITICAL: the events the round's loader, with the round's
    own window, would score at an as_of it can draw (both ends of the as_of window and
    every instant between where its answer can change: a leg leaving the window, a
    determined-only verdict turning settleable) that still have open legs (avoidable).
    WARN: events a recorded round already holds that are scored again or still open
    (locked), and a key two of one challenger's recorded rounds hold, one of them the
    round it wrote last (lost, paged at every run until that challenger writes again),
    read per challenger from the weather state file over every retained round (F1's
    input, over-approximated); and a round timer whose last trigger is unknown (answered
    by the calendar, never an OK). ERROR: the state file cannot be read, or none of its
    paired records parses (the locked/lost half is blind; a labelled ledger inference is
    a diagnostic). NOTE: partial events the round would not score (pending), an earlier
    loss, and a round timer with no next elapse.
  - The as_of window is the calendar's Mon 02:30 America/New_York plus the timer's
    delay and a 5-minute margin. The probe refuses inside it, while the round's service
    is running, when the timer's last trigger shows this week's round has not fired, and
    with that trigger unknown outside the 12 h before the next round. The timer's current
    draw is re-rolled on daemon-reload, so it is shown, not trusted. Every read runs in
    one READ ONLY transaction with a statement timeout.
  - `sibyl-weather-straddle.timer` (Sun 20:00, Mon 01:30, Mon 04:00) runs
    `scripts/weather_straddle_check.py`, which pages with the hours left and exits 1 on
    an ERROR finding, a refusal, or a page not delivered: no destination, or answered
    True while the notifier's own send counter does not move.
  - The runbook diagnoses the settle path from the settler's own log lines and the venue
    store, escalates (the capture tail on #2447), never prescribes a restart (#2395 is
    fixed by #2449), and says why the settlement reconciler is not an on-demand settle.

- **R4/weather is derived from the R4 fixture registry** (#2450; tau's ruling,
  2026-09-30). Before, `check_r4` wrote a hard-coded NOT INSTRUMENTED whose reason had
  been false since the R4/weather fixtures merged (#2429).
  - **The registry** is the two `EXPECTED_XFAILS` sets of the R4 files. Each entry is a
    test that strict-xfails because its settlement-rule branch is unhandled. Its xfail
    reason names the issue, and its class or function name names the branch.
  - **`scripts/check_r4.py`** reads them from HEAD's committed blobs by AST and prints one
    row. It reads:
    - FAIL naming each unhandled branch, its issue and its test count, while any remain;
    - PASS at zero;
    - NOT INSTRUMENTED only if the registry is absent.
    - At #2450 that is FAIL: B3 #2393, B6 #2394, B8 #2396, B9 #2397. B4 #2395 was fixed by
      #2449.
  - **Fail-closed, never PASS:**
    - half a registry;
    - a file without its `EXPECTED_XFAILS`;
    - an entry with no xfail, issue or branch;
    - an xfail-marked test its registry omits;
    - a reader that does not answer exactly one known row.
  - **Every other domain** keeps a NOT INSTRUMENTED row: the R4 fixtures cover weather
    only.

- **Auto-promotion evidence trail.** Tournament auto-promotion now stamps a
  complete, consistent evidence record — parent, measured baseline, effective
  IC/DSR/streak thresholds, concurrent-active trial count, and registry
  before/after status — into both the `auto_promotion` lesson and the
  auto-executed chat-action, so a merit-gated promotion can be audited without
  weakening or manually forcing a gate. (The v1.1 release scorecard itself ships
  separately as `release-check-v11`; this change only enriches the record.)

- **Honest ADR-005 §5 gate — DL-cohort diversity (v1.2).** §5 ("≥5 *diverse* DL
  experts") only checked the count, so five *correlated* experts passed as a diverse
  ensemble. Added a prediction-decorrelation precondition: the dl_expert cohort's
  predicted probabilities (aligned on `contract_id` from `validator_outcomes.jsonl`)
  must have mean pairwise Spearman below `SIBYL_ADR005_DIVERSITY_MAX_CORR` (default
  0.95). Wired into `evaluate_adr005_preconditions` (reason `insufficient_diversity`),
  so all three §5 consumers — tournament dl_expert auto-promote, `hedger_gate`,
  `rl_deploy_gate` — inherit it; the latter two now forward a `diversity_fn`.
  **Fail-closed**: insufficient overlapping predictions → not diverse → gate holds
  (also enforcing the §5 "serving calibrated probabilities" half). **Empirical
  finding:** the live v17 cohort (TFT/Mamba/iTransformer/KAN/WaveNet) is **0.987**
  mean pairwise correlation — near-identical — so the gate now correctly HOLDS until
  the cohort is genuinely decorrelated. Metric: `tournament.cohort_prediction_correlation`.

- **Formula-expression features for equity challengers (approach C-A, experimental, off by default).**
  An LLM-proposed `{name, formula}` feature can now become a REAL trained+scored
  column for a tournament challenger — genuinely-new alpha (feature *interactions*
  v7 never saw), not just re-including a pruned feature. The formula is computed in
  `equity_feature_assembly.build_feature_row` — the ONE builder both train and
  score call — so the column is identical at train and score by construction (the
  same mechanism that fixed the gkx present-at-train/NaN-at-serve skew), threaded
  via `ChallengerSpec.formula_features`. **Pointwise functions only** (`ratio/sign/
  log/abs/clip`/arithmetic over the `extractor ∪ gkx` vocabulary minus `sr_*`/
  labels); temporal functions (`rolling_*`/`z_score`) are rejected (they collapse on
  a 1-row score frame) and deferred to a Phase-B matrix-level path. **Off by default**
  behind `SIBYL_EQUITIES_FORMULA_CHALLENGERS=1`; with the flag off, v7/production/live
  are byte-unchanged. (Operator-chosen experiment — "see if it's promising.")

- **Anomaly arm emits computable challengers (flywheel-finish).** `feature_drift`
  and `alpha_decay` HYPOTHESIS tickets (from the anomaly router) carried no feature
  proposal, so for equities they materialized a parent-clone that could never win.
  The hypothesis→tournament bridge now derives a *computable* proposal for them:
  `feature_drift` → ablate the drifting feature (`feature_subset = v7 − {feature}`),
  `alpha_decay` → add the next under-used feature (`feature_additions`). Both are now
  feature-proposing origins (so the #965 catalog validation + no-op guard apply); a
  drift on a non-v7 feature has nothing to ablate and is completed as a no-op rather
  than registered. Closes the last producer that couldn't make a winnable challenger.

- **Synthesizer emits computable features (flywheel-finish).** The equities
  autonomous research arm now proposes COMPUTABLE features instead of prose,
  closing the byte-identical-IC failure so `hyp-*` challengers actually exercise
  slice-2/3 train-on-demand: (1) the weekly synthesizer prompt is grounded in the
  real feature catalog (`extractor ∪ v7`) so the LLM stops hallucinating /
  proposing formula-form additions; (2) the hypothesis→tournament bridge validates
  feature proposals at emission (drops non-computable names, skips no-op
  parent-clones — feature-proposing origins only, anomaly arm untouched); (3) a
  deterministic proposer (`propose_underused_equities_features.py`) sweeps v7's
  254 under-used features into computable `feature_additions` challengers. New:
  `domains/equities/feature_catalog.py` (catalog oracle). The autonomous
  merit-promotion loop now closes end-to-end. The anomaly-router arm
  (feature_drift/alpha_decay) still emits empty additions — a separate follow-up.

- **Equities feature-additions train-on-demand (flywheel slice 2/3).** The
  tournament round runner now trains a cheap variant for a `feature_additions`
  challenger (cached in `models/<challenger>/` via atomic staging+rename) and
  scores *that* — so an additions hypothesis can finally beat v7 on merit instead
  of scoring the byte-identical parent. Fail-soft: a training error or an
  un-materializable addition scores the parent baseline, stamps the fallback into
  `RoundResult.notes` (visible in tournament state, not just logs), and never
  crashes the weekly round; a materializability guard prevents a silent
  parent-clone from posting a false merit signal. No production gate changed — a
  trained variant still clears the same auto-promote gates. (v1.1 flywheel-finish.)

- **Equities per-ticker sample-uniqueness weights (opt-in).** `use_sample_uniqueness`
  composes AFML Ch.4 average-uniqueness (computed per ticker, clipped [0.1, 3.0])
  into the training sample weights, so overlapping forward-return labels don't
  dominate the LightGBM ranker. Off by default (ships dark); validate via the
  tournament before defaulting on. (v1.1 integrity block, piece A.)

### Removed

- **Retired the stale `equities_v8c` soak/canary units.** `sibyl-equities-v8c-soak`
  + `sibyl-equities-v8c-canary` (`.timer`/`.service`) scored the already-**demoted**
  `equities_v8c_shadow` past a passed `SOAK_END_DATE=2026-05-21` (the canary's
  one-shot `Persistent=false` timer had been dead since then). The live shadow
  (`equities_v8_use_meta_features`) is driven by the autopilot canary, not these.
  Disabled + removed on gmk (both scopes) and dropped from `deploy/systemd/`.
  Concurrently deduplicated 6 cross-scope **double-fire** units (incl.
  `dx-festina-writer`, `tournament-rank`/`-materialize`, `hypothesis-to-tournament`,
  `ingest-equities`) by disabling the legacy user-scope copies — gmk drift audit
  now reports `double_fire: 0`, `orphan_installed: 0`.

### Fixed

- **Cumulative-trials selection-bias count.** The tournament's DSR `n_trials`
  and Šidák auto-promote bar now count the flywheel's *cumulative* challenger
  search (monotonic `TournamentState.cumulative_trials`), not just the ≤10
  currently-active challengers — so a continuously-searching, loser-pruning loop
  is no longer under-penalized for multiple testing. (v1.1 integrity block.)

- **Honest tournament DSR sample size.** `compute_leaderboard` now feeds the
  Deflated Sharpe Ratio the effective number of independent *rounds* (deflated
  for forward-label overlap via `effective_sample_size`) instead of the sum of
  per-round ticker counts, which overstated `n_observations` by ~1000x and made
  the overfitting gate far too lenient. (v1.1 integrity block, piece C.)

- **Equities walk-forward purge gap.** `_walk_forward_split` now inserts a
  calendar-day embargo (`ceil(target_horizon_days * 7 / 5)`) at the walk-forward
  seams so a sample's forward-return label window cannot overlap a downstream
  evaluation period. The **train→val** purge is effective for the production v7
  preset (252-day horizon → 353-day embargo) and removes the dominant
  overlapping-label leakage that inflated the reported equities IC and the
  early-stopping decision; reported walk-forward metrics will shift to their
  honest (lower) values on the next retrain. The **val_cal→test** purge is
  active only when the embargo is narrower than the validation window; for the
  v7 252-day horizon it cannot be satisfied at all (the embargo exceeds the
  1-year val window), and that case now **raises** rather than falling through
  — see the next entry. (v1.1 integrity block, piece A.)

- **The val_cal→test purge fails closed (#2185).** When no calibration row can
  survive the embargo, `_walk_forward_split` used to log
  `"keeping it unpurged"` and return the leaky set. Under the production
  geometry (252-trading-day horizon → 353-calendar-day embargo, `val_years=1`,
  `val_cal` = the *later* 40% of val) that fallback was the only reachable
  branch, so the purge was **vacuous**: measured on a 40-ticker × 4-year panel
  it returned 4160/4160 (100.0%) calibration rows whose label window reached
  the test period, while reporting success. It now raises
  `PurgeInfeasibleError` naming the geometry, and a post-condition
  (`_assert_val_cal_purged`) independently verifies that the surviving rows are
  clean, non-empty, and still index-aligned with their labels — the
  calibration fit consumes `X_val_cal`/`y_val_cal` positionally, so a mask
  applied to one and not the other would silently calibrate against the wrong
  labels. Widening the val window (`val_years=3` at horizon 252) makes the
  purge feasible: 0/2440 overlapping in the control. **No recorded v7/v8 metric
  changes**: in `mode="cross_sectional"` (every v7/v8 preset) no calibration
  map is fit, so `y_val_cal` was never trained on — the leak channel was latent,
  not live. The `val_es`→test seam, which *is* live (early stopping), is a
  separate defect tracked in #2143 and is **not** fixed here. Making the purge
  feasible for the production geometry is a modeling change requiring a paired
  retrain and gate, tracked as Follow-up 0 of
  `docs/superpowers/plans/2026-06-15-v1.1-purge-gap.md`.

---

## [1.0.0] — 2026-06-15

**Theme:** v0.4.0's 7-domain autonomous platform → GA-grade operations.
The 30-day production soak ran on gmk while the release machinery became
mechanical (`just release-check` runs all 12 ADR-006 gates), the learning
flywheel started actually spinning per-domain (settlement pollers fueling
binary tournaments), the derivatives layer grew its Phase-3 D0 hedging
substrate (Intent-Ack wire contract, canonical book, net-Greeks caps),
dashboards switched to money-truth sources, and the autonomous dev loop
(TODOS → dispatch → PR → safe-path auto-merge) took over routine work.

**674 commits, 3,313 files changed, +188K / −274K lines** across ~3.5 weeks
(v0.4.0 2026-05-16 → cut).

### By the numbers

| | v0.4.0 | v1.0.0 | Δ |
|---|---|---|---|
| Domains | 7 | 7 | — |
| Exchanges | 6 | 6 | — |
| Python source files | 946 | 1,075 | +129 |
| OCaml lib+test files | 199 | 225 | +26 |
| R files | 39 | 43 | +4 |
| Source LOC | ~302K | ~347K | +45K |
| Unit tests collected | 19,902 | 22,516 | +2,614 |
| Integration tests | 613 | 613+ | — |
| Alembic migrations | 19 | 36 | +17 |
| Deploy systemd units | 294 | 407 (224 system / 183 user) | +113 |
| ADRs | 5 | 15 | +10 |
| Models in registry | 99 (JSON) | 148 (PG is SoT, ADR-011) | +49 |
| Research items | 407 | ~408 | +1 |
| DL experts (ADR-005 §5 count gate) | 0 | 5 (v17 cohort) | +5 |

### Added — GA release machinery (ADR-006)

- **`just release-check`** (#816). `scripts/verify_release_criteria.sh`
  runs all twelve C-criteria verification checks and prints a
  PASS/FAIL/WARN/SKIP scorecard; gmk-side halves ssh-wrap and SKIP when
  unreachable (never fake-PASS). ADR-006 C2/C3/C4/C6/C7 verification
  cells de-drifted to mechanically checkable forms.
- **Env backup split — postmortem P1-5 closed** (#817). Borg archives a
  0600 root:root mirror (`/etc/sibyl/env.backup-only`, refreshed
  sync-on-backup) and excludes the runtime `/etc/sibyl/env` (0640
  root:sibyl) whose chmod caused the 2026-05-13 102-unit outage.
  Restore runbooks gained the recreate-runtime-copy step.
- **GA gate de-drift.** Created the `incident-p0`/`incident-p1`/`P1-C`
  labels that C4/C5 query — they were absent, so those gates passed
  vacuously. C5's mtime-based check → filing-date + incident-issue query.
- **`/api/portal/v1_release_clock`** — C4 halt-streak + C5 soak-day
  dashboard card; the release-check script reads it for the C4 gate.

### Added — Flywheel actually spinning (WS-FLY + ADR-005 wiring)

- **Continuous-PnL strategy tournament** (#793). `StrategyTournament`
  (PSR/DSR-scored) + `MtmAnomalySubscriber` + MTM producer — futures/
  commodity strategies and hedgers (CVaR-reduction-vs-baseline) now
  compete like binary-domain challengers.
- **Per-domain settlement poller** (#812). `settlements.jsonl` →
  `validator_outcomes` per domain; fixed the 0-rounds gap that left 6/7
  binary tournaments starved (economics ic=None → 0.4327 with n_obs=44
  in prod on deploy day).
- **Real settlement stats in the ADR-005 §5 gate** (#805) and
  **insufficient_rounds vs below_brier_threshold** distinction in the
  stacker gate (#807) — the autonomy gates now evaluate real data and
  HOLD for the right reasons.
- **Atomic calendar-roll PairedExecutor** (#794) + **N-book orchestrator
  sleeves with per-sleeve PnL attribution** (#795).
- **Autonomous dev loop** (#626/#728/#731/#742). TODOS.md `(auto-dev)`
  tags → PG dispatch queue (SKIP LOCKED) → rate-limit-resilient headless
  claude → `just pre-push` → PR → safe-path auto-merge; event-driven
  listener + idle-time reconcile that reruns CI flakes and escalates
  genuine failures.

### Added — Derivatives: futures Phase 1 + options Phase 3 D0 (ADR-003/ADR-012)

- **Futures domain plugin Phase 1** (#791/#792). CME contract parser +
  multiplier-aware notional caps; MESM26 ledger-contamination containment.
- **Commodity/FX TSMOM paper sleeve** (#776, Workstream B) and **5
  dormant weather strategies wired + forecast feeder** (#786, Workstream C).
- **Phase 3 WS-D D0 hedging substrate** (#796–#802): canonical position
  Book Manager (one writer, atomic+monotonic, Greeks-derived-on-read) +
  IPC fault-injection gate; `OptionIntent`/`OptionAck` wire contract with
  byte-for-byte OCaml↔Python parity; `OptionExecutionEngine` Intent-Ack
  consumer (idempotency/TTL/stale-spot/risk gates, never-silent acks);
  `MultiLegOptionLimitChecker` net-Greeks cap per `leg_group_id`;
  Greeks-aware stress gate (IV-spike/smile-rotation/term-shift/corr-break
  + hedging-efficiency, the deep-hedger D4 prerequisite).
- **Deep-hedger cross-domain glue** (ADR-012): fail-closed deploy gate —
  evaluated honestly and currently HOLDing (NN −9.8% CVaR vs analytical
  baseline; no production weights ship until the gate passes).

### Added — Registries, ledger, observability

- **ADR-011 registry → PG cutover.** gmk runs
  `SIBYL_REGISTRY_BACKEND=pg`; PG is the source of truth,
  `models/registry.json` is gitignored and regenerated via
  `sibyl model export-json`; 148 models + 405 research items backfilled;
  live-order path is `model_dir`-pinned (registry-independent).
- **ADR-013 mark-to-market paper ledger** hardening: residual ledger
  emitters (#782), boot-time shadow self-heal (#780), drifted-shadow-log
  reseed tool (#772), `reconcile_on_boot` folds the real book id (#781).
- **Sentry error reporting with secret scrubbing** (#814). DSN-gated
  no-op, lazy-import fail-soft init from `configure_logging()`, recursive
  case-insensitive scrubber with a Sibyl-specific secret deny-list.
- **Unified dashboard NAV** (#659) + **money-truth fixes**: equities
  books read the value ledger, not the $0 residual (#811); positions page,
  mark_cents MTM, PublicReconciler (#586–#595).
- **OpenClaw operator skills** (#774/#775) — recs/perf/research/models/
  greeks, auto-discovered, read-only, Telegram-shaped.

### Added — Models (v17 DL cohort + autopilot backtesters)

- **Crypto v17 DL cohort** — TFT, Mamba (SequenceNormalizer fix #598),
  iTransformer, KAN, WaveNet → `count_dl_experts` 0→5, opening the
  ADR-005 §5 COUNT gate (281/5 passes); skill gates still hold (correct).
- **NHL/MLB/economics autopilot backtesters** (#726, F11) — real
  walk-forward backtesters in the retrain loop (was NO_BASELINE);
  shared `backtesting/winprob.py`; `_load_data` fails loudly for
  PG-backed domains.
- **MLB real-data retrain** (#765) — root cause was `train_mlb.R`
  hardcoding the dev DB; real posterior promoted (blend 0.4).

### Changed

- **ADR renumber (2026-06-02):** resolved two number collisions — deep-hedger
  unfreeze `ADR-006 → ADR-012`, canonical paper ledger `ADR-009 → ADR-013`.
  `ADR-006` now unambiguously = v1.0 GA Readiness, `ADR-009` = cross-language
  differential testing. Added `docs/adr/README.md` (index + numbering convention).
- `pyproject.toml` → `0.4.1-dev` — restores the `docs/RELEASE.md` §6 next-`-dev`
  invariant between releases.
- **Equities shadow rotation:** `equities_v8c` demoted;
  `equities_v8_use_meta_features` promoted to `shadow_production`
  (IC=0.158, IR=1.221, PBO=0.0). v8 stacked levers
  (residualize+rank-normalize+meta, all three) empirically degrade vs v7
  (−21% rank_ic) — forensic at `data/equities_v8_levers_forensic.md`;
  defaults stay False.
- **Tournament IC metric** (#567/#818): `score_round_for_challenger`
  reports the trainer's sector-neutral/vol-adjusted rank_ic (v7≈0.139
  scale) instead of raw-return Spearman (≈0.02 scale); soak rows carry
  `metric` provenance and consumers never average the two scales.

### Fixed

- **Kill-switch `trigger_reason` lost across restarts** (#806). The
  checkpoint round-trip dropped it → `reconciliation_escalation`
  auto-clear (#668) was dead after any restart → halts latched (the 19h
  NHL/Weather episode, see Hardening). Reason now persists; recon
  latches self-clear again.
- **Equities v7 served 28% of its feature importance as NaN** —
  `gkx_*` block computed only at train time; shared
  `compute_gkx_features` + one `build_feature_row` assembler for
  trainer/scorer/Festina (#548/#559/#560).
- **v8c soak pipeline rot (E1-OP-2)** — the soak expected directional
  fills that equities never produces; rewritten to offline walk-forward
  IC with absolute-skill canary gates (#534/#538).
- **Crypto scalar-bracket mis-spec** — Kalshi crypto events are a
  mutually-exclusive partition (tails + between-brackets), not
  independent thresholds; remediation + cohort flywheel (#621/#648/#654).
- **Reconciliation**: retired the obsolete `equities_alpaca` target +
  hardened the escalation guard (escalation_exempt both directions,
  balance_clean, `_broker_leg` staleness) (#813); flat $1 balance
  tolerance → equity-relative (#584).
- **CI test-gating gap** (#743) — the matrix silently dropped ~524 tests
  (`tests/unit/dispatch` et al.); self-correcting ignore-list lint added;
  `SIBYL_DEVICE=cpu` kills the GPU flake class.
- **Weather sigma non-finite ensemble guard** (#778); **R-worker CI
  trilogy** (#759/#763/#767); **integration gate on a real psycopg2
  connect** (#769); **per-module timeout(120) for Rscript/torch import
  flakes** (#629).
- **Equities retrain pushed model dirs to `origin/main` from prod** (#938)
  — the Phase-4 `auto_commit` `git push`ed the model dir after a successful
  train+promote and died exit-128, ticketing the digest; dropped the call
  (PG is the registry SoT, ADR-011). Same PR raised the MLB retrain
  `TimeoutStartSec` 30m→2h (feature extraction overran). NFL retrain
  offseason empty-val-split clamp (#934); copy-trade silent IPC-sync
  failure now logged (#935). Autodev follow-ups: all post-training
  bookkeeping non-fatal (#941), MLB extraction journal heartbeat (#942),
  train triage-doc + seasonal-clamp regression test (#943).

### Security

- **pip-audit in CI** (#752) — `--no-emit-project` (the nightly was
  false-green); immediately caught the idna CVE.
- **Safe-merge guardrail** (#754) — `just safe-merge` gates `gh pr merge`
  on green required checks (branch protection is tier-gated on private
  repos; this is the client-side mitigation).
- **ChatOps file-credential leak class closed** (#678 follow-ups) +
  XSS structural linter for infra-JS sinks.
- **Sentry secret scrubbing** (#814) — exchange/LLM/DB secret names
  redacted from events including exception stack-frame locals.

### Hardening — soak-window anomalies (C5 honesty record)

The 30-day C5 window (2026-05-16 → cut) had **zero P0/P1 incidents**
(no postmortems filed, no incident-labeled issues). Two paper-side
anomalies occurred and are recorded here deliberately — both were
diagnosed, fixed, and judged non-incidents (no capital at risk, no
production outage); documenting them keeps the soak record honest:

- **19h reconciliation-escalation latch (2026-06-05→06).** NHL/Weather
  paper traders halted on a `reconciliation_escalation` false positive
  and stayed latched because the kill-switch checkpoint round-trip
  dropped `trigger_reason`, killing the #668 auto-clear across restarts.
  Root cause fixed in #806, deployed 2026-06-06; trading resumed.
  Paper-only; the trap class now has a regression test.
- **MESM26 paper-ledger contamination.** Futures shadow-accounting drift
  from a contaminated MESM26 leg; contained in #792 (excluded residual,
  ledger soak green). Shadow accounting only — no money at risk; not
  related to the recon halts above.
- **Service-failure-digest over-ticketing spiral (2026-06-13/14).** A flood
  of OPS_TICKETs (#1734→#1787) traced to gmk running stale digest code
  (deploy lag outran the daily oneshot), not new failures. The digest now
  judges oneshots by `Result` not age, synthesizes honest Result-based +
  cross-scope-phantom cause_hints, and skips not-found phantoms
  (#917/#919/#920/#927/#932/#933/#936); post-deploy the entire
  false-positive class drained (digest would-ticket=0). Operator hygiene
  only — no capital at risk, no production outage.

Carried from the 2026-05-25 snapshot: halt-panel PG join (P0-A),
ibgateway `Restart=always` (P0-B), stat-card.js delta escape XSS (P0-C),
v8c canary absolute venv python (#358), `SIBYL_DATA_DIR` lazy resolution
(#364), deploy-aware watchdog flap suppression (#779).

### Infrastructure

- **8-runner gh-actions pool** (`gmk-nucbox-{1..8}`) with per-runner
  `OPAMROOT`/`OPAMTMP`; multi-runner cache keys scoped by `runner.name`.
- **Post-merge stale-daemon auto-restart** on gmk
  (`scripts/restart_stale_daemons.sh`, staggered, soak-safe) — persistent
  daemons no longer run stale code after `git pull`.
- **Parallel-session worktree discipline** — primary checkout is
  git-read-only via PreToolUse guard; per-session worktrees with
  pre-commit/pre-push guards; Rule 0 (can't remove the worktree you're
  in, #733/#737); native fast pre-push ruff gate.
- **Borg external backup layer** on `/mnt/sibyl-external` (916 GB ext4,
  `nofail` automount) + per-arch transient systemd units for v17 cohort
  training (`MemoryMax=30G`).
- **~94 dependency bumps** rolled up via dependabot (semver-major held:
  pandas 3.x blocked by river's `<3` pin).
- **No-prefix worktree git commits** (#944) — the PreToolUse guard resolves
  the git command's *effective* worktree (`git -C <path>` / `cd <path> &&`)
  so worktree commits run without a `SIBYL_ALLOW_MAIN_GIT=` prefix while the
  primary checkout stays read-only (41/41 guard regression tests); also
  closed a latent hole where a `-C <path>` token let `git -C <main> commit`
  slip the block. `block-sed` hook relaxed to in-place-only;
  `new-claude-session.sh` defaults to `origin/main` + fetch. Local launchd
  post-cut gmk-deploy job (gated on the `v1.0.0` tag).

### Documentation

- **20 directory READMEs** (#803/#810) + threshold-based Project
  Organization policy (READMEs only for subsystems, not leaf dirs);
  root README/CLAUDE.md refresh; `migrations/` + `tools/` READMEs.
- **KEY_CLASSES.md + module map** post-merge syncs for hedging/flywheel
  (#808); models registry README + cleanup policy refresh (#804).
- **Runbooks**: ADR-011 registry-PG cutover, ADR-013 MtM ledger,
  unit-drift cleanup, cross-domain priors, restore-from-backup env-split
  step (#817).
- **ADR-017** (options strategy taxonomy — amends ADR-002 §1: market-making
  + naked-long-vol-into-events stay retired; equity-option overlays +
  defined-risk relative-value vol become paper-soak-gated) + **ADR-018**
  (volatility strategy suite roadmap) (#939); ADR index refreshed.

### Deferred to v1.1

Per ADR-006 §C2/C3, every box still open in `TODOS.md` at the cut is a
documented 1.1 commitment. Headliners: PPO RL execution agent + deep
hedger NN production weights (fail-closed gates hold until skill
thresholds pass), `MIN_PROMOTE_IC` re-pin on the adjusted scale (≥8
adjusted rounds), `portal_routes.py` split continuation, branch
protection via GitHub Pro (C8 waiver strike), xlang exotic-pricer parity
extensions (ADR-010), Festina producer roadmap decision (D17),
earnings-aware equity-option overlay (ADR-018 P1, #940 drafted), the
`models/` runtime-artifact untrack (423 tracked files — the gitignore-drift
behind #938), and the volatility-strategy soaks (ADR-018 P2–P4: VRP,
dispersion, gamma-scalp).

---

## [0.4.0] — 2026-05-16

**Theme:** 6-domain paper-trading system → 7-domain autonomous trading
platform with Festina equity-investing as canonical production strategy,
multi-domain fanout, OCaml derivatives engine, and full production
hardening after the 2026-05-13 multi-domain outage.

**1,915 commits, 12,236 files changed, +1.7M / -252K lines** across ~3 months.

### By the numbers

| | v0.3.0 | v0.4.0 | Δ |
|---|---|---|---|
| Domains | 6 | 7 (+Equities) | +1 |
| Exchanges | 2 (Kalshi, Polymarket) | 6 (+Alpaca, Kraken, IBKR, Public.com) | +4 |
| Python source files | 227 | 946 | +719 |
| OCaml lib+test files | 0 | 199 | +199 |
| R / SQL / Stan files | 39 / 3 / 5 | 39 / 7 / 6 | +0 / +4 / +1 |
| Source LOC | ~61K | ~302K | +241K |
| Test LOC | ~60K | ~301K | +241K |
| Unit tests collected | 4,081 | 19,902 | +15,821 |
| Integration tests | 58 | 613 | +555 |
| Risk layers | 6 | 7 (+PredictionQualityGate) | +1 |
| Alembic migrations | 7 | 19 | +12 |
| Deploy systemd units | 8 | 294 | +286 |
| ADRs | 1 | 5 | +4 |
| Models in registry | 8 | 99 | +91 |
| Audit-trail event types | 0 | 9 | +9 |
| Trained production models | 2 | 7 | +5 |
| Research items | 38 | 407 | +369 |

### Added — Equities (7th domain) + Festina operating mode (ADR-002)

The canonical production strategy as of v0.4.0:

- **Equities v7** — LightGBM LambdaRank cross-sectional ranker, 252-day horizon, 97/497 features, **Rank IC=0.139, IR=1.056**. Frozen for production; `LiveTrader(mode='production')` reads only v7.
- **Festina operating mode** (ADR-002) — Weekly Tuesday cadence, conviction composite over 6 weighted signal sources (accumulation 0.37, dark pool 0.16, analyst 0.16, options flow 0.13, fundamentals 0.13, insider 0.12), shadow portfolio for execution-alpha measurement, HOLD/WATCH/TRIM/EXIT interactive gate. Implementation: `src/sibyl/trading/festina/` subpackage with ConvictionComposite, ConvictionAllocator (SLSQP), plan_orders, FestinaRunRepository, FestinaShadowPortfolio.
- **Equities v8c shadow soak** — 102 features, IC=0.112, IR=1.106, 4-week paper validation against v7 (since 2026-04-23). Cannot auto-promote to live; requires operator `/promote_from_shadow` + full 6-metric gate.
- **20 UW API endpoints + 19 FMP endpoints** wired (institutional, ETF, insider, dark pool, options flow, analyst signals)
- **ValuePortfolioBuilder** + walk-forward backtester + factor-timing + ownership-signal modules
- **Claude LLM analyst** integration

### Added — Multi-domain fanout (ADR-004)

All 7 domains run autonomous paper-trading flywheels. Per-domain promotion gradient: paper → shadow is autonomous, shadow → live requires operator approval + 4-week soak + 100+ settlement events + manual reconciliation.

### Added — Autonomous learning loop (ADR-005)

Settlement events drive: settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow, all without daily operator supervision. Only live capital allocation requires `/promote_from_shadow`.

- `SettlementBus` → `PgEventBus` (PG-persisted, LISTEN/NOTIFY cross-process delivery, 200-event startup replay)
- `AnomalyToTicketSubscriber` — turns settlement losses / drift / flash-crash / alpha decay into research_queue tickets
- `EquityTournament` with walk-forward IC scoring
- `weekly_lessons_synthesis` (Sun 12:00 UTC) — auto-enqueues HYPOTHESIS tickets
- `LessonsStore` — cross-side mac↔gmk knowledge store (migration 011)

### Added — Futures overlay (ADR-003)

ES/MES on IBKR with TSMOM + beta overlay, phased rollout. `PortfolioOrchestrator` allocates at `futures_share=0.30` default alongside Festina at `equity_share=0.70`.

### Added — Exchanges (Alpaca, Kraken, IBKR, Public.com)

- **Alpaca** — API key auth, REST client, fractional shares, paper mode, options chain/snapshot/order
- **Kraken** — HMAC-SHA512 nonce auth, public/private rate limiting
- **IBKR** — Socket auth to IB Gateway, equities/CME futures/ForecastEx, bare-metal IB Gateway 10.45 + IBC 3.23.0 on gmk under Xvfb, IbkrConnectivityMonitor with GREEN/YELLOW/RED hysteresis
- **Public.com** — Primary brokerage, commission-free, SDK-wrapped via `publicdotcom-py`, equities/options/crypto/ETF/bonds

### Added — OCaml DX engine

199 files, 1,131 tests across 82 suites. Derivatives pricing + Greeks + edge harvesting + execution algorithms; runs alongside Python via file-based IPC at `/tmp/sibyl-dx/`.

- **Pricing**: Black-Scholes, SVI, SABR, Heston, Rough Heston
- **Strategies**: delta hedge, deep hedger (Bühler et al. 2019 NN policy + analytical fallback), vol arb, Avellaneda-Stoikov market maker, edge harvester (IPC-fed contract edges), arb executor (cross-exchange Kalshi↔Polymarket), copy trader (Polymarket wallet mimicry)
- **Exchange**: Deribit REST+WS+HMAC, Alpaca REST, Kalshi REST, Polymarket CLOB REST
- **Risk hierarchy**: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate
- **Flash crash**: Composite CUSUM+VPIN+spread blow-out detector, auto-trips kill switch with 600s cooldown
- **Regime**: Two-axis (direction × volatility) state, 3×3 multiplier adapter, IPC-primary with native fallback

### Added — ChatOps × Portal integration

- **chat_actions** PG-backed action queue (5 kinds × 5 statuses, atomic SQL guard)
- 5 Telegram approval flows (HALT/STATUS/GATE/PROMOTE/TRADE)
- voice/photo intake → research_queue
- Playwright scrapers
- 8-endpoint portal under `/api/portal/chatops/*`
- Bloomberg-density `chatops.html` (4-pane, /ws/live live updates)
- Migration 010: PG LISTEN/NOTIFY for cross-process state-change fan-out
- **OpenClaw**: Telegram bot @sibyl_gmk_bot routes to claude CLI (Max plan)

### Added — Risk hierarchy expansions

6 → 7 layers: PredictionQualityGate sits as a pre-signal quality chokepoint (data freshness, feature completeness, dead zone, expert health). Plus `should_trade` fail-closed, kill switch vol scaling + velocity trigger + sibyl_events persistence, settlement bus retry + cross-process trace_id, IPC staleness hardening, scale-factor caps, group Kelly hard cap, order-gateway circuit breakers, heartbeat dead-man's switch.

### Added — 9-type audit trail + trace_id propagation

- `AuditTrail` — Append-only `data/audit/trading_audit.jsonl`, fsync per write, 9 event types (SIGNAL, RISK_CHECK, ORDER_SENT, ORDER_FILL, ORDER_REJECTED, SETTLEMENT, KILL_SWITCH, OPERATOR_OVERRIDE, MARKET_SNAPSHOT), all wired into LiveTrader
- Trace-ID propagation: LiveTrader binds UUID per poll cycle → re-binds on fill callback → structlog `merge_contextvars` → TradeLogger auto-injects → `PgEventBus._serialize_settlement` carries trace_id through PG seam (closes audit R-P1-1)
- `LogQueryEngine` — DuckDB `read_json_auto()` over JSONL, predicate pushdown, `sibyl logs trace <id>` CLI

### Added — Production infrastructure

- **gmk NucBox** deployment: 294 deploy units (215 system + 79 user)
- **IBKR Gateway** end-to-end: bare-metal IB Gateway 10.45 + IBC 3.23.0 under Xvfb (no Sway needed); IbkrConnectivityMonitor with 60s TCP+ib_async+accounts probe + webhook + dashboard card
- **8-runner gh-runner pool** for self-hosted CI
- **Borgbackup** to TrueNAS via Tailscale (Tier 4 hardening)
- **Cloudflare Tunnel** for sibyl.oldham.io dashboard access
- **Ops dashboard** at port 8271 with two-layer Bearer+X-API-Key auth, 13 section pages, 21+ `/api/*` endpoints
- **Structured webhooks** — 8 event types
- **Daily reconciliation** at 6 AM ET
- **5-domain Bayesian experts** (R/Stan integration)

### Hardening — 2026-05-13 multi-domain outage RCA

Unattended kernel-upgrade reboot exposed 3 latent fragilities (env-file 0640→0600 perm regression, missing claude/node binaries, ibgateway clean-exit bypassing Restart=on-failure). Postmortem at `docs/postmortems/2026-05-13-multi-domain-outage.md` with 14 action items P0-P2. 6 new integration test files act as executable audit:

- `tests/integration/dashboard/test_endpoint_smoke.py`
- `tests/integration/data/test_heartbeat_writer_coverage.py`
- `tests/integration/risk/test_kill_switch_recovery.py`
- `tests/integration/broker/test_ibkr_probe_states.py`
- `tests/integration/settlement/test_settlement_stream_health.py`
- `tests/integration/ops/test_env_file_readable.py`

### Hardening — 2026-05-14 dashboard re-audit + 12 follow-up PRs

8-workstream multi-agent audit at `docs/audits/2026-05-14/`. 12 PRs closing P0/P1 items in 12 hours:

- **#87** audit deliverable; **#89 / #92 / #93** halt panel `sibyl_events` join cascade (fixed the "4 latched halts, reason=auto_halt, halted_at=null" production symptom); **#90** ibgateway Restart=always; **#94** alpha-decay time-bomb test fix; **#98** OCaml opam metadata (CI red-on-every-PR for 1+ week → green); **#101 / #102** audit cleanup + IBKR test API-drift rewrite; **#103** TODOS session entry; **#108 / #109 / #111** repo security (dep CVE bumps, Actions SHA pins, gitleaks); **#123** reconciler positions refresh (P1-C — the actual cause of daily halt re-trips since 2026-05-11)

### Security

- 5 HIGH dependabot advisories closed: urllib3 2.7.0, python-multipart 0.0.28, mako 1.3.12
- GitHub Actions SHA-pinned (21 `uses:` lines across 3 workflows)
- gitleaks pre-commit hook + CI gate (replacement for GHAS-gated secret scanning push protection)
- Settings: `delete_branch_on_merge=true`, squash-only merging

### Models — Equities v7 production + 4 candidates

- **Crypto v16b** (53 ft, 84.49% acc, 0.934 AUC)
- **NFL v3** (418 ft, 61.8% acc)
- **Equities v7** (97 ft, IC=0.139, IR=1.056, LightGBM LambdaRank 252d) — canonical production
- **Equities v8c shadow** (102 ft, IC=0.112, 4-week soak since 2026-04-23)
- **Economics Bayesian v3** (15 ft, Rhat 1.004)
- **MLB v1, NHL v1** (+ NHLFuturesModel for Cup/conference/division via Elo + 10k MC bracket)
- **Weather v2** (bias-corrected GFS, 42 features, 31 ensemble members)

99 total registry: 6 prod / 1 shadow / 4 candidate / 37 experimental / 51 deprecated. Retention policy at `models/CLEANUP_POLICY.md`.

### Documentation

- 5 ADRs (001 exception discipline, 002 Festina, 003 futures overlay, 004 multi-domain fanout, 005 autonomous learning)
- 2 audit deliverables (`docs/audits/2026-05-02/`, `docs/audits/2026-05-14/`)
- 1 outage postmortem (`docs/postmortems/2026-05-13-multi-domain-outage.md`)
- `TODOS.md` — append-only operator-visible todo list
- `docs/RELEASE.md` — release process (this release's process)
- `CHANGELOG.md` — this file
- `~/.claude/plans/vast-sniffing-hickey.md` — 0.3 → 0.4 → 1.0 path

### Deferred to v1.0 or later

Per the v1.0 acceptance criteria in `~/.claude/plans/vast-sniffing-hickey.md`:

- P0-C `settings.html` stored-XSS sweep (likely fleet-wide via `StatCard.render`)
- P1-5 `/etc/sibyl/env` split into env.secrets + env.config
- P1-8 ibgateway pre-IB-protocol-exit timer (PR #90's `Restart=always` covers the crash path only)
- ADR-006 v1.0 GA readiness criteria document
- Branch protection on `main` (requires GitHub Pro, operator decision)
- OpenAPI spec drift fix (8 routes missing from `docs/api/portal_openapi.yaml`)
- Soak window: 30+ days on gmk without P0/P1 incident

### Operator follow-ups (gmk)

- `ssh gmk; claude login` to refresh OAuth (unblocks `sibyl-daily-digest.service`)
- `borg init` on gmk (unblocks `sibyl-borg-backup.service`)

---

## [0.3.0] — 2026-02-23

**Theme:** 2-domain prototype → 6-domain production-grade trading system.
111 commits, 479 files changed, ~88K lines added.

### By the numbers

| | v0.2.0 | v0.3.0 | Δ |
|---|---|---|---|
| Domains | 2 (NFL, Crypto) | 6 (+Economics, MLB, NHL, Weather) | +4 |
| Source files | ~80 | 227 | +147 |
| Source LOC | ~25.9K | ~61K | +35K |
| Unit tests | 1,259 | 4,081 | +2,822 |
| Risk layers | 3 | 6 | +3 |
| Strategies | 5 | 8 + ensemble | +3 |
| Trained models | 2 | 8 (2 prod) | +6 |

### Added — Domains
- **Economics** — Rule-based model using 17 FRED features. Threshold-based logic; no ML required.
- **MLB** — 6 PostgreSQL tables, MLB Stats API + Statcast ingestion, 6 sub-feature extractors (~80 features), XGBoost win/spread/total models with Platt calibration.
- **NHL** — 5 PostgreSQL tables, NHL Stats API ingestion, 7 sub-feature extractors, XGBoost win/puck_line/total, Elo ratings.
- **Weather** — Bias-corrected GFS forecasts for KXHIGH/KXLOW/KXSNOW contracts. Open-Meteo + NWS, per-city/season bias correction.

### Models — Crypto evolution v2 → v6
Crypto model iterations to production at v6 (36 features, 80.8% acc, 0.893 AUC). Microstructure features (IBS, skewness, SMA cross), 5-seed diverse ensemble (XGBoost + LightGBM + CatBoost), 3-param beta calibration, DirichletStacker (ML + BS + options-implied), MetaLabeler profitability gate. Feature pipeline grew 28 → 80 features (36 surviving prune).

### Added — Online learning system
End-to-end settlement-driven loop:
- `SettlementBus` — pub/sub for settlement events with 6 subscribers
- `BayesianCalibrationTracker` — per-decile Beta posteriors
- `CalibrationDriftDetector` — ADWIN-based drift monitor
- `DriftGate` — risk layer scales positions 0.5× on calibration drift
- `PerModelTracker` — per-domain accuracy, Brier, P&L with Beta posteriors
- `BayesianRefitTrigger` — recommends model retrain when accuracy degrades
- `DirichletStacker` — online responsibility-weighted ML + BS expert combination
- `AdaptiveConformalPredictor` — online α adjustment for prediction intervals

### Added — Risk
3 → 6 layer hierarchy: KillSwitch + PositionLimits + LiquidityGate + FeatureHealth + CVaRGate + DriftGate.

### Infrastructure
8 systemd units, post-receive hook, bootstrap script, PG tuning. Git-push-to-deploy via `git push prod main` with smoke test + atomic symlink swap.

---

## [0.2.0] — 2026-02-15

**Theme:** First multi-domain release. NFL + Crypto paper-trading prototype.

### Added — Domains
- **NFL** — XGBoost game-level model (62.9% win accuracy, 0.691 AUC), Elo+Monte Carlo futures model. 19 PostgreSQL tables, 8 sub-feature extractors (418 features).
- **Crypto** — Black-Scholes digital option baseline + XGBoost ML model. 28-feature extractor, Binance OHLCV pipeline (parquet-backed).

### Added — Trading infrastructure
- **Exchanges**: Kalshi (RSA-PSS auth) + Polymarket (HMAC-SHA256 auth) — live clients + paper client.
- **Strategies**: Directional, Market Maker, Hybrid, Arbitrage, Stat Arb — domain-agnostic via DomainRegistry routing.
- **Risk**: Kill switch, drawdown monitor, position limits, feature health checks (3 layers).
- **Execution**: Paper trading with PaperPriceFeed, reconciliation, price feed.

### Quality
- 1,259 unit tests + 45 integration tests (all passing)
- mypy: 0 errors, ruff: 0 errors
- ~25.9K LOC source, ~20.4K LOC tests
