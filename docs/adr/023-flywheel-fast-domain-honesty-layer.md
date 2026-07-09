# ADR-023: Fast-Domain Flywheel — Falsification Bar & Honesty Layer

**Status:** Accepted (2026-07-08)
**Graduates:** docs/superpowers/specs/2026-07-04-flywheel-fast-domain-design.md (panel-reviewed design, phases 0–5 shipped)
**Related:** ADR-005 (autonomy asymmetry), ADR-015 (continuous-strategy flywheel), ADR-021 (measurement-first), ADR-022 (CSP executor fold)

## Context

ADR-021 established measurement-first: no actuation on top of an unfalsifiable
scoreboard. The 2026-07-04 design spec (9-dimension code audit + 6/7-leg expert
panel) set out to make the loop physically TURN on the fast-feedback domains —
crypto, options, futures — where a data point takes days-to-weeks instead of
the 6–12 months equities needs. Its diagnosis: the generative and measurement
arcs were strong, but actuation was inert (a promoted winner flipped a DB label
no order path read = $0 by construction) and per-strategy PnL was unmeasurable
(~15 built OCaml options strategies sharing one Alpaca paper account and one
commingled equity curve).

Phases 0–5 of that spec have now shipped (Decision §2): sleeve-NAV attribution,
the in-process shadow forecaster, the offline fail-fast gate, the 12-arm
pre-registered seed wave, and a two-wave statistical-honesty layer. Phase 3
(crypto Bayesian) was killed by its own pre-build gate — the honest outcome,
not a failure of the process. Sophistication is now an output the loop
promotes, not an input we hand-code.

The spec's Status line said "likely graduates to ADR-023"; this is that
graduation. Wave 2 (this PR) closed the last honesty decisions D1–D6 (Decision
§3): the fill booking basis, the observe-only PBO sidecar, per-run BH-FDR,
the staged demotion policy, and the benchmark artifact discipline. The spec
remains the design history; this ADR is the binding record.

## Decision

### 1. The falsification bar (spec §8, now binding)

"It's working" means EXACTLY: the shadow portfolio, allocated by the flywheel's
rules, shows a statistically-significant excess over the control_1n
equal-weight control on the PAIRED block-bootstrap test
(`strategy_paired_daily`), across a pre-registered window, with DSR surviving
the global `strategy_trials` n_trials penalty — for at least ONE fast domain.
Anything less is not yet a learning flywheel. The paired artifact + scoreboard
are the SoT for this claim; a training metric or a marginal-series comparison
never qualifies.

### 2. What shipped (phases 0–5)

