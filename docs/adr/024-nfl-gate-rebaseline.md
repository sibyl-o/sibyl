# ADR-024: NFL Promotion-Gate Rebaseline — LF-v4 Replaces Leakage-Inflated v4

**Status:** Accepted (executed 2026-07-11, ratified post-hoc by this ADR — solo-operator audit trail)
**Related:** ADR-005 (autonomy asymmetry), ADR-021 (measurement-first), #1248 (closing-line leakage fix), #1264 (feature allowlist), #1251/#1252/#1253/#1263 (v5 feature + calibration + retrain campaign)

## Context

The NFL v5 audit (#1248) found that production `nfl_v4`'s two most important
features — `consensus_spread` (importance 0.0545, #1) and the closing-line
`opening_consensus` join (#2) — read the SAME game's CLOSING odds at train
time. The market features were rewritten opening-lines-only, which removed
three of v4's 92 trained features (`consensus_spread`, `spread_dispersion`,
`books_count`) from the extractor entirely.

(A fourth closing-derived feature, `total_movement`, was also removed — v4
kept 88 of its 92 trained features under the current extractor.)

That leaves two structural problems the weekly retrain loop (#1253) cannot
fix on its own:

1. **The gate bar is fictional.** `sports_promotion.auto_promote_domain` is
   metadata-only: it compares a candidate's train-time validation metrics
   against the production model's FROZEN registry metrics
   (`sports_promotion.py:300-308`) — no model is ever re-evaluated. v4's
   stored bar (acc 0.6250 / AUC 0.6774 / Brier 0.2247, val-2025) was minted
   in March 2026 from a different training window (2020–2025), different
   odds coverage, and the leaked closing lines. Whatever its direction, the
   bar is UNREPRODUCIBLE — no candidate trained under the current extractor
   is being compared like-for-like against it, which defeats the gate's
   purpose.
2. **v4 serves degraded today.** The paper trader resolves `@production` →
   `models/nfl_v4`, whose four removed features are now NaN at every
   predict (XGBoost routes NaN down learned default branches — defined but
   degraded output, with the model's #1 signal amputated). No interim paper
   trades were contaminated: NFL is off-season, so zero NFL predictions
   were made between #1248's merge (2026-07-10) and this rebaseline.

All four v5 data prerequisites landed before this decision: opening-lines
odds backfill (244,223 rows, 92% of the 2025 holdout covered), plays-2025,
situational_v5 + Elo (#1251), snap-count continuity (#1263), and fail-closed
calibration (#1252).

## Decision

1. **LF-v4 (`nfl_lf4_20260711`) replaces `nfl_v4` as registry production**
   via the operator force path (`sibyl model promote --to-status production`,
   which the offline gate passes for non-crypto IDs by design). LF-v4 is
   v4's exact surviving feature universe: the trainer was fed v4's original
   92-name `feature_names.json` and the #1264 intersect-and-warn mechanism
   dropped the 4 no-longer-emitted names, training on exactly the 88
   survivors with pruning disabled (`--min-feature-importance 0`, exact
   pin) on the weekly-script window (seasons 2021–2025, val 2025,
   n_val=272).
   - This promotion **bypasses the Δ-gate deliberately**: the gate compares
     against v4's leakage-inflated numbers, which this ADR declares invalid
     as a baseline. Forcing an honest model past a fictional bar is the
     entire point; the alternative (waiting for a candidate to beat fiction)
     leaves an amputated model in production indefinitely.
   - LF-v4's honest val-2025 metrics — **acc 0.6360, AUC 0.6778,
     Brier 0.2254** (n_val=272, beta-cal + Venn-ABERS both fitted) — become
     the standing gate bar. Against v4's stored numbers: accuracy higher
     (0.636 vs 0.625), AUC flat within noise (0.6778 vs 0.6774), Brier
     marginally worse (0.2254 vs 0.2247). No causal attribution is claimed —
     the comparison is confounded three ways (odds backfill coverage,
     training window 2021–2025 vs 2020–2025, 4 fewer features), which is
     precisely why this ADR argues frozen cross-era bars are meaningless.
     The rebaseline stands on reproducibility, not the bar's direction: a
     same-window, same-extractor bar that candidates can be compared
     against like-for-like is the deliverable.
2. **v5 candidates gate against LF-v4 normally.** The first candidate
   (`nfl_20260711`: all current features incl. the 4 new v5 families,
   standard 0.005 CV pruning, same seasons/val) goes through
   `sibyl model auto-promote nfl --candidate nfl_20260711` with NO special
   treatment: Δacc ≥ +0.01 ∧ ΔAUC ≥ +0.015 ∧ Brier-not-worse ∧ n_val ≥ 100
   (the standard #1049 thresholds, unchanged) vs LF-v4's honest numbers. First run: acc 0.6029, AUC 0.6720,
   Brier 0.2279 → **HELD** (Δacc −0.0331, ΔAUC −0.0058, ΔBrier +0.0025).
   The CV importance pruner collapsed the 435-feature universe to 15
   survivors (the 0.005 threshold interacts badly with a 435-wide, heavily
   correlated feature set) — the first concrete v5 iteration target.
   LF-v4 stays production; the campaign iterates (pruning threshold /
   `--tune` / family ablations) against a bar that is now honest.
3. **The weekly retrain timer may only be enabled after this rebaseline**
   (August ops item). Every subsequent `retrain_sports_weekly.sh nfl` run
   then auto-gates against an honest incumbent, restoring the ADR-005
   paper-autonomous promotion loop with a truthful bar.
4. **Comparability discipline.** LF-v4 and every v5 candidate in this
   campaign train on identical windows (2021–2025, val 2025) so the gate's
   frozen-metadata comparison is same-holdout, same-split apples-to-apples.
   The known residual asymmetry — the incumbent's bar ages as seasons roll —
   is unchanged from the existing gate design and is re-anchored every time
   a candidate promotes.

## Consequences

- Registry: `nfl_v4` → `deprecated` (its artifacts and metadata remain for
  forensics; its metrics must never again be cited as a baseline).
  `@production` consumers (paper_nfl.toml) resolve the new model at next
  service start — `sibyl-paper-nfl.service` restart is part of the rollout.
- The scoreboard (ADR-021) keeps attributing per-`(model, version)` series;
  LF-v4 and v5 accrue separate live-settled records from their promotion
  dates.
- The v5 campaign's honest claim becomes measurable: any improvement v5
  shows over LF-v4 is attributable to the new feature families + calibration
  stack, not to leakage removal (both sides of the comparison are already
  leakage-free).
- Operator gotcha (bit us during this rollout): a manual `uv run sibyl`
  on gmk WITHOUT `set -a; . /etc/sibyl/env` runs against the JSON registry
  (`.env` does not set `SIBYL_REGISTRY_BACKEND`), while every systemd
  service reads PG. The first promotion landed in JSON only and the paper
  trader kept resolving `nfl_v4`; redone under the pg env (`sibyl model
  scan` + `promote`). Manual registry mutations on gmk must source
  `/etc/sibyl/env` first.
- Anti-pattern recorded: a metadata-frozen promotion gate silently breaks
  when a leakage fix invalidates the incumbent's stored metrics. If a future
  leakage fix removes features from a production model's trained set, the
  rebaseline (retrain-pinned + force-promote + ADR) must be repeated.
