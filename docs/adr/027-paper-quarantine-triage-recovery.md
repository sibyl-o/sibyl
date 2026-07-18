# ADR-027: Paper-Book Quarantine, Notional Re-Basing, and Triage-Gated Recovery

**Status:** Proposed (operator sign-off pending; panel-consulted 2026-07-17, text panel-reviewed 2026-07-17)
**Related:** ADR-002 (Festina discipline), ADR-004 §7 (promotion criteria), ADR-005 (autonomy asymmetry), ADR-021 (measurement-first), ADR-023 (falsification bar)
**Panel record:** 6-leg architecture consult 2026-07-17 (Gemini, Grok, DeepSeek, GLM, Kimi, Mistral; OpenAI leg failed provider-side). Consensus on re-basing/triage-wiring/anti-flap; split on record-only quarantine resolved by the quarantine-then-escalate design below. A second 6-leg text review of this document produced the joint promotion rule, the sleeve-exclusion scope language, and the quantified §4 predicates.

## Scope (normative)

**Domain paper books** in this ADR means the **non-sleeve directional paper
books**: crypto, MLB, NHL, weather, and economics. Every part of this ADR
applies to those books ONLY.

Explicitly OUT of scope:

- **All sleeve paper books** — `vrp_harvest_paper` and every §1-scored wave-3
  sleeve, and any future sleeve. Re-basing or regime-flagging a sleeve would
  be a booking change prohibited by the 2026-08-19 pre-registered protocol
  (§1); no regime column is ever written to sleeve rows.
- **All live and shadow books** — untouched by every part of this ADR;
  fail-closed, operator-gated, unchanged.

## Context

The risk ladder (KillSwitch → PositionLimits → Liquidity → FeatureHealth →
CVaR → DriftGate) was designed for live capital: fail-closed halts, operator-
cleared. Applied unchanged to PAPER books — whose entire purpose under ADR-021
is generating settlement streams for the measurement flywheel — it produces a
structural conflict between protecting (simulated) capital and protecting the
learning signal.

Observed on 2026-07-17 (all verified on the production host):

- `Weather (Ensemble)` halted: kill-switch `drawdown`, peak $1,365.29 →
  $1,146.15 (−16.05%), 3 positions frozen. Its prediction→settlement stream is
  stopped; the flywheel for that book is dark.
