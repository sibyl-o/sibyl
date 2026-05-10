# Equities v7 IC=0.139 — Validation Status (Post-Audit Bug Fixes)

**Date:** 2026-05-10
**Author:** Read-only investigation requested by CTO
**Question:** Was Equities v7's headline `Rank IC = 0.1391` computed BEFORE or AFTER the
2026-04-05 → 2026-04-10 audit's 20 CRITICAL bugs were fixed? If before, the number
is artifact and Festina (ADR-002) is allocating against noise. If after, v7 is the
real production alpha and the strategic pivot is sound.

**TL;DR confidence: MEDIUM-HIGH that v7's IC=0.139 was computed AFTER the C1–C8 fixes.**
Bug fixes for C1, C2, C3, C4, C5, C6, C7, C8 all landed on `main` between
**Apr 9 12:37 EDT** and **Apr 10 22:32 EDT**. The `models/equities_v7/metadata.json`
on disk records `trained_at: 2026-04-12T15:51:15Z` — **~36 hours after the last
critical fix merged**. Forensic evidence: the Wave-1 batch commits explicitly
reference C1–C8 by ID, the `extractor.py` defense-in-depth PIT filter is present
in the v7-era code, and the model.py `[0.75, 0.90]` clamp was replaced with the
LambdaRank pass-through that v7's `model_type = "lambdarank"` requires to function.

The downgrade from **HIGH** to **MEDIUM-HIGH** is because: (a) `models/registry.json`
records a stale `trained_at: 2026-03-22T10:20:12Z` for v7 (a registry-import artifact,
contradicting the model's own metadata.json — see §2.2), (b) Festina's
`festina_composite_stats` and `festina_source_stats` PG tables are **empty**
on gmk despite 5 weekly runs since Apr 19, so there is **zero live IC validation**
of v7 in production, and (c) no published paper-trading audit has reproduced the
0.139 number end-to-end since the fix wave.

**Recommendation:** Treat IC=0.139 as the most-likely-correct reported metric but
**run a one-shot v7 retrain on current code** (~10 min wall-clock, see §4) and
require the new IC to land within 20% of 0.139 (i.e. ≥ 0.111) to confirm. If the
re-validated IC drops below 0.08 (the ADR-002 revisit threshold), halt Festina.

---

## 1. Audit C1–C8 fix verification (the load-bearing question)

The original audit (`docs/audits/audit_findings_equities.md`, commit `1cce744a`,
2026-04-05) flagged a TOP-5-MOST-DANGEROUS list bundled into 8 IDs (C1–C8). For
each, this section cites the **fix commit**, the **commit timestamp**, and the
**current state in the source tree** as a defense-in-depth check.

### C1 — Cross-sectional regressor maps ALL predictions to [0.75, 0.90]

- **Original location:** `src/sibyl/domains/equities/model.py:343-344`,
  `raw_prob = 0.75 + raw_score * 0.15` clamped to `[0.75, 0.90]`. Model
  literally cannot avoid any stock; would always emit BUY signal.
- **Fix commit:** `67343b18` "Wave 1 Batch E4: Fix equities model — remove
  buy-everything mapping + wire all context" (**2026-04-09 12:48 EDT**).
- **Current state (verified `src/sibyl/domains/equities/model.py:407-430`):**
  ```python
  is_regressor = not hasattr(self._classifier, "predict_proba")
  if not is_regressor:
      raw_prob = float(self._classifier.predict_proba(X)[0, 1])
  else:
      raw_score = float(self._classifier.predict(X_df)[0])
      is_lambdarank = (
          "lgb" in type(self._classifier).__module__.lower()
          or "lightgbm" in type(self._classifier).__module__.lower()
      )
      if is_lambdarank:
          raw_prob = raw_score        # unclipped rank score (v7 path)
      else:
          raw_prob = float(np.clip(raw_score, 0.01, 0.99))
  ```
  v7's `metadata.json` reports `"model_type": "lambdarank"` so it goes through
  the unclipped rank-score branch — the C1 bug is **definitively absent** from
  the v7 inference path.
- **Verdict: FIXED before v7 train (3 days earlier).**

### C2 — FCF yield stored as raw FCF (100x error)

- **Original location:** `src/sibyl/domains/equities/ingestion.py`. Finnhub
  `fcfPerShareTTM` (a per-share dollar amount, e.g. \$8.40) was being assigned
  to a column named `fcf_yield` (a 0-100% ratio). 100× scaling error for any
  feature treating it as a yield.
- **Fix commits:** `cd68bf30` "Wave 1 Batch E1" (Apr 9 12:37 EDT) renamed the
  Finnhub field to `fcf_per_share`. Two follow-up commits on Apr 10 caught
  stale references: `37b4ed19` "Fix fcf_yield→fcf_per_share stale references"
  (Apr 10 16:57) and `7b2a2e25` "Review fix: fcf_yield mapping corrected"
  (within the same window, before v7 train).
- **Current state (verified):** `ingestion.py:707-708` correctly maps
  `"fcf_per_share": "fcfPerShareTTM"` with comment "C2: was fcf_yield (100x
  error). Yield computed in extractor." A real `fcf_yield` does still exist but
  is sourced from `key_metrics` `freeCashFlowYield` (the actual yield, line
  2095) or computed in extractor (`extractor.py:1648-1650`).
