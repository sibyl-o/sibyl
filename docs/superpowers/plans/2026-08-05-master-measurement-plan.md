# Master measurement plan — toward flywheel v1.1 (real recursive self-improvement)

> **Status:** ACTIVE roadmap, 2026-08-05. Owner: single operator, executed across Claude sessions
> (all sessions read the auto-memory mirror: `project_unified_measurement_plan_2026-08-05`).
> **For agentic workers:** this is a ROADMAP, not a step-executable plan; each workstream gets its
> own spec/plan per SDD when picked up. Panel-review every PR (standing rule).

## North star

ADR-021 named the honest gap: the flywheel is a research-generation + challenger-evaluation
system whose actuation and measurement halves were unfinished — it earns $0 by construction.
**v1.1 = a flywheel whose every ring is really measured**: challengers that can differ from the
incumbent, comparisons that refuse to lie, meta-loop fixes whose efficacy is scored, and
silent-zero producers that page instead of rotting. Autonomy rises only where measurement is
real — with the crypto edge currently NEGATIVE vs its own market baseline, a working flywheel's
first honest output is *holds*, not promotions.

## Shipped substrate (2026-08-05)

- **#1704** (RSI moves 1+2): options kill-path un-crashed (family-sized board, per-arm isolation,
  `non_evaluable` verdicts, honest exit codes) + meta-loop outcome measurement (KSI `pr_url`
  writeback, playbook application resolver + daily timer) + ADR-026 clocks (g) options writer and
  (h) improvement loop.
- **#35 settled** (cross-session): with `SIBYL_CRYPTO_V18_DENSITY` off, the crypto bracket ladder
  is `lognormal_p_above(spot, vol, tte)` — zero learned parameters — so shadow and production emit
  identical ladders and the live-confirmation gate auto-passed a Δ≡0 non-inferiority forever.
  **The learned crypto model contributes nothing to the bracket forecast while v18 is off.**

## Workstreams

### WS-1 — crypto gate: honest now, meaningful later (supersedes "flip to mandatory")
- **1a (this PR)**: numerical-identity guard in BOTH ledger comparators — matched deltas
  indistinguishable from zero ⇒ refuse (`numerically_identical`, INSUFFICIENT shape), never PASS.
- **1b (PR-2)**: doctor probe — shadow-vs-production numerical parity across ALL domains,
  report-not-gate (the instrument that catches the #35 class everywhere; sports/equities
  "genuinely distinct" becomes measured fact).
- **1c (this PR)**: CLAUDE.md corrected — crypto/econ/sports `live_gate_mode` is per-domain
  `advisory` (deliberate calibration posture), equities `mandatory`. No mandatory flip until 1d.
- **1d (post-Aug-19)**: re-couple the model to the ladder. v18 fast path is blocked: the RV soak
  reports `n_v18=0 n_paired=0 verdict=CONTINUE` daily (~2 weeks) — a dead producer. Pre-step:
  diagnose the soak's zero accrual (PR-2) + clock it. Then the pre-registered GO decision, or a
  boundary-sensitive model sweep as research. Only after ladders can differ does
  calibrate-then-mandatory become meaningful.
- **1e (with #26 arc)**: two-sided mid market baseline (migration 061) — model-vs-MARKET lane.

### WS-2 — the loop must not destroy its own input (this PR)
- RETRAIN consumer observe mode: claim → hold → **release** (was: terminal `dry_run` completion
  that consumed every drift episode before the consumer was ever enabled).
- arxiv paper-intake: producer stamps `origin=paper_intake`; the daily materializer
  holds-and-releases reader tickets (was: terminal-failed as `unsupported_origin` at 04:30 daily,
  before the Tue/Thu reader ever ran).

### WS-3 — feed the starving measurement streams (PR-3)
- Economics scorer: interim binary-strikes Brier over its ~185 settled/30d (the only domain
  settling real volume with zero scoreboard series).
- `quantity` on SettlementEvent → `_derive_cost_cents` fires: ~1.1M ledger rows are cost-NULL,
  biasing every gross-only comparison exactly where ADR-027's fee-honesty hunt lives.
  New-rows-forward; pre-look-safe.

### Inherited/parallel items (from the settled cross-session list)
- **#34** weather_ensemble settlement prereg verification — scheduled AM check (ledger rows are
  durable; pre-registered outcomes incl. "no rows under either domain = a different defect").
- **#26** edge-vs-market comparator (#1703, draft): pre-registered first read **2026-08-19** —
  keep alive, no scored-series changes before the read.
- **#30** equities IEX-vs-SIP root cause (open; live store pinned IEX as mitigation).
- **#20** weather quarantine flag fails open; **#28** Alpaca ingester dedup (deliberate,
  guard-tested debt).

## Calendar constraints
- **Fri 2026-08-08**: M2/§8-terminate decision (kill-path artifacts from #1704 feed it — a
  non-evaluable arm visibly blocks the FALSIFIED branch).
- **2026-08-19**: locked decision look + #26 first read. Freeze: no changes to scored series,
  sleeve booking, or trial counts. Gate *restrictions* (1a) are safety-direction and logged.

## The failure class this whole plan is about

Three instances in 48h: options sleeves (crashed nightly, "Finished"), dispatch chain (dark 7
days, no watchdog), crypto RV soak (n=0 daily, CONTINUE forever) — **writers that write nothing
while reporting success**, plus one deeper variant: a comparator comparing a thing to itself and
calling it a pass. v1.1's bar: every producer has a dead-producer clock, every comparison can
refuse, every auto-generated fix gets outcome-scored.
