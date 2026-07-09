# Experiment A — Small-Cap Cross-Sectional Alpha: honest go/no-go harness

> **Status: SHELVED (2026-07-06, never implemented).** Killed at the
> data-coverage gate before any code was built: Polygon's free tier caps
> history at ~2 years (insufficient for the walk-forward design below), and
> Sharadar (~$50/mo) is not worth it for a $25k paper book. **Revisit trigger:
> ≥$100k live book.** The design itself (panel-hardened harness, leakage
> gates, go/no-go criteria) is preserved as the starting point for that
> revisit. Side-products of the investigation DID ship: #1209 (FeatureHealth
> NaN-blind fix) + #1213 (FMP acceptedDate PIT leak).

**Date:** 2026-07-06 · **Status:** DRAFT v2 (design, pre-implementation; hardened after 6-model design panel + 5-critic adversarial spec review) · **Owner:** operator + Claude
**Decision it informs:** whether Sibyl should extend equities below the S&P 500 into US small-caps (S&P SmallCap 600), by measuring whether v7-style cross-sectional features carry **durable, cost-surviving** alpha there.

> This spec is a **pre-registration**. The decision tree in §3 is committed to git **before any backtest runs** (the `basis_harvest` pattern). The cardinal sin is a **false GO**; an honest **INCONCLUSIVE** is a first-class, expected outcome (§7). Every design choice below is biased toward *failing to detect* alpha rather than *inventing* it.

---

## 1. Purpose & the honest question

The prior research memo concluded any durable small-cap edge is **cross-sectional and quality-conditional**, not the size factor and not the AI-capex beta. Experiment A is the cheapest decisive test:

> On a **survivorship-free, point-in-time** S&P 600 universe, does a freshly-trained cross-sectional ranker produce a rank-IC and a **realistically-tradable, net-of-cost** return that is (a) statistically distinguishable from zero at the **traded horizon**, (b) not merely a size/sector/factor bet, (c) stable across walk-forward windows and across the delisting-return assumption, and (d) not an artifact of look-ahead?

**Thesis reconciliation (resolves the §1-vs-neutralization tension):** *quality/profitability is treated as part of the alpha, not a nuisance factor to remove.* The neutralization set is **size + sector only**; the FF5+Momentum regression (§5.6) is a *diagnostic* to show the residual isn't purely those factors — it does **not** neutralize quality/value out of the signal.

**Non-goals:** live trading, a shadow sleeve, any capital. Produces a report + a verdict; earns **$0** (ADR-021); promotes nothing.

---

## 2. Scope

- **Universe:** S&P SmallCap 600 (positive-earnings inclusion screen = the quality prior), point-in-time (§5.3).
- **Traded horizon:** **252 trading days** is *the* executed/decision horizon. 21/63/126d are **supporting diagnostics only** (§3, §7).
- **History:** target 2010→present; **gated** by the coverage audit (§5.2) — its result sets the usable window and can cap the verdict at INCONCLUSIVE.
- **Features:** the v7 **computable** subset (`feature_catalog.equities_feature_catalog`), **filtered** to drop the options/UW families absent for small-caps, in two provenance tiers:
  - **PIT-safe-by-construction:** technical / price / volume / liquidity / macro (prices are never restated).
  - **PIT-fundamental:** ~35 valuation/quality/growth ratios, PIT-sourced (§5.1), **re-priced with the rebalance-date price** over trailing as-filed fundamentals.
- **Book:** ~$25k, **long-only is the tradable expression** (small-cap borrow 5–20%/yr, many names unshortable — the short leg is a research diagnostic, not a gate; §3, §5.5).

---

## 3. Pre-registered decision tree (committed before any run)

Evaluated as an **ordered, exhaustive, mutually-exclusive** tree. `decide(metrics) -> Verdict{outcome, reasons[]}` is a **pure function** with a committed truth-table fixture (§9).

**Frozen decision inputs** (a distinct typed object, separate from sweep results): traded horizon = 252d; cost = **flat 250 bps one-way** (ADV formula is sensitivity-only); ONE feature set; weighting = **liquidity/ADV-capped** (§5.5); delisting convention = **−55% distress / 0% M&A** as the base case (bracket is sensitivity, §5.4); LightGBM hyperparameters = **frozen at v7's values**. The 2022–2024 holdout is consumed **exactly once** via a single-use accessor (§5.6).