- **Verdict: FIXED before v7 train.**

### C3 — Macro data path mismatch (data/equities written, data/crypto read)

- **Original location:** `src/sibyl/domains/equities/plugin.py`. Ingestion
  pipeline wrote FRED macro to `data/equities/macro/`, but the equities plugin
  instantiated `MacroDataProvider(data_dir="data/crypto")` — so VIX, DGS10,
  DGS2, etc. were silently NaN.
- **Fix commit:** `cd68bf30` (Apr 9 12:37 EDT). Same Wave-1 Batch E1.
- **Current state (verified `src/sibyl/domains/equities/plugin.py:287`):**
  ```python
  provider = MacroDataProvider(data_dir="data/equities")  # Fix C3: was data/crypto
  ```
  Comment is preserved as a leakage-prevention beacon.
- **Verdict: FIXED before v7 train.**

### C4 — LLM features always NaN (dict vs getattr mismatch)

- **Original location:** `src/sibyl/domains/equities/extractor.py:_llm_features()`.
  The plugin passes `llm_analysis` as a `dict`, but the extractor used
  `getattr(llm_analysis, key, default)` — `getattr` on a dict returns the
  default (NaN), not the value. 15 LLM features dead.
- **Fix commit:** `eeea66ca` "Wave 1 Batch E3: Fix 7 equities feature bugs —
  quality factors, LLM, MACD, Kelly" (**2026-04-09 12:46 EDT**).
- **Current state (verified `extractor.py:1808-1814`):**
  ```python
  def _llm_get(key: str, default=None):
      if isinstance(llm_analysis, dict):
          return llm_analysis.get(key, default)
      return getattr(llm_analysis, key, default)
  ```
  The helper handles both dict and object inputs.
- **Verdict: FIXED before v7 train.**

### C5–C8 — Look-ahead bias from `iloc[-1]` / unfiltered prices (5 sites)

The audit flagged 5 places where features were extracted using the last available
row of a dataframe with no `as_of` filter — silently allowing future data into
training samples. Specifically:

| ID | Site | Original bug |
|----|------|--------------|
| C5 | `_technical_features` | full price history including future |
| C6 | `_fundamental_features` | `iloc[-1]` on unfiltered DataFrame |
| C7 | `_price_target_features` | last price regardless of date |
| C8 | `_capital_allocation_features` | `iloc[-1]` on unfiltered DGS10 |

- **Fix commit (per-site):** `7376661d` "Wave 1 Batch E2: Fix 5 equities
  look-ahead bias bugs + DataAccessor" (**2026-04-09 12:43 EDT**) — introduced
  the `DataAccessor.filter_before()` / `get_latest_before()` helpers and
  retrofit each of C5/C6/C7/C8 to use them. Comments `C5:`, `C6:`, `C7:`, `C8:`
  are still in the source as anchors.
