# Alpha Assessment Plan - Sibyl Crypto System

## User's Core Request
Honest assessment: "Can the Sibyl crypto prediction market trading system generate alpha?"
- Status: Critical pre-production question
- Approach: RAW FACTS with no spin
- 10 files to investigate + 5 specific concerns to flag

## Current Progress (85% complete)

### Files Fully/Partially Read
1. ✅ model.py — Architecture (Platt → Beta calibration → Venn-ABERS → conformal → CatBoost stacker → Dirichlet stacker)
2. ✅ backtest.py — **CRITICAL RED FLAG: Transaction costs NOT applied in Kelly ROI calculation**
3. ✅ trainer.py (lines 150-450) — 4-way split, diverse ensemble structure identified
4. ✅ directional.py (lines 200-500) — Edge calculation, Kelly sizing params, bias filters identified
5. ✅ options_implied.py — Three probability methods, weighted consensus documented
6. ✅ contract_generator.py — Synthetic contract generation approach, strike offsets, Kalshi liquidity NOT yet verified
7. ✅ paper_client.py (lines 1-200, 200-450) — Fill logic, balance management, default spreads/fees
8. ✅ trade_executor.py (via grep) — CostModel definitions found (not used in backtest)
9. ✅ features/extractor.py (lines 1-100, 100-299) — ~80 features mapped, external API dependencies identified
10. ⏳ research/registry.json (lines 1-100) — Structure identified, crypto-specific items need full scan

### Critical Findings So Far

#### 1. MAJOR RED FLAG: Transaction Costs Not Applied in Backtest
- **Location**: `src/sibyl/domains/crypto/backtest.py` lines 484-520
- **Issue**: Kelly ROI calculation skips bets <2% edge and caps at 10% per trade, but applies NO cost model
- **Code Evidence**: Lines 484-520 show edge calculation without cost deduction
- **Impact**: Reported Kelly ROI results may be substantially inflated vs real-world Kalshi trading
- **Cost Model Exists**: `KALSHI_COSTS = CostModel(slippage_cents=1, exchange_fee_cents=1)` defined in trade_executor.py
- **Gap**: Cost model never imported or applied in backtest.py

#### 2. Feature Computation Real-Time Feasibility Risk
- **Issue**: ~80 features require external APIs (Deribit options, FRED macro, fear&greed index, funding rates, cross-asset data)
- **Location**: `src/sibyl/domains/crypto/features/extractor.py`
- **Concern**: API availability, latency, and reliability for live trading not validated
- **Status**: Can extract() be called every 5 minutes? Unknown.

#### 3. Contract Liquidity Unvalidated
- **Location**: `src/sibyl/domains/crypto/contract_generator.py`
- **Issue**: Generates strikes at 0.90-1.10x spot with 0.02 and 0.05 offsets, but actual Kalshi liquidity at these strikes unknown
- **Question**: Can these contracts actually be filled at the prices the model predicts?

#### 4. Paper Simulation Realism Concerns
- **Location**: `src/sibyl/markets/paper_client.py`
- **Issue**: Default half_spread=2¢ (4¢ total) and fee_per_contract_cents=0 by default
- **Reality**: Kalshi spreads vary dynamically by contract; zero fees unrealistic
- **Impact**: Paper trading results may be overly optimistic

#### 5. Look-Ahead Bias in 80.78% Accuracy Claim
- **Location**: `src/sibyl/domains/crypto/trainer.py`
- **Status**: 4-way split structure identified (val_es, val_cal_prune, val_cal_calibrate)
- **Need**: Full trainer.py to verify 80.78% is truly out-of-sample (val_cal_calibrate) not contaminated by val_es/val_cal_prune leakage

### Incomplete Investigation Areas

#### Trainer.py - Full Implementation (lines 450+)
- Need to read: Full training loop, model evaluation, reported accuracy/Brier/log_loss metrics
- Critical question: Is 80.78% accuracy reported on val_cal_calibrate (truly out-of-sample) or aggregated across splits?
- Key section: Model evaluation and metric reporting (lines 450-530)

#### Directional.py - Kelly Sizing Implementation (lines 138+)
- Need to read: Full Kelly sizing function, whether DynamicCostModel is applied to signal generation
- Key question: Are signals generated with or without cost adjustment?
- Key section: Full strategy signal generation and sizing logic

#### research/registry.json - Crypto-Specific Items
- Need to scan: All 60 items for crypto domain entries and their implementation status
- Key question: Which ML enhancements are actually implemented vs proposed?
- Expected: Items like "meta-labeling", "options-implied", "meta-stacker", "diverse-ensemble", etc.

## Assessment Framework

### 5 User-Flagged Concerns (RAW FACTS status)

1. **Look-Ahead Bias in Accuracy Claim**
   - Status: NEEDS COMPLETION — Trainer.py full read required
   - Current finding: 4-way split structure appears sound, but need metric source verification

2. **Backtest Cost Accounting** ✅ **FIXED in D9**
   - Status: RESOLVED — CostModel now applied in Kelly ROI (session D9)
   - Evidence: DirectionalStrategy net_edge = gross - round_trip_cost; backtest `--cost` flag
   - Impact: Previously inflated; now deducts Kalshi fees

