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

sd_AA = 0.0278; pairwise |ΔIC| up to 0.0549. Early stopping halts at 1–3 trees:
on the corrected shared-calendar basis the recipe is near-stump, and the seed
scatter is structural, not incidental. This is consistent with the §2 prior
evidence (weekly corrected-basis draws sd ≈ 0.03–0.04) — the gate did exactly
what it was built to do: refuse to run a ±0.02-rail screen through 0.0227 of
instrument noise. **The `use_meta_features` question is UNANSWERED by design —
the instrument refused; it did not measure.**

## What §7 licenses now (operator decisions, none taken here)

Per the INVALID row: a §8 amendment must state what changed BEFORE any re-run.
The arithmetic, laid out and nothing more:

* **Wider rail**: feasibility needs rail ≥ 2 × floor ⇒ at this sd, a rail of
  **±0.045 or wider** — at which point the screen can only catch effects larger
  than the gate bar itself (0.0563); state honestly what such a screen is for.
* **More seeds at the ±0.02 rail**: floor ≤ 0.0100 needs
  K ≥ 2·(sd/0.01)² ≈ **16 seeds** (≈ 32 trains ≈ 2 days on gmk) — and sd_AA
  itself is a 3-seed estimate, so a §8 amendment going this way should
  re-derive K from a larger pilot, not from 0.0278.
* **Accept the finding**: at this instrument precision the recipe-level
  meta-features question may simply be unanswerable; the standing default
  (`use_meta_features=False` as pending-retest policy) already encodes that.

No verdict row is written to `research_verdicts` (INSUFFICIENT/INVALID at the
feasibility gate is not an outcome on the lever — §7). The K-extension was NOT
consumed: it never triggered (the floor overshot the band).

## Ops footnote

The collision (item 2) cost one extra ~3h determinism cycle and is recorded in
the systemd journal (`sibyl-vs10-determinism`, invocation ids) and the session
handoff; the recovering session and the colliding session coordinated by
cross-session message, and the colliding session's queued auto-deploy of gmk
was killed before it could shift the bound code identity mid-trial.