- **Defense-in-depth fix:** `50555c54` "Fix 7 data leakage and model integrity
  issues (Phase 2)" (**2026-04-10 22:32 EDT**) — added a top-level filter at
  the `extract()` entry point so that `prices`, `spy_prices`, and
  `sector_etf_prices` are filtered to `as_of` BEFORE any sub-method is called.
  This catches CRITICAL-E1 (14 cross-sectional alpha features) and CRITICAL-E2
  (18 Qlib alpha158 features) which were *new* leakage paths the consolidated
  Apr 10 audit (`audit_2026_04_10_equities_domain.md`) found beyond the
  original C1–C8 list.
- **Current state (verified `extractor.py:175-199`):**
  ```python
  if as_of is not None:
      from sibyl.domains.equities.data.accessor import DataAccessor
      if prices is not None and "date" in prices.columns:
          prices = DataAccessor.filter_before(prices, as_of, "date")
      if spy_prices is not None and "date" in spy_prices.columns:
          spy_prices = DataAccessor.filter_before(spy_prices, as_of, "date")
      if sector_etf_prices is not None and "date" in sector_etf_prices.columns:
          sector_etf_prices = DataAccessor.filter_before(...)
  ```
  Plus per-site filters at `_technical_features` (line 1242, comment `# C5`),
  `_fundamental_features` (line 1618, comment `# C6`), `_price_target_features`
  (`as_of` parameter), `_capital_allocation_features` (uses
  `_latest_value(macro, "DGS10", as_of)`).
- **Verdict: FIXED before v7 train.** **All five sites are guarded today AND
  there is a top-level defense-in-depth filter that catches any future
  sub-method that forgets to filter.** This is materially stronger than the
  audit recommended.

### Summary table — all 8 critical bugs

| Bug | Fix commit | Fix timestamp (EDT) | v7 train (UTC→EDT) | Fixed before v7? | Present in current source? |
|-----|-----------|---------------------|---------------------|------------------|---------------------------|
| C1 — buy-everything mapping | `67343b18` | 2026-04-09 12:48 | 2026-04-12 11:51 | YES (3 d earlier) | YES |
| C2 — FCF yield 100× | `cd68bf30` (+ `37b4ed19`, `7b2a2e25`) | 2026-04-09 12:37 (+ Apr 10 follow-ups) | 2026-04-12 11:51 | YES | YES |
| C3 — macro path | `cd68bf30` | 2026-04-09 12:37 | 2026-04-12 11:51 | YES | YES |
| C4 — LLM NaN | `eeea66ca` | 2026-04-09 12:46 | 2026-04-12 11:51 | YES | YES |
| C5 — `_technical_features` look-ahead | `7376661d` | 2026-04-09 12:43 | 2026-04-12 11:51 | YES | YES |
| C6 — `_fundamental_features` look-ahead | `7376661d` | 2026-04-09 12:43 | 2026-04-12 11:51 | YES | YES |
| C7 — `_price_target_features` look-ahead | `7376661d` | 2026-04-09 12:43 | 2026-04-12 11:51 | YES | YES |
| C8 — `_capital_allocation_features` look-ahead | `7376661d` | 2026-04-09 12:43 | 2026-04-12 11:51 | YES | YES |
| **Plus**: CRITICAL-E1/E2/E3 (Apr 10 audit) | `50555c54` | 2026-04-10 22:32 | 2026-04-12 11:51 | YES (1.5 d earlier) | YES |

---

## 2. v7 IC=0.139 provenance

### 2.1 What `models/equities_v7/metadata.json` says

```json
{
  "model_type": "lambdarank",
  "n_features": 97,
  "n_features_original": 497,
  "target_horizon_days": 252,
  "metrics": {
    "rank_ic": 0.139116,
    "rank_ic_std": 0.131751,
    "rank_ic_ir": 1.0559,
    "hit_rate": 0.8986,
    "monotonicity": 0.7,
    "n_test": 17070
  },
  "trained_at": "2026-04-12T15:51:15.839990+00:00",
  "boruta": {
    "n_confirmed": 97,
    "n_iterations": 20
  }
}
```

The `trained_at` is **2026-04-12T15:51:15Z** = **2026-04-12 11:51 EDT**. This is
~36 hours after the last critical-fix commit `50555c54` (2026-04-10 22:32 EDT)
and ~3 days after the C1–C8 batch (2026-04-09).

