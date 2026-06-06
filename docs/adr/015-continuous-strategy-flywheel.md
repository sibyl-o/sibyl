# ADR-015: Continuous-strategy flywheel generalization

- **Status:** Accepted (2026-06-05) — phased; FLY-1 (scoring substrate) shipped.
- **Context:** ADR-005 (autonomous learning), ADR-003 (futures overlay), #776 (commodity/FX sleeve).

## Context

The autonomous learning loop (settlement → anomaly → research ticket → walk-forward
tournament → auto-promote-to-shadow) is fully wired for the 7 binary-outcome /
equities domains. Each has a `Tournament` subclass scored on **model prediction
quality** — Spearman rank IC (equities) or Brier-skill (binary domains).

As the production surface diversifies into **continuous-PnL** sleeves — futures
TSMOM (ADR-003), the commodity/FX sleeve (#776), options overlays, and the deep
hedger — these run as *fire-and-forget paper books*: they emit no settlement
events, have no tournament runner, and never enter the flywheel. A futures book
earning (or losing) money daily produces **zero** learning signal for promotion
or drift detection. The `SettlementBus` already has a parallel
`MarkToMarketEvent` channel (`publish_mtm`/`subscribe_mtm`), but it has no
consumer on the anomaly/tournament path.

## Decision

Generalize the flywheel to continuous-PnL strategies, reusing the existing
machinery rather than forking it.

1. **Metric = Probabilistic Sharpe Ratio (PSR), not rolling Sharpe.** A
   continuous strategy is scored on PSR — the Deflated Sharpe with the
   best-of-`n_trials` selection-bias penalty (Bailey & López de Prado 2014),
   reusing `tournament.deflated_sharpe_ratio`. Rolling Sharpe is too sensitive to
   short-window luck and ignores multiple testing; PSR discounts both. PSR lands
   in the existing `ic` slot (∈[0,1], higher-better) so the leaderboard and the
   promotion gate work unchanged. `research/strategy_tournament.py::StrategyTournament`
   (+ `FuturesTournament`/`CommodityTournament`), registered in
   `tournament_registry`. **[FLY-1, shipped]**

2. **Hedgers are scored separately.** A hedge's objective is risk *reduction*,
   not return — ranking it on absolute PnL mis-orders a good (cost-bearing)
   protector. `score_round_for_hedger` scores on
   **CVaR-improvement-vs-analytical-baseline**. **[FLY-1, shipped]**

3. **Separate event channel + from-scratch thresholds.** A new `MtmSubscriber`
   converts daily MTM PnL into anomalies on a **separate** path
   (`MTM_LOSS_THRESHOLD_CENTS`, tuned from scratch on continuous data) with its
   **own ticket budget**. Binary-domain settlement thresholds are never inherited
   — an E-mini vol spike must not spawn phantom research tickets, and high-frequency
   daily marks must not starve the settlement ticket budget. **[FLY-1b]**

4. **Auto-promote = to shadow only.** Continuous-strategy tournaments promote
   paper→shadow autonomously (ADR-005); shadow→live keeps the operator
   `/promote_from_shadow` gate. Continuous tournaments are kept **out of any
   global auto-decommission** until one observe cycle validates them.

5. **MTM producer wiring** (`MarkToMarketSettler` → `FuturesMarketClient.get_settlement_price`
   on IBKR + a session-close job) so futures actually emit `MarkToMarketEvent`. **[FLY-2]**

## Consequences

- `get_tournament('futures')` / `'commodity'` now resolve (previously `KeyError`).
- The flywheel surface is uniform: any sleeve that emits MTM PnL can be scored,
  ticketed, and shadow-promoted with the same machinery as the 7 model domains.
- PSR's `baseline_ic = 0.5` (coin-flip point) means a challenger must demonstrate a
  real, selection-bias-discounted edge to be shadow-eligible.
- Deferred (named, not dropped): the hedger *tournament* wiring (Phase 3, after the
  deep-hedger gate); transaction-cost-aware continuous backtests; per-domain ticket
  caps if MTM cardinality proves to crowd the shared budget.

## Phasing

- **FLY-1 (shipped):** `StrategyTournament` (PSR/DSR) + hedger scorer + registry.
- **FLY-1b:** `MtmSubscriber` (separate-channel anomalies) + end-to-end integration test.
- **FLY-2:** MTM producer wiring (IBKR settlement price + daily job).
- **FLY-3:** futures roll `PairedExecutor`.
- **FLY-4:** N-book `PortfolioOrchestrator` + per-sleeve PnL attribution/dashboards.
