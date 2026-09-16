# Sports training and serving artifact contracts

## Objective and authorization

Continue the pipeline audit from sports draft #2215 at `e8cb0456`. The user
authorized fixing the remaining gaps; this successor changes source and offline
fixtures only. No retrain of registered models, deployment, promotion, historical
rewrite, or live database write is authorized or performed.

## Root causes

- NFL calibrates the primary classifier but serving averages seed files 43–46.
  Neither the averaging membership nor calibrator input is saved as a contract.
- All sports trainers inject mutable FeatureStore formulas after extraction;
  serving runs only native extractors. Cross-row DSL formulas also have no
  defined single-game serving context.
- NFL reports metrics on the full validation partition, including calibration
  rows. MLB/NHL use the same rows for calibration and reported raw metrics.
  Stored registry metrics therefore cannot establish a common holdout comparison
  of the static serving score.

## Design

1. A versioned sports artifact manifest pins domain, ordered trained features,
   adopted formula/name/version recipes, raw home-win score aggregation and
   member filenames, and digests of the consumed model/calibration artifacts.
   New NFL bundles explicitly average the primary plus seeds 43–46 before fitting
   beta and Venn-Abers calibration. Loading checks the saved definition; it does
   not infer new semantics from old artifact filenames.
2. A sports-only feature helper snapshots adopted definitions from FeatureStore
   and evaluates supported row-wise formulas identically in batch training and
   one-game serving. It never reads FeatureStore during serving. Rolling means,
   rolling standard deviations, percentage changes and rolling z-scores are
   excluded because their cross-game row history has no serving contract.
   Missing trained feature names are structural errors; present nullable values
   retain the model's learned missing-value behavior and existing starvation gate.
3. Legacy single-score models keep their existing transforms. Calibrated NFL
   seed ensembles without an explicit score contract refuse loading, requiring
   an offline refit rather than a silent calibrator migration. A malformed or
   mismatched new manifest refuses serving. Legacy adopted features without a
   saved definition cannot be fabricated from the current FeatureStore.
4. Evaluation rows must be separate from training, early stopping and calibration,
   and strictly later than calibration. Split boundaries preserve entire NFL
   season/week groups or MLB/NHL provider game-date groups; incomplete chronology
   or too few distinct groups cannot produce validation evidence.
   Saved evidence, when produced, identifies games, labels, and the artifact's
   static serving probabilities. A promotion comparison must use identical
   labeled games and preserve existing gain/floor/window policy. Missing legacy
   evidence remains an explicit blocker; it is never invented or backfilled.

## Boundaries and alternatives

Using the current FeatureStore at serve time was rejected: a later formula edit
would change an already-registered model. Silently adding the primary to old NFL
ensembles was rejected: their saved calibrators would still have unknown input
basis. Common FeatureStore and shared factory/execution code remain untouched.
Adaptive settlement calibration and optional Bayesian overlays are separate
runtime layers; static artifact validation does not certify their live behavior.

## Verification

Use actual small XGBoost fits and real calibrator save/load for score parity;
real temporary FeatureStore catalogs for frozen formula provenance; actual
domain model extraction boundaries for serving; malformed and legacy artifacts
for refusals. No dependency installation or live services. Test invocation uses
the existing main checkout virtualenv with this worktree's `src` on `PYTHONPATH`.