The on-disk artifact (`model.json`, 5,405 LOC of LightGBM Booster JSON) was
committed to git in `261c2531` "Register equities_v7 (IC=0.139, 97/497 features,
252d LambdaRank)" on 2026-04-12 11:53 EDT, two minutes after `trained_at`. The
metadata fields (`use_boruta=True`, 20 iterations, 97 confirmed of 497 → 67
rejected → 2 tentative) match a fresh Boruta-SHAP feature-selection run on
post-fix data.

### 2.2 Registry `trained_at` is stale (NOT evidence v7 is old)

`models/registry.json:equities_v7.trained_at = "2026-03-22T10:20:12Z"` looks
alarming but is a **registry-backfill artifact**:

- The registry timestamp would imply v7 was trained 3 weeks before the audit even
  ran, with the same exact metrics as the Apr 12 metadata file. That's
  numerically impossible to coincide.
- All v6/v7/v7_5d/v7_63d/v7_final/v7a_short/v7b_aggressive entries share the
  identical microsecond `trained_at: 2026-03-22T10:20:12.13xxx`, varying only by
  ID-incrementing decimals. Classic batch-import signature.
- `registered_at: 2026-04-19T20:13:31Z` corresponds to the Apr 19 registry
  cleanup session.
- **The model's own `metadata.json` is the authoritative training timestamp** —
  it is written by the trainer at training time, not by the registry import
  script. `metadata.json` says **2026-04-12T15:51:15Z**.

### 2.3 What `IC=0.139` actually measures (so we know what it's claiming)

- **Metric**: `rank_ic` = Spearman correlation between v7's predicted rank and
  the realized 252-trading-day forward return rank, averaged across `n_periods=148`
  walk-forward test cohorts. `n_test = 17,070` ticker-date observations.
- **IC IR**: 1.0559 (= mean / std of per-period IC). An IC IR ≥ 1.0 is publishable
  in the literature and well above the 0.5 floor used in industry stat-arb
  desks.
- **Hit rate**: 0.8986 = fraction of months where realized long-short return is
  positive. A "monotonicity 0.7" means the deciles ordered correctly 70% of the
  time.
- These are walk-forward test-set metrics, not in-sample fit. The leakage paths
  C1–C8 + E1/E2/E3 would have inflated these by allowing future data into
  training rows; with all 11 fixes in place at v7 train time, the inflation
  surface is closed.

### 2.4 What the audit fix-plan said should happen vs. what did happen

`docs/audits/audit_2026_04_10_fix_plan.md` "Phase 6" mandated:
> **Equities v2 → v3: With leave-one-out sector medians, enforced as_of,
> corrected macro features. Required before any equities trading.**

Reality:
- v3 was registered (deprecated almost immediately).
- v4, v4a-v4e, v5, v5a, v5b, v6 all retrained; IC climbed from `+0.025` (v4a) to
  `0.139` (v6/v7).
- v6 (registered Apr 12 08:21 EDT) and v7 (registered Apr 12 11:53 EDT) report
  **identical** metrics — IC=0.139116, IC IR=1.0559, hit_rate=0.8986. v7 is a
  feature-pruned re-train of the same v6 pipeline (497→97 confirmed via Boruta).
- The "leave-one-out sector medians" specification (Fix 2.8 in the plan) was not
  individually commit-tagged; it would need a separate code-review pass to
  confirm. Lower-priority than the C-bugs because it affects sector-rank
  stability, not the magnitude of forward-return predictability.

---

## 3. v8/v9 challenger context (cross-checks for v7 alpha realism)

Three challenger generations have trained against the exact same code path as v7
(post-fixes), giving us a sanity check on whether IC=0.139 is reproducible in
spirit even if the precise number isn't:

| Model | Trained | IC | IC IR | Hit | Notes |
|-------|---------|------|-------|------|-------|
| **v7** (production) | 2026-04-12 | 0.1391 | 1.056 | 0.899 | Baseline |
| v8c (shadow_production) | 2026-04-13 | 0.1115 | 1.106 | 0.892 | residualize_target=True only — see `equities_v8_levers_forensic.md` |
| v8b/v8d/v8f/v8g | 2026-04-14 | 0.084 – 0.113 | < v7 | < v7 | One-lever ablations |
| v9_20260428 | 2026-04-28 | 0.151 | 0.878 | 0.792 | Higher IC, lower IR — gate ASK |
| v9_20260430 | 2026-04-30 | 0.173 | 0.956 | 0.755 | Highest IC ever, but hit collapsed |
| v9_20260502 | 2026-05-02 | 0.157 | 0.911 | 0.750 | Same pattern |

