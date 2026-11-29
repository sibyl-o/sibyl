# Autopilot

Scheduled jobs that close the model lifecycle — **train → candidate-eval →
auto-promote** — without operator intervention. This is the mechanical
expression of **ADR-005** (`docs/adr/005-autonomous-multi-domain-learning.md`):
paper → shadow promotion is autonomous; shadow → production is time-gated; and
allocation of **live capital** stays behind an explicit operator
`/promote_from_shadow` sign-off (ADR-005 §4, ADR-004 §7).

The flywheel that *feeds* the autopilot (settlement → anomaly → research_queue →
tournament → leaderboard) lives in `learning/` and `research/`. This subpackage is
the downstream half: it takes whatever the trainers produce, scores it
head-to-head against current production, and flips registry status when the gates
pass.

## The loop

```
                        ┌──────────── weekly (Sun 02:00 UTC) ────────────┐
                        │                                                │
   sibyl autopilot retrain --all                                        │
                        │                                                │
                        ▼                                                │
   ┌─────────────────────────────────────────────────────────────────┐ │
   │ run_once(domain)                                                  │ │
   │   1. train candidate          (_TRAIN_COMMANDS subprocess)       │ │
   │   2. detect new model_id      (diff vs pre-known registry ids)   │ │
   │   3. no production yet?  ──▶  register candidate as production    │ │
   │   4. walk-forward backtest     prod vs candidate                 │ │
   │   5. promotion_gate.decide()                                     │ │
   │        ├─ canary gate:   beat prod by ≥ min_improvement_pct on   │ │
   │        │                  ≥ 2 of {ic, sharpe, hit_rate}, and no  │ │
   │        │                  regression > 2× threshold on any       │ │
   │        └─ overfitting gate: DSR ≥ 0.5 (Deflated Sharpe);         │ │
   │             PBO < 0.5 when n_trials>1; equities FAILS CLOSED      │ │
   │             when n_observations/n_trials missing (ADR-021 P0c)    │ │
   │   6a. PROMOTE  ──▶  registry.promote(cand, "shadow_production")   │ │
   │   6b. REJECT   ──▶  registry.deprecate(cand)                     │ │
   └─────────────────────────────────────────────────────────────────┘ │
                        │                                                │
                        ▼                                                │
            status = shadow_production  ◀── soak ≥ min_shadow_weeks ─────┘
                        │
                        │  daily (06:00 UTC)
                        ▼
   ┌─────────────────────────────────────────────────────────────────┐
   │ canary_check(domain)                                              │
   │   - shadow younger than min_shadow_weeks?  ──▶  HOLD             │
   │   - shadow's canary_metric > production's?  ──▶  PROMOTE         │
   │       registry.promote(shadow, "production")                     │
   │   - else                                    ──▶  HOLD            │
   └─────────────────────────────────────────────────────────────────┘
                        │
                        ▼
            status = production   (registry status only)
                        │
                        ▼
        live capital allocation  ──▶  STILL operator-gated
                                       (/promote_from_shadow, ADR-005 §4)
```

## Layer 1 — live-settled confirmation gate + A5 shadow-IC logger (ADR-021, equities)

`canary_check` above is Layer 0 (a metric compare). The shadow→production decision is
an AND of two layers: `promote = Layer0 ∧ live_confirmation(...)`.

