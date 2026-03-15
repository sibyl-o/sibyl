# Sibyl Code Audit Findings

**Date:** 2026-03-15
**Baseline Commit:** `bfeffc5` (post-fix from previous audit rounds)
**Scope:** 864 source files across Python (619), OCaml (89), R (39), Stan (5), TOML (34), systemd (27), shell (9)
**Method:** 12 parallel `feature-dev:code-reviewer` agents, each covering a non-overlapping partition
**Prior fixes verified:** Batch 1 (#1-#98), Batch 2 (Groups 1-10), Fresh audit (32 issues) — all in commits `569dd9d` through `bfeffc5`

## Summary

| Severity | Count |
|----------|-------|
| Critical | 20 |
| High | 56 |
| Medium | 26 |
| Low | 6 |
| **Total** | **108** |

**All 12 agents complete. Audit finalized 2026-03-15.**
**Verification pass (12 agents, commit 02e70c0): ZERO regressions. 17 new Medium/High findings added below.**

### Top Priority Fixes (regressions from bfeffc5)
1. **A12-1**: post-receive `|| true` defeats smoke test (regression)
2. **A12-2**: Deribit get_balance `currency="any"` invalid (regression from blanket fix)

### Most Dangerous Clusters
- **Risk layer**: A1-3 (kill switch re-fire), A1-4 (feature health cache dead), A12-4 (backtest equity wrong)
- **Crypto training**: A8-1 (BS vol hardcoded 0.65), A8-2 (duplicate features), A8-3 (identical seasonality z-scores)
- **Exchange clients**: A4-1/2/3 (IBKR cancel/get/fill all broken), A3-2 (Polymarket get_order wrong URL)
- **Data leakage**: A10-1 (NFL cal on ES data), A10-2 (NHL full-season goalie stats)
- **Paper trading**: A4-7/8/9 (Side.BUY broken for PnL, settlement, conservative fills)

---

## Agent Reports

### A3: Kalshi + Polymarket + Kraken (COMPLETE)

#### Issue A3-1 — `_order_strategies` dict grows without bound (all 3 Python clients)
- **File:** `src/sibyl/exchanges/kalshi/client.py:311`, `polymarket/client.py:338`, `kraken/client.py:327`
- **Severity:** High
- **Category:** Memory Leak
- **Confidence:** 92
- **Description:** `_order_strategies` populated on every `place_order` but never pruned. Cancelled/filled/rejected orders remain forever. In a long-running trader this dict grows indefinitely.
- **Fix:** Evict entries when order reaches terminal status (FILLED, CANCELLED, REJECTED).

#### Issue A3-2 — Polymarket `get_order` routes to wrong base URL
- **File:** `src/sibyl/exchanges/polymarket/client.py:391-394`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 95
- **Description:** `get_order` calls `_request("GET", f"/data/order/{order_id}")` without specifying `client=self._data_http`. Request goes to CLOB client URL instead of Data API URL → 404 on every call.
- **Fix:** Pass `client=self._data_http, authenticated=False`.

#### Issue A3-3 — Polymarket address not validated (query param injection)
- **File:** `src/sibyl/exchanges/polymarket/client.py:401-409`
- **Severity:** High
- **Category:** Security
- **Confidence:** 88
- **Description:** `POLYMARKET_ADDRESS` env var used directly in query params without validation. Malformed address could inject additional query parameters.
- **Fix:** Validate Ethereum address format at auth load time with regex `^0x[0-9a-fA-F]{40}$`.

#### Issue A3-4 — Kalshi batch cancel counts optimistically
- **File:** `src/sibyl/exchanges/kalshi/client.py:486-496`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** `cancelled += len(chunk)` before confirming success. Partial failures overcount.
- **Fix:** Check response body for per-order errors, count only confirmed cancellations.

#### Issue A3-5 — Polymarket `cancel_all_orders` returns pre-cancel count without verification
- **File:** `src/sibyl/exchanges/polymarket/client.py:572-607`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 88
- **Description:** Returns `before_count` without validating the DELETE response body.
- **Fix:** Check response for `"deleted"` field.

#### Issue A3-6 — Polymarket HMAC auth crashes on unpadded base64url secrets
- **File:** `src/sibyl/exchanges/polymarket/auth.py:112`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 90
- **Description:** `base64.urlsafe_b64decode` requires padding but API secrets commonly omit it → `binascii.Error`.
- **Fix:** Add padding: `padded = secret + "=" * (4 - len(secret) % 4)`.

#### Issue A3-7 — Deribit WS timed-out Ivars not filled (memory accumulation)
- **File:** `ocaml/lib/exchange/deribit_ws.ml:205-213`
- **Severity:** High
- **Category:** Bug / Memory Leak
- **Confidence:** 88
- **Description:** On timeout, Ivar is removed from pending table but never filled with error. References held by `Deferred.choose` prevent GC.
- **Fix:** `Ivar.fill_if_empty ivar` with timeout error before removing.

#### Issue A3-8 — Deribit WS pending Ivars not drained on reconnect
- **File:** `ocaml/lib/exchange/deribit_ws.ml:266-277`
- **Severity:** High
- **Category:** Race Condition
- **Confidence:** 85
- **Description:** On reconnect, old pending Ivars never filled with errors. Callers awaiting responses from dropped connection block indefinitely.
- **Fix:** Drain all pending Ivars with disconnection error at start of `reconnect`.

#### Issue A3-9 — Kraken `get_fills` downloads entire trade history with no limit
- **File:** `src/sibyl/exchanges/kraken/client.py:432-457`
- **Severity:** High
- **Category:** Performance / Bug
- **Confidence:** 93
- **Description:** Loops over all `/TradesHistory` pages with no `max_pages` guard. Long history → many API calls → rate limit hits.
- **Fix:** Add `max_pages=10` parameter.

#### Issue A3-10 — Kalshi `parse_order` zero avg fill price when cost fields absent
- **File:** `src/sibyl/exchanges/kalshi/schemas.py:123`
- **Severity:** Medium
- **Category:** Bug
- **Confidence:** 87
- **Description:** When both `taker_fill_cost` and `maker_fill_cost` are absent, `avg_fill_price = 0` instead of falling back to limit price.
- **Fix:** Fall back to `price_cents` when cost fields are None.

#### Issue A3-11 — OCaml backtest zero-quantity positions not removed
- **File:** `ocaml/lib/exchange/backtest.ml:193-222`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** Position with `quantity=0` after close stays in hash table forever.
- **Fix:** `Hashtbl.remove` when `new_total = 0`.

#### Issue A3-12 — O(N²) list+set dedup in subscription tracking
- **File:** `src/sibyl/exchanges/kalshi/websocket.py:270`, `polymarket/websocket.py:232`
- **Severity:** Medium
- **Category:** Performance
- **Confidence:** 82
- **Description:** `list(set(self._ticker_markets + market_tickers))` on every subscribe call.
- **Fix:** Use `set` as internal data structure.

#### Issue A3-13 — OCaml Polymarket client address path injection
- **File:** `ocaml/lib/exchange/polymarket_client.ml:114`
- **Severity:** High
- **Category:** Security
- **Confidence:** 86
- **Description:** Address spliced into URL path without validation. Same root cause as A3-3 but in OCaml.
- **Fix:** Validate address format in `from_env`.

---

### A1: Risk + Execution first half (COMPLETE)

#### Issue A1-1 — live_trader: N+1 get_positions() calls per poll cycle
- **File:** `src/sibyl/execution/live_trader.py:512`
- **Severity:** Critical
- **Category:** Performance
- **Confidence:** 95
- **Description:** `_handle_market_data()` calls `get_positions()` per contract. With 50 contracts → 51 API calls/cycle instead of 1. Hits rate limits, 50x latency.
- **Fix:** Fetch once in `_poll_cycle`, pass through to `_handle_market_data`.

#### Issue A1-2 — algo_execution: silent contract loss in deficit redistribution
- **File:** `src/sibyl/execution/algo_execution.py:217, 374`
- **Severity:** Critical
- **Category:** Logic Error
- **Confidence:** 90
- **Description:** When min_slice zeroes ALL buckets, redistribution loop finds no eligible target. Entire deficit silently dropped → systematic under-execution.
- **Fix:** Force-assign remaining deficit to largest bucket with warning log.

#### Issue A1-3 — kill_switch: record_error() returns stale event when already triggered
- **File:** `src/sibyl/risk/kill_switch.py:187-188`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** Returns non-None `_trigger_event` on every subsequent error → kill switch handler executes repeatedly.
- **Fix:** Return `None` when `self._triggered`.

#### Issue A1-4 — risk_manager: feature health TTL cache is dead code
- **File:** `src/sibyl/risk/risk_manager.py:644-668`
- **Severity:** High
- **Category:** Performance
- **Confidence:** 85
- **Description:** `_run_health_check()` called unconditionally before TTL check. TTL guard always sees age≈0, never skips. Full PSI check runs 50x/cycle.
- **Fix:** Check TTL before calling `_run_health_check`.

#### Issue A1-5 — latency_tracker: P95/P99 percentile index off by one
- **File:** `src/sibyl/execution/latency_tracker.py:180-181`
- **Severity:** Medium
- **Category:** Numerical
- **Confidence:** 80
- **Description:** `sorted_vals[int(n * 0.95)]` reports p96 as p95. (Same finding as A2-5, confirming.)
- **Fix:** Use `np.percentile` or correct index.

### A2: Execution (second half) (COMPLETE)

#### Issue A2-1 — Semaphore double-release on cancellation race
- **File:** `src/sibyl/execution/structured_concurrency.py:123-133`
- **Severity:** High
- **Category:** Bug / Race Condition
- **Confidence:** 92
- **Description:** When `_cancel_requested` becomes True after attempt 0 fails, the top-of-loop check fires and releases the semaphore, then the "all attempts exhausted" block also releases — corrupting the semaphore counter and permanently raising effective concurrency.
- **Fix:** Move all `semaphore.release()` to a `finally` block in `_run_task` outer wrapper.

#### Issue A2-2 — Duplicate results on timeout boundary in TaskGroup
- **File:** `src/sibyl/execution/structured_concurrency.py:244-254`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 88
- **Description:** After `asyncio.wait_for` timeout, code appends "timeout" results for all tasks including those that already completed and appended results — duplicating entries.
- **Fix:** Skip tasks that already have results: `if tid not in existing_result_ids`.

#### Issue A2-3 — RL scheduler: no deterministic mode for live trading
- **File:** `src/sibyl/execution/rl_scheduler.py:380`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 80
- **Description:** `schedule()` always samples stochastically. No `deterministic=True` argmax option for live trading.
- **Fix:** Add `deterministic` parameter with `np.argmax` path.

#### Issue A2-4 — RL scheduler: intensity/weight semantics inverted
- **File:** `src/sibyl/execution/rl_scheduler.py:391-394`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 91
- **Description:** Action 0 (described as "gentle/uniform") actually front-loads most aggressively. Action N-1 ("aggressive") produces uniform splits. Weight formula `intensity^(i/N)` with small intensity → steep decay, large intensity → flat.
- **Fix:** Invert: `(1 - intensity + 1e-9)^(i/N)` or swap intensity mapping.

#### Issue A2-5 — Latency tracker: off-by-one percentile index
- **File:** `src/sibyl/execution/latency_tracker.py:180-181`
- **Severity:** Medium
- **Category:** Numerical
- **Confidence:** 85
- **Description:** `sorted_vals[int(n * 0.95)]` reports p96 as p95. For n=100, index 95 is the 96th percentile.
- **Fix:** Use `np.percentile(arr, 95)`.

#### Issue A2-6 — `shield()` swallows CancelledError
- **File:** `src/sibyl/execution/structured_concurrency.py:337-350`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 88
- **Description:** After catching `CancelledError` and awaiting inner coroutine, function returns normally instead of re-raising. Outer task never knows it was cancelled.
- **Fix:** Add `raise` after `result = await inner`.

#### Issue A2-7 — Crossed-book snapshots excluded from Kyle lambda history
- **File:** `src/sibyl/execution/pmxt_lob.py:158-187`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** Valid snapshot pairs spanning a crossed-book gap have 2× normal time delta, distorting lambda estimate during market stress.
- **Fix:** Append crossed-book snapshots to history, or skip pairs with abnormal time gaps.

#### Issue A2-8 — Implementation shortfall mixes buy and sell fill prices
- **File:** `src/sibyl/execution/lob_replay.py:443-460`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 83
- **Description:** `_compute_implementation_shortfall` averages buy and sell fills together. For sells, higher price is better, not worse.
- **Fix:** Compute shortfall separately per side.

#### Issue A2-9 — CompositePaperPriceFeed.update_prices silently skips async-only feeds
- **File:** `src/sibyl/execution/price_feed.py:301-312`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** Sync `update_prices()` skips feeds that only have async `update()` (crypto) with no warning. Crypto prices go stale.
- **Fix:** Log warning or add sync fallback.
### A4: Alpaca + IBKR + Markets (COMPLETE)

#### Issue A4-1 — IBKR cancel/get_order: searches by IBKR orderId, not Sibyl order_id
- **File:** `src/sibyl/exchanges/ibkr/client.py:283-304`
- **Severity:** Critical
- **Category:** Bug
- **Confidence:** 95
- **Description:** `cancel_order`/`get_order` compare `str(trade.order.orderId)` against caller's Sibyl string ID. Always fails → `ContractNotFoundError`.
- **Fix:** Store Sibyl→IBKR ID mapping on `place_order`, use it in cancel/get.

#### Issue A4-2 — IBKR cancel_order returns dummy Order (wrong side/price/qty)
- **File:** `src/sibyl/exchanges/ibkr/client.py:285-293`
- **Severity:** Critical
- **Category:** Bug
- **Confidence:** 92
- **Description:** Hardcoded `side=BUY, price_cents=1, quantity=1` regardless of actual order.
- **Fix:** Read actual values from `trade.order` attributes.

#### Issue A4-3 — IBKR get_fills passes integer orderId to parse_execution
- **File:** `src/sibyl/exchanges/ibkr/client.py:462`
- **Severity:** Critical
- **Category:** Bug
- **Confidence:** 88
- **Description:** `execution.execution.orderId` is int, not str. Creates Fill with wrong type.
- **Fix:** `order_id=str(execution.execution.orderId)`.

#### Issue A4-4 — Alpaca get_fills: Fill with price_cents=0 when no fill price
- **File:** `src/sibyl/exchanges/alpaca/client.py:518-533`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 88
- **Description:** `filled_avg_price=None` → `fill_price=0` → zero-cost fill corrupts PnL.
- **Fix:** Skip fills with `fill_price <= 0`.

#### Issue A4-5 — Alpaca get_order truncates fractional fills to 0
- **File:** `src/sibyl/exchanges/alpaca/client.py:413`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 90
- **Description:** `int(float("0.5"))` → 0. Fractional fill reported as unfilled.
- **Fix:** Round up sub-1 fractional fills to 1.

#### Issue A4-6 — IBKR ForecastEx opposing contract case sensitivity bug
- **File:** `src/sibyl/exchanges/ibkr/forecastex.py:109-118`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 90
- **Description:** Suffix check on `.upper()` but replacement on original string. Mixed-case IDs produce wrong opposing contract.
- **Fix:** Normalize to uppercase or use case-insensitive replace.

#### Issue A4-7 — Paper client total_pnl_cents wrong for Side.BUY equity positions
- **File:** `src/sibyl/markets/paper_client.py:526-530`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 90
- **Description:** BUY positions fall into NO-contract formula: `(100 - mid_price) * qty`. $150 stock → -14900 position value.
- **Fix:** Add `Side.BUY` to YES branch.

#### Issue A4-8 — Paper client settle_contract: Side.BUY always settles as loser
- **File:** `src/sibyl/markets/paper_client.py:394-395`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** Only YES/NO sides recognized. BUY positions → payout=0 always.
- **Fix:** Add `Side.BUY` to YES branch in settlement logic.

#### Issue A4-9 — Paper client conservative fill check identical for YES and NO
- **File:** `src/sibyl/markets/paper_client.py:447-455`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** Same condition for both sides. NO orders and BUY/SELL orders skip conservative fill entirely.
- **Fix:** Differentiate NO-side fill logic.

#### Issue A4-10 — Alpaca get_options_chain: no pagination (truncates at 100)
- **File:** `src/sibyl/exchanges/alpaca/client.py:648-670`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** Single request, no `next_page_token` loop. SPY has thousands of contracts.
- **Fix:** Add pagination loop.

#### Issue A4-11 — _order_strategies unbounded in Alpaca and IBKR clients
- **File:** `src/sibyl/exchanges/alpaca/client.py:192`, `ibkr/client.py:104`
- **Severity:** Medium
- **Category:** Memory Leak
- **Confidence:** 82
- **Description:** Never pruned. Same as A3-1 for different clients.

#### Issue A4-12 — Alpaca place_options_order: invalid `asset_class` field
- **File:** `src/sibyl/exchanges/alpaca/client.py:731`
- **Severity:** Medium
- **Category:** Bug
- **Confidence:** 80
- **Description:** Alpaca API doesn't accept `asset_class` in POST body. May cause 400/422.
- **Fix:** Remove field.

#### Issue A4-13 — IBKR GatewayConnection.ensure_connected not concurrency-safe
- **File:** `src/sibyl/exchanges/ibkr/gateway.py:148-152`
- **Severity:** Medium
- **Category:** Race Condition
- **Confidence:** 82
- **Description:** Multiple coroutines can call `connect()` simultaneously, overwriting `_ib`.
- **Fix:** Add `asyncio.Lock` with double-checked locking.

#### Issue A4-14 — IBKR get_fills commission extraction may AttributeError
- **File:** `src/sibyl/exchanges/ibkr/client.py:467-469`
- **Severity:** Medium
- **Category:** Bug
- **Confidence:** 83
- **Description:** `execution.commissionReport.commission` accessed without None guard.
- **Fix:** Explicit None check before attribute access.
### A5: Learning A-L (COMPLETE)

#### Issue A5-1 — Causal selector: comment contradicts code (stores max p-value, says min)
- **File:** `src/sibyl/learning/causal_selector.py:414-415`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 97
- **Description:** Comment says "Store the minimum p-value (strongest independence signal)" but code stores maximum. Misleading comment could cause a developer to "fix" it and break correct behavior.
- **Fix:** Update comment to "Store the maximum p-value (strongest independence evidence)".

#### Issue A5-2 — TS2Vec `_random_crop` returns identical crops (zero augmentation diversity)
- **File:** `src/sibyl/learning/temporal_contrastive.py:240-242`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 95
- **Description:** Both `crop1` and `crop2` use the same `start` and `crop_len`, making them byte-identical. TS2Vec paper requires two *different* random subseries. Current implementation reduces to masked reconstruction, missing the temporal locality signal.
- **Fix:** Generate independent random crop positions/lengths for each view.

#### Issue A5-3 — BetaCalibrator uses unconstrained Nelder-Mead: non-monotone calibration possible
- **File:** `src/sibyl/learning/beta_calibration.py:66-71`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 88
- **Description:** Beta calibration requires `a > 0, b > 0` for monotonicity. Unconstrained Nelder-Mead can converge to negative values, producing a calibrator that inverts the model's signal in certain ranges.
- **Fix:** Switch to L-BFGS-B with `bounds=[(1e-4, None), (1e-4, None), (None, None)]`.

#### Issue A5-4 — Autoencoder gradient over-scaled by n_features
- **File:** `src/sibyl/learning/autoencoder_drift.py:319`
- **Severity:** Medium
- **Category:** Numerical
- **Confidence:** 88
- **Description:** `np.mean(residual**2)` averages over both batch and features, but gradient only divides by batch_size, not n_features. Effective LR is `lr * n_features` (e.g., 0.197 for 197 features).
- **Fix:** `delta = 2.0 * residual / n_features`.

#### Issue A5-5 — ClusterMDA runs 153 XGBoost trains per fit() call
- **File:** `src/sibyl/learning/cluster_mda.py:152-174`
- **Severity:** Medium
- **Category:** Performance
- **Confidence:** 85
- **Description:** Uses 3-fold CV on every permutation (50 permutations × 3 folds + baseline = 153 model trains). Over a minute for 200-feature datasets.
- **Fix:** Use single-fit train-set AUC for permutation importance ranking.

#### Issue A5-6 — ConsensusFeatureSelector: O(P²) sort key
- **File:** `src/sibyl/learning/consensus_selector.py:165`
- **Severity:** Low
- **Category:** Performance
- **Confidence:** 82
- **Description:** `feature_names.index(f)` is O(P) per sort comparison.
- **Fix:** Pre-build `name_to_idx` dict.

#### Issue A5-7 — BonferroniScreen: adjusted p-value not capped at 1.0
- **File:** `src/sibyl/learning/bonferroni_screen.py:75`
- **Severity:** Low
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** `p_adj = p_value * n_features` can exceed 1.0 — functionally correct but violates p-value convention.
- **Fix:** `p_adj = min(p_value * n_features, 1.0)`.
### A6: Learning M-Z (COMPLETE)

#### Issue A6-1 — VQ-VAE codebook double update: Adam gradients conflict with EMA writes
- **File:** `src/sibyl/learning/discrete_tokenizer.py:535-540, 199-201`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 95
- **Description:** Optimizer includes `quantizer.parameters()` but VQ-VAE uses EMA codebook updates via `.data.copy_()`. Adam applies gradient on top of EMA write, corrupting codebook.
- **Fix:** Exclude `quantizer.parameters()` from optimizer; remove `q_latent_loss` from loss.

#### Issue A6-2 — TabNet missing sqrt(0.5) step output normalization
- **File:** `src/sibyl/learning/tabnet_model.py:228-231`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** TabNet paper Eq 2 requires `sqrt(0.5)` normalization on combined shared+independent layer output. Missing here.
- **Fix:** `output_aggregate += math.sqrt(0.5) * nn.functional.relu(h)`.

#### Issue A6-3 — Autoencoder n_batches denominator wrong in loss log
- **File:** `src/sibyl/learning/autoencoder_drift.py:149`
- **Severity:** Low
- **Category:** Bug (logging)
- **Confidence:** 92
- **Description:** `n_batches = n_samples // batch_size` but actual batches = `ceil(n_samples / batch_size)`. Logged loss inflated.
- **Fix:** Use `math.ceil(n_samples / batch_size)`.

#### Issue A6-4 — MultiTaskLearner: F.binary_cross_entropy on sigmoid output (NaN risk)
- **File:** `src/sibyl/learning/multi_task.py:352`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 85
- **Description:** Sigmoid can produce exact 0/1 for large logits. `log(0) = -inf` → NaN loss.
- **Fix:** Remove sigmoid from head, use `F.binary_cross_entropy_with_logits`.

#### Issue A6-5 — TransformerXL: BCELoss on sigmoid output (same NaN risk)
- **File:** `src/sibyl/learning/transformer_expert.py:282,387`, `transformer_trainer.py:167`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 85
- **Description:** Same pattern as A6-4. Sigmoid head + BCELoss.
- **Fix:** Remove sigmoid, use BCEWithLogitsLoss.

#### Issue A6-6 — NeuralStacker: learning_rate=0.1 too high for full-batch GD
- **File:** `src/sibyl/learning/neural_stacker.py:60`
- **Severity:** Medium
- **Category:** Numerical
- **Confidence:** 80
- **Description:** 100x typical SGD default. Full-batch with lr=0.1 causes oscillation.
- **Fix:** Default to 0.01.
### A7: Trading + Backtesting (COMPLETE)

#### Issue A7-1 — mean_reversion: time_decay always returns 0.0 or 1.0 (never intermediate)
- **File:** `src/sibyl/trading/mean_reversion.py:421`
- **Severity:** Critical
- **Category:** Logic Error
- **Confidence:** 97
- **Description:** `days_to_expiry / min_days_to_expiry >= 1.0` always true when guard passes. `min(1.0, ratio)` always 1.0. Linear ramp completely broken.
- **Fix:** Add `max_decay_days` config; compute ratio between min and max days.

#### Issue A7-2 — market_maker: global spread_captured_cents tracking (fabricated metric)
- **File:** `src/sibyl/trading/market_maker.py:311`
- **Severity:** Critical
- **Category:** Logic Error
- **Confidence:** 95
- **Description:** After first bid fill + first ask fill on ANY contracts, every subsequent fill adds spread. Cross-contract fills counted as round-trips.
- **Fix:** Track bid/ask fills per contract, not globally.

#### Issue A7-3 — stat_arb: relationship type ignored in signal direction
- **File:** `src/sibyl/trading/stat_arb.py:279, 310`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 88
- **Description:** `_check_pair` always generates signals for "implies" relationship. "inverse" and "correlated" pairs get wrong-direction signals.
- **Fix:** Add relationship-conditional direction logic.

#### Issue A7-4 — avellaneda_stoikov: dead `len(distances)` statement
- **File:** `src/sibyl/trading/avellaneda_stoikov.py:337`
- **Severity:** Low
- **Category:** Dead Code
- **Confidence:** 85
- **Description:** Bare `len(distances)` expression result discarded. Same in `garch_vol.py:216`.
- **Fix:** Remove or assign to variable.

#### Issue A7-5 — mean_reversion: exit path skips cooldown update
- **File:** `src/sibyl/trading/mean_reversion.py:427-494`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 80
- **Description:** `_check_exit` never calls `_record_signal`. Immediate re-entry possible after exit.
- **Fix:** Call `_record_signal(contract_id)` in exit path.

#### Issue A7-6 — cem_allocator: negative val Sharpe not flagged as overfit
- **File:** `src/sibyl/trading/cem_allocator.py:~94`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 80
- **Description:** Only positive val_sr triggers overfit warning. Negative val_sr (strategy loses on validation) is silently accepted.
- **Fix:** Check `abs(val_sr)` or add separate negative-Sharpe guard.
### A8: Crypto domain (COMPLETE)

#### Issue A8-1 — Trainer: wrong feature key for BS baseline vol (always uses hardcoded 0.65)
- **File:** `src/sibyl/domains/crypto/trainer.py:1971, 2110`
- **Severity:** Critical
- **Category:** Bug
- **Confidence:** 100
- **Description:** `features.get("realized_vol_30d", 0.65)` but actual key is `"vol_30d"`. Every bs_prob uses hardcoded 65% vol. Corrupts edge_residual target and BS expert in DirichletStacker.
- **Fix:** `features.get("vol_30d", 0.65)`.

#### Issue A8-2 — Trainer: dollar bar feature names duplicated in feature_cols
- **File:** `src/sibyl/domains/crypto/trainer.py:254, 268-276`
- **Severity:** Critical
- **Category:** Bug
- **Confidence:** 95
- **Description:** Dollar bar features already in `feature_names()`, then appended again. XGBoost accepts duplicates silently but `validate_features=True` on load raises ValueError.
- **Fix:** Remove duplicate-appending block at lines 267-281.

#### Issue A8-3 — Extractor: seasonality z-scores are three identical values
- **File:** `src/sibyl/domains/crypto/features/extractor.py:2429-2436`
- **Severity:** Critical
- **Category:** Logic Error
- **Confidence:** 100
- **Description:** `hour_return_zscore`, `dow_return_zscore`, `month_return_zscore` all compute `(current_ret - mean_all) / std_all` — same formula, no per-group stats. Three features carry identical info.
- **Fix:** Implement per-group z-scores or collapse to single `overall_return_zscore`.

#### Issue A8-4 — LLM signal cache: daily_cost_usd read without lock
- **File:** `src/sibyl/domains/crypto/llm_signals/signal_cache.py:153-154, 168`
- **Severity:** High
- **Category:** Race Condition
- **Confidence:** 82
- **Description:** Property reads `_daily_cost_usd` without `_lock`. Budget check in `_refresh_loop` also unlocked.
- **Fix:** Acquire lock in property and refresh loop reads.

#### Issue A8-5 — Breeden-Litzenberger: wrong denominator for non-uniform strike grids
- **File:** `src/sibyl/domains/crypto/options_implied.py:264-274`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 82
- **Description:** Uses `h_avg²` instead of `h_fwd * h_bwd` for central difference. O(h) error instead of O(h²) on Deribit's non-uniform strikes.
- **Fix:** `dK_sq = h_fwd * h_bwd`.

#### Issue A8-6 — BAW implied_probability ignores American early-exercise premium
- **File:** `src/sibyl/domains/crypto/american_pricer.py:241-260`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** `price_call()` result discarded; falls through to plain N(d2). American premium never influences probability. 0.6 weight in consensus is double-counting N(d2).
- **Fix:** Use American price to adjust d2.

#### Issue A8-7 — SVI: no-butterfly-arbitrage constraints not validated post-fit
- **File:** `src/sibyl/domains/crypto/vol_surface.py:193-204`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 82
- **Description:** L-BFGS-B bounds don't enforce Gatheral's arbitrage-free conditions. Negative total variance possible at extreme moneyness → silent 0.0 vol features.
- **Fix:** Add post-fit arbitrage condition checks.
### A9: Economics + Weather + Shared (COMPLETE)

#### Issue A9-1 — Weather TailHarvester: passes contract_id as plugin name (always None)
- **File:** `src/sibyl/domains/weather/tail_harvester.py:298`
- **Severity:** Critical
- **Category:** Logic Error
- **Confidence:** 100
- **Description:** `_registry.get_plugin(contract_id)` called with contract ID string instead of `"weather"`. Always returns None → strategy can never generate signals.
- **Fix:** `self._registry.get_plugin("weather")`.

#### Issue A9-2 — FOMCMinutesAnalyzer: tz-naive vs tz-aware comparison crash
- **File:** `src/sibyl/domains/shared/fomc_analysis.py:137, 170-173`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 85
- **Description:** `_parse_date_from_filename` returns naive datetime. Callers pass UTC-aware `as_of`. Comparison raises TypeError.
- **Fix:** Add `tzinfo=UTC` to parsed datetime.

#### Issue A9-3 — EconomicsBayesianExpert: incorrect regime marginalization in credible_interval
- **File:** `src/sibyl/domains/economics/bayesian_expert.py:164-172`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 85
- **Description:** Pairs MCMC draws by index across independent chains. Draw ordering is arbitrary → credible intervals depend on MCMC chain order, not true posterior.
- **Fix:** Sample regime assignments from regime_probs, then compute probability per-draw.

#### Issue A9-4 — Economics plugin: compute_surprise_z argument order wrong
- **File:** `src/sibyl/domains/economics/plugin.py:153-157`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** Computes `(prior_actual - estimate) / std` instead of `(actual - consensus) / std`. Pre-release surprise_z is meaningless; should be 0.0.
- **Fix:** Return 0.0 pre-release; compute post-release when actual is known.

#### Issue A9-5 — VAEAugmentor: KL divergence logvar overflow → NaN
- **File:** `src/sibyl/domains/shared/synthetic_augmentation.py:215`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 85
- **Description:** `logvar.exp()` can overflow for large unclamped logvar → inf → NaN gradients → VAE never recovers → NaN-filled synthetic data poisons training.
- **Fix:** `logvar = logvar.clamp(-30.0, 20.0)` before exponentiation.

#### Issue A9-6 — TailGAN: label threshold on unbounded linear output
- **File:** `src/sibyl/domains/shared/tail_gan.py:220`
- **Severity:** High
- **Category:** Numerical
- **Confidence:** 82
- **Description:** `y_raw > 0.5` on raw linear output. Generator learns large positive values → nearly all synthetic labels are y=1 regardless of true distribution.
- **Fix:** Apply sigmoid before thresholding.

#### Issue A9-7 — Calendar module: tz-aware/tz-naive comparison fragility
- **File:** `src/sibyl/domains/shared/calendar.py:134-154`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 80
- **Description:** All stored dates are UTC-aware. Any caller passing naive datetime → TypeError. Economics, crypto, and backtest pipelines all call these functions.
- **Fix:** Normalize incoming `dt` with `if dt.tzinfo is None: dt = dt.replace(tzinfo=UTC)` in each public function.
### A10: NFL + MLB + NHL + Equities (COMPLETE)

#### Issue A10-1 — NFL trainer: calibrators fitted on ES-contaminated val data
- **File:** `src/sibyl/domains/nfl/trainer.py:498-502`
- **Severity:** Critical
- **Category:** Data Leak
- **Confidence:** 95
- **Description:** NFL trainer uses entire `X_val` for both early-stopping eval_set AND calibrator fitting. MLB/NHL correctly split val into val_es (60%) and val_cal (40%), but NFL does not.
- **Fix:** Carve val_es/val_cal split like MLB/NHL trainers.

#### Issue A10-2 — NHL trainer: season-cumulative goalie stats leak future data
- **File:** `src/sibyl/domains/nhl/trainer.py:90-122`
- **Severity:** Critical
- **Category:** Data Leak
- **Confidence:** 92
- **Description:** `nhl_goalie_stats` fetched as full-season aggregates. October games see full-season SV%/GAA including future games. Goalie_df fallback path for season openers uses end-of-season stats.
- **Fix:** Filter goalie_df to stats accumulated up to game date, or add per-game goalie stats table.

#### Issue A10-3 — MLB OPS: SLG numerator wrong (hits + hr instead of total bases)
- **File:** `src/sibyl/domains/mlb/features/rolling.py:376-378`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 96
- **Description:** SLG = `(total_hits + total_hr) / total_ab` instead of `total_bases / total_ab`. Double-counts HR and ignores extra-base weighting. Severely underestimates SLG for power teams.
- **Fix:** Rename as approximate or add doubles/triples to schema.

#### Issue A10-4 — MLB Glicko-2: thread-unsafe cache in parallel training
- **File:** `src/sibyl/domains/mlb/features/glicko.py:39-47`
- **Severity:** Critical
- **Category:** Race Condition
- **Confidence:** 90
- **Description:** Glicko cache uses `(season, max_prior_date)` key. Multiple threads can read/write same key concurrently. Last writer wins, potentially losing updates.
- **Fix:** Add `threading.Lock` around cache reads/writes.

#### Issue A10-5 — NFL coaching features: mid-season changes not point-in-time
- **File:** `src/sibyl/domains/nfl/features/situational_features.py:236-312`
- **Severity:** High
- **Category:** Data Leak
- **Confidence:** 88
- **Description:** `coaching_staff.season = season` reflects end-of-season staffing, not as-of-game-week. Mid-season firings leak future info.
- **Fix:** Document limitation; low priority since coaching records set pre-season.

#### Issue A10-6 — NFL model: missing features default to 0.0 instead of NaN
- **File:** `src/sibyl/domains/nfl/model.py:229`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 92
- **Description:** `features.get(col, 0.0)` during inference. XGBoost learned NaN routing at training time. 0.0 takes wrong split path for features like `home_glicko_rating` (valid range 1400-1600).
- **Fix:** `features.get(col, float("nan"))`.

#### Issue A10-7 — NFL trainer: es_mask positional alignment risk
- **File:** `src/sibyl/domains/nfl/trainer.py:421`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 88
- **Description:** `sample_weights[~es_mask.values]` assumes positional alignment. Risk of length mismatch if X_train.index has duplicates.
- **Fix:** Add `assert len(es_mask) == len(sample_weights)`.

#### Issue A10-8 — MLB trainer: game_date mixed type sort risk
- **File:** `src/sibyl/domains/mlb/trainer.py:450-451`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 82
- **Description:** `game_date` from PostgreSQL DATE type may produce mixed `datetime.date`/`pd.Timestamp` in Series. `sort_values()` raises TypeError in pandas >= 2.0.
- **Fix:** `pd.to_datetime(val_game_dates.loc[X_val.index]).sort_values()`.

#### Issue A10-9 — NHL goaltending: season filter drops cross-season history
- **File:** `src/sibyl/domains/nhl/features/goaltending.py:146-147`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** `games_df[season == season]` discards prior-season games. Season-opener goalies with 60-game prior season get zero history, falling back to leaky goalie_df.
- **Fix:** Extend lookback to `season >= season - 1`.

#### Issue A10-10 — Equities trainer: calendar-day timedelta for monthly splits
- **File:** `src/sibyl/domains/equities/trainer.py:~995`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 88
- **Description:** `pd.Timedelta(days=cfg.test_months * 30)` for 12 months = 360 days (not 365). Drops ~1 week of test data.
- **Fix:** Use `dateutil.relativedelta(months=cfg.test_months)`.

#### Issue A10-11 — NFL trainer: ES on penultimate training season (inconsistent with MLB/NHL)
- **File:** `src/sibyl/domains/nfl/trainer.py:411-440`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** NFL uses penultimate training season for early-stopping; MLB/NHL use 60% of val season. NFL approach may have biased stopping if penultimate season is unusual.
- **Fix:** Align with MLB/NHL val-split approach.

#### Issue A10-12 — MLB rolling ISO inconsistent with OPS SLG formula
- **File:** `src/sibyl/domains/mlb/features/rolling.py:407-416`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 90
- **Description:** ISO = `hr/ab`, OPS SLG = `(hits + hr)/ab`. Internally inconsistent features.
- **Fix:** Fix OPS first (A10-3), document ISO as simplified proxy.

#### Issue A10-13 — Equities Boruta: no temporal CV guard
- **File:** `src/sibyl/domains/equities/trainer.py:~263`
- **Severity:** Medium
- **Category:** Data Leak
- **Confidence:** 80
- **Description:** Boruta's internal CV shuffles time-series samples. Features correlated with recent targets survive selection via look-ahead.
- **Fix:** Run Boruta on first 80% of training data only.

#### Issue A10-14 — NFL Elo: regress_to_mean vs offseason_adjustments ordering not enforced
- **File:** `src/sibyl/domains/nfl/futures/ratings.py:157-163`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** API doesn't enforce correct ordering of `regress_to_mean()` then `apply_offseason_adjustments()`. Wrong order understates coaching penalties.
- **Fix:** Combine into single `new_season()` method.

#### Issue A10-15 — NFL defensive scoring drives pct always hardcoded 0.35
- **File:** `src/sibyl/domains/nfl/features/play_features.py:519-527`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** `def_scoring_drives_pct_allowed` returns constant 0.35 for all teams. Zero model importance.
- **Fix:** Compute from play data or remove feature.

#### Issue A10-16 — NFL motion features always hardcoded constants
- **File:** `src/sibyl/domains/nfl/features/play_features.py:768-771`
- **Severity:** Low
- **Category:** Logic Error
- **Confidence:** 80
- **Description:** `motion_rate` (0.45) and `motion_pass_epa` (0.08) are constant placeholders.
- **Fix:** Remove from feature set or document as placeholder.
### A11: Monitoring + Supervisor + Infra (COMPLETE)

#### Issue A11-1 — Retrainer: redundant double-saves in except + finally
- **File:** `src/sibyl/supervisor/retrainer.py:182-202`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 92
- **Description:** All 3 except blocks save state then return, but `finally` also saves. Dead code in except handlers.
- **Fix:** Remove state saves from except blocks; let finally handle it.

#### Issue A11-2 — Ops dashboard: _cached_read on directory (stale research cache)
- **File:** `src/sibyl/monitoring/ops_dashboard.py:506-510`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 88
- **Description:** `path.stat().st_mtime` on directory only changes on file add/remove, not content edits. Research counts go stale.
- **Fix:** Use max mtime across all `*.json` files in directory.

#### Issue A11-3 — IPC message: _strip_none is shallow (nested None not stripped)
- **File:** `src/sibyl/ipc/message.py:197-199`
- **Severity:** High
- **Category:** Bug
- **Confidence:** 85
- **Description:** Only top-level None stripped. Nested dataclass None fields serialize as JSON null → OCaml `[@yojson.option]` expects missing key, not null.
- **Fix:** Make `_strip_none` recursive for dicts and lists.

#### Issue A11-4 — LogQueryEngine.query(): raw SQL with no sanitization
- **File:** `src/sibyl/monitoring/log_query.py:219-233`
- **Severity:** High
- **Category:** Security
- **Confidence:** 88
- **Description:** DuckDB supports `read_csv_auto`, `COPY TO`, file system functions. No allowlist on raw `query()`.
- **Fix:** Add blocked pattern regex or restrict to operator-only use.

#### Issue A11-5 — Retrainer: remote training PID never recorded → stale lock never cleared
- **File:** `src/sibyl/supervisor/retrainer.py:104-112`
- **Severity:** Medium
- **Category:** Bug
- **Confidence:** 82
- **Description:** SSH PID not stored. `_is_process_running(None)` → always False. Hung remote training blocks refit queue permanently.
- **Fix:** Detect stale remote locks by `started_at` age.

#### Issue A11-6 — Watcher: multi-paper-state domain aggregation mixes absolute equity with PnL delta
- **File:** `src/sibyl/supervisor/watcher.py:83-90`
- **Severity:** Medium
- **Category:** Logic Error
- **Confidence:** 84
- **Description:** First file sets `equity_cents = equity` (absolute), subsequent files add `equity - initial` (delta). Drawdown calculation wrong for multi-state domains.
- **Fix:** Accumulate both equity and initial separately.

#### Issue A11-7 — Analyst: str.format() on user-derived state_summary (template injection)
- **File:** `src/sibyl/supervisor/analyst.py:176-179`
- **Severity:** Medium
- **Category:** Security
- **Confidence:** 80
- **Description:** `_ANALYST_PROMPT.format(state_summary=...)` where state_summary comes from paper state JSON. Malicious `{` chars could inject format escapes.
- **Fix:** Use f-string concatenation instead of `.format()`.

#### Issue A11-8 — Retrainer: concurrent retrains can produce duplicate model version IDs
- **File:** `src/sibyl/supervisor/retrainer.py:524-542`
- **Severity:** Medium
- **Category:** Race Condition
- **Confidence:** 80
- **Description:** `next_version = prod.version + 1` without checking if version already exists. No file lock on registry.
- **Fix:** Loop to find next unused version or add file lock.

#### Issue A11-9 — LogQueryEngine.latency_stats: WHERE references `s.timestamp` but column is `s.signal_time`
- **File:** `src/sibyl/monitoring/log_query.py:179-180`
- **Severity:** Medium
- **Category:** Bug
- **Confidence:** 83
- **Description:** CTE projects `timestamp AS signal_time`. WHERE clause uses `s.timestamp` → DuckDB BinderError.
- **Fix:** `WHERE s.signal_time >= ...`.

#### Issue A11-10 — Ops dashboard: Sharpe ratio not annualized (per-minute values)
- **File:** `src/sibyl/monitoring/ops_dashboard.py:954-955`
- **Severity:** Low
- **Category:** Logic Error
- **Confidence:** 80
- **Description:** `mean_r / std_r` with 1-minute equity snapshots. Shows near-zero Sharpe for all strategies.
- **Fix:** Annualize or label as raw per-period Sharpe.
---

## Verification Pass Findings (commit 02e70c0)

*12 parallel agents re-audited the full codebase after all Critical fixes. Zero regressions found. 17 new findings below.*

#### V1-1 — live_trader: reconciliation silently fails (max_fix_quantity kwarg TypeError)
- **File:** `src/sibyl/execution/live_trader.py:860-863`
- **Severity:** High
- **Confidence:** 95
- **Description:** `_reconciler.run(max_fix_quantity=...)` but `run()` has no such parameter. TypeError caught by broad except → reconciliation never runs.
- **Fix:** Remove unsupported kwarg.

#### V2-1 — race() propagates exception from first-to-fail coroutine
- **File:** `src/sibyl/execution/structured_concurrency.py:332-334`
- **Severity:** High
- **Confidence:** 88
- **Description:** `winner.result()` re-raises if winner failed. Fast-failing coro beats slow-succeeding one → exception instead of success.
- **Fix:** Check `winner.exception()` before `.result()`, or skip failed winners.

#### V2-2 — PropagatorModel.calibrate fill_map drops duplicate fills per (contract, side)
- **File:** `src/sibyl/execution/propagator_model.py:153-162`
- **Severity:** High
- **Confidence:** 85
- **Description:** Dict keyed on `(contract_id, side)` overwrites earlier fills. OLS calibration of eta/delta/gamma uses wrong fill quantities.
- **Fix:** Use parallel lists or unique key (include timestamp/index).

#### V4-1 — IBKR get_fills doesn't use _sibyl_to_ibkr mapping for order_id filter
- **File:** `src/sibyl/exchanges/ibkr/client.py:478`
- **Severity:** High
- **Confidence:** 88
- **Description:** `str(execution.execution.orderId)` compared directly against Sibyl UUID. Never matches → empty fills list.
- **Fix:** Translate via `_sibyl_to_ibkr.get(order_id, order_id)` like cancel/get_order do.

#### V7-1 — directional.py _prediction_cache never evicts stale entries
- **File:** `src/sibyl/trading/directional.py:1292-1297`
- **Severity:** High
- **Confidence:** 92
- **Description:** TTL check skips stale entries on read but doesn't delete them. Dict grows monotonically. Same pattern in hybrid.py.
- **Fix:** `del self._prediction_cache[cache_key]` when expired.

#### V7-2 — market_maker per-contract stats keys grow unboundedly
- **File:** `src/sibyl/trading/market_maker.py:311-317`
- **Severity:** Medium
- **Confidence:** 87
- **Description:** `_bid_fills_{contract_id}` keys in `_stats` never removed. Thousands of contracts → memory leak.
- **Fix:** Use separate `_per_contract_fills` dict with cleanup on contract clear.

#### V7-3 — ExpiryGammaScaler instantiated on every hot-path call
- **File:** `src/sibyl/trading/directional.py:752-762`
- **Severity:** Medium
- **Confidence:** 85
- **Description:** Fresh `ExpiryGammaScaler(ExpiryScalerConfig(...))` created every `on_market_data()`. Config is constant.
- **Fix:** Instantiate once in `__init__`.

#### V7-4 — _cusum_detectors dict grows unboundedly
- **File:** `src/sibyl/trading/directional.py:350, 596-606`
- **Severity:** Medium
- **Confidence:** 85
- **Description:** New `CUSUMDetector` per contract, never removed. High-churn markets grow indefinitely.
- **Fix:** Cap at 1K with LRU eviction.

#### V5-1 — causal_selector: dead `if found_independent: break`
- **File:** `src/sibyl/learning/causal_selector.py:434-435`
- **Severity:** Medium
- **Confidence:** 90
- **Description:** Inner `break` already exits loop; outer `if found_independent: break` is unreachable. Dead code.
- **Fix:** Remove dead statement.

#### V5-2 — horizon_optimizer: best horizon trained twice
- **File:** `src/sibyl/learning/horizon_optimizer.py:140`
- **Severity:** Medium
- **Confidence:** 88
- **Description:** First pass discards model, then re-trains best horizon. Wasted compute.
- **Fix:** Keep model reference from first pass.

#### V5-3 — attention_selection: .numpy() without .cpu()
- **File:** `src/sibyl/learning/attention_selection.py:201`
- **Severity:** Medium
- **Confidence:** 85
- **Description:** Works on CPU today but breaks if network moves to GPU. All other DL modules use `.cpu().numpy()`.
- **Fix:** `m.cpu().numpy()`.

#### V6-1 — device.py cache ignores memory_required_mb after first call
- **File:** `src/sibyl/learning/device.py:78-82`
- **Severity:** Medium
- **Confidence:** 90
- **Description:** Singleton caches first result; subsequent calls with different memory budgets silently ignored.
- **Fix:** Skip cache when `memory_required_mb > 0`.

#### V6-2 — TS2Vec loss divisor counts skipped scales
- **File:** `src/sibyl/learning/temporal_contrastive.py:173-209`
- **Severity:** Medium
- **Confidence:** 85
- **Description:** When `temporal_unit > 0`, skipped scales still increment `n_scales` divisor. Gradient signal halved.
- **Fix:** Use separate `loss_scales` counter for accumulated scales only.

#### V10-1 — test_play_features: mocks wrong DB method (vacuous assertions)
- **File:** `tests/unit/domains/nfl/features/test_play_features.py:317-335`
- **Severity:** Medium
- **Confidence:** 88
- **Description:** Tests mock `fetch_dataframe` but implementation uses `fetch_all`/`fetch_one`. Test passes vacuously from defaults.
- **Fix:** Mock `fetch_all` and `fetch_one` instead.

#### V11-1 — unix_runner: thread leak on timeout
- **File:** `src/sibyl/supervisor/unix_runner.py:437-448`
- **Severity:** Medium
- **Confidence:** 88
- **Description:** `_with_timeout` doesn't cancel/shutdown executor on timeout. Worker thread stays alive.
- **Fix:** `executor.shutdown(wait=False, cancel_futures=True)`.

#### V11-2 — log_query.query(): single-occurrence "logs" replace
- **File:** `src/sibyl/monitoring/log_query.py:231`
- **Severity:** Medium
- **Confidence:** 87
- **Description:** `.replace("logs", ..., 1)` only replaces first occurrence. Self-join queries break.
- **Fix:** Replace all occurrences or document single-use constraint.

#### V12-1 — arb_executor: orphaned deferreds on timeout create phantom fills
- **File:** `ocaml/lib/trading/arb_executor.ml:105-121`
- **Severity:** Medium
- **Confidence:** 87
- **Description:** On timeout, both placement deferreds stay alive. Late fills create untracked positions. Cancels are sequential.
- **Fix:** Issue concurrent cancels, then await original deferreds.

---

### A12: OCaml + R + Stan + Deploy (COMPLETE)

#### Issue A12-1 — post-receive: `|| true` swallows pytest exit code (REGRESSION from bfeffc5 fix)
- **File:** `deploy/post-receive:70-71`
- **Severity:** Critical
- **Category:** Bug
- **Confidence:** 100
- **Description:** The fix in bfeffc5 added `|| true` which makes `$?` always 0. `SMOKE_EXIT` is always 0. Deployment never blocked by test failures.
- **Fix:** Use `set +e` / `set -e` instead of `|| true`.

#### Issue A12-2 — Deribit get_balance uses `currency="any"` (invalid for get_account_summary)
- **File:** `ocaml/lib/exchange/deribit_client.ml:291-292`
- **Severity:** Critical
- **Category:** Bug
- **Confidence:** 100
- **Description:** The blanket `currency="any"` fix for get_positions was also applied to get_balance, but `private/get_account_summary` only accepts specific currencies ("BTC","ETH","USDC"). Every get_balance call will fail.
- **Fix:** Use `"BTC"` for get_account_summary; keep `"any"` only for get_positions.

#### Issue A12-3 — SABR discriminant: sqrt of negative → silent NaN
- **File:** `ocaml/lib/pricing/sabr.ml`
- **Severity:** Critical
- **Category:** Numerical
- **Confidence:** 95
- **Description:** `1 - 2*rho*z + z²` can be negative for |rho| near 1 and large z. `Float.sqrt` returns NaN, propagates through entire SABR formula silently.
- **Fix:** Guard discriminant; fall back to ATM approximation when negative.

#### Issue A12-4 — Backtest total_equity_cents: double-subtracts cost basis
- **File:** `ocaml/lib/exchange/backtest.ml:158-161`
- **Severity:** Critical
- **Category:** Logic Error
- **Confidence:** 95
- **Description:** `equity = available + unrealized` but `available` already deducted cost basis. Equity appears too low with open positions → artificially early kill switch trips.
- **Fix:** Track realized PnL separately; compute `equity = initial + realized + unrealized`.

#### Issue A12-5 — Kalshi avg_price integer division truncation
- **File:** `ocaml/lib/exchange/kalshi_client.ml:162`
- **Severity:** Critical
- **Category:** Numerical
- **Confidence:** 95
- **Description:** `exposure / Int.abs position` truncates. Up to 0.5¢ error per position, accumulates across portfolio.
- **Fix:** Use `Float.iround_nearest_exn` with float division.

#### Issue A12-6 — Exotic MC: Heston antithetic paths are independent (not antithetic)
- **File:** `ocaml/lib/pricing/exotic.ml`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 90
- **Description:** "Antithetic" Heston path is a fresh independent sample instead of negated Brownian increments. Zero variance reduction.
- **Fix:** Expose driving variates from path generator; negate for antithetic.

#### Issue A12-7 — NFL prod config: references deprecated game_outcome_v2
- **File:** `deploy/config.prod.toml:50`
- **Severity:** High
- **Category:** Config Error
- **Confidence:** 92
- **Description:** Production config references v2 but v3 (418 features, 61.8% acc) is current.
- **Fix:** Update to `game_outcome_v3`.

#### Issue A12-8 — Economics R trainer: GDP QoQ frequency assumption
- **File:** `src/sibyl/domains/economics/bayesian/train_economics_v3.R:339`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 88
- **Description:** `lookback=1` in `change_value()` steps by index, not calendar quarter. If GDPC1 parquet has non-quarterly rows, annualization (×4) produces wrong result.
- **Fix:** Verify parquet is quarterly; or use date-based differencing.

#### Issue A12-9 — NFL turnover query missing game_type='REG' filter
- **File:** `src/sibyl/domains/nfl/features/play_features.py:793-810`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 88
- **Description:** Turnover history includes playoff games. Different risk profiles distort rolling window.
- **Fix:** Add `AND g.game_type = 'REG'`.

#### Issue A12-10 — CVaR gate uses static equity_cents config (diverges from live portfolio)
- **File:** `ocaml/lib/risk/cvar_gate.ml:196-197`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 85
- **Description:** CVaR threshold scales by fixed `config.equity_cents`, not live equity. Under-blocks when account grows.
- **Fix:** Pass current equity to `check` instead of using static config.

#### Issue A12-11 — DeviceManager singleton silently ignores config after first init
- **File:** `src/sibyl/learning/device.py:48-55`
- **Severity:** High
- **Category:** Logic Error
- **Confidence:** 82
- **Description:** Second call to `get(config=X)` silently ignores X. First importer wins for entire session.
- **Fix:** Raise ValueError if non-None config passed to initialized singleton.

#### Issue A12-12 — EventImpactTracker._find_event: O(N²) linear scan
- **File:** `src/sibyl/domains/shared/event_impact.py:145-149`
- **Severity:** High
- **Category:** Performance
- **Confidence:** 80
- **Description:** `update_pending_impacts` × `_find_event` does up to 1M comparisons per tick at max_events=1000.
- **Fix:** Add `event_id → EventRecord` dict alongside deque.

---

## Cross-Module Seam Inspection (Round 3)

**Date:** 2026-03-15
**Baseline Commit:** `99f3cc0`
**Scope:** Cross-module boundaries across Python (619), OCaml (89), R (39), Stan (5), TOML (34), systemd (27), shell (9)
**Method:** 14 parallel `feature-dev:code-explorer` agents in 2 batches, each covering a non-overlapping cross-module seam
**Prior audits:** Rounds 1-2 focused on per-file correctness; Round 3 focuses on contract mismatches between components

### Summary

| Severity | Count |
|----------|-------|
| Critical | 39 |
| High | 64 |
| Medium | 74 |
| Low | 69 |
| **Total** | **246** |

After deduplication (diagnostics key mismatch found by 3 agents, sigma_constant save found by 2): **~230 unique findings**.

### Top Priority Fix Clusters

1. **Cross-domain signals permanently dead** (S13-1/2/3/4): `get_plugin()` routes by contract ID not domain name; `_registry` never injected; `create_settlement_subscribers()` uses empty registry
2. **OCaml exchange auth broken** (S2-1/2/3/4/5): Kalshi path prefix missing, Polymarket orderType key wrong, Alpaca cancel endpoint mismatch, Polymarket auth signs query params differently
3. **Bayesian un-standardization bug** (S3-1): R exports z-scale coefficients, Python applies to raw features; `scaling` dict exported but never consumed
4. **Regime state encoding inversion** (S14-1): HMM 0=bull vs conformal/trainer 0=bear → wrong intervals at inference
5. **Exit signals blocked by risk checks** (S10-1): No `is_exit` bypass, stop-losses treated as new entries
6. **Config loader ignores 5 sections** (S6-1): allocation/serving/consensus_filter/supervisor/architect never built from TOML
7. **OCaml engine crash on strategy exception** (S11-15): No try/with around `strategy.on_tick`
8. **Production deploy env var mismatch** (S7-1): `KALSHI_PRIVATE_KEY_PATH` never read by auth code

### Findings by Agent

#### S1: Python↔OCaml IPC Schema Parity (0 Critical, 4 High, 4 Medium, 4 Low)

- **S1-H1** Timestamp `Z` suffix may not parse in OCaml `of_string_with_utc_offset`; fallback appends `+00:00` to `Z`-terminated string producing malformed double-offset
- **S1-H2** `ops_dashboard` monitors `vol_arb_summary.json` but actual file is `vol_arb_status.json`
- **S1-H3** `hedge_weights_ipc` has no Python writer; OCaml's `check_files` always reports absent
- **S1-H4** `metrics_ipc` (OCaml writes) has no Python reader or message type

#### S2: Python↔OCaml Exchange Client Parity (5 Critical, 7 High, 6 Medium, 5 Low)

- **S2-C1** Kalshi auth: Python signs `/trade-api/v2{path}`, OCaml signs just `{path}` → all OCaml Kalshi requests get 401
- **S2-C2** Kalshi demo default inverted: Python=production, OCaml=demo
- **S2-C3** Polymarket `orderType` vs `type` — OCaml sends wrong JSON key → orders rejected
- **S2-C4** Polymarket auth: Python excludes query params from signature, OCaml includes → auth mismatch
- **S2-C5** Alpaca cancel: Python uses `DELETE /v2/orders:by_client_order_id`, OCaml uses `DELETE /v2/orders/{id}`
- **S2-H1** Kalshi NO position: negative quantity stored raw, corrupts risk calculations
- **S2-H2** Kalshi filled qty: Python reads `fill_count`, OCaml computes from `remaining_count`
- **S2-H3** No `client_order_id` in OCaml Kalshi orders — cross-system reconciliation impossible
- **S2-H4** Polymarket base64 padding: Python includes `=`, OCaml strips it
- **S2-H5** Alpaca `filled_qty`: OCaml does `Int.of_string` on fractional share strings → crash
- **S2-H6** Alpaca `"accepted"` → OPEN in Python, Pending in OCaml
- **S2-H7** Polymarket positions: Python reads `asset_id`, OCaml reads `asset`

#### S3: Python↔R Bayesian Artifact Contract (3 Critical, 3 High, 6 Medium, 5 Low)

- **S3-C1** NFL/Crypto standardized-scale coefficients multiplied against raw-scale features; `scaling` dict never consumed by Python
- **S3-C2** Economics feature list mismatch: v1=32, v3=15, no version guard
- **S3-C3** Economics v1/v3 Stan parameter name mismatch (`alpha` vs `alpha_mu`) on wrong pairing
- **S3-H1** Diagnostics keys: R writes `rhat_max`/`ess_bulk_min`, Python reads `max_rhat`/`min_ess_ratio` → convergence warnings never fire
- **S3-H2** `save()` omits `sigma_constant=True` → wrong load path on re-save/reload
- **S3-H3** NHL coefficient naming ambiguity (no `_z` suffix)

#### S4: Python↔Stan Data Contract (0 Critical, 5 High, 8 Medium, 4 Low)

- **S4-H1** Diagnostics key mismatch (duplicate of S3-H1)
- **S4-H2** MLB `n_divergences` vs `n_divergent` inconsistency
- **S4-H3** CPI regime drift under on_observation (latent architectural risk)
- **S4-H4** `save()` omits `sigma_constant` (duplicate of S3-H2)
- **S4-H5** V2/V3 comment says "32 features" but list has 15; computed features discarded

#### S5: Python↔PostgreSQL Schema Consistency (3 Critical, 5 High, 5 Medium, 10 Low)

- **S5-C1** `participation` ingestion always fails — `safe_ingest` issues `DELETE WHERE season=X` but table has no `season` column
- **S5-C2** `games.home_turnovers`/`away_turnovers` never written by R; turnover luck features always return defaults
- **S5-C3** `EXTRACT(DOW FROM kickoff)` without timezone → TNF/MNF misclassified
- **S5-H1** UNION includes NULL::boolean aggregate rows → offensive success rate diluted ~50%
- **S5-H2** `espn_qbr.season_type` not normalized; Python `= 'Regular'` may never match
- **S5-H3** `games.updated_at` is TIMESTAMP without timezone (inconsistent)
- **S5-H4** `coaching_staff.offensive_coordinator`/`defensive_coordinator` never populated; OC/DC continuity features always 0
- **S5-H5** `NHLDatabase._get_pool()` lacks thread-safety lock

#### S6: TOML Config↔Code Default Consistency (5 Critical, 9 High, 8 Medium, 8 Low)

- **S6-C1** Loader silently ignores 5 config sections: allocation, serving, consensus_filter, supervisor, architect
- **S6-C2** Production TOML has dead risk keys: `max_position_size_cents`, `max_open_positions`, `log_signals` — not in schema
- **S6-C3** Production TOML `log_signals` not in MonitoringConfig
- **S6-C4** `auto_discover_contracts` (TOML) vs `auto_generate_contracts` (code) — key name mismatch
- **S6-C5** `use_lascal_recalibration` (TOML) vs `use_lascal` (code) — key name mismatch
- **S6-H1** `AllocationConfig` has 3 unknown TOML keys (`domains`, `checkpoint_dir`, `output_path`)
- **S6-H2** `paper_harvester.toml` has `min_edge_mode`/`cost_buffer_cents` not in schema
- **S6-H3** Multi-venue TOML `[exchanges.*]` sections have no schema counterpart
- **S6-H4** `SIBYL_LOG_FORMAT` env var can write string into `bool|None` field
- **S6-H5** OCaml VPIN `bucket_volume=100` vs Python `vpin_bucket_volume=50`
- **S6-H6** OCaml `cvar.window_days=60` has no Python equivalent (Python uses `ewma_halflife_days=30`)
- **S6-H7** `_load_supervisor_config` uses `hasattr` instead of `dataclasses.fields()`
- **S6-H8** `[exchange.kalshi]` (singular/prod) vs `[exchanges.kalshi]` (plural/dev)
- **S6-H9** `paper_equities.toml` `[claude_overseer]` has no schema counterpart

#### S7: Deploy Infrastructure Integrity (4 Critical, 9 High, 10 Medium, 8 Low)

- **S7-C1** `KALSHI_PRIVATE_KEY_PATH` env var never read by auth code (reads `KALSHI_PRIVATE_KEY`)
- **S7-C2** `sibyl-architect.service` uses `Type=exec` but sends `READY=1` → watchdog dead
- **S7-C3** `sibyl-paper-weather.service` references non-existent `models/weather_v1`
- **S7-C4** Bootstrap missing `/opt/sibyl/shared/state/` dir → trader crashes on first checkpoint
- **S7-H1** `sibyl-trader.service` depends on `postgresql.service` but DB runs in Docker
- **S7-H2** `sibyl-model-server.service` sets `SIBYL_DEVICE=cuda` on AMD/ROCm
- **S7-H3** `sibyl-model-server.service` missing EnvironmentFile and sandboxing
- **S7-H4** 7 config files referenced by services never deployed to `/etc/sibyl/`
- **S7-H5** DX services `ExecStartPre mkdir` fails under `ProtectSystem=strict` ReadOnlyPaths
- **S7-H6** `post-receive` only restarts `sibyl-trader.service` — 7+ other services stale after deploy
- **S7-H7** `sudoers-sibyl` only grants restart on `sibyl-trader.service`
- **S7-H8** R scripts under `PrivateTmp=yes` may fail on R package cache writes
- **S7-H9** Supervisor services `ReadWritePaths=/home/dro` — overly broad

#### S8: R Script Full Inspection (5 Critical, 14 High, 17 Medium, 19 Low)

- **S8-C1** SQL injection in `train_mlb.R` via `--seasons` CLI arg into `sprintf("WHERE season IN (%s)")`
- **S8-C2** Table name injection in `ingest_bulk.R` `safe_ingest()` via `--tables` arg
- **S8-C3** Table name injection in `ingest_tracking.R` via `stat_type`
- **S8-C4** DB connection leak in `train_nfl.R` — no `on.exit(dbDisconnect(con))`
- **S8-C5** Broken export script path detection in `train_weather.R`
- **S8-H1** `ingest_all_mlb.R` suppresses all stderr/stdout from sub-scripts
- **S8-H2** CPI/FOMC dates hardcoded only through mid-2027
- **S8-H3** `train_mlb.R` default seasons 2022:2025 excludes current year (2026)
- **S8-H4** `train_weather.R` bare `loo()` call without `tryCatch()`
- **S8-H5** MLB Stats API: 45 calls with zero rate limiting
- **S8-H6** `chadwick_player_lu()` hard dependency on GitHub download
- **S8-H7** GDP model fits 8 params on 24 obs (severely underpowered)
- **S8-H8** MLB/NHL O(n²) rolling feature loops
- **S8-H9** Equities SPY fallback uses forward VIX (data leakage)

#### S9: Training→Inference Pipeline (agent still pending results — see next section)

#### S10: Strategy→Execution Signal Flow (2 Critical, 4 High, 6 Medium, 3 Low)

- **S10-C1** Exit signals blocked by position-size risk checks — no `is_exit` bypass
- **S10-C2** Shallow `copy.copy(signal)` shares mutable `metadata` dict
- **S10-H1** NO-side exit `model_prob` uses YES probability; slippage wrong direction for NO buys
- **S10-H2** Sequential position limit sub-layers cascade-reduce to zero
- **S10-H3** Kelly sizing units: `bankroll_cents/cost_per_contract` correct by accident, breaks if "normalized"
- **S10-H4** Arb two-leg signals checked independently — one blocked → unhedged exposure

#### S11: OCaml Trading Pipeline Internal (2 Critical, 6 High, 11 Medium, 6 Low)

- **S11-C1** `strategy.on_tick` exceptions unhandled → crash engine
- **S11-C2** Edge harvester Kelly fraction unit mismatch between Python/OCaml bankroll definitions
- **S11-H1** MarginGate runs before KillSwitch check
- **S11-H2** Edge harvester sell price is `100 - yes_bid_cents` (NO ask, not bid)
- **S11-H3** `flatten_positions` uses stale `avg_price_cents` as limit price
- **S11-H4** `List.find_exn` on position list → potential crash
- **S11-H5** Margin estimate 15% of notional — should be 100% for binary contracts
- **S11-H6** CVaR gate: `update()` never called → permanently in cold-start bypass

#### S12: Monitoring/Supervisor Wiring (0 Critical, 3 High, 13 Medium, 6 Low)

- **S12-H1** `SignalCorrelationMonitor` never subscribed to settlement bus
- **S12-H2** `_replay_settlements` replays entire history every cycle — inflates counts
- **S12-H3** Dashboard paper state registry missing crypto/NFL/equities filenames

#### S13: Cross-Domain Signal Contracts (4 Critical, 8 High, 7 Medium, 5 Low)

- **S13-C1** `DomainRegistry.get_plugin()` routes by contract ID not domain name → always returns None for domain names
- **S13-C2** `_registry` never injected into `EconomicsDomainPlugin` or `EquitiesDomainPlugin`
- **S13-C3** Crypto econ features (`econ_hawkish_prob`, `econ_cpi_surprise_z`, `econ_fed_sentiment`) always NaN at inference
- **S13-C4** `create_settlement_subscribers()` creates empty `DomainRegistry()` → Bayesian updating broken
- **S13-H1** FOMC calendar missing April 2026 meeting entirely
- **S13-H2** FOMC December 2026 date wrong (Dec 16 vs actual Dec 9)
- **S13-H3** `CrossDomainSignalProvider.get_equity_signals()` creates fresh `MacroDataProvider` per call (no TTL reuse)
- **S13-H4** `sector_extractor.py` reads flat `hawkish_prob` but provider nests under `regime`
- **S13-H5** `sector_extractor.py` expects `fedwatch_cut_prob`/`fed_hawkish_score` — never provided
- **S13-H6** `MacroDataProvider` relative paths fail if cwd != repo root
- **S13-H7** `get_equity_signals()` returns empty when no registry even for parquet-only signals
- **S13-H8** Crypto vol bridge NaN passthrough vs empty dict semantics

#### S14: Learning Pipeline Contracts (1 Critical, 3 High, 7 Medium, 9 Low)

- **S14-C1** Regime state encoding inversion: HMM 0=bull (descending sort) vs conformal/trainer 0=bear (ascending) → wrong alpha tier at inference
- **S14-H1** DirichletStacker responsibility sum >1.0 with `min_responsibility` floor + many experts
- **S14-H2** `NeuralStacker` documents `dropout=0.2` but implements `dropout=0.0`
- **S14-H3** `HMMRegimeDetector` and `NeuralRegimeDetector` use different output dict keys, breaking substitution

#### S9: Training→Inference Pipeline (3 Critical, 5 High, 6 Medium, 6 Low)

- **S9-C1** Equities: `XGBClassifier` loaded unconditionally when `XGBRegressor` was trained in `cross_sectional` mode → `AttributeError` at inference
- **S9-C2** Weather: `self._beta_cal.calibrate(prob)` — method doesn't exist, should be `.transform()`, silently swallowed
- **S9-C3** Weather: Venn-ABERS upper bound replaces point prediction → systematic upward bias
- **S9-H1** NFL: `win_prob_seed_42.json` is duplicate of primary model — ensemble has 4 unique models, not 5
- **S9-H2** Crypto: 4 dollar-bar features always NaN at inference (`dollar_bar_data=None` default)
- **S9-H3** MLB: 7 weather features always NaN at inference — `weather_df` never forwarded from context
- **S9-H4** MLB/NHL: `multi_target_model.json` saved but never loaded at inference
- **S9-H5** NHL: Look-ahead bias in goalie/skater training features (cumulative stats, no date filtering)