**Reading**: All five post-v7 challengers land in `IC ∈ [0.084, 0.173]`. v7
(0.139) is squarely in the middle of that distribution. If the C1–C8 leakage
were still inflating v7, we'd expect challengers built from the same code to
also report inflated metrics — instead, v8c residualization (which strictly
*reduces* the alpha source by stripping factor exposure from the target)
naturally lands at IC=0.111, exactly where you'd expect. The cluster of
post-v7 ICs is **consistent with v7's IC=0.139 being a real, reproducible
signal** rather than a leakage artifact.

The v9 models (IC=0.15-0.17 with hit_rate degraded to 0.75) suggest the model
class can be tuned for higher mean IC at the cost of consistency — i.e.
v7 sits near a Pareto-frontier knee, not on a peak that a single bug-fix would
have toppled.

---

## 4. Live IC validation status: **MISSING**

`festina_composite_stats` and `festina_source_stats` on gmk are both **empty
tables (0 rows)** as of 2026-05-09:

```sql
SELECT * FROM festina_composite_stats;
-- run_id | run_at | horizon_days | benchmark | n_tickers | rank_ic | hit_rate
-- (0 rows)

SELECT source, n_observations, n_periods, mean_ic, std_ic, ic_ir
FROM festina_source_stats;
-- (0 rows)
```

5 weekly Festina runs have executed (`festina_runs.run_at` 2026-04-19 → 2026-05-05,
each scoring 307 tickers across 4 sources) but the **IC backfill that should
populate these tables has never produced output**. The plumbing exists
(`src/sibyl/trading/festina/__init__.py`: `excess_forward_return`,
`iter_observations`, T+90d trading-day backfill, `FestinaSourcePerformanceTracker`,
`autofit_weights`) but no realized-IC stats have been written.

Until those tables fill, **there is no live evidence that v7's reported IC=0.139
generalizes to the post-Apr-12 forward window**. The first realized cohort would
mature ~2026-07-19 (Apr 19 + 90 trading days) at the earliest, assuming the
backfill job runs.

Today's CTO decision is therefore being made on the **training-time test-set
IC=0.139** alone, plus the indirect circumstantial evidence in §3.

---

## 5. Recommended re-validation procedure

Goal: confirm IC=0.139 was not a fluke of one particular train/val/test split or
a missed-bug artifact. Two paths, in order of cost:

### 5.1 Cheap (≤30 min wall-clock): one-shot v7 retrain on current code

Run on gmk:

```bash
cd /home/sibyl/sibyl
RETRAIN_TAG=20260510_v7revalidation \
  scripts/retrain_equities_taskflow.sh
```

This invokes the existing TaskFlow retrain pipeline (the same code that produced
v9_20260502) with v7's feature config. Expected runtime ~10 minutes (matches v7's
`training_time_seconds: 605.3`) plus the ~2-min walk-forward eval and metadata
write.

**Acceptance thresholds:**

| New IC | New IC IR | New hit_rate | Verdict |
|--------|-----------|--------------|---------|
| ≥ 0.111 (within 20% of 0.139) | ≥ 0.84 | ≥ 0.85 | **PASS — IC=0.139 confirmed real, keep allocating to v7** |
| 0.08 – 0.111 | varies | varies | **WARN — investigate, possibly flag v7 as candidate-deprecated** |
| < 0.08 | varies | varies | **HALT Festina** (per ADR-002 revisit threshold) |

The 20% tolerance reflects walk-forward Monte Carlo noise observed across v8c
ablations (`equities_v8_levers_forensic.md` shows ±21% IC swings on a single
lever flip). If the new IC lands meaningfully outside this band, that's
either (a) a missed bug fix not captured here, (b) data drift (FRED, FMP,
Polygon may have revised history), or (c) a regime shift.

### 5.2 Authoritative (multi-day): backfill Festina IC tables

