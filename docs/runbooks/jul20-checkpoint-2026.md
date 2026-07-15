# Jul-20 2026 checkpoint — operator runbook + pre-recorded decisions

Prepared 2026-07-15 (dry-runs executed on gmk; panel-consulted 4/4 on the ADR-025
baseline decision). Everything here is recorded BEFORE the checks run — fix-forward
discipline: no rule below may be adjusted after seeing results.

## 1. ADR-025 mlb live-secondary (mlb_20260712) — baseline amendment [OPERATOR SIGN-OFF]

**Problem (discovered 2026-07-15 dry-run).** The pre-specified comparison —
candidate live Brier over its first ~100-200 settled events vs the incumbent's
preceding same-length window (+0.01 tolerance) — is **unsatisfiable**: the
incumbent `mlb_honest2_20260711` recorded ZERO genuine pre-game forecasts (140/140
ledger rows were lookahead contamination, quarantined 2026-07-13) and is
deprecated, so it will never accrue a valid window.

**Amendment (panel-consulted, unanimous — adopt on sign-off):**
- The incumbent leg is **waived for this promotion cycle only**.
- Comparator: **same-game market-implied paired Brier** — the de-vigged market
  probability from `market_price_cents` recorded on the same row at decision time.
- Window: the candidate's first **≥100 settled genuine pre-game forecasts** (the
  `scripts/check_mlb_live_secondary.py` contamination filter defines "genuine";
  currently 4 settled; MLB cadence ⇒ expect the trigger late Jul–late Aug).
- **Pass:** Brier_candidate ≤ Brier_market + 0.01 on the identical game set.
- **Guardrail (secondary):** candidate live Brier ≤ 0.25 absolute — a
  "non-regressing but unskillful" forecast still fails.
- **Fail action:** revoke `mlb_20260712`'s production status; production falls back
  to the market-follower baseline behavior (NOT to the deprecated incumbent, whose
  live record is provably invalid). File the post-mortem ticket.
- Scope: look-1 of THIS promotion only. Future promotions resume the incumbent
  comparison once a clean live-incumbent window exists.

Sign-off: ☐ operator approves the amendment above (date: __________)

## 2. Crypto ECE re-gate recheck (rolling recal — KILL currently STANDS)

Dry-run findings (2026-07-15):
- `scripts/refit_rolling_calibrators.py` **WRITES calibrator sidecars** (inert
  while `SIBYL_CRYPTO_ROLLING_RECAL` is off, but NOT a pure dry-run — do not treat
  a rehearsal as read-only).
- ⚠ **All 5 v17 DL models reported an IDENTICAL ECE = 0.1911 over identical
  24,232 rows.** Five distinct architectures with byte-identical calibration error
  strongly suggests the calibrator inputs are NOT per-model (a shared
  validator-outcomes stream keyed identically), i.e. the recheck as currently
  runnable measures ONE series five times. **Do not render a KEEP/KILL verdict off
  this tool until the input keying is verified per-model.** Investigate first;
  if inputs are genuinely shared, the pre-registered recheck needs its metric
  source fixed before any verdict counts.

## 3. Weather W-c PAVA batch-seam — documented deferral

The defect: weather's XGBoost blend emits per-strike jitter so exceedance ladders
are occasionally non-monotone; the tested `WeatherPredictionModel.enforce_monotonicity`
(PAVA) exists but is never called — the batch seam (all thresholds of one
city/date/metric scored together) does not exist in the per-contract predict path.
Incoherent events are honestly DROPPED from CRPS (never scored on a corrected
distribution the model didn't emit).

**Why deferred:** weather has only ~16 fully-settled events — below the 30-obs
publication floor — so the binding constraint is ACCRUAL, not coherence; wiring
the seam today changes nothing observable until the event count approaches the
floor. Revisit when weather settled-events ≳ 25 (check
`alpha_event_ledger WHERE domain='weather' AND settled_at IS NOT NULL`).
Fix shape when built: mirror the crypto coherent-partition pattern (#1352) —
a memoized per-(city,date,metric) ladder in the model's predict path.

## 4. Season-startup state (for reference)

- NFL 2026: schedule ingested 2026-07-15 (272 games, all kickoffs, Sep 10–Jan 10)
  — the NFL game-start guard's data source is populated. Weekly `sibyl-ingest-nfl`
  timer enablement keeps kickoffs fresh in-season.
- NHL 2026-27: schedule unpublished as of 2026-07-15 (0 games at October probes).
  With the dynamic-season CLI default + unit fix (#1359) and the timer enabled,
  it auto-populates `nhl_games.game_start_utc` on publish with zero operator action.