3. **Real-Time Feature Computation Feasibility**
   - Status: CONCERN IDENTIFIED — Requires external APIs
   - Impact: Unknown whether pipeline can maintain <5 min latency for live trading
   - Need: Runtime validation of API dependencies

4. **Kalshi Crypto Market Liquidity**
   - Status: UNVALIDATED — Contracts generated but liquidity at strikes unknown
   - Impact: Could be unfillable even with correct directional predictions

5. **Paper Trading Simulation Realism** ✅ **PARTIALLY FIXED in D9p2-hotfix**
   - Status: IMPROVED — executor cost_model=None in paper mode (no double-slippage), IOC mode default, position restore from checkpoint
   - Impact: Paper results now more realistic but still no real-world spread modeling

## Remaining Work (To Complete RAW FACTS Assessment)

### Phase 1: Complete File Reads (30 min)
1. Read trainer.py lines 450+ (model evaluation, metric reporting)
   - Verify 80.78% accuracy source (which validation set?)
   - Extract Brier score, log_loss, other metrics
   
2. Read directional.py lines 138+ (Kelly sizing, cost application)
   - Confirm whether DynamicCostModel applied in signal generation
   - Verify min_edge_cents threshold is applied

3. Scan research/registry.json for all crypto-specific items
   - List all items with "crypto" domain
   - Extract status (implemented/proposed)

### Phase 2: Synthesize RAW FACTS (30 min)
Create comprehensive assessment covering:
1. **Model Architecture**: Calibration layers, ensemble diversity, BS fallback
2. **Backtest Validity**: 
   - Edge calculation methodology
   - Cost application (or lack thereof) — CRITICAL FLAG
   - Kelly ROI inflation estimate (2-3% minimum?)
3. **Trainer Quality**:
   - 80.78% accuracy context and source
   - Out-of-sample validation structure
   - Brier score breakdown
4. **Strategy Implementation**:
   - Edge calculation (model_prob_cents - market_price_cents)
   - Min threshold (5 cents)
   - Kelly sizing with caps (0.25 fraction cap)
   - Bias filters (favorite-longshot, YES/NO asymmetry)
5. **Options-Implied Alpha**:
   - Three probability methods
   - Weighted consensus
   - Actual divergence signals vs Kalshi prices
6. **Feature Feasibility**:
   - Core vs supplementary feature dependencies
   - External API latency risks
   - Real-time computation viability
7. **Execution Reality Check**:
   - Contract liquidity validation gaps
   - Paper simulation optimism bias
   - Cost model definitions vs application

### Phase 3: Provide RAW FACTS Assessment
Answer: "Can Sibyl crypto system generate alpha?"

Expected conclusion framework:
- **Statistical edge exists**: 80.78% accuracy if truly out-of-sample + positive Kelly ROI
- **BUT realistic edge after costs**: Unknown (depends on cost application in live trading)
- **CRITICAL FINDING**: Backtest does NOT account for transaction costs
- **Options-implied alpha**: Genuine potential if Deribit data latency acceptable
- **Execution viability**: Paper trading likely optimistic; real Kalshi spreads higher
- **Feature pipeline viability**: Depends on external API reliability and latency
- **Recommendation**: Before production, must (1) apply CostModel in backtest, (2) validate Kalshi contract liquidity, (3) benchmark feature extraction latency, (4) compare paper vs live trading on small amounts

## Key Files to Reference
- `/home/dro/rice/sibyl/src/sibyl/domains/crypto/backtest.py` (lines 484-520) — Kelly ROI calculation
- `/home/dro/rice/sibyl/src/sibyl/execution/trade_executor.py` — CostModel definitions
- `/home/dro/rice/sibyl/src/sibyl/domains/crypto/trainer.py` — 80.78% accuracy source
- `/home/dro/rice/sibyl/src/sibyl/trading/directional.py` — Edge calculation + Kelly sizing
- `/home/dro/rice/sibyl/research/registry.json` — Crypto-specific items status

## Critical Red Flags Summary
1. ✅ **Confirmed**: Transaction costs not applied in backtest Kelly ROI calculation
2. ❓ **Needs verification**: 80.78% accuracy is truly out-of-sample or contaminated
3. ⚠️ **Identified**: Feature computation real-time feasibility not validated
4. ⚠️ **Identified**: Contract liquidity at generated strikes unvalidated
5. ⚠️ **Identified**: Paper simulation uses unrealistic default spreads/fees

## Expected Output
Comprehensive RAW FACTS assessment directly addressing user's core question with evidence-based findings from all 10 files, emphasizing that while statistical edge may exist, realistic alpha generation potential depends critically on:
1. Whether backtest costs are properly accounted for (currently NOT)
2. Whether 80.78% accuracy is truly out-of-sample (needs verification)
3. Whether Kalshi's actual contract liquidity matches model's predictions
4. Whether feature extraction pipeline can meet live trading latency requirements