- **Phase 0 — sleeve-NAV attribution (#1199/#1201):** per-strategy isolated
  $10k sleeves on the single shared Alpaca paper account, replayed off the
  strategy-tagged `data/options_trades.jsonl` trade log by
  `OptionsSleeveLedger` (integer cents; cumulative per-`request_id` booking so
  a partial-then-filled sequence never double-books; NAV = capital base + cash
  + Σ(qty × mark), convention-free). Daily NAV → per-strategy returns JSONL →
  PSR points in `model_performance_series`. A cent-exact hand-computed
  reconciliation golden anchors the ledger; #1201 threads the async
  terminal-fill path through the one shared trade-log writer.
- **Phase 1 — in-process shadow forecaster (#1202/#1203, gate-wiring #1205):**
  `ShadowForecaster` runs the registered `shadow_production` model on
  production's OWN tick/context, in-process and record-only, writing to the
  alpha event ledger under the shadow's explicit full `(model_id,
  model_version)` identity — a paired, same-tick A/B on the crypto ledger.
  `crypto_paired_comparison_ledger` pairs settled scalar-bracket EVENTS only
  when both identities scored identical complete bracket compositions. #1205
  wires the comparator into `live_confirmation`'s mandatory gate with OOS
  `since` discipline (only rows after the challenger's registration count).
- **Phase 2 — offline fail-fast gate (#1207):** a leakage-safe (purged,
  embargoed) walk-forward gate that a crypto challenger must clear BEFORE
  shadow-promotion spends live wall-clock: an OOS directional-Brier floor vs
  the climatological baseline. The metric was deliberately pivoted from
  bracket-RPS to directional Brier — between-bracket geometry is
  version-blind under Black-Scholes banding, so RPS would have compared
  models on a surface they don't control.
- **Phase 3 — crypto Bayesian:** NOT built — killed by the pre-build ECE gate
  (degenerate bracket probs; the vol-percent bug, PR #1217). Reframed as a
  from-scratch R/brms build; deferred.
- **Phase 4 — seed wave (#1223):** 12 built-but-dormant strategies into
  pre-registered, individually-measured paper sleeves — 10 OCaml options arms
  as instances of ONE templated `sibyl-strat@.service` unit + 2 Python
  challengers. `configs/strategy_manifest.toml` records
  thesis/benchmark/cost-model/min-sample/kill-criteria BEFORE the first trade
  behind a fail-closed loader; the global monotonic `strategy_trials` counter
  (PG, migration 051) counts every seeded trial at registration, not at
  success — the DSR multiple-testing deflator's spine.
- **Phase 5 — honesty layer (wave 1 #1224, wave 2 #1225):**
  net-of-cost sleeve NAV (per-side debit from the venue cost presets), global
  `strategy_trials`-deflated DSR beside the family-deflated PSR, NBBO forward
  capture on both trade-log writers → mid booking (D1), the control_1n
  equal-weight control, the paired block-bootstrap test vs control with
  per-run BH-FDR annotation (D3), the observe-only PBO sidecar (D2), typed
  kill criteria + the read-only recommendations consumer (D4), and the
  put-write benchmark series with pre-registration-driven paired deltas
  (D5/D6).

### 3. Wave-2 decisions (D1–D6, binding)

- **D1 — fill basis + price/cost separation:** quoted single-leg lines book at
  NBBO mid ((bid+ask)//2, half-cent floor); unquoted lines keep limit booking
  (pre-registered legacy bias); multi-leg keeps per-leg limits (a combo quote
  is never applied per-leg). The per-side cost debit is the ONLY spread model
  — a mid-booked fill never also embeds spread. Per-run
  `legs_mid_booked`/`legs_limit_booked` counters audit the split.
- **D2 — PBO observe-only:** per-sleeve PBO (6 contiguous equal blocks, ≥30
  obs) is RECORDED in `data/research/pbo_scoreboard.json` with NO reader. It
  becomes a gate only via a future ADR revision that defines the threshold +
  the action.
- **D3 — BH per-run family, q=0.10:** the paired artifact annotates the
  per-run published family with BH q-values (`q_value`/`bh_significant`,
  `bh_scope="per-run"`). The CAMPAIGN-wide FDR budget was an open question at
  acceptance; it is now CLOSED by
  `docs/preregistration/2026-08-19-decision-protocol.md` §2 (locked
  2026-07-09): daily runs are monitoring-only, and BH authority exists only at
  the pre-registered decision looks, per family per direction.
- **D4 — staged demotion escalation:** kill criteria are (i) operator-gated
  NOW (recommendation + DRY-RUN log + `/api/portal/kill-recommendations`);
  (ii) a `SIBYL_KILL_ENFORCE=1` opt-in MAY ship only AFTER the first
  operator-confirmed real kill AND ≥30 published obs on the affected arm, and
  it MUST write an immutable kill-event record before acting; (iii) full-auto
  demotion only via ADR revision. This graduates `strategy_tournament.py`'s
  blanket auto-decommission exclusion into a staged policy (the module
  comment now points here).
- **D5 — benchmark artifact-first, schema-later:** benchmark series (put-write
  now; the other manifest benchmarks later) live as reserved-name JSONL
  artifacts + artifact keys, NOT `model_performance_series` rows and NOT
  migrations, until one benchmark survives contact with ≥30 shared
  observations. Honesty note: the put-write benchmark's underlying backtest
  carries a pre-existing internal position-sizing look-ahead
  (`put_write_backtest.py` sizes trade N+1 using trade N's future-realized
  PnL within one pass) — the derived series' DATE-honesty is unaffected (the
  realized-step convention reconstructs NAV independently), but its
  MAGNITUDES are approximate; treat it as a yardstick, not a precision
  instrument.
- **D6 — benchmark mapping is pre-registration-driven:** an arm gets a
  paired-vs-benchmark delta ONLY against the benchmark its manifest row
  pre-registered (today: put-write for `vrp_harvest` + `vrp_harvest_paper`).
  Retro-fitting a benchmark an arm never named is a forking path.

## Consequences

- **What gets easier:** every "is it working" claim now has one falsifiable
  shape (§1) and one SoT (the paired artifact + scoreboard). Excess is
  measured against a control and a pre-registered benchmark, net of costs, on
  a booking basis that separates price from spread — so a published
  `bh_significant` delta means something, and a merely-positive Sharpe means
  nothing by construction.
- **What stays deliberately manual:** kills (D4 stage i — the operator flips
  the manifest row; the machine only recommends) and live routing (ADR-005
  `/promote_from_shadow` sign-off + the ADR-004 §7 / ADR-020 criteria — this
  ADR changes nothing about live capital).
- **What's deferred:** the hierarchical-Bayes allocator (spec Phase 6, ≥50
  obs/arm), the bounded STRATEGY_VARIANT generator (Phase 7, only after the
  leaderboard is trustworthy), options-research signals into equities (Phase
  8), any PBO threshold/action (D2), and the Phase-3 crypto Bayesian rebuild
  (from scratch, R/brms, behind the Phase-2 gate — pre-build ECE gate re-run
  2026-07-09 on post-fix settlements: **kill stands**, v16b bracket layer
  still negative-skill; the shadow improved to ECE 0.043/positive skill,
  which argues the recal layer is unneeded there too).
- **The campaign-wide FDR budget (D3) is CLOSED** by
  `docs/preregistration/2026-08-19-decision-protocol.md` §2 (decision-look discipline)
  (locked 2026-07-09, panel-ruled): decision-look discipline — daily sweeps
  are monitoring-only; BH q=0.10 applies once per dated look (2026-08-19,
  then monthly) within each family. That document also operationalizes this
  ADR's §2 falsification bar into exact gates (BH-adj p<0.10 + DSR≥0.95),
  outcome branches, the cost-preset amendment mechanics, and the
  family-membership freeze. It is the authority for look-day decisions.
- **Revisit triggers:** the first operator-confirmed real kill (unlocks
  considering the D4 stage-ii opt-in); ≥30 shared observations on the
  put-write benchmark (graduates D5 from artifact to schema candidate).
