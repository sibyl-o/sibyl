# Sports static predictor admission

## Problem and resulting behavior

The actual MLB plugin defaulted to a 0.4 Bayesian blend even though its XGBoost
model constructor defaulted to zero. A separately loaded sibling posterior could
therefore change a manifest-validated static probability from 0.70 to 0.46, with
unchanged artifact bytes and positive confidence. All three sports models also
applied a domain-global persisted calibration tracker after the static score;
the same bounded fixture changed probabilities to 0.0833. These compositions were
absent from the held-out static validation used by the sports promotion gate.

NFL, MLB and NHL XGBoost serving now retain their static model probability:
classifier score, saved beta calibration, then contract-side conversion; spread/
total heads keep their existing CDF conversion. Saved Venn-ABERS intervals and
model uncertainty-based confidence remain intact. Domain-global adaptive trackers
continue to collect and persist observations, but do not change serving output.
The MLB plugin defaults to zero blending, and an explicit nonzero blend request
cannot authorize a Bayesian composition in these runtime classes. Offline Bayesian
expert loading and prediction APIs remain usable.

Predictions report `prediction_contract="sports_xgboost_static:v1"`,
`postprocessing_policy="static_only"` and `refused_overlays` explaining requested
Bayesian blending or attached adaptive state. These fields describe composition;
they are not a new claim that an old artifact passed evaluation. The policy also
applies to legacy bundles without a sports manifest, since their unversioned
optional overlays have no stronger admission evidence. It preserves useful static
predictions rather than disabling an entire sport. Exact extracted feature copies,
including missing values, accompany successful results for downstream health checks.

MLB/NHL missing or corrupt explicitly pinned artifacts now raise typed load errors
and clear all partially loaded model components. Registry loading records a failure
instead of caching an unloaded object as a successful model. Empty unconfigured
paths remain intentional unloaded defaults. NFL's existing explicit-load error
behavior is preserved.

## Scope and uncertainty paths

- Five changed source files: three model classes, MLB plugin, shared sports artifact
  helpers. No generic factory, registry, tracker subscriber or execution edits.
- The predictor result's saved VA interval and confidence are unchanged by the
  refused overlays. MLB/NHL `_conformal` objects are loaded but are not consumed by
  these classes' `predict_full`; no `expert_uncertainty` variant mutates their result.
- PSI produces an explicitly returned `drift_scale` for risk sizing; this patch
  neither treats it as probability calibration nor attests its mutable state.
- Existing #2230 frozen adopted formulas, raw ensemble calibration, disjoint
  evaluation groups and common-game promotion comparison remain intact.
- No native extractor/resource fingerprinting, artifact publication redesign,
  futures model, settlement logic, production training or deployment is included.

## Evidence

The read-only audit and throwaway probes are preserved at
`/private/tmp/sibyl-sports-residual-audit-20260917.md` and
`/private/tmp/sibyl-sports-residual-fixtures-20260917/`.

New tests deserialize zero-tree XGBoost heads, beta/VA JSON and explicit Bayesian
posterior JSON. They never invoke a fit/train/update routine. DB constructors are
blocked, and all artifact/tracker files are temporary. Fixtures exercise actual
factory/plugin/registry paths, both manifest and legacy bundles, both contract
sides, explicit/default blend requests, fresh model/tracker hydration, and failed
load cleanup. The feature-injection boundary isolates the postprocessor; this does
not claim native feature ingestion or empirical skill.

- Before repair: all 20 focused regressions failed for probability substitution or
  missing explicit-load exceptions, `/private/tmp/sports-admission-red-complete.log`.
- Initial focused model/plugin/admission suite: 234 passed,
  `/private/tmp/sports-admission-focused.log`.
- Final reload, observation-only and offline-expert checks, lint/type checks and
  independent review receipts follow below. Full combined gate is parent-owned.

## Remaining work

A future serving overlay needs its own immutable base/predictor identity, posterior
or mutable-state revision, target/side semantics, held-out or forward evaluation of
the actual final score, and durable deduplicated observation/checkpoint semantics.
The existing domain-only tracker files are not evidence for admitting such a model.

Native extractor source and package resources remain unbound (the audit's real MLB
park lookup probe changed a consumed value while the manifest stayed valid).
MLB/NHL runtime snapshot adapters and NFL's finite allowlist support for the newer
sports manifest/validation files remain separate runtime-receipt work. Current-
season input availability, NHL futures and sports settlement rows remain queued.

### Final focused receipt

- 244 focused model/plugin/static-admission/observation tests passed in 3.68 s,
  `/private/tmp/sports-admission-focused-final.log`.
- Mypy passed all five changed source files, `/private/tmp/sports-admission-mypy.log`.
- Ruff checks and formatting passed; generated stats/module map were already in
  sync; documentation coverage passed.
- Independent review and the full combined gate remain publication requirements.