**Significance = block-bootstrap CI (annual blocks) with Newey-West HAC t (≥12-month lag)** on every series — never i.i.d. bootstrap (§7).

**Step 1 — NO-GO (evaluated first; any one ⇒ NO-GO):**
- Net **long-only top-decile-vs-IJR** return: HAC-t lower bound **≤ 0** at 252d; **or**
- Rank-IC at **252d**: HAC t **< 2**; **or**
- Transaction cost **≥ 60%** of gross decile spread; **or**
- LightGBM does **not** beat the **ridge baseline** on a paired Diebold-Mariano / paired block-bootstrap IC test by the pre-registered margin **AND** ridge itself is not significant (i.e. *no* model shows alpha); **or**
- Residual **HAC alpha-intercept t ≤ 0** after size+sector cross-neutralization (fully a size/sector bet); **or**
- Sign **flips** across the delisting bracket `{0, −30, −55, −100}`; **or**
- **> 40%** of the decile spread is attributable to delisted terminal returns (magnitude domination); **or**
- Leakage diagnostic (§5.6) **fires** (+0 IC materially above the fitted decay curve).

**Step 2 — GO (only if no NO-GO trigger, and ALL hold):**
1. Net long-only-vs-IJR HAC-t lower bound **> 0** at 252d **AND** sign-stable in **≥⅔** of walk-forward windows (both required).
2. Rank-IC **t > 2 at 252d** (necessary); ≥1 shorter horizon corroborates (supporting).
3. Cost **< 60%** of gross.
4. **Beats ridge** by the pre-registered margin (paired test) — "ML adds value".
5. Residual size+sector-neutral **alpha-intercept HAC t > 2** (positive).
6. No sign-flip and ≤40% delisting attribution across the bracket; leakage diagnostic clean; survives the single 2022–2024 holdout confirmation.

**Step 3 — INCONCLUSIVE (catch-all; the honest default):** anything not routed to NO-GO or GO — chiefly: 252d bootstrap CI spans zero / cannot distinguish IC≈0 from **IC≈0.03** (expected given §7), or coverage audit <80% (§5.2), or exactly-one-horizon significance. Reported as "underpowered — needs longer history or a shorter-horizon confirmation," never massaged toward GO.

**"Alpha exists" vs "ML adds value" are separate questions:** criterion (4) gates *model choice*, not existence. A significant ridge with LightGBM≈ridge ⇒ "alpha exists, ML adds nothing" (a distinct, reportable result), not an automatic NO-GO.

**Multiple-testing:** one frozen cost + one frozen feature set for the decision; sweeps {40,80,150,250,500}bps and any feature variation are **sensitivity only**, DSR/PBO-haircut reported (§5.6), 2022–2024 holdout touched once.

---

## 4. Architecture — bounded components (each ≈ one PR)

Built in **feasibility-gated** dependency order. The "zero trainer edits" hope is **withdrawn** — two modest trainer/universe changes are required (items ⚑ below).

```
 (A2-GATE) coverage + feasibility spike ── HARD STOP if <80%  ◄── runs FIRST, cheap, read-only
        │  (Polygon delisted bars+splits+divs coverage; EDGAR small-cap tag probe; constituent-source agreement)
        ▼
 (A0) FMP acceptedDate leak fix ⚑ prod-risk ── first-pass PIT fundamentals + fixes prod v7
 (A2a) Polygon delisted prices + delisting-returns convention
 (A2b) PIT S&P 600 constituents (IJR holdings + FMP cross-check, >5% disagreement gate)
 (AF)  FF5+Momentum factor returns (Ken French) + small-cap GICS sector map ⚑
        ▼
 (A3) delisting-aware total-return labeler  +  net-of-cost decile/long-only metric (stateful)
        ▼
 (A4) walk-forward driver + ridge baseline + leakage diagnostic + pure verdict engine + report
        ┄┄ (A1, independent value) EDGAR PIT fundamentals — see §5.1 sequencing note ┄┄
```

