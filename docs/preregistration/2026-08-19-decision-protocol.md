# Pre-registered Decision Protocol — Wave-3 Campaign · First Decision Look 2026-08-19

**Status: LOCKED at the merge of the PR that introduced this file** (the squash
commit hash on `main` is the lock stamp; `git log --follow` on this path is the
audit trail). After the lock, this document may change **only** via dated,
forward-only amendments appended to §9 — each an ordinary panel-reviewed PR
that never edits §§1–8.

**Authority:** operationalizes the ADR-023 §2 falsification bar — *"a
statistically-significant paired excess over the 1/N control, with a DSR that
survives the global n_trials penalty, for at least one fast domain — anything
less is not a learning flywheel."* Panel-ruled 2026-07-09 (6-leg design
consult; unanimous on all five questions below). ADR-023 §3-D3 named the
campaign-wide FDR budget an open question; §2 of this document closes it.

**Why this exists:** the 12 pre-registered sleeves began accruing net-of-cost
daily returns on 2026-07-09. Every analysis rule that could move a verdict is
fixed HERE, before the data can argue back. Goalposts do not move under
pressure; they move only in §9, dated, forward-only, and reviewed.

---

## §1 Scope and campaign clock

- **Campaign:** the wave-3 sleeve campaign — 12 pre-registered strategy
  sleeves (`configs/strategy_manifest.toml`, #1223): 11 options-family members
  (10 OCaml arms + `vrp_harvest_paper`) + 1 futures member
  (`futures_tsmom_mop`). Seeded 2026-07-08; first daily returns 2026-07-09.
- **Scored series:** the net-of-cost sleeve NAV/returns produced by the frozen
  booking layer (#1224/#1225: per-side cost debit is the sole spread model;
  NBBO-mid booking for quoted single-leg lines). The booking layer is out of
  scope for this document and MUST NOT change during the campaign except via
  §6's amendment mechanism (cost presets) — any other booking change ends the
  campaign and requires a new pre-registration.
- **Publication floor:** entries below `min_observations = 30` are recorded,
  never published (ADR-023 invariant 5). At the 2026-08-19 look the sleeves
  will have ~30 observations — the floor lifts essentially AT the look.

## §2 Decision-look discipline (campaign-wide FDR budget)

- **Decision looks:** `2026-08-19`, `2026-09-19`, then the 19th of each month
  (next business day when the 19th is not one), until the campaign is closed
  by an amendment.
- **Daily sweeps are monitoring-only.** The nightly artifacts
  (`paired_vs_control.json` incl. its `bh_significant` flags,
  `pbo_scoreboard.json`, `kill_recommendations.json`, PSR/DSR series points)
  carry **no decision authority**. No capital action, no sleeve status change,
  no documentation claim may cite a non-look artifact. Rationale: the same ~11
  hypotheses re-tested daily on nested data makes "first day a flag crosses
  BH" a textbook optional-stopping harvest.
- **FDR is applied once per decision look, within each family** (§3), at
  **BH q = 0.10** over that family's published (n ≥ 30) entries. Below-floor
  entries are excluded from the BH family; their raw p-values are reported as
  a footnote.
- **Across-look inflation is accepted and disclosed:** each look is corrected
  per-family, not across looks. Protection against look-shopping is the
  bounded, pre-registered look schedule itself plus the DSR trials penalty.
  If interim (between-look) declarations are ever wanted, the only path is a
  §9 amendment pre-registering a group-sequential boundary (O'Brien-Fleming
  style) BEFORE the data it would apply to; K-consecutive-runs heuristics are
  rejected.

## §3 Families and tests at each look

All paired tests use the existing machinery, unchanged:
`monitoring/scoreboard_pairs.strategy_paired_daily` — paired daily returns on
shared dates, circular block bootstrap (`block = max(3, round(n^(1/3)))`),
one-sided p = fraction of bootstrap mean-deltas ≤ 0.

**Family A — fast-domain options (N = 11).** Each options sleeve vs
`control_1n` (the options-family equal-weight mean; RESERVED name, never a
sleeve, never a trial). BH q = 0.10 within the family. Family A is the ONLY
family that can trigger VALIDATED.

**Family B — benchmarks (N = 3, informational).**
1. `ocaml_vrp_harvest` vs `benchmark_putwrite` (realized-step series),
2. `vrp_harvest_paper` vs `benchmark_putwrite`,
3. `futures_tsmom_mop` vs `futures_paper_book:sim` (the vanilla 252d TSMOM
   paper-book PSR series — the benchmark its manifest row pre-registered).
   No 1/N construct exists for the futures singleton: a 1/N of one member is
   the member. BH q = 0.10 within Family B.

**Futures is declared NOT a fast domain** for the ADR-023 bar (weekly-cadence
signals). Family B results are reported in full and contribute to learning,
but cannot trigger VALIDATED. Fallback: if the futures-vs-vanilla comparison
is not wired by 2026-08-19, `futures_tsmom_mop` is diagnostic-only at that
look and joins Family B at 2026-09-19.

**Frozen family parameters for the 2026-08-19 look:** options
`family_size = 11`; benchmarks family = 3; global `strategy_trials = 12`.
(§7 defers any 13th sleeve past this look.)

**No slicing.** No post-hoc sub-periods, no subset selection, no
per-instrument re-cuts at a look.

## §4 Gates (per sleeve, at a look)

- **Gate 1 — paired excess:** BH-adjusted one-sided p **< 0.10** within its
  family (Family A for the validation question).
- **Gate 2 — deflated significance:** **DSR ≥ 0.95**, where DSR is the
  PSR-style probability from `research/strategy_tournament.
  global_deflated_sharpe` (0.5 = coin-flip), deflated by the global PG
  `strategy_trials` counter (= 12 at the first look). This is the
  Bailey–López de Prado significance convention and the direct reading of the
  ADR-023 phrase "DSR surviving the global n_trials penalty".
- **PSR (family-deflated) is a reported diagnostic, never a gate** — at
  n ≈ 30 a PSR ≥ 0.95 requirement would be unreachable even for real effects
  and would merely guarantee CONTINUATION by construction.
- **Falsification test (per sleeve; affirmative evidence of harm, not mere
  absence of significance):** significantly **negative** paired excess
  (one-sided in the opposite direction, BH-adjusted p < 0.10 within family)
  OR an ADR-023 §3-D4 kill-criterion trip confirmed by the operator. Low
  power alone can never falsify.

## §5 Outcome branches at a look

**Pre-declared expectation for 2026-08-19: CONTINUATION.** At n ≈ 30 against
an internally-correlated 1/N control, power is low; this first look is
primarily a falsification screen and a data-quality checkpoint. 2026-09-19
(n ≈ 60) is the first serious power look, at which Diebold–Mariano tests with
HAC standard errors become available and may be added as a diagnostic layer
via a §9 amendment locked before that look.

**VALIDATED** — ≥ 1 Family-A sleeve passes Gate 1 AND Gate 2.
- The passing sleeve(s) are annotated `validated: 2026-08-19` in the manifest
  (ordinary PR citing this protocol).
- ADR-021/023's flywheel framing may be updated to cite the specific
  sleeve(s) and look — and nothing broader.
- **No capital scaling.** ADR-005 asymmetry holds. Any scaling decision
  happens no earlier than the 2026-09-19 look, requires explicit operator
  sign-off, and its rule must be pre-registered by §9 amendment before that
  look.

**FALSIFIED** — EVERY Family-A sleeve individually meets the §4 falsification
test.
- The look emits the verdict artifact; the operator (never the machine, per
  ADR-005) executes: flip falsified rows to `excluded` with reasons, stop
  their `sibyl-strat@` units, schedule a post-mortem.
- The flywheel claim in ADR-021/023 references is demoted to "not supported
  at wave-3 (2026-08-19 look)".
- `strategy_trials` is never decremented — trials are counted, not
  un-counted. Family B continues informationally.

**CONTINUATION** — everything else (the expected branch). Sub-branches are
pre-declared so none can be re-narrated later:

| | Gate 1 (BH p<0.10) | Gate 2 (DSR≥0.95) | Handling |
|---|---|---|---|
| C-a | pass | fail | Continue. Real excess vs control that does not yet survive the trials penalty — expected shape of an early true effect. No claim. |
| C-b | fail | pass | Continue. Absolute performance without relative excess over 1/N — not flywheel evidence. No claim. |
| C-c | fail | fail | Continue (unless falsified per §4). |

All CONTINUATION sleeves keep accruing unchanged to the next look. The look's
full table (raw p, BH-adjusted p, DSR, PSR-diagnostic, n) is persisted so the
next look can be compared against a fixed record.

## §6 Cost-model presets (fill-simulator calibration)

- **Presets are frozen as scored** for this campaign: `spy_option` 1.5%
  half-spread per side; `us_equity` 1 bp per side (manifest, #1224).
- A **measure-only calibration harness** (to be built days 2–8; no effect on
  scoring) accumulates observed half-spread `= (ask − bid) / 2 / mid` from the
  placement-time NBBO captured on every trade-log line since #1224, and emits
  a weekly per-instrument-class report: volume-weighted median observed
  half-spread, bootstrap 95% CI, and the ratio observed/preset.
- **Materiality trigger (pre-declared):** observed median half-spread outside
  **[0.75×, 1.25×]** of the preset for an instrument class on **two
  consecutive weekly reports**.
- **Amendment mechanics:** a triggered preset change may be adopted **only at
  a decision look**, applies **forward-only** from the following day, and the
  historical NAV series is **never recomputed** — post-cutover trade-log
  lines carry a `cost_regime` tag. The observed-cost numbers remain a
  diagnostic; there is no dual-booked parallel scored series (panel 5:1
  against dual-booking: two competing performance narratives).

## §7 Family-membership freeze

- The per-leg fill schema (optional per-leg filled quantities on trade-log
  lines; ledger books per-leg when present) is a **booking-correctness fix**
  and may ship at any time — it is additive and changes no existing sleeve's
  booking.
- **`ratio_spread` seeds no earlier than 2026-08-20** (the day after the
  first look), via the standard registration path: its own start date,
  `strategy_trials` 12 → 13 at registration, options `family_size` 11 → 12
  from its date forward, first evaluable look 2026-09-19. No other sleeve may
  be added or removed before the first look.

## §8 Data-quality precondition

The first-cycle launch-guard evidence (2026-07-09: oneshot unit results,
per-sleeve returns rows, `control_1n` row, artifact freshness, PSR/DSR series
rows) is recorded in the ops log. A material data-quality defect discovered
in the accrued series before a look (e.g. a booking bug, a torn checkpoint)
is handled per ADR-023 invariant 3 — fix forward, never rewrite; if the
defect invalidates the accrued window, the look date moves by §9 amendment
rather than the data moving.

## §9 Amendments (append-only)

*(none)*
