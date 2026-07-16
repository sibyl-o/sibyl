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

Sign-off: ☑ **operator approved the amendment above (2026-07-15).**

**Amended check invocation (execution-ready — run when the candidate reaches
≥100 genuine settled games, expected late Jul–late Aug):**

```bash
/home/sibyl/sibyl/.venv/bin/python scripts/check_mlb_live_secondary.py \
    --baseline market --n-target 100 --tolerance 0.01 --brier-ceiling 0.25 \
    --json /tmp/adr025_mlb_look1.json
```

Exit 0 = PASS or INSUFFICIENT_N (report-only); exit 2 = FAIL (execute the
pre-declared fail action: revoke mlb_20260712's production status).

**Scheduled**: `sibyl-adr025-mlb-look1.timer` (gmk user-scope, daily 10:20 UTC)
runs this invocation via `scripts/adr025_mlb_look1_watch.py` and journals
`ADR025_LOOK1_WATCH: status=ACCUMULATING|VERDICT ...`. The unit goes RED on
FAIL (the revoke stays operator-executed). After a rendered verdict, act, then
`systemctl --user disable --now sibyl-adr025-mlb-look1.timer`.

**Collision ruling (2026-07-16, panel 6/6 — see ADR-025 §4 codification):** a
parallel operator session signed a hybrid anchored-excess variant of this rule
on 2026-07-16. The rule above (first-signed-and-deployed) STANDS for look-1 —
unchanged, no advisory looks alongside. The hybrid is codified as the FORWARD
gate for look-2+ / NHL Oct-7 / all future sports promotions
(`evaluate_forward_gate`, `--baseline forward`) and is retro-validated on this
look-1 window post-cycle only.

## 2. Crypto ECE re-gate recheck (rolling recal — KILL currently STANDS)

Dry-run findings (2026-07-15):
- `scripts/refit_rolling_calibrators.py` **WRITES calibrator sidecars** (inert
  while `SIBYL_CRYPTO_ROLLING_RECAL` is off, but NOT a pure dry-run — do not treat
  a rehearsal as read-only).
- ⚠ **All 5 v17 DL models reported an IDENTICAL ECE = 0.1911** — ROOT-CAUSED
  2026-07-15 (parallel session, `project_v17_identical_ece_root_cause_2026-07-15`):
  the ECE metric is INNOCENT; the v17 cohort SERVING stream has been dead since
  the ~mid-June real-ladder switch (far-boundary sequences None → `_p_above`
  0.5-fallback fires BEFORE any model runs → the event ladder telescopes betweens
  to exactly 0.0 and tails to 0.5, identically for all five architectures).
  **The Jul-20 ECE recheck CANNOT render a KEEP/KILL verdict — the stream it
  would measure is dead.** Recalibration is GATED on the serving fix; the #1320
  signal-watch is also watching the dead stream. Verdict deferred until the
  serving fix lands and genuine per-model outcomes re-accrue.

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