- **`live_confirmation.py`** (the Layer-1 gate) reads a FROZEN pre-registration
  (`pre_register_trial` → `promotion_trial_registry`, anti-hypothesis-shopping) + the
  paired live-settled comparison (`scoreboard_pairs.paired_comparison` over
  `model_performance_series`, `universe_hash`-matched), and applies a graduated rule:
  INSUFFICIENT (`n_matched < min_n=12`) → NON_INFERIORITY (early) → SUPERIORITY (mature).
  `LIVE_GATE_DOMAINS = {equities, crypto, weather} | BINARY_LEDGER_DOMAINS` (= mlb, nfl,
  nhl, economics). Weather (RSI S2') confirms a promoted θ on the baseline cohort's
  post-flip cells with RSI PR-3b's paired bound (`research/weather_live_gate.py`),
  decided ONCE at look-1 (the first daily look from the flip with 60 events on 7 dates;
  `SINGLE_LOOK_DOMAINS`). The canary acts on a look-1 decision at first sight, and ONCE: it
  archives it to `research_verdicts` (first record per trial wins), and a look-1 FAIL
  whose record is the first, or whose write is not confirmed, retires the shadow
  (`shadow_revoked`); a later recompute is held. A dry run writes neither the registry nor
  the verdict archive (its audit line is still appended), so it cannot know whether its
  decision is the first record: its FAIL is reported as
  `dry_run_revoke_if_first_record`, and any other look-1 decision's result carries
  `archive_status: UNKNOWN_DRY_RUN` and says so. Its writes into a tier the weather book does not serve (production, since RSI S3) are
  HELD by `_weather_serving_interlock(domain, tier)` (a PASS is archived, the registry does
  not move); Edge A into paper_active, which the book serves, proceeds under the family's
  registration lock. For a domain outside `LIVE_GATE_DOMAINS` (since RSI S2' none of the seven in `retrain_loop._VALID_DOMAINS` is) `_compute_live_confirmation` returns
  `deferred_domain_confirmation(...)` — an INSUFFICIENT verdict (`DEFERRED_DOMAIN`,
  `passed=False`) built without a database, so it cannot come back `None` the way a
  gated domain's uncomputable verdict can. `live_gate_outcome` combines with Layer 0 as `advisory`
  (annotate) or `mandatory` (a hard AND — can only turn a promotion True→False, never
  cause one). Under `mandatory` a domain with no live gate therefore HOLDS a canary
  winner, and an empty production slot is left for the operator (`sibyl model promote`)
  instead of being filled with no comparison (operator decision 2026-09-24).
- **`shadow_ic_logger.py` (A5)** is what FEEDS that gate. The gate was built but starved —
  nothing scored the shadow *model* on live data. `record_shadow_ic_series` scores the
  production + current `shadow_production` model at each settle-able **OOS** rebalance
  (`as_of > trained_at`, E0-safe) and persists a `composite_rank_ic` point per model per
  horizon (63d canary + 252d authoritative) keyed by the scorer's cohort `universe_hash`.
  Run by `sibyl autopilot shadow-ic-log` + the weekly `sibyl-autopilot-shadow-ic-log.timer`.
  The series accrues with TIME (a 252d point can't exist for a model younger than 252d).

Every decision (promote / reject / hold / train_failed) is appended to the
append-only audit trail at `data/audit_trail.jsonl` and mirrored to MLflow when
available (the MLflow hook is fire-and-forget — tracking failure never blocks a
retrain).

> **Registry status ≠ live routing.** `canary_check` flips a model's *registry
> status* from `shadow_production` to `production`. For the canonical equities
> strategy, `LiveTrader(mode='production')` reads only the frozen **v7** entry
> (see CLAUDE.md "Equities model version policy"); a fresh `production`-status
> challenger does not auto-route live capital. Promoting a challenger into the
> live book is the separately-gated operator step.

## Modules

| File | Purpose |
|------|---------|
| `retrain_loop.py` | The two public entry points — `run_once()` (train + head-to-head + shadow promotion) and `canary_check()` (shadow → production graduation). Owns `AutopilotConfig`/`_DomainConfig` (TOML loader), the per-domain walk-forward dispatch, model-id detection, and the `data/audit_trail.jsonl` append. Reuses `_TRAIN_COMMANDS` from `supervisor.retrainer` (with a kept-in-sync fallback) so it dispatches the same trainers the supervisor does. **Multiple-testing honesty (Task #35):** before the gate call, `_tighten_n_trials_with_cumulative()` raises the candidate's DSR/PBO `n_trials` to the research tournament's monotonic `cumulative_trials` for the domain (`max(cumulative, per-gate floor, 1)`) — a strict tightening so the overfitting deflation reflects every challenger ever evaluated, never a loosening; fail-soft to the per-gate floor when no tournament state exists. |
| `retrain_freeze.py` | The ONE retrain-freeze policy, for WEATHER (monday audit S5, 2026-10-01): `[domains.weather] retrain_frozen_until` (a TOML date) + `retrain_frozen_reason`, both or neither. Before the date the domain is `frozen`, on or after it `freeze_expired`; both hold, and only removing both keys, after approval, resumes training (the date is never a time bomb). Only a domain with a guarded training boundary (`SERVING_BOOK_CONFIGS`: weather) may be frozen; the loader refuses the pair elsewhere, since those domains train through doors that never read it. Every weather door reads it: `run_once` (frozen if the canonical config OR a `--config` override says so), the drift-ticket consumer, `SupervisorRetrainer.process_queue`, `sibyl train weather` via `guard_training_output` (refuses a `model_dir` a serving book loads, read from the repo and deployed `/etc/sibyl` book configs) and `sibyl train bayesian` (refuses the default weather train while frozen). The config resolves from the repo root and must name every domain; one that cannot be loaded refuses training. Weather is frozen until 2026-11-30, through look-1. |
| `season_gate.py` | The seasonality gate for the sports domains (operator decision 2026-11-28): mlb, nhl and nfl train and register only while their own games table (`mlb_games`, `nhl_games`, `games`) shows a game settled in the last 14 days or one scheduled in the next 7. Both zero refuses, and so does a table that cannot be read (fail closed, the opposite of `capture_nfl_prop_ladders._in_season`). Read at the training boundary (`_train_mlb`, `_train_nhl`, the nfl path of `train_impl`), the registration boundary (`_auto_register_model`), the Bayesian door before R/Stan runs, and by `run_once`, which records `out_of_season` in the audit trail as a freeze is recorded. A CLI door exits `EXIT_OUT_OF_SEASON` (75) out of season, which `sibyl-train` and `sibyl-retrain-nfl` declare as success (`SuccessExitStatus=0 75`), and 1 on an unreadable schedule, which still fails the unit. |
| `promotion_gate.py` | Pure `decide(prod_metrics, cand_metrics, config) -> PromotionDecision`. The relative-improvement "canary gate" — composes a human-readable reason for the audit log. No I/O. |
| `gate_sweep.py` | The **attendant** for the Layer-1 gate. Until 2026-08-07 the gate had never rendered a verdict in the system's life: one pre-registration sat in `promotion_trial_registry` from 2026-07-05 and nothing ever evaluated it — the only code path computing a live verdict lives in `retrain_loop`, which crypto isn't scheduled into. The gate wasn't broken; it was **unattended**. `sweep()` enumerates `shadow_production` challengers, asks `live_confirmation` about each, and returns the verdicts. Owns **no thresholds** (every bar comes from the challenger's frozen pre-registration) and is **read-only by construction** — it never promotes, demotes, or writes a trial. `GateResult.actionable` is True only for a real PASS: a raised gate (`verdict is None`) is non-passing, because "the checker died" must never read as "the checker approved". `summarize()` surfaces `unregistered` as a first-class count — 4 of 5 armed shadows are permanently unconfirmable for want of a pre-registration, which makes **enrolment**, not actuation, the throughput constraint. Pre-registration: `docs/preregistration/2026-08-07-rsi-kernel-v1.1.md`. `archive_sweep()` (Phase 2 of the verdict archive) records each verdict to `research_verdicts` so rejections stop surviving only as comments in this file's own source — kept SEPARATE from `sweep()` precisely so the read-only-by-construction property above still holds and is still tested. **Neither `sweep()` nor `archive_sweep()` has a production caller yet**: enrolment remains the constraint, and wiring an invocation path is its own change. |
| `overfitting_gate.py` | `check_overfitting()` — Deflated Sharpe Ratio (Bailey & López de Prado 2014) to reject lucky-of-N candidates from a hyperparameter sweep. Pure-numeric, dependency-free. PBO is informational at `n_trials ≤ 1` and **promoted to a hard gate** (< 0.5) once `n_trials > 1` (multiple-testing regime). `require_dsr_inputs=True` makes the gate **fail closed** — a candidate whose Sharpe can't be deflated (missing/zero `n_observations`/`n_trials`) is rejected, not waved through. The retrain loop sets this for `equities` and `crypto` (ADR-021 P0c). Crypto's generic walk-forward emits `n_observations` (= daily-return observation count) + `n_trials` (= 1) alongside its Sharpe; with `n_trials = 1` the DSR reduces to the Probabilistic Sharpe Ratio, so a crypto candidate whose backtest Sharpe is negative/degenerate is rejected instead of promoted on the (previously unvalidated) Sharpe. |
| `feature_autopilot.py` | Daily LLM-driven *candidate feature* proposer. Pulls cached news → asks an LLM for DSL formulas → validates (variance / KS stability / look-ahead) → registers passers in the FeatureStore tagged `["candidate", "llm", domain]` so the next retrain can score them by SHAP delta. Best-effort: a bad LLM response or unreachable server can never crash the scheduler. |
| `formula_parser.py` | Safe formula DSL for LLM-proposed features. Parses via `ast` (`mode='eval'`) and walks a strict whitelist of operators/functions — **never** `eval()`. Untrusted-input RCE guard. |
| `hypothesis_materializer.py` | Bridges synthesizer-produced HYPOTHESIS tickets into the FeatureStore candidate pool — parses/validates a ticket's formula (or accepts a legacy bare name), making each ticket self-contained for the tournament. |
| `look1_decisions.py` | The single-look live gate's own decision store (RSI S3a, migration 072 `live_gate_decisions`): `record_first` writes the FIRST DURABLE look-1 decision and its `research_verdicts` copy in ONE transaction (the copy built from the stored row); `read_first` answers the record, `ABSENT` or `UNREADABLE`. The canary acts on what it reads back, never on a write's status. Not `research_verdicts` itself: that archive is never used to compute live verdicts (its spec §6.1.1). |
| `single_look_canary.py` | RSI S3a-2a (S3 design v3.2.1 §3): weather's actuator. `canary_check` DISPATCHES a single-look domain here, replacing every generic branch for it. Two lanes on every run, each in its own error boundary (`lane_error`): Lane P (the paper_active θ: FAIL demotes, a final INSUFFICIENT retires after `INSUFFICIENT_RETIRE_AFTER` = 24 h, PASS HOLDS `graduation_operator_only` with a daily WARNING and a read-only readiness report; no automatic production write, ever) then Lane S (the shadow θ: the recompute is recorded once via `look1_decisions.record_first`, then F = `read_first` is acted on; FAIL revokes, a final INSUFFICIENT retires after 24 h, no look-1 `LOOK1_MAX_WAIT` = 28 d after the flip retires `look1_never_arrived` on a CLEAN not-reached only; a read fault holds `look1_unreadable`, never retired; PASS climbs the Edge A ladder `no_production` → `parent_rollover` → `soak_floor` (from the FAMILY registration, §3.3, `family_age_weeks`) → Layer-0 presence → `paper_active_occupied` → `serving_interlock` → `transition(shadow_production → paper_active, require_tier_empty)`). Drift (a recompute differing from F) is reported, never acted on. Every move is a conditional `ModelRegistry.transition`, at most one per lane. The three stuck holds (`STUCK_CODES`) page `single_look_stuck` (critical) on entry and on new evidence, and recover with `single_look_unstuck` until the close is scheduled: the incident store is the truth of both (`monitoring/incident_delivery.py`'s `latest_incident`; nothing local is remembered). An unreadable store pages anyway and refuses the recovery. A dry run recomputes and reports `dry_run_<decision>`, and writes, moves and pages nothing. |
| `weather_layer0.py` | RSI S3a-2a (§4): `weather_layer0_snapshot(theta, *, not_before, now)` → `Layer0Snapshot` (θ's LATEST COUNTED round, per the tournament's own `_round_counts`: shadow = its `ic`, prod = `1 − paired.baseline_brier` on the same events, and the round's identity, all from ONE read of `WEATHER_VENUE_STATE_PATH`) or a named `Layer0Hold`: `layer0_no_round`, `layer0_unscored` (never falls back to an older round), `layer0_digest_mismatch`, `layer0_stale` (> 8 d), `layer0_unpaired`, `layer0_nonfinite`, `layer0_no_round_after_entry`, `layer0_unreadable`. Edge A asks for presence; Lane P's readiness report passes entry + 7 d. |
| `serving_restart.py` | Propagates a promotion to the SERVING path (P0-4b, #1577). A registry tier flip is metadata; the paper daemons resolve `model_dir="@production"` / `"@paper_active"` ONCE at startup, so without this a gate-passing promotion reached the live path only on the next *incidental* restart. `restart_after_promotion()` is the ONLY entry point a promotion path may call — the single BaseException-tight boundary shared by `sports_promotion` and `retrain_loop`, because `auto_promote_domain`'s outer handler is fail-closed by contract and would otherwise report a promotion FAILED after `registry.promote()` had already committed it. `try-restart`, never `restart`. Both systemd scopes, no short-circuit. Equities deliberately absent from `SERVING_UNITS` (operator-pinned). |
| `rl_trainer.py` | PPO RL execution-agent training harness. **Deferred** per ADR-005 §5 until ≥5 diverse DL experts ship; `check_corpus_readiness()` gates `train()` against an under-filled LOB corpus. Scaffolding, off the production path. |
| `equities_gate.py` | Pure `decide(new_meta, prod_meta) -> GateDecision` for the **weekly equities retrain** (ADR-028), plus a `main()` CLI shim that `scripts/retrain_equities_weekly.sh` invokes. Lived in a shell heredoc for four months where nothing exercised it, dividing a candidate's rank IC by the incumbent's with a hardcoded `or 0.139` fallback and no check that the two were measured the same way — v7's 0.139 was minted on ~115-name pseudo-cross-sections against a 439-name universe, so no candidate could clear it, so the gate never fired, so nobody looked at the bar (third sighting of the ADR-024 fictional-bar anti-pattern). **Fails closed** on: either side missing `metrics.basis`, mismatched bases, any basis LABEL that is not usable text (a non-string, a blank, or a placeholder like `"unknown"`) or that both sides agree on but is not the CURRENT `SAMPLING_BASIS` — validated centrally, before any equality, on the candidate's basis, the incumbent's and the bar's, because a sentinel matches itself and satisfies every equality check — a `gate_bar_rank_ic` whose own `gate_bar_basis` is absent or foreign, and a zero/absent/**negative** incumbent bar (a negative bar inverts `ratio >= PROMOTE_RATIO` and would promote a *more* anti-predictive model). **The bar is rank IC AND rank-IC IR, under one validation geometry** (2026-10-14): PROMOTE needs BOTH `new_ic / bar_ic` and `new_ir / bar_ir` to reach `PROMOTE_RATIO` — on 2026-10-12 the v7 recipe at `--val-years 3` (IC 0.05557, IR 0.9353) printed PROMOTE at IC ratio 98.70% with an IR ratio of 49.75%. So it also **fails closed** on: a bar with no IR (`metrics.gate_bar_rank_ic_ir`, or the artifact's own `metrics.rank_ic_ir` when the artifact stands in for the recipe), an IR bar that is not a finite number or is zero/negative, a candidate with no/invalid `metrics.rank_ic_ir` (an IR is not held to the IC's [-1, 1] range); a recipe bar recorded by halves (`gate_bar_rank_ic_ir`/`gate_bar_val_years` without `gate_bar_rank_ic`); and a validation geometry absent on either side, not a positive whole number of years, or different — the bar's is `metrics.gate_bar_val_years` (on the fallback, the artifact's top-level `val_years`), the candidate's its top-level `val_years`; the incumbent's own top-level `val_years` describes the deployed artifact and is never read as a recipe bar's. Nothing records `gate_bar_val_years` yet, so until the recipe is re-measured under the weekly unit's `--val-years` and labelled (an operator decision), every weekly candidate is REJECTed with that reason. **The geometry is a FINGERPRINT, not one field** (2026-10-15): after the `val_years` check, and only then, the gate compares `SPLIT_GEOMETRY_FIELDS` — `test_months`, `train_years`, `target_horizon_days`, `split_algorithm`, `sample_frequency_days`, `expanding_window`, `purge_embargo_days_effective`, in that order — the bar's `metrics.gate_bar_<field>` (on the fallback, the artifact's top-level `<field>`) against the candidate's top-level `<field>`, and REJECTs, naming the field, when either side is absent (the bar first; absence is `None`, so a recorded `expanding_window: false` is a value), invalid, or not EXACTLY equal (`SPLIT GEOMETRY MISMATCH`). Invalid means: the five integers not positive whole numbers (a bool or `12.0` is refused before the equality; an effective embargo of `0` too, though the trainer accepts `purge_embargo_days=0`, because a split with no embargo is never a like-for-like candidate); `expanding_window` not a bool exactly (`0`/`1` are refused); `split_algorithm` not EXACTLY one of `SPLIT_ALGORITHMS` = `{"val_cal_purge_v1", "window_purge_v1"}` (no case-folding or stripping; a label nothing produces is refused naming it, however well it matches the other side). The last three fields were added by #2562's review: on the old gate a candidate sampled every 7th day against a bar sampled daily, all else equal, printed PROMOTE. `trainer.py` stamps the four integers `test_months`/`train_years`/`target_horizon_days`/`sample_frequency_days` today; `split_algorithm`, `expanding_window` and `purge_embargo_days_effective` come with the window-purge change (#2564), so until it lands every candidate is refused naming the first of them it lacks (fail-closed, and moot while the bar records no geometry at all); a test pins `SPLIT_ALGORITHMS` to the trainer's `SPLIT_ALGORITHM_*` constants once they exist. A re-measured bar must record all eight geometry labels (`gate_bar_val_years` + the seven). The rendered head line carries the matched fingerprint. **Gates on the RECIPE, reports the ARTIFACT**: `gate_bar_rank_ic` is the incumbent's recipe retrained on the current basis; `metrics.rank_ic` is what the deployed weights score, and gating on it would be a second fictional bar in the opposite direction. `metrics.rank_ic` is resolved on FIELD PRESENCE, not truthiness: a recorded `0.0` is a measurement of no skill, and an `or` chain discarded it and substituted a stale `ic` (a candidate that measured zero promoted at ratio 7.10). The producer half is `domains/equities/trainer.py::SAMPLING_BASIS`, stamped into every candidate's `metrics.basis` — without it the gate refuses everything forever. Every path emits a `PROMOTION_DECISION=` line, because the shell greps for one and a missing answer reads exactly like a considered one. |

## Env / flag gates

| Gate | Where | Effect |
|------|-------|--------|
| `dry_run` (TOML) / `--dry-run` (CLI) | `AutopilotConfig.dry_run`; CLI override on `retrain`/`canary` | Run the full train + backtest + gate, but **skip all registry mutations**. Use while soak-testing the autopilot. |
| `min_improvement_pct` | `configs/autopilot.toml` `[defaults]` / `[domains.<name>]` | Relative threshold a candidate must beat production by on ≥ 2 canary metrics; 2× this value is the per-metric regression ceiling. |
| `min_shadow_weeks` | same | Minimum soak before `canary_check` will graduate a shadow → production. |
| `canary_metric` | same | Which of `{ic, sharpe, hit_rate}` the canary graduation compares on. |
| `backtest_window_days` | same | Walk-forward lookback per domain. |
| `retrain_frozen_until` / `retrain_frozen_reason` | `[domains.weather]` only | A dated retrain freeze, read by every door that trains weather (`retrain_freeze.py`). Both keys or neither; under any other domain, or any section that does not allow it, the config is refused at load. |
| `audit_path` | same | Append-only decision log (default `data/audit_trail.jsonl`). `SIBYL_AUTOPILOT_AUDIT_PATH`, when set, overrides both the default and this TOML key, and the override is logged at WARNING. `tests/conftest.py` sets it per test process so no test, or subprocess of one, appends to the checkout's trail (#2328/#2335: 15 fake crypto_v2 promotions reached gmk's real trail). It is unset in production (gmk measured 2026-09-25, per the comment at `_AUDIT_PATH_ENV` in `retrain_loop.py`), where the paths are unchanged. An explicit `audit_path=` keyword argument to `run_once()` / `canary_check()` is not overridden. Precedence: that argument > `SIBYL_AUTOPILOT_AUDIT_PATH` > TOML `audit_path` > default. |
| `SIBYL_OLLAMA_MODEL` | `feature_autopilot.py` / `sibyl-feature-autopilot.service` | LLM model for the daily feature autopilot (gmk pins `qwen2.5:7b`). |
| `SIBYL_OLLAMA_READ_TIMEOUT` | `sibyl-feature-autopilot.service` | Read timeout (gmk CPU-only inference can take minutes). |
| `SIBYL_LLM_BACKEND=ollama` | `sibyl-autopilot-retro.service` | Forces the weekly retrospective onto the local LLM. |
| `--force` | `rl_trainer` CLI | Bypasses `check_corpus_readiness()` for smoke tests on tiny synthetic data. |

**Fail-soft contract.** The retrain unit is non-blocking: a failed train, missing
new model, or backtest error returns a `train_failed`/`rejected` outcome and
leaves production in place — the operator (or the next weekly run) recovers.
`feature_autopilot` and the retrospective likewise never crash the scheduler.

## CLI

```bash
sibyl autopilot retrain --all --config configs/autopilot.toml   # train + shadow-promote
sibyl autopilot retrain --domain equities --dry-run             # no registry writes
sibyl autopilot canary  --all                                   # graduate aged shadows
sibyl autopilot status                                          # production + shadow per domain
sibyl autopilot compare --domain crypto --last 5                # recent MLflow runs
```

(`src/sibyl/cli/autopilot_cli.py`.)

## Scheduling

Systemd units under `deploy/systemd/` (system scope):

| Unit | Cadence | Runs |
|------|---------|------|
| `sibyl-autopilot-retrain.{service,timer}` | Sun 02:00 UTC | `autopilot retrain --domain crypto --domain nfl --domain economics --domain weather` since 2026-11-28 (was `--all`; the blind equities, mlb and nhl generation stopped) |
| `sibyl-autopilot-canary.{service,timer}` | daily 06:00 UTC | `autopilot canary --all` (fast read + compare + maybe-promote) |
| `sibyl-autopilot-retro.{service,timer}` | Sun 04:00 UTC | `scripts/autopilot_retrospective.py` — local-70B summary of the week's audit trail + MLflow runs → `data/llm_reports/` |
| `sibyl-feature-autopilot.{service,timer}` | daily 04:00 UTC | `python -m sibyl.autopilot.feature_autopilot --domain all` |

All timers are `Persistent=true` so a missed run (host down) fires on next boot.

## See also

- `docs/adr/005-autonomous-multi-domain-learning.md` — the governing ADR (esp. §4 the promotion asymmetry, §5 the RL/deep-hedger deferral).
- `docs/adr/002-festina-operating-discipline.md` — the original gate discipline.
- `configs/autopilot.toml` — the per-domain config with inline comments.
- `src/sibyl/learning/` + `src/sibyl/research/` — the flywheel that feeds candidates in.
- `src/sibyl/models/registry.py` — the registry the autopilot mutates (`promote`/`deprecate`).