- MLB book at 39.87% drawdown on a **$963** book — an ~$180 loss reads as an
  18.39% > 15% kill-switch trip. The threshold is not wrong; the denominator
  is. (Part of that drawdown WAS a real defect — the exit-flip bug, fixed in
  #1371/#1372 — see the counterpoint below.)
- Crypto trips at 10.29% and 12.88% vs 10.00%; the system's OWN anomaly-triage
  loop classified them "DISMISS: kill-switch functioning as designed" — and
  the halts still stopped the books.
- Operator-clear latency: some switches last cleared 52 days prior. One human
  is the recovery bottleneck for a fleet of paper books.

The counterpoint that shapes the whole design: halts have been epistemically
productive. The MLB exit-flip (execution path, not model) was caught precisely
because the trip froze the book and the kill-switch investigator root-caused
the crime scene. Any design that silently keeps "learning" through a broken
EXECUTION path is a regression.

Starvation is also not free for evidence quality: a halted book produces a
GAP in the quality series, and a gap is ambiguous — "model was bad", "system
halted", and "book decayed into a hair-trigger" are indistinguishable to the
2026-08-19 protocol and the promotion gates. Annotated data beats gaps.

## Decision

Five parts, applying to the domain paper books defined in Scope.

### 1. Notional re-basing (domain paper books only)

Each domain paper book gets a fixed **measurement base** (default $10,000).
Drawdown and the kill-switch envelope are computed against the **current
fixed notional base** (the base set by the most recent `RECAPITALIZED`
event), never against decayed equity. Re-capitalization triggers when equity
drifts below 20% or above 500% of base; each event is ledgered as an explicit
`RECAPITALIZED` record (timestamp, old equity, new equity, trigger) so NAV
attribution stays honest. Re-basing NEVER flattens positions — it is a cash
adjustment, not a portfolio action. Fix the base, never the threshold.

**Base immutability:** per-domain base values are declared in configuration
at the implementing PR and are frozen thereafter; changing a base value
requires an amendment to this ADR, never a config-only edit. (A mutable base
would itself be an analyst degree of freedom.)

### 2. Regime flags on the alpha-event ledger

Additive column `regime` stamped at prediction time (when the model emits the
alpha event) on every prediction row:

- `NORMAL` — full sizing.
- `QUARANTINE_TOKEN` — post-trip: model predicting, sizing clamped to 1-lot.
- `SOFT_START_25` / `SOFT_START_50` — recovery ladder sizing.
- `HALTED` is not a row flag (a halted book emits no predictions); halt
  windows remain visible as gaps bounded by trip/clear event records.
- `RECAPITALIZED` is an event record, not a prediction regime.

### 3. Paper trip response: 1-lot quarantine, then triage-routed

On a domain-paper-book kill-switch trip, the book does NOT halt. It enters
**quarantine**:

- Open positions remain frozen as-is for forensic reconciliation (no forced
  liquidation — rejected below).
- The model keeps predicting and recording to the alpha ledger under its own
  `(model_id, model_version)` with `regime=QUARANTINE_TOKEN`.
- New order sizing clamps to the **minimum viable unit**: the venue/lot
  minimum, floored at one contract or one share. Sizing is NOT zero: the
  execution path keeps firing so execution-class defects (the exit-flip
  class) remain observable at token scale instead of becoming latent.

The existing anomaly-triage verdict then routes the terminal state:

- `DISMISS` (functioning as designed) → quarantine holds; auto-resume path
  (§4) arms.
- `WATCH` → quarantine holds; operator ratification item in the worklist.
- `INVESTIGATE` → **escalate to hard halt**: freeze everything, fire the
  kill-switch investigator, operator-clear only. This is the path the MLB
  exit-flip would take; nothing about that loop's productivity is lost.

### 4. Triage-gated auto-resume with anti-flap (domain paper books, DISMISS only)

Auto-resume requires a conjunction of four machine-checkable conditions:

1. triage = `DISMISS`;
2. cooldown elapsed — **24h × 2^(flap_count)** since the most recent trip;
3. drawdown stable-or-recovering — **drawdown vs the fixed base has not made
   a new maximum during the trailing 24h**;
4. anti-flap counter **< 3 trips in the rolling 7-day window**.

Resume runs a soft-start ladder — 25% sizing, then 50%, then 100%, each step
gated on a **clean day** (a 24h period with zero trips and zero `INVESTIGATE`
verdicts for the book), stamped `SOFT_START_*`.

Anti-flap: a trip during soft-start returns the book to quarantine and
increments the counter; the **3rd trip in the rolling 7-day window converts
to a permanent halt** requiring operator clear. Flapping is itself Bayesian
evidence that the DISMISS verdict was wrong.

Operator interface: auto-resume surfaces in ChatOps/worklist as a
**default-approve ratification with a 24h veto window** — the deliberate
inverse of the live side. Paper is autonomous with human veto; live is
human-gated with no auto path. The ADR-005 asymmetry is preserved, extended
from promotion to recovery.

**Anti-precedent clause:** the quarantine, auto-resume, default-approve
ratification, and re-basing machinery are approved solely for domain paper
books. Nothing in this ADR weakens ADR-005 or may be cited as precedent for
live or shadow books; any extension to real capital requires a new ADR that
re-argues the fail-closed case from scratch.

### 5. Evidence integrity for consumers

- The scoreboard's model-quality series (Brier/log-loss/ECE/rank-IC/RPS)
  INCLUDE `QUARANTINE_TOKEN` and `SOFT_START_*` rows — prediction quality is
  independent of sizing, and quarantine windows capture behavior under
  stress.
- Execution/PnL-quality series over **domain paper-book NAV/returns** (PSR,
  expectancy) treat `QUARANTINE_TOKEN` as excluded (1-lot sizing artificially
  dampens variance) and weight `SOFT_START_*` rows by their **target notional
  fraction (0.25 or 0.50) relative to the NORMAL-regime target size**; where
  the actual fill differs from target, use
  `min(actual_notional / normal_notional, regime_cap)`. The 12 wave-3 sleeve
  NAV/return series remain governed by §1 of the 2026-08-19 protocol; no
  regime column is ever written to sleeve rows.
- **Paper→shadow promotion requires BOTH**: (a) at least **30 settled
  `NORMAL`-regime predictions** in the evaluation window, AND (b) at least
  **70% of the window's settled predictions in `NORMAL`** (per the protocol's
  §9 amendment). Neither condition alone is sufficient. Quarantine proves the
  model can predict; it does not prove the system can execute. (Extends
  ADR-004 §7.)