**Reuse (verified against code):** `trainer.EquitiesModelTrainer` via `EquitiesTrainerConfig.v8_alpha_preset(universe_file, feature_allowlist_file, data_end_date)`; `cross_sectional.compute_rank_ic` for the **gross Spearman leg only**; `labeling.compute_multi_factor_residual` for neutralization; `backtesting.walk_forward.WalkForwardConfig` for embargo; `feature_catalog.equities_feature_catalog`; `EquityDataStore` + `DataAccessor.get_latest_before`; `scoreboard`'s effective-sample utilities. **⚑ Build-new trainer/universe edits:** (11) a small-cap GICS `sector_map` (config hook `sector_map_file` or a pre-built `EquityUniverse`) — else all S&P 600 names bucket to "Unknown", `sr_*` sector-relative features go all-NaN, and GO#5 is unproducible; (12) PIT membership is enforced at **per-window grain** (one `universe_file` per `as_of`) — `universe_file` is a flat list and does **not** encode `constituents_as_of`; the intra-window residual (a name added/dropped mid-window) is quantified and reported, not ignored.

---

## 5. Component designs

### 5.0 (A0) FMP `acceptedDate` leak fix — standalone, ships early, PROD-RISK ⚑
**Problem (verified live):** fundamentals are keyed on fiscal **period-end**; `filingDate`/`acceptedDate` are never read → a 10-K's numbers are treated as known ~30–90 days early, in **every** equities run today including prod v7.
**Fix:** capture `acceptedDate` from `/income-statement|/balance-sheet-statement|/cash-flow-statement`; add an `available_date` column; switch the PIT walker (`extractor.py` ~1633, `accessor.get_latest_before(..., "date")`) to filter on `available_date`. **For the currently-consumed `/ratios` + `/key-metrics` features (which carry no filing date) the fix is effectively a uniform `date + 75d` shift**, validated against sampled real `acceptedDate`s; capturing acceptedDate on the raw statements is groundwork for §5.1.
**Dependency:** the FeatureHealth NaN-honesty fix (this session's **PR #1209**) — so newly-NaN fundamentals are gated honestly.
**Risk profile:** mutates the live prod PIT path → **elevated review bar**; the v7/v8 re-ingest+retrain it implies stays **operator-gated**, not automatic. Must land before any FMP-PIT run.

### 5.1 (A1) EDGAR point-in-time fundamentals — independently valuable; sequencing note below
**Source:** `edgartools` (new dep), **as-originally-filed** route: `Company(cik).get_filings(form="10-K"|"10-Q").latest().obj().financials` (or `filing.xbrl().statements`), statement accessors → `.to_dataframe()`, `filingDate`/`periodEnd` from the Filing object. **NOT** the companyfacts API (serves restated → leak). **Split:** a thin network adapter (`filing → facts dict`) from a **pure derivation** (`facts → ~35 ratios`) so derivation unit-tests on hand-written JSON with zero network.
**PIT re-pricing:** valuation ratios (PE/PB/EV-EBITDA/FCF-yield) use the **rebalance-date PIT price** over trailing as-filed fundamentals, refreshed each rebalance (not frozen at filing-date price).
**Edge cases:** Q4 balance sheet carried by the 10-K (period-axis mismatch); **foreign filers (20-F) excluded from the tradable universe** (not just NaN'd — else a systematically-NaN cohort trades); missing tags → NaN. Cross-check derived ratios vs FMP on a sample.
**Sequencing (reconciles operator preference vs reviewer's YAGNI):** EDGAR is a **first-class deliverable regardless** — the operator wants it and it permanently fixes the prod v7 fundamentals leak. But it must **not block** the go/no-go: the experiment's critical path runs first on **A0-corrected FMP-PIT** fundamentals (the source seam is config-selectable), and EDGAR swaps in when ready and/or if the leakage diagnostic flags the +75d heuristic as leaky. So: build EDGAR in parallel, gate the *experiment* on the cheaper source.

### 5.2 (A2-GATE + A2a) Polygon delisted prices + coverage spike (runs FIRST, hard gate)
**Coverage spike (standalone, read-only, PR-A2-gate, runs before everything):** hit Polygon on a **committed, provenance-sourced fixture list** of 50–100 known S&P-600-band names delisted 2015–2020; measure coverage of (i) daily bars, (ii) **split factors**, (iii) **dividends**, (iv) recoverable **terminal/delisting value**. Also probe EDGAR small-cap XBRL tag coverage and constituent-source agreement. **Rule (deterministic): overall coverage < 80% ⇒ the whole program's verdict is capped at INCONCLUSIVE** (drop the "restrict window" branch to keep rule==test). Boundary test at exactly 80.0% passes.
**Fetcher (A2a):** `GET /v3/reference/tickers?active=false` + `/v2/aggs` with **`adjusted=true`** (an unadjusted split reads as a spurious ±50% on exactly the terminal bars that dominate the result); validate adjustment-factor continuity to the delist date on the audit sample; store keyed by **CUSIP/CIK, not ticker** (recycling). Capture delist date + reason.

### 5.3 (A2b) Point-in-time S&P 600 constituents
Reconstruct membership **as-of (rebalance − ≥7 trading-day announcement lag)** (distressed mid-quarter deletions otherwise give the book a free pass). Primary: historical IJR holdings; cross-check: FMP historical-constituents. **Validate 50 events vs S&P press releases; >5% disagreement ⇒ abandon that source** (its own gate). Point-in-time GICS sector from the same as-of snapshot (no current-GICS-on-history look-ahead). Interface: `constituents_as_of(date) -> list[SecurityId]`.

### 5.4 (A2a) Delisting-returns table + convention bracket
Terminal return (not `None`-drop) for names delisting in-horizon, keyed by reason:
- distress/exchange-rule/unknown → bracket **{−30 (CRSP NYSE/AMEX), −55 (CRSP NASDAQ, base), −100}**; M&A → **last-traded / 0%** (never deal terms); plus **0%** as the bias anchor.
**Two kill-rules (§3):** sign-flip across the bracket, **and** a **magnitude gate** — if >40% of the decile spread comes from delisted terminal returns, cap at INCONCLUSIVE even without a flip. Report delisting **attribution**. Reason-code reclassification (hold M&A fixed, vary distress) as sensitivity.

### 5.5 (A3) Delisting-aware total-return labeler + net-of-cost metric
- **Labels:** `total_return_{h}d` from **ONE pinned source** — an adjusted total-return series **XOR** raw close + explicit dividend cashflows, never both (dividend double-count) — **overridden by the delisting terminal return** in-horizon. Exclude IPOs <250 trading days (listing bias).
- **Weighting (pre-registered, first-order):** long book = **liquidity/ADV-capped** weights (equal-weight only if liquidity-floored — raw EW concentrates uncapturable paper-alpha in the tiniest names); the long-only benchmark is **weight-consistent with IJR**; report EW as sensitivity.
- **Cost & turnover:** per-name one-way = `max(0.5·spread_est, k·(size/ADV)^0.5)` with `k`, `spread_est` (Corwin-Schultz) defined; **frozen decision uses flat 250 bps one-way**, ADV formula is sensitivity. Positions capped at 5% of 20-day ADV. **Round-trip = turnover × 2 × per-side** (guard the ×2). **Turnover is computed from the ACTUAL traded book** — `Σ|Δw|` over long/short **decile membership** between consecutive rebalances **plus the retrain reshuffle** — not index-membership churn (which understates 3–6×). Rebalance cadence pinned; per-horizon turnover reported.
- **Metric (NEW stateful function, not "extend compute_rank_ic"):** date-ordered, retains per-rebalance decile membership, diffs adjacent rebalances for turnover; reuses `compute_rank_ic` only for the **gross Spearman** leg; re-buckets to **deciles**; emits gross + **net** decile L/S (advisory) and **net long-only-vs-IJR** (binding), plus **size+sector cross-neutralized IC** (neutralize **before** forming deciles; via `compute_multi_factor_residual`).

### 5.6 (A4 + AF) Walk-forward driver, factor data, ridge, leakage, verdict, report
- **Factor data (AF):** fetch **Ken French FF5+Momentum** returns over the small-cap window (no component fetches them today) — used only as the §5.6 regression diagnostic.
- **Embargo:** `≥ max(horizon)=252 td + filing lag (~75d)`; per-horizon runs use that horizon. **Unit test:** no training label window overlaps any OOS feature date, per horizon.
- **OOS scoring path (explicit — `train()` only scores its own split):** per `as_of`, `train(data_end_date=as_of)` → **load model + `feature_names.json`**, rebuild the OOS cross-section via `equity_feature_assembly`/`ValueScorer` at **identical PIT settings**, predict, feed the §5.5 metric. Do **not** reuse `train()`'s internal metrics. Driver takes an injected `fit_score(train_df, score_df) -> scores` **port** so the loop unit-tests with a stub; one slow integration test.
- **Ridge baseline:** built (P4) with its own test; identical holdout; **paired** DM/block-bootstrap on per-window IC diffs with a pre-registered margin.
- **Leakage diagnostic (pure + fires):** decompose into pure `shift_availability(lag)` + pure **magnitude/curvature** check (not slope-sign — a mis-timestamped feature decays *monotonically* and passes a slope test). Steps **+0/+1/+2/+3/+6/+12 months** (sub-quarter resolves a 30–90d leak). Rule: **+0 IC materially above the fitted decay ⇒ FIRE ⇒ cap INCONCLUSIVE.** Ship a **planted-leak fixture the diagnostic MUST fire on** (§9).
- **Verdict engine:** pure `decide(FrozenInputs, Metrics) -> Verdict`; reads only frozen inputs; 2022–2024 holdout via single-use accessor.
- **Report** (`reports/smallcap_experiment/<date>.{md,json}`): verdict + reasons; per-horizon rank-IC w/ block-bootstrap CI + HAC t; gross/net decile & long-only curves; cost-as-%-of-gross; delisting bracket table + attribution; ridge paired test; FF5+Mom residual + neutralized alpha-intercept; **DSR/PBO haircut**; leakage-diagnostic curve; coverage-audit fraction.

---

## 6. Data flow

```
 coverage spike (HARD GATE) ─► PIT constituents(as_of−lag) ─┐   EDGAR/FMP-PIT (available_date) ─┐   Polygon delisted+active (adjusted, CUSIP) ─┐
                                                            └──────────────┬─────────────────────┴──────────────┬────────────────────────────────┘
                                                                           ▼                                    ▼
                                               feature matrix (PIT, NaN-honest, re-priced)        total-return + delisting-terminal labels
                                                                           └───────────────┬────────────────────┘
                                                                                           ▼   per-window: fresh LambdaRank (embargo≥252d+75d)
                                                       load model ─► rebuild OOS cross-section (ValueScorer, PIT) ─► scores
                                                                                           ▼
                                          size+sector-neutralized deciles ─► gross+net returns (actual-book turnover×2) ─► FF5/Mom residual ─► ridge paired test
                                                                                           ▼
                                                              pure decide(FrozenInputs, Metrics) ─► GO / NO-GO / INCONCLUSIVE (+reasons)
```

---

## 7. Statistical power (why 252d significance + block bootstrap + INCONCLUSIVE)

Overlapping 252d labels: `n_eff ≈ n/(1+2Σρ)`, ρ≈0.7–0.9 → `n_eff ≈ n/11`. On the **actual training span (~2015–2021 after the holdout carve-out)** monthly rebalances give **~10–12 independent obs** ⇒ SE(IC) ≈ 0.03–0.045 ⇒ true IC 0.03 gives **t < 1**. So: i.i.d. bootstrap is banned (manufactures significance); use annual-block bootstrap + Newey-West HAC (≥12mo) + `effective_sample_size`; require t>2 at 252d; shorter horizons only triangulate. **INCONCLUSIVE is the modal honest outcome** and is pre-registered as such.

---

## 8. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Polygon delisted access/coverage unverified | Coverage spike is PR-1, read-only, **hard <80% ⇒ INCONCLUSIVE** (§5.2). This *is* the operator's folded-in data spike. |
| False GO from autocorrelated labels | Block bootstrap + HAC + 252d-necessary + INCONCLUSIVE default (§3,§7). |
| "Alpha" is size/sector/factor | size+sector neutralize-before-deciles + alpha-intercept t>2 + FF5/Mom diagnostic (§3,§5.5). |
| Delisting convention dominates | bracket + sign-flip **and** >40% attribution kill-rules (§5.4). |
| Turnover/cost understated | actual-book turnover ×2, flat 250bps frozen, ADV formula sensitivity (§5.5). |
| Look-ahead (fundamentals/membership/embargo) | acceptedDate/filingDate, ≥7d membership lag, ≥252d+75d embargo, planted-leak diagnostic that must fire (§5.0,§5.3,§5.6). |
| "zero trainer edits" was false | conceded: small-cap sector map + per-window PIT membership as explicit build-new (§4). |
| Restatement residual | as-filed (not companyfacts); accepted for v1; diagnostic catches gross leakage. |
| Short-leg unrealism | long-only-vs-IJR is the sole binding gate; L/S advisory (§3,§5.5). |

---

## 9. Testing strategy (TDD; the verdict engine is the sole deliverable → tested hardest)

- **`decide()` truth-table (top priority):** each GO criterion at its boundary, each NO-GO trigger, all INCONCLUSIVE caps (incl. coverage<80%, leak-fires, >40% attribution). Pure function, committed as pre-registration.
- **Leakage diagnostic:** planted-leak fixture ⇒ **must FIRE**; clean synthetic ⇒ must not; sub-quarter monotonicity/curvature unit-tested.
- **PIT no-look-ahead:** fixtures with `periodEnd ≤ as_of < available_date` (excluded only if the NEW column governs — the old fixture passed against un-fixed code); `/ratios` row lacking acceptedDate ⇒ `available_date=date+75d`; `as_of=None` else-branch corrected.
- **Labeler:** delisted-in-horizon ⇒ terminal bracket return (boundary cases delist at `as_of+h, +h−1, +h+1`); survivor ⇒ total return; IPO<250d excluded; delisted name is ranked into a decile and moves the spread.
- **Cost/turnover:** round-trip = turnover×2×per-side (guard ×2); turnover from a known consecutive-rebalance name-set delta; cost on returns not IC.
- **Delisting bracket & attribution:** each convention → distinct ordered spread; attribution sums; >40% ⇒ INCONCLUSIVE.
- **EDGAR derivation:** raw facts JSON → ratios match hand-computed; missing tags → NaN. **No SEC network in unit tests.**
- **Bootstrap:** i.i.d. input → HAC t≈OLS t; AR(1) input → HAC t shrinks, block-CI widens (proves §7).
- **Transport ports:** a `Protocol` per fetcher (Polygon/FMP → record-once JSON cassettes; EDGAR → facts-dict fixture); no network in unit tests.

---

## 10. Sequencing (feasibility-gated PR breakdown)

1. **PR-A2-gate** — coverage + feasibility spike (read-only). **Hard stop / cap if <80%.** *(runs first; cheap; re-checks the operator's "full build" against reality)*
2. **PR-A0** — FMP `acceptedDate` leak fix (prod-risk; fixes v7; enables FMP-PIT first pass). *depends on PR #1209*
3. **PR-A2a** — Polygon delisted prices (`adjusted=true`, CUSIP-keyed) + delisting-returns convention + SecurityId crosswalk (CUSIP↔CIK↔ticker).
4. **PR-A2b** — PIT S&P 600 constituents + >5%-disagreement gate + PIT GICS.
5. **PR-AF** — FF5+Momentum factor returns + small-cap GICS sector map/config hook.
6. **PR-A3** — delisting-aware total-return labeler + net-of-cost stateful decile/long-only metric + size/sector neutralization.
7. **PR-A4** — walk-forward driver (injected `fit_score` port) + ridge baseline + leakage diagnostic + pure verdict engine + report.
8. **PR-A1** — EDGAR PIT fundamentals (independent value; swaps into the seam; does not block the gate).

Each PR: TDD, `just pre-push` green, `panel_review` before merge, **no auto-deploy**. Nothing routes an order or promotes a model (ADR-021). A false GO is the cardinal sin; INCONCLUSIVE is honorable.

---

## 11. Open questions for operator review

1. **History window** — target 2010→ or accept whatever the coverage spike supports (likely 2015→)? *(the spike decides the ceiling; set the preference)*
2. **Retrain cadence** — annual (fewer windows) vs semi-annual (more power)? Rebalance cadence for turnover?
3. **PR-A0 now?** — ship the FMP `acceptedDate` fix + trigger a v7 re-ingest/retrain immediately (independent prod win), or bundle with the experiment?
4. **EDGAR sequencing** — confirm the reconciliation: build EDGAR as its own first-class PR (you wanted it; it fixes prod), but run the *experiment* first on A0-corrected FMP-PIT so the go/no-go isn't blocked on the biggest build. OK, or build EDGAR before the first run?
5. **Effort/gate appetite** — this is now ~8 PRs. Confirm we proceed through PR-A2-gate and **stop if coverage <80%**, rather than committing the whole stack up front.
