# Crypto P1a xgb_pava partition is DEGENERATE (diagnosed 2026-07-14, panel-consulted)

## Finding
P1a (#1346 "Option B xgb_pava", merged 2026-07-14 morning) fixed the Σp over-count
(2.6-3.3 → ~0.87) but produces a **coherent-sum, semantically-degenerate distribution**:
the XGBoost `_raw_p_above` provider returns a FLAT ~0.17-0.18 for every boundary
(verified from live rows: event KXETH-26JUL1418, less<1030 pp=0.822 vs market 1¢;
all betweens telescoped to ~0 → 0.01 clamp vs market up to 70¢; same constant 0.820-0.822
on BTC and ETH). PAVA can't rescue a flat CDF — it telescopes ~82% of mass into the
bottom tail. P1a's own `_raw_p_above` docstring admits "XGBoost saturates flat" beyond
±15% of spot but calls it "not catastrophic" — empirically it IS, and the flatness
extends to near-money boundaries too (possible causes: learned insensitivity to the
moneyness/norm_distance features it does have, or a stale current_price in the context
prices df; sub-cause doesn't change the fix).

## Live coverage impact
Last-3-days: 284 partitions, only 125 coherent (Σp∈[0.9,1.1]), avg Σp 1.648 (mixed
legacy paths + P1a). The ADR-021 crypto RPS scoreboard + the mandatory paired-RPS
live_confirmation gate are computed over partitions like this → untrustworthy.

## Panel verdict (7-leg consult, 6/6 responding, unanimous)
1. Root cause class: boundary-insensitive p_above (confirmed from data, not just theory).
2. between=0.010 anomaly: clamp floor presenting a near-zero telescoped band (NOT
   stale spot — 0 stale warnings in 24h; refuted that leg of the panel diagnosis).
3. FIX: route the ENTIRE recorded partition (tails+betweens) through
   `event_ladder.band_probabilities(markets, lognormal_p_above)` — monotone, Σ≈1 by
   construction, strike-sensitive; stamp as forecast_prob at record time. XGB path
   UNTOUCHED for trading/sizing. Do NOT renormalize XGB tails; PAVA-over-flat is garbage.
4. Sequencing: fix-forward record path + coherence-filter scoreboard reads
   (Σp∈[0.9,1.1]) + spot-freshness guard (a coherent ladder on a stale spot is
   coherently wrong). Never rewrite recorded rows.

## Status — RESOLVED 2026-07-15, live-verified
Operator approved; TWO fixes shipped (the "fix one link → expect another" chain):
1. **#1352** — partition p_above → `lognormal_p_above` (xgb sweep benched); spot
   PROVENANCE guard (`_spot_live_assets`); tte-scaled confidence. First live
   re-verify showed Σp=1.040 = 0.5+0.5+clamps → exposed link 2:
2. **#1355** — parser expiry ET→UTC conversion wrapped the hour WITHOUT carrying
   the day (`(hour_et−offset)%24`): every ET-evening event stamped 24h early →
   "expired all day" → tte=0 → lognormal degenerate 0.5. Fixed via full
   `astimezone(UTC)` stamp (year/month/day/hour together).

**FINAL LIVE VERIFICATION (2026-07-15, gmk, model crypto_v16b):**
- KXBTC-26JUL1518: **188 brackets recorded, Σp = 1.000 exactly**; KXETH: 75, Σp=1.000.
- Textbook lognormal bell: peak 0.205 at spot (~64.9k), smooth decay, far tails 0.000
  (was 0.822-in-a-1¢-tail). Coverage blocker CLOSED.
- ATTRIBUTION CORRECTION: the 188-bracket full-ladder recording is **#1353 P1b**
  (built + merged by a PARALLEL session, rebased over #1352; `record_only` col,
  migration 054, single-writer end-of-cycle pass) — deployed together with my
  #1352/#1355 in the same gmk pulls. The verified result is the JOINT chain:
  P1b records the full ladder, lognormal+expiry fixes make the values real.
  This observation IS the "Task 10 soak proof" that session was waiting for
  (~188 rows/(event,identity), Σp≈1).

Residual: the benched XGB sweep needs a strike-sensitive retrain before it can ever
return; all 5 v17 DL models showed identical ECE=0.1911 in the Jul-20 dry-run
(suspicious — investigate at the Jul-20 checkpoint).
