# Core optional wiring audit completion

Scope: repair the confirmed contextual-selector object mismatch and prediction
feature-health handoff. Preserve explicit opt-in, ordinary domain wrappers and
actual fill attribution. Draft PR only; no live configuration changes.

1. Reproduce healthy-cache reuse, cross-domain group contamination, and unknown
   strategy-name execution with focused regressions.
2. Bind health caching to contract, domain and exact vector; select only that
   domain's declared groups. Domain group requirements replace the old global
   NFL-sized count floor. Preserve missing/nonfinite inputs for validation.
3. Copy model inputs at prediction time through directional/hybrid signal
   metadata; forward snapshots in market, arbitrage and cycle risk calls.
4. Construct only explicitly named tick-driven strategy arms; own their lifecycle
   inside domain wrappers. Reward actual fills only and omit ambiguous mixed-arm
   contract PnL instead of assigning it to the final fill.
5. Exercise factory, strategy, risk and LiveTrader regressions; independently
   review the resulting source, run repository pre-push checks and publish draft.

## Limits

The optional selector remains disabled by default. Additional arms require
`strategy.contextual_bandit.strategy_names`; enabling the selector alone adds no
strategies. Cycle-driven strategies are rejected because per-contract selection
has no defined portfolio allocation semantics. The selector's learned state is
process-local; a restart starts a new learning cohort. No production performance
or promotion is implied.

A missing or conflicting prediction vector blocks feature health when groups
are configured. The gate does not invent inputs or re-extract after scoring.
The factory's per-domain checkers assess critical groups and compression; global
PCA/AE/PSI detector objects are not shared across differently shaped domains.
Existing model-side drift hooks continue to run.

## Independent review corrections

The first review reproduced four boundary failures: sibling fill callback
starvation, forecast-only events consuming execution rewards, non-predictive
arms unable to satisfy enforced feature health, and incomplete startup rollback.
The follow-up isolates child callbacks/cleanup, requires positive integer fill
quantity for settlement rewards, and rejects incompatible arm configurations
under the existing enforced health policy. It never disables that policy itself.
Regressions use the real SettlementEvent and MarketMaker inventory paths.
