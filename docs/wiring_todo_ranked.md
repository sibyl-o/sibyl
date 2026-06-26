# Wiring backlog — ranked by *realizable* system-performance improvement

Companion to `docs/wiring_backlog.md` (the raw DARK_FORGOTTEN list) and the
`just audit-wiring` ratchet. This file **re-ranks** the same items by expected
improvement to *this* system, which is NOT the verification agents' naive
feature-potential scores. Run `just audit-wiring` for the live dark set; this
ranking is a point-in-time judgment (2026-06-21).

## The value model (why this order)

1. **Deployment is the binding constraint.** Everything is paper except a ~$1k
   live equities ceiling (ADR-020 Phase-1, #1047) + ~$100 Kalshi. Paper-only
   alpha earns ≈ **$0 real** → hard down-weight, regardless of "med/high" agent
   ratings. See `mem:project_performance_levers_2026-06-20`.
2. **Loss-prevention > speculative alpha.** The recurring real damage this system
   takes is **silent failure** (dormant book, dead NaN features, ledger drift,
   claude-401, stale feeds, #1054 nfl DB) — not missed alpha. Monitors/gates that
   catch these are near-guaranteed value.
3. **Confidence-weighted.** A wired+validated monitor is a guaranteed win; an
   alpha feature is uncertain (needs tournament validation) and gated behind
   deployment.
4. **Infra-gated items down-weighted.** Anything needing a live options broker /
   cross-exchange arb / DL-expert pipeline that doesn't exist can't pay off until
   that infra lands — so high feature-potential ≠ high realizable value.

Format: `[effort S/M/L] module — the one missing wire — why this rank`.

---

## ★ NEXT 5 — ranked by overall leverage (2026-06-25)

The active worklist, re-ranked after the Tier-1 redundancy sweep + the
Tier-3 #16 earnings wire. Leverage = deployment-advancing **or** loss-preventing
**or** silent-degradation-fixing; paper-only alpha is down-weighted (≈ $0).

1. `[M]` **value_portfolio gkx/earnings wire → ✅ DONE (PR #1071).** The 3
   remaining direct-vector scorers (rank table, portfolio report, the
   `value_portfolio.score_universe` paper-equities flywheel) served gkx_* (~28%
   of v7 importance) + the 4 earnings-event features as NaN — only the Festina
   batch scorer was wired (#1070). Extracted a single shared
   `equities/serving_features.apply_serving_features` (gkx + earnings, tz-safe,
   PIT-safe) that ALL FOUR loops now call (the Festina scorer refactored onto it
   too), ending the "keep the loops in sync" drift footgun. Silent-degradation
   fix on the flywheel scoring path → better soak signal quality (deployment-adjacent).
2. `[M]` **festina-isolated NAV → ✅ DONE (PR #1072).** The ADR-020 drawdown gates
   (Item ② hard halt + the FU1 auto-trip) measured whole-account
   `get_balance_cents`, not the festina sleeve → a deposit/withdrawal or a
   non-festina position move false-trips the halt under `--additive`. Built
   `trading/festina/sleeve_nav.py`: reconstructs festina's OWN sleeve by replaying
   `get_fills` through `PnLTracker` (FIFO, NAV = cash + Σ net_qty×mark), seeded
   with `--capital`, marked via `EquityDataStore`. `compute_sleeve_nav` (CLI gate,
   fail-CLOSED, sole writer) + `load_sleeve_nav_readonly` (auto-trip, pure-read,
   fail-SOFT); separate `festina_sleeve_hwm.json` so the sleeve peak never reads
   the stale ~$21k whole-account HWM. gmk-deployed+verified (sleeve empty — no
   §7-live fills yet). KEY BUG fixed: an unimported `json` made the saved-marks
   fallback silently dead (swallowed NameError). See
   `mem:project_festina_sleeve_nav_2026-06-26`.
3. `[M]` **▶ NEXT — domain silent-degradation triage** — the #1 recurring damage class,
   multi-domain (2026-06-21 audit): MLB CONFIRMED scoring **0.5 every contract**
   (no `season` key → empty context), economics macro-None, weather empty-cache —
   all warn-not-fail → silent garbage scoring. Route critical-group-absent through
   `FeatureHealthChecker` (loud fail) or fix the per-domain context builders. A
   trap when those domains route live; loud-fail > silent-0.5 regardless.
4. `[M]` **correlation_stress (#5)** — the genuine surviving Tier-1 risk gate:
   `CorrelationShockTester` → `RiskManager`/`position_limits`. Stress the book
   against correlation breaks. Loss-prevention, touches the live gate (human review).
5. `[M]` **TCA / transaction_cost (Tier-2 #10)** — `PostTradeTCA` /
   `TransactionCostAnalyzer` in the executor: measure real slippage on live fills,
   closing the loop the Festina net-of-cost TCA (#1019) opened. Value scales with
   live capital; cost-truth on the live path.

---

## TIER 1 — Loss-prevention & silent-failure detection (do first; near-guaranteed value)

1. `[M]` **execution_auditor** — wire `ExecutionAuditor` into a scheduled reconciliation (factory + timer). *Reconciliation/ledger-drift false-positives consumed multiple full debugging sessions this quarter; an automated audit catches them early — attacks the #1 recurring pain.*
2. `[M]` **data_quality** — `DataQualityMonitor` as `sibyl monitor data-quality` + timer. *Stale/degraded data is the dormant-book failure class; catches it before it silently zeroes the book.*
3. `[M]` **autonomy_gates** — instantiate `GateEvaluator` in `SupervisorState`, call in the watcher cycle. *Safety governor (OBSERVE/RECOMMEND/ACT_CONFIRM/AUTONOMOUS) on a system designed to self-act — cheap insurance against runaway automation.*
4. `[M]` **trading_validator** — `TradingValidator.validate()` pre-trade in `create_live_trader`. *Pre-trade sanity gate on the now-live ($1k) equities path.*
5. `[M]` **correlation_stress** — `CorrelationShockTester` into `RiskManager`/`position_limits`. *Stress the book against correlation breaks; real risk hygiene, modest effort.*
6. `[M]` **shap_monitor** — wire `SHAPMonitor` into the training pipeline. *Catches model SHAP-drift — the gkx-class "model silently rots" failure.*
7. `[M]` **strategy_correlation** — feed per-strategy PnL to `StrategyCorrelationMonitor`. *Portfolio-level correlated-bet detection (the Kalshi trap, generalized).*
8. `[L]` **greeks_stress** — `GreeksStressGate` into RiskManager layer 5.5 (ADR-012 deep-hedger prereq). *The ladder is documented to have this layer but it's unwired; L effort + matters mainly for options/hedging → below the equity-book monitors.*
9. `[M]` **manipulation_detector** — wire into the market-data stream. *Real concept but LOW realizable value on $100 Kalshi/paper venues — down-ranked despite the "high" agent rating.*

## TIER 2 — Execution quality (real value on the live path; extends shipped TCA)

10. `[M]` **tca** + `[M]` **transaction_cost** — `PostTradeTCA` / `TransactionCostAnalyzer` in the executor. *Measure real slippage on live fills; closes the loop the festina net-of-cost TCA (#1019) opened.*
11. `[M]` **kyle_lambda** — `PriceImpactEstimator` for impact-aware sizing. *Feeds the cost model; better sizing under impact.*
12. `[L]` **algo_execution** — AC/TWAP/VWAP schedulers into `trade_executor`. *Better fills on larger orders; value scales with order size (small now) → L effort lowers it.*
13. `[S]` **latency_tracker**, `[M]` **adaptive_aggression** / **fragmentation_tracker** / **price_discovery** / **spread_decomposition** — execution microstructure. *Incremental fill-quality; matter more as volume grows.*
14. `[low/M]` **vrp_pnl_decomp** — attribution for the VRP book.
15. `[M/L]` **market_router**, **multi_venue_router** — routing; only pays off with multi-venue live (not yet).

## TIER 3 — Equities alpha enablement (flywheel-testable; tiny live $ but the tournament validates, so low-risk to try)

16. `[M]` ★ **PRODUCER WIRING** — wire `compute_earnings_event_signals` into the **score/build** path (train/score-symmetric + a parity test). **Ranked first in tier because it's a multiplier:** it makes ~17 already-cataloged earnings/`under_used` features (`earnings_drift_5d/20d`, `sue_score`, `surprise_vs_history`, `days_since_earnings`, `earnings_acceleration`, …) **genuinely tournament-testable**. Today they fall back to the parent baseline — *proven* by TOURNAMENT_RUN 1952 ("additions not materializable → scored as parent"). One M-effort wire unblocks a whole feature family for autonomous evaluation.
17. `[M]` **fundamental_momentum**, **iv_skew_signal**, **technical_fetcher**; `[low/M]` **forecast_dispersion**, **alpha_orthogonalizer**, **calendar_overlay**, **ibs_calculator** — equities alpha features; flywheel-testable, uncertain, modest effort.
18. `[M]` **boltzmann_kelly** — Boltzmann Kelly in the copy executor; sizing improvement.
19. `[low]` **earnings_drift** (the orphaned `EarningsDriftCalculator`) — **SUBSUMED by #16's producer wiring.** Only wire its rigorous Novy-Marx SUE/CAR variant if the simpler earnings features prove out. Park.

## TIER 4 — Paper-only domain alpha ($0 realizable until the domain routes live)

20. **MLB**: `sabermetrics`, `strikeout_matchup`, `win_strength`, `personnel_park`, `spread_distribution`. **NHL**: `skill_xgoals`. **Crypto**: `narrative_regime`, `signal_cache`, `synthetic_augmentation`. **Weather**: `weather_mm`, `threshold_arb`, `gem_fetcher`, `metar_fetcher`. **Shared**: `ts_imputation`, `semantic_clustering`, `text_baseline`, `network_ranking`.
    *All `[S/M]`. They improve paper models in domains with **no live routing** → $0 system impact now. Wire only when a domain promotes to live (ADR-004 per-domain gate). The flywheel can't auto-test them (tournament is equities-only).*

## TIER 5 — Infra-gated / speculative / deferred (can't pay off until missing infra lands)

21. `[M]` **latency_arb**, **universal_contract_matcher** — need live cross-exchange/copy-trade infra that isn't running.
22. `[M]` **option_intent_ports** — needs a live options broker (ADR-002 retired standalone options).
23. `[M]` **dl_factor_alpha** — needs the DL-expert pipeline (ADR-005 defers DL until ≥5 experts).
24. `[M]` **vrp_regime** — `VRPRegimeStrategy` in limbo (config TOML, no factory). Decide: promote-to-factory vs mark research.
25. `[M]` **hawkes_mm**, **lp_microstructure**, **relative_value_signal**, **pmxt_lob** — microstructure/MM infra not on the live path.
26. `[L]` **unix_runner** — supervisor refactor; code-health, no perf gain.
27. `[M]` **paper_state_db** — ops hygiene (persist paper state to PG).
28. `[M]` **explain_downstream** — flywheel promotion-gate hygiene.
29. `[S]` **buy_dip_analysis** — likely a negative-result archive; **mark deferred** in `wiring_baseline.json` (not a gap to wire).

---

## Excluded — already wired since the 2026-06-20 scan
`equity_index_beta_hedge` (#1043 beta_snapshot), `causal_regime_portfolio`, `xgoals` (#1034), `tail_dependence` (#1031). Same silent-degradation class: `nfl` DB auto-init (#1054).

## Blocked on data ingestion (not wireable until upstream data exists)
`news_sentiment` (CryptoCompare API key + ingest), `biomechanics` + `pitch_sequence` (pitch-level Statcast not persisted anywhere — needs a new ingest pipeline first).

## How to use
- Work **top-down**: Tier 1 is near-guaranteed value (loss-prevention) and mostly `S/M`. Tier 3 #16 is the single highest-leverage *alpha-enabling* item.
- The clearly-safe Tier-1/2 monitor wirings are good `(auto-dev)` candidates (PG-queued autonomous-dev loop) — but **not** the risk-ladder ones (`greeks_stress`, `correlation_stress`), which touch the live gate and want human review.
- Re-run `just audit-wiring` before starting an item — the live dark set shrinks as you close these (the detector self-corrects, e.g. `equity_index_beta_hedge` dropped the moment `beta_snapshot` imported it).