- Any surface reading these series MUST disclose the regime composition of
  the window it scored (fraction NORMAL / quarantine / soft-start).
- The 2026-08-19 pre-registered protocol's boundary is set by its §9
  amendment dated 2026-07-17 (introduced in the same pull request as this
  ADR and thereafter living in the protocol file itself): the wave-3 scored
  sleeve series are untouched by this ADR, and regime handling is
  pre-specified before any regime-flagged row exists.

## What stays operator-gated (unchanged or strengthened)

- Every live- or shadow-book trip and clear. No quarantine, no auto-resume,
  no re-basing on live/shadow. Fail-closed.
- Every `INVESTIGATE`-escalated paper halt.
- Every anti-flap permanent halt (3 trips / 7 days).
- Veto on any paper auto-resume (within the window).
- shadow→live promotion and the mandatory live-settled paired gate
  (untouched).

## Implementation order (four standalone, reviewable PRs)

1. Notional re-basing (§1) — fixes the hair-trigger; no trip-response change.
2. `regime` column on the alpha ledger (§2) — additive, no behavior change.
3. Quarantine-with-escalation as the paper trip response (§3).
4. Triage-wired auto-resume + anti-flap + ChatOps ratification (§4).

## Rejected alternatives

- **Status quo** — 52-day uncleared switches; ambiguous gaps in prereg
  evidence; the operator as single point of stagnation.
- **Record-only (size-0) quarantine** — blinds the system to execution-path
  defects; the exit-flip would have stayed latent. 1-lot keeps the path
  observable.
- **Liquidate-on-trip** (one panel leg) — destroys the frozen-book forensics
  that made the exit-flip investigation work.
- **Daily re-base flattening positions at mid** (one panel leg) — destroys
  multi-day-holding measurement and the crime scene; re-basing must be
  floor-triggered and position-preserving.
- **Vol-scaled thresholds** — a discontinuous, harder-to-audit risk surface;
  fixing the base is simpler and prereg-compatible.
- **Lowering thresholds on small books** — worsens the hair-trigger; the
  denominator is the bug.

## Failure modes accepted

- Triage mis-classifies an execution bug as DISMISS → the bug re-fires at
  1-lot/25% scale and the anti-flap counter escalates to a human within 1–2
  cycles. Cost: bounded token-scale noise, not silent corruption.
- Operator misses a veto window on a bad resume → re-trip is counted by
  anti-flap; self-correcting.
- Re-basing masks a genuinely decaying model's PnL optics → irrelevant to
  the model-quality series (Brier/RPS degrade regardless of notional), which
  is what the gates read.

## Revisit triggers

- Any quarantined book's execution path produces a defect that token-sizing
  failed to surface within one anti-flap cycle → revisit §3's 1-lot choice.
- Triage DISMISS precision drops below ~90% on audited trips → tighten §4's
  gates or require ratification (not default-approve) for auto-resume.
- A live book is ever proposed for any part of this machinery → this ADR
  does not apply; a new ADR is required.
