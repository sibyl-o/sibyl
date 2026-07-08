# Fast-domain flywheel + honesty layer (ADR-023) — system record

**Canonical doc: `docs/adr/023-flywheel-fast-domain-honesty-layer.md`** (falsification bar, D1-D6 decisions, staged demotion ladder). This memory is the pointer + operational map; don't duplicate the ADR.

## What runs (all gmk, all paper/observe-only)
- **12 pre-registered strategy sleeves** (configs/strategy_manifest.toml; fail-closed loader `trading/sleeves/manifest.py`, RESERVED_NAMES = {control_1n, benchmark_putwrite}): 10 OCaml options arms as `sibyl-strat@<name>.service` instances (one template; env: SIBYL_ADR002_OVERRIDE=shadow-soak, SIBYL_DX_ALLOW_STARTUP_POSITIONS=1, SIBYL_DX_TRADE_LOG=data/options_trades.jsonl) + vrp_harvest_paper + futures_tsmom_mop (python, via write_python_strat_returns).
- **Measurement chain** (22:00 benchmark → 22:15 sleeves → 22:30 python-strat timers): OCaml `trade_log.ml` tap (env-gated, fail-soft, NBBO bid/ask/quote_ts captured) → `OptionsSleeveLedger.replay` (NBBO-mid booking for quoted single-leg lines, per-side cost debit = the SOLE spread model — spy_option 1.5%/us_equity 1bp, integer cents, idempotent per request_id) → per-strategy NAV history + returns.jsonl → PSR (family-deflated, options=11/futures=1 via manifest.family_size) + DSR (global strategy_trials counter) → model_performance_series (:sim). Sidecar artifacts in data/research/: paired_vs_control.json (circular block bootstrap vs control_1n, one-sided p, per-run BH-FDR q=0.10 over published n≥30 entries, benchmarks.putwrite family for the 2 pre-registered arms), pbo_scoreboard.json (6-block LdP PBO, observe-only), kill_recommendations.json (observe-only; DRY-RUN would-disable log; portal routes /api/portal/{paired-vs-control,kill-recommendations}).
- **Clocks**: first sleeve returns 2026-07-09; 30-obs publication floor lifts ~2026-08-19 → ADR-023's falsification bar (paired excess over control_1n + DSR surviving global n_trials, ≥1 fast domain) becomes decidable.

## Load-bearing invariants (violating any breaks measurement honesty)
1. Price/cost separation: a mid-booked fill must never also embed spread (the debit is the only spread model).
2. Yardsticks are never hypotheses: control_1n + benchmark_putwrite never manifest rows / strategy_trials rows / tournament challengers / inside their own means.
3. Sleeve checkpoints (data/sleeves/options_*.json) + NAV histories (history_*.jsonl) reset TOGETHER or never (net-of-cost is forward-only via checkpoint-incremental replay; wiping only the checkpoint fabricates one giant negative return).
4. Nothing auto-disables: kill enforcement is operator-gated until ADR-023's ladder conditions are met (first operator-confirmed real kill + ≥30 published obs → SIBYL_KILL_ENFORCE=1 opt-in with immutable kill-event record).
5. Points below min_observations=30 are recorded, never published (no fake zeros anywhere in the chain).

## Known biases (pre-registered, documented)
Limit/mid booking has phantom-entry (over-book) + partial-remainder (under-book) skews — Phase-5 fill sim wave-3; put-write benchmark magnitudes approximate (underlying backtest's internal sizing look-ahead), dates honest; benchmark realized-step understates intra-period vol (never PSR-scored, so no claim).

## Wave-3 backlog
Preset calibration vs accrued NBBO spreads; DM/HAC at n>60; ratio_spread per-leg fill schema; campaign-wide FDR budget; kill stage ii; futures 1/N control.

Related: `mem:handoff/session_handoff` (the shipping session), ADR-021 (measurement-first framing), ADR-005 (promotion asymmetry).
