# VS-10 paired retrain — trial record (verdict: INVALID, 2026-09-02)

Pre-registration: `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`
(LOCKED at the #2080 merge, 2026-09-02 10:02Z). This directory is the §6/§7 artifact
of record, copied verbatim from gmk `/home/sibyl/ab_meta_20260902/` (which remains
on disk, read-only by convention).

## What happened, in order (all times ET, 2026-09-02)

1. **06:34** — store frozen (455-file byte hash), manifest `102a6fe8089e7b36`
   created at HEAD `e094bf44`, porcelain 0 (55 runtime paths moved to
   `.git/info/exclude` first — an untracked daily-churn status file would have
   shifted the bytes-bound code identity mid-trial).
2. **07:27** — cross-session collision: a second operator session stopped the
   determinism unit 52 minutes in and its `cp -a` nested a second store copy
   into the frozen dir. **The immutable-manifest guard refused the relaunch on
   `store content hash` — the §3.2 freeze working as designed.** Pollution
   removed, store verified byte-identical to the manifest (0 files newer),
   clean relaunch 07:30.
3. **09:58** — determinism license GREEN: `identical: true` — both arms of
   seed 42, trained twice, byte-identical decision artifacts
   (`determinism_check.json`, ledger-anchored `d6791c73…`).
4. **10:01** — trial launched (`--arms baseline,treatment`, one invocation).
5. **11:31** — **verdict: INVALID.** Feasibility gate: decision `infeasible`,
   noise floor **0.0227** (sd_AA 0.0278 × √(2/3)) vs the 0.0100 bound — ABOVE
   the (0.0100, 0.0141] extension band, so the pre-registered K-extension
   never fired, no treatment arm trained, and D / S_T never existed.

## The observables (aa_report.json)

| seed | baseline rank IC | best_iteration |
|---|---|---|
| 42 | −0.0075 | 1 |
| 7 | −0.0425 | 1 |
| 101 | +0.0124 | 3 |

Determinism license: `identical: true` (seed 42, both arms, trained twice,
byte-identical decision artifacts) — so a rerun reproduces these exact numbers.

sd_AA = 0.0278; pairwise |ΔIC| up to 0.0549. Early stopping halts at 1–3 trees:
on the corrected shared-calendar basis the fitted models are near-stumps
(observable), and because reruns are byte-identical the scatter is a property
of the RECIPE across seeds, not of this run; whether it is irreducible or
shrinks at larger K is precisely what a §8 pilot would measure — three seeds
cannot say. The magnitude is consistent with the §2 prior evidence (weekly
corrected-basis draws sd ≈ 0.03–0.04). The gate did exactly what it was built
to do — declared `infeasible` and, per §7, halted before any treatment
compute — rather than run a ±0.02-rail screen through 0.0227 of instrument
noise. **The `use_meta_features` question is UNANSWERED by design —
the instrument refused; it did not measure.**

## What §7 licenses now (operator decisions, none taken here)

Per the INVALID row: a §8 amendment must state what changed BEFORE any re-run.
The arithmetic, laid out and nothing more:

* **Wider rail**: feasibility needs rail ≥ 2 × floor ⇒ at this sd, a rail of
  **±0.0454 or wider** — at which point the screen's rail approaches the
  ADR-028 promotion bar itself (**S_T ≥ 0.0563**, the pre-registration's own
  §4 constant); state honestly what such a screen is for.
* **More seeds at the ±0.02 rail**: floor ≤ 0.0100 needs
  K ≥ 2·(sd/0.01)² ≈ **16 seeds** (≈ 32 trains ≈ 2 days on gmk) — and sd_AA
  itself is a 3-seed estimate, so a §8 amendment going this way should
  re-derive K from a larger pilot, not from 0.0278.
* **Accept the finding**: at this instrument precision the recipe-level
  meta-features question may simply be unanswerable; the standing default
  (`use_meta_features=False` as pending-retest policy) already encodes that.

The attempt-level INVALID verdict lives in the hash-chained trial ledger
(`attempts.jsonl`, sealed) and in this filing; no LEVER-level row is written to
`research_verdicts` — a feasibility-gate INVALID is not an outcome on
`use_meta_features` (§7). On the K-extension: §7's INVALID row carries a
"K-extension has already been spent" clause that was drafted for the
extend-then-fail path; that path never occurred — the extension's trigger
condition (floor ∈ (0.0100, 0.0141]) was never met at 0.0227, so it never
fired. This filing does not claim the extension remains available to a future
attempt: whether any §8 re-run design carries a fresh extension is for that
amendment to state.

## Disposition (2026-09-02, after this filing)

The operator adopted **accept-unanswerable** per the unanimous 7-leg F20
consult — recorded as the pre-registration's first §8 entry (with the named
reopen trigger). No re-run is authorized.

## Ops footnote

The collision (item 2) cost one extra ~3h determinism cycle and is recorded in
the systemd journal (`sibyl-vs10-determinism`, invocation ids) and the session
handoff; the recovering session and the colliding session coordinated by
cross-session message; the colliding session's queued auto-deploy of gmk was
killed, and the manifest guard had already refused on the store content hash —
the bound code identity was never shifted.