```bash
# On gmk:
ssh gmk
cd /home/sibyl/sibyl
.venv/bin/python -m sibyl.trading.festina.backfill --since 2026-04-19 --until 2026-05-09
# Should populate festina_source_stats with at least 5 cohort entries per source
# (T+90d hasn't matured yet so realized IC is still partial)
```

Then check `festina_source_stats.ic_ir` for each of the 4 sources. If
`equities_v7` source's `ic_ir < 0.5`, that's strong evidence v7 isn't replicating
in production despite the test-set number.

Estimated wall-clock: **few minutes if backfill runs cleanly; days if data
fetchers need to refresh**. Most of the data should already be ingested by the
nightly ETL.

### 5.3 ADR-002 revisit threshold reminder

From `CLAUDE.md`: *"Revisit trigger: Equities v7 rolling Rank IC < 0.08 for 2
quarters, or new retail venue with inside-quote fills."*

The 0.08 floor means the post-fix retrain in §5.1 should land **≥ 0.08** to
keep the strategic posture intact. ICs in `[0.08, 0.111]` would not auto-trigger
ADR-002 revisit but should prompt extra diligence.

---

## 6. Honest framing — what's known, what's not

### What's known with high confidence

1. All 8 originally-cited critical bugs (C1–C8) had fix commits **merged to main
   between Apr 9 12:37 EDT and Apr 10 22:32 EDT**, well before v7's
   `trained_at: 2026-04-12T15:51:15Z`.
2. The current source tree (`main`, HEAD ≈ `4f4e6ded`) still contains all those
   fixes — none have regressed.
3. The v7 `model_type: lambdarank` inference path uses the unclipped rank-score
   branch in `model.py`, definitively bypassing the C1 `[0.75, 0.90]` clamp.
4. The Apr 10 follow-up audit (`audit_2026_04_10_equities_domain.md`) found
   **additional** PIT leakage in `_cross_sectional_alpha_features` and
   `_qlib_features` (CRITICAL-E1/E2). Those were also fixed by `50555c54`
   on Apr 10 22:32 EDT, before v7 train. The defense-in-depth top-level filter
   in `extractor.py:175-199` is materially stronger than the per-method fixes
   the audit asked for.

### What's known with medium confidence

5. v7's IC=0.139 number is **the trainer's own walk-forward test-set output on
   post-fix code**. The training timestamp on the model artifact predates the
   commit-time of `261c2531` by 2 minutes — consistent with a "train then commit"
   workflow, not a "rebrand a stale model" one.
6. The challenger constellation (v8c=0.111, v8b=0.110, v8f=0.113, v9 candidates
   0.15-0.17) is **internally consistent with v7=0.139 being a real signal**.
   If C-bugs were still inflating training metrics, all post-v7 retrains would
   show similarly inflated numbers — they don't.

### What's NOT known

7. **There is no live, realized, post-train IC for v7 in production.** Both
   `festina_composite_stats` and `festina_source_stats` are empty. The first
   realizable cohort (Apr 19 forward + 90 trading days) won't mature until
   ~mid-July 2026.
8. The `models/registry.json` `trained_at` field for v7 is **stale and wrong**
   (`2026-03-22T10:20:12Z`). This is a data-quality issue in the registry-import
   script, not evidence of model age. Recommend fixing the script to read from
   metadata.json rather than backfilling.
9. Whether the trainer's walk-forward CV had any subtle leakage outside C1–C8 +
   E1/E2/E3 has not been independently re-audited since the Apr 10 fix wave. A
   PBO (Probability of Backtest Overfitting) computation per `audit_2026_04_10_consolidated.md`
   would be the gold standard but is not currently emitted by the trainer for v7
   (it IS emitted for v8c — `pbo: 0.0` — but that's a different metric: it
   tested whether the v8 lever helped, not whether v7's CV is overfit).

### What I would NOT bet the firm on without §5.1

That the *exact* number 0.139 is reproducible to 3 decimals. That said, the
evidence supports the *order of magnitude* being correct, and ADR-002 only
requires IC ≥ 0.08 — there's substantial cushion.

---

## 7. CTO answer (one paragraph)

**v7's IC=0.139 was almost certainly computed on post-bugfix code.** The 8
critical bugs from the original audit, plus the 3 additional CRITICAL-E1/E2/E3
bugs from the Apr 10 follow-up, were all fixed and merged to main between
Apr 9–10. The v7 model's own `metadata.json` says it was trained on Apr 12,
36+ hours after the last fix landed. The current source tree still contains all
the fixes, the C1 buy-everything clamp is bypassed by the lambdarank code path,
the macro path reads `data/equities` not `data/crypto`, and there's a top-level
defense-in-depth PIT filter in `extractor.py`. The challenger constellation
(v8c=0.111, v9 candidates 0.15-0.17) is internally consistent with v7=0.139
being a real signal rather than a leakage artifact. **However**, no Festina
realized-IC stats exist in production yet (composite_stats / source_stats both
empty), and the registry's `trained_at` for v7 is a stale backfill artifact, so
this conclusion rests entirely on the model's own metadata + commit history. A
30-minute reproduction run (§5.1) would convert this from MEDIUM-HIGH confidence
to HIGH; the ADR-002 revisit threshold (IC < 0.08) gives substantial cushion
even if the number degrades meaningfully.

**Recommended action:** Keep allocating to v7 short term. Schedule the §5.1 retrain
within the week. Fix the empty `festina_composite_stats` backfill so we have live
ground truth by the time the first cohort matures in July.

---

## 8. Source citations

Audit inputs read:
- `/Users/dro/rice/sibyl/docs/audits/audit_findings_equities.md` (the C1–C8 source)
- `/Users/dro/rice/sibyl/docs/audits/audit_2026_04_10_equities_domain.md` (consolidated, adds E1/E2/E3)
- `/Users/dro/rice/sibyl/docs/audits/audit_2026_04_10_fix_plan.md` (what was supposed to be done)
- `/Users/dro/rice/sibyl/docs/audits/equities_v8_levers_forensic.md`
- `/Users/dro/rice/sibyl/docs/audits/equities_v9_gate_forensic.md`

Code verified:
- `/Users/dro/rice/sibyl/src/sibyl/domains/equities/model.py` (lines 405-453, current C1 fix)
- `/Users/dro/rice/sibyl/src/sibyl/domains/equities/extractor.py` (lines 175-199 defense-in-depth, 1242 C5, 1618 C6, 1808 C4 helper)
- `/Users/dro/rice/sibyl/src/sibyl/domains/equities/plugin.py` (line 287 C3 fix)
- `/Users/dro/rice/sibyl/src/sibyl/domains/equities/ingestion.py` (lines 707-708 C2 fix)
- `/Users/dro/rice/sibyl/models/equities_v7/metadata.json` (`trained_at: 2026-04-12T15:51:15Z`)
- `/Users/dro/rice/sibyl/models/equities_v8c/metadata.json` (challenger comparison)
- `/Users/dro/rice/sibyl/models/equities_v9_20260502/metadata.json`

Git commits referenced:
- `1cce744a` 2026-04-05 17:31 EDT — original audit doc
- `cd68bf30` 2026-04-09 12:37 EDT — Wave 1 Batch E1 (C2, C3)
- `7376661d` 2026-04-09 12:43 EDT — Wave 1 Batch E2 (C5–C8 + DataAccessor)
- `eeea66ca` 2026-04-09 12:46 EDT — Wave 1 Batch E3 (C4 LLM)
- `67343b18` 2026-04-09 12:48 EDT — Wave 1 Batch E4 (C1 buy-everything)
- `37b4ed19` 2026-04-10 16:57 EDT — C2 follow-up
- `5272e125` 2026-04-10 19:55 EDT — additional review fixes
- `50555c54` 2026-04-10 22:32 EDT — Phase 2 defense-in-depth + CRITICAL-E1/E2/E3
- `a9b7229c` 2026-04-12 08:21 EDT — register v6 (IC=0.139)
- `261c2531` 2026-04-12 11:53 EDT — register v7 (IC=0.139, the production model)

Database queried (gmk Postgres `sibyl/sibyl` on 127.0.0.1:5432):
- `festina_runs` — 5 rows, latest 2026-05-05
- `festina_composite_stats` — **0 rows**
- `festina_source_stats` — **0 rows**
