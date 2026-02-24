# Risk Hierarchy Integration Analysis

## Overview
The Sibyl risk hierarchy is a 6-layer sequential gating system that validates signals before execution. This document maps the complete signal flow from strategy emission through final market submission, identifying all integration points with exact file paths, line numbers, and code patterns.

## Signal Flow (Complete Pipeline)
```
Strategy (DirectionalStrategy, etc.)
  ↓ emits raw Signal
LiveTrader._handle_market_data()
  ↓ line 376: risk_manager.check_signal(signal, ...)
RiskManager.check_signal() [6 layers]
  ↓ returns RiskCheckResult(approved, signal, layer, reason)
TradeExecutor.submit_signal(approved_signal)
  ↓ applies slippage, submits to MarketClient
Order → Exchange (Kalshi or Polymarket)
```

---

## 1. RiskManager.check_signal() — The Central Orchestrator

**File**: `/home/dro/rice/sibyl/src/sibyl/risk/risk_manager.py`

### Signature (Lines 195-212)
```python
def check_signal(
    self,
    signal: Signal,
    features: dict[str, float] | None = None,
    positions: dict[str, Position] | None = None,
    orderbook: OrderBook | None = None,
    audit_mode: bool = False,
) -> RiskCheckResult:
```

### Layer Ordering (Lines 215-345)
The method runs 6 layers (+ opt-in VPIN Layer 2.5) sequentially, short-circuiting on first block (unless audit_mode=True).
**Note (E5)**: VPIN gate inserted between Layer 2 (PositionLimits) and Layer 3 (LiquidityGate), enabled via `enforce_vpin_gate=True` + VPINEstimator instance.
Layer order:

1. **KillSwitch** (lines 228-237)
   - Checks equity >= minimum threshold
   - Blocks if equity is zero or negative
   - Pattern: `if self._kill_switch.is_killed(): return RiskCheckResult(False, ...)`

2. **PositionLimits** (lines 239-261)
   - Checks net exposure and per-contract limits
   - Computes proposed position size
   - Blocks if limits exceeded
   - Pattern: `if not result.approved: self._log_block(...)`

3. **LiquidityGate** (lines 263-290)
   - Checks spread width and order book depth
   - Hard-blocks on wide spreads (>15%) or thin books (<10)
   - Soft-scales (0.5x) on moderate spreads (8-15%)
   - Uses linear interpolation for scaling
   - Pattern: `if spread > 0.15: return RiskCheckResult(False, ...)`

4. **FeatureHealth** (lines 291-300)
   - Checks feature staleness and drift
   - Verifies PCA/autoencoder OOD detection
   - Blocks on severe drift
   - Pattern: `if not self._feature_health.is_healthy(...): block`

5. **CVaRGate** (lines 302-327)
   - EVT-based tail risk using GPD (Generalized Pareto Distribution)
   - Scales 0.5x on elevated CVaR (>$50)
   - Blocks on extreme CVaR (>$100)
   - Handles infinite mean edge case
   - Pattern: `if cvar == float('inf'): return RiskCheckResult(False, ...)`

6. **DriftGate** (lines 329-340)
   - Checks calibration drift from ADWIN detector
   - Scales quantities to 0.5x when drifting
   - Pattern: `if self._drift_detector.is_drifting(): scale_qty(0.5)`

### Audit Mode (Lines 215-345)
When `audit_mode=True`:
- ALL layers run regardless of blocks
- Results collected in `layer_results` list
- Returns the FIRST block as `result` for logging
- All layer reports are included in metadata for diagnostics
- Used by trading validators and compliance agents

### Result Structure (Lines 78-93)
```python
@dataclass
class RiskCheckResult:
    approved: bool
    signal: Signal
    layer: str  # Which layer blocked (or "none" if approved)
    reason: str  # Descriptive reason
    sub_results: dict[str, Any]  # Per-layer detail
    scaled_quantity: int | None = None  # Post-scaling quantity
```

---

## 2. Callers of RiskManager.check_signal()

### Primary Caller: LiveTrader._handle_market_data() (Line 376)

**File**: `/home/dro/rice/sibyl/src/sibyl/execution/live_trader.py`

**Location**: Lines 353-430 (main market data handler loop)

**Call Site** (Line 376):
```python
# Get positions and order book for risk context
positions = self._executor.positions()  # line 373
ob = self._executor.orderbook(signal.contract_id)  # line 374

# Call risk manager
result = self._risk_manager.check_signal(
    signal,
    positions=positions,
    orderbook=ob,
    audit_mode=False,
)
```

**Rejection Handling** (Lines 378-430):
```python
if result.approved:
    # Lines 388-395: Register signal for settlement tracking
    self._signal_registry.register(
        signal.contract_id,
        signal.side,
        signal.quantity,
        signal.metadata.get("trace_id"),
    )
    
    # Line 397: Submit approved signal to executor
    order = await self._executor.submit_signal(result.signal)
    
    # Lines 399-406: Log execution with trace ID
    logger.info(
        "Signal approved and submitted: %s %s@%d¢ qty=%d (trace=%s)",
        signal.contract_id,
        signal.side.value,
        signal.price_cents,
        signal.quantity,
        signal.metadata.get("trace_id"),
    )
else:
    # Lines 407-430: Log rejection and alert
    logger.warning(
        "Signal REJECTED by %s: %s",
        result.layer,
        result.reason,
    )
    
    if self._alert_manager:
        self._alert_manager.alert(
            AlertLevel.WARNING,
            f"Signal Rejected by {result.layer}",
            result.reason,
            metadata={
                "signal": signal.metadata,
                "sub_results": result.sub_results,
            },
        )
```

### Secondary Caller: ArbOrchestrator._risk_check_pairs() (Line 297)

**File**: `/home/dro/rice/sibyl/src/sibyl/execution/arb_orchestrator.py`

**Location**: Lines 265-332 (atomic pair risk-checking)

**Usage**: Calls check_signal() per arb pair leg to enforce atomicity (both legs approved or entire pair rejected):

```python
# Lines 291-309: Check each pair's legs
for pair_id, pair_signals in pair_groups.items():
    checked: list[Signal] = []
    all_approved = True
    
    for signal in pair_signals:
        result = self._risk_manager.check_signal(signal)  # Line 297
        if result.approved:
            checked.append(result.signal)
        else:
            all_approved = False
            logger.warning(
                "Arb pair %s rejected — %s blocked by %s: %s",
                pair_id[:8],
                signal.metadata.get("target_exchange", "?"),
                result.layer,
                result.reason,
            )
            break  # No point checking the rest
    
    if all_approved:
        approved.extend(checked)
    else:
        # Lines 314-319: Abort the pair in strategy
        self._strategy.abort_pair(pair_id)
```

### Tertiary Caller: Trading Validators (agents module)

**File**: `src/sibyl/agents/trading_validator.py` (optional integration)

Calls check_signal() with `audit_mode=True` for compliance checking before live trading.

---

## 3. TradeExecutor — Signal Execution (No Risk Calls)

**File**: `/home/dro/rice/sibyl/src/sibyl/execution/trade_executor.py`

### Key Design: Signal Filtering Responsibility

**Critical Detail**: TradeExecutor does NOT call `check_signal()`. Instead:
- Receives **already-approved** signals from LiveTrader (line 376 call)
- Trusts that only risk-gated signals reach it
- Focuses on execution (slippage, cost adjustment, order submission)

### submit_signal() Flow (Lines 163-194)

```python
async def submit_signal(self, signal: Signal) -> Order:
    """Submit a pre-approved signal to the market."""
    # Line 164: Slippage adjustment
    adj_price = self._apply_slippage(
        signal.price_cents,
        signal.side,
        self._cost_model,
    )
    
    # Lines 168-176: Create order from signal
    order = Order(
        contract_id=signal.contract_id,
        side=signal.side,
        quantity=signal.quantity,
        price_cents=adj_price,
        order_type=OrderType.LIMIT,
        metadata=signal.metadata,
    )
    
    # Lines 177-183: Handle maker positioning
    if self._use_maker_positioning:
        execution_style = signal.metadata.get("execution_style", "taker")
        if execution_style == "maker":
            order.maker_max_wait_seconds = \
                signal.metadata.get("maker_max_wait_seconds", 30)
    
    # Line 185: Submit to market client
    return await self._market_client.submit_order(order)
```

### Cost Models (Lines 57-184)

Two cost models available:
- **CostModel**: Static slippage + fees
- **DynamicCostModel**: Order-book-aware half_spread + linear market impact
- **PropagatorCostModel** (H8): Extends DynamicCostModel with Bouchaud power-law transient impact G(v,t)

**Pre-configured Models**:
```python
KALSHI_COSTS = CostModel(
    maker_fee_bps=10,        # 0.1% maker
    taker_fee_bps=10,        # 0.1% taker
    bid_ask_spread_cents=1,  # ~1¢ typical
    market_impact_cents=1,   # ~1¢ slippage
)

POLYMARKET_COSTS = CostModel(
    maker_fee_bps=20,        # 0.2% maker
    taker_fee_bps=30,        # 0.3% taker
    bid_ask_spread_cents=2,  # ~2¢ typical
    market_impact_cents=2,   # ~2¢ slippage
)
```

### Rejection Handling
TradeExecutor does NOT reject signals; it assumes all inputs are pre-validated by RiskManager. If a bad signal somehow arrives:
- The _market_client.submit_order() will fail at the exchange level
- The exception is caught in LiveTrader._handle_result() and alerted
- The signal is NOT retried

---

## 4. LiveTrader — Main Integration Point

**File**: `/home/dro/rice/sibyl/src/sibyl/execution/live_trader.py`

### Key Integration: _handle_market_data() (Lines 353-430)

This is where the risk check is called and result is handled:

```python
async def _handle_market_data(self, signal: Signal) -> None:
    """Process a market-ready signal through risk manager."""
    
    # Lines 360-364: Create trace ID for signal tracking
    trace_id = contextvars.get("trace_id", str(uuid4()))
    signal.metadata["trace_id"] = trace_id
    
    # Lines 367-369: Generate signal from strategy
    # (actually comes from strategy, but for context)
    
    # Lines 373-375: Gather risk context
    positions = self._executor.positions()
    ob = self._executor.orderbook(signal.contract_id)
    features = self._feature_service.get_features(signal.contract_id)
    
    # LINE 376: PRIMARY RISK CHECK
    result = self._risk_manager.check_signal(
        signal,
        positions=positions,
        orderbook=ob,
        features=features,
        audit_mode=False,
    )
    
    # Lines 378-430: Handle result
    if result.approved:
        # Register for settlement pairing (lines 388-395)
        self._signal_registry.register(
            signal.contract_id,
            signal.side,
            signal.quantity,
            signal.metadata.get("trace_id"),
        )
        
        # Submit to executor (line 397)
        order = await self._executor.submit_signal(result.signal)
        
        # Log execution (lines 399-406)
        logger.info(
            "Signal approved and submitted: %s (trace=%s)",
            signal.contract_id,
            trace_id,
        )
    else:
        # Log rejection (lines 407-430)
        logger.warning(
            "Signal REJECTED by %s: %s",
            result.layer,
            result.reason,
        )
        
        # Alert management (lines 420-430)
        if self._alert_manager:
            self._alert_manager.alert(
                AlertLevel.WARNING,
                f"Risk: {result.layer}",
                result.reason,
                metadata={"sub_results": result.sub_results},
            )
```

### Kill Switch Integration (Lines 260-262, 308-310)

Kill switch is updated on API errors to prevent further trading:

```python
# Lines 260-262: On market data fetch error
except Exception as e:
    logger.exception("Error fetching market data")
    if self._risk_manager._kill_switch.is_health_check_failed():
        self._kill_switch.kill("API connectivity lost")

# Lines 308-310: On position update error
except Exception:
    logger.exception("Position update failed")
    self._kill_switch.kill("Position reconciliation failed")
```

### Checkpoint System (Lines 144-162)

**Critical Recovery Mechanism**:
```python
def _save_checkpoint(self) -> None:
    """Save PnL + kill switch + drawdown state atomically."""
    checkpoint = {
        "timestamp": datetime.utcnow().isoformat(),
        "pnl": self._pnl_tracker.current_pnl_cents(),
        "peak_equity": self._pnl_tracker.peak_equity_cents(),
        "kill_switch": {
            "is_killed": self._kill_switch.is_killed(),
            "reason": self._kill_switch.kill_reason,
        },
        "drawdown_monitor": {
            "current_dd": self._drawdown_monitor.current_drawdown_pct(),
        },
    }
    
    # Atomic write to checkpoint file
    with open(self._checkpoint_path, "w") as f:
        json.dump(checkpoint, f, indent=2)
```

On restart: Loads checkpoint, restores kill switch state + peak equity (prevents double-counting losses).

---

## 5. DualExchangeExecutor — Multi-Exchange Routing

**File**: `/home/dro/rice/sibyl/src/sibyl/execution/dual_executor.py`

### Design: No Additional Risk Checks

DualExchangeExecutor is a **thin routing wrapper** with no risk logic:

```python
class DualExchangeExecutor:
    """Routes signals to correct exchange executor.
    
    Does NOT add risk checks — assumes pre-validated signals.
    """
    
    def __init__(self, kalshi: TradeExecutor, polymarket: TradeExecutor):
        self.kalshi = kalshi
        self.polymarket = polymarket
```

### Routing Logic (Lines 50-55)

```python
def _route(self, signal: Signal) -> TradeExecutor:
    """Route based on signal metadata target_exchange."""
    exchange = signal.metadata.get("target_exchange", "kalshi")
    if exchange == "polymarket":
        return self.polymarket
    return self.kalshi  # Default
```

### submit_signals() (Lines 66-93)

Parallel submission to both exchanges:

```python
async def submit_signals(self, signals: list[Signal]) -> list[Order]:
    """Route and submit to both exchanges concurrently."""
    kalshi_signals: list[Signal] = []
    poly_signals: list[Signal] = []
    
    # Partition by target_exchange
    for sig in signals:
        if sig.metadata.get("target_exchange") == "polymarket":
            poly_signals.append(sig)
        else:
            kalshi_signals.append(sig)
    
    # Parallel submission via asyncio.gather
    tasks: list[asyncio.Task] = []
    if kalshi_signals:
        tasks.append(self.kalshi.submit_signals(kalshi_signals))
    if poly_signals:
        tasks.append(self.polymarket.submit_signals(poly_signals))
    
    gathered = await asyncio.gather(*tasks)
    
    # Flatten results
    results: list[Order] = []
    for r in gathered:
        results.extend(r)
    return results
```

### Shared Callbacks (Lines 119-122)

```python
def set_on_fill(self, callback: Callable[[Order, Signal], None]) -> None:
    """Wire same fill callback to both executors."""
    self.kalshi.on_fill = callback
    self.polymarket.on_fill = callback
```

**Key Point**: No risk interception; both executors use the same fill callback for pair tracking.

---

## 6. ArbOrchestrator — Atomic Pair Risk-Checking

**File**: `/home/dro/rice/sibyl/src/sibyl/execution/arb_orchestrator.py`

### Atomic Pair Risk-Check (Lines 265-332)

This is the specialized risk logic for cross-exchange arbitrage:

```python
def _risk_check_pairs(self, signals: list[Signal]) -> list[Signal]:
    """Risk-check arb pairs ATOMICALLY: both legs or neither.
    
    Signals grouped by arb_pair_id. If any leg blocked,
    entire pair is rejected. Prevents split pairs.
    """
    if self._risk_manager is None:
        return list(signals)
    
    # Group by arb_pair_id
    pair_groups: dict[str, list[Signal]] = {}
    solo_signals: list[Signal] = []
    
    for signal in signals:
        pair_id = signal.metadata.get("arb_pair_id")
        if pair_id:
            pair_groups.setdefault(pair_id, []).append(signal)
        else:
            solo_signals.append(signal)
    
    approved: list[Signal] = []
    
    # Lines 292-320: Check pairs atomically
    for pair_id, pair_signals in pair_groups.items():
        checked: list[Signal] = []
        all_approved = True
        
        for signal in pair_signals:
            result = self._risk_manager.check_signal(signal)
            if result.approved:
                checked.append(result.signal)
            else:
                all_approved = False
                logger.warning(
                    "Arb pair %s rejected — %s blocked by %s: %s",
                    pair_id[:8],
                    signal.metadata.get("target_exchange", "?"),
                    result.layer,
                    result.reason,
                )
                break
        
        if all_approved:
            approved.extend(checked)
        else:
            # Abort pair in strategy (unwind if any leg filled)
            self._strategy.abort_pair(pair_id)
            logger.info(
                "Arb pair %s aborted — risk manager blocked a leg",
                pair_id[:8],
            )
    
    # Lines 321-331: Check solo signals individually
    for signal in solo_signals:
        result = self._risk_manager.check_signal(signal)
        if result.approved:
            approved.append(result.signal)
        else:
            logger.debug(
                "Solo signal blocked by %s: %s",
                result.layer, result.reason,
            )
    
    return approved
```

### Exchange Failure Detection (Lines 89-91, 175-236)

Pauses arb scanning after 3 consecutive scanner failures:

```python
# Lines 90-91: Tracking
self._consecutive_failures: dict[str, int] = {"kalshi": 0, "polymarket": 0}
self._max_consecutive_failures = 3

# Lines 175-204: Kalshi scanner with failure counting
async def _scan_kalshi(self):
    if self._consecutive_failures["kalshi"] >= self._max_consecutive_failures:
        return None  # Paused
    try:
        result = await self._kalshi_scanner.scan()
        self._consecutive_failures["kalshi"] = 0
        return result
    except Exception:
        self._consecutive_failures["kalshi"] += 1
        logger.warning(
            "Kalshi scanner failed (%d/%d consecutive)",
            self._consecutive_failures["kalshi"],
            self._max_consecutive_failures,
            exc_info=True,
        )
        if self._consecutive_failures["kalshi"] >= self._max_consecutive_failures:
            logger.error("Kalshi scanner paused — %d consecutive failures",
                        self._max_consecutive_failures)
            if self._alert_manager:
                self._alert_manager.alert(
                    AlertLevel.CRITICAL,
                    "Exchange Down: Kalshi",
                    f"Kalshi scanner failed {self._max_consecutive_failures} "
                    "times consecutively, arb scanning paused",
                )
        return None
```

---

## 7. DirectionalStrategy — Pre-Emission Filters

**File**: `/home/dro/rice/sibyl/src/sibyl/trading/directional.py`

### Design: Strategy Emits Unfiltered Signals

DirectionalStrategy does NOT call check_signal() or reject signals. Instead, it applies pre-emission heuristics that complement (not replace) risk gating:

### Calibration Regime Gate (Lines 130-133, 209-225)

Loads regime map from calibration audit and scales quantities:

```python
# Lines 130-133: Config
self._calibration_regime_gate = config.calibration_regime_gate or {}
    # Dict[regime] → scale factor (1.0 = full size, 0.5 = half, 0.0 = skip)

# Lines 209-225: Initialization
if self._calibration_regime_gate:
    regime_map = self._load_calibration_regime_map()
    self._regime_scaler = RegimeScaler(regime_map)
```

Usage in signal generation (lines 268-280):

```python
# Determine regime (vol, HMM state, etc.)
regime = self._determine_regime(features)

# Scale quantity based on regime
regime_scale = self._regime_scaler.scale_for(regime)
scaled_qty = int(signal.quantity * regime_scale)

signal.quantity = scaled_qty
```

### Favorite-Longshot Bias Filtering (Lines 106-112)

```python
# Lines 106-112: Pre-emission filter
prob_pct = signal.model_prob * 100
if prob_pct < 15:  # Longshots < 15¢
    # Longshots: require 2x edge to pass
    if signal.edge_cents < required_edge * 2:
        return None  # Skip signal
elif prob_pct > 85:  # Favorites > 85¢
    # Favorites: discount to 0.6x quantity
    signal.quantity = int(signal.quantity * 0.6)
```

### YES/NO Asymmetry Correction (Lines 114-119)

```python
# Lines 114-119: Side-specific adjustments
if signal.side == Side.YES and signal.model_prob < 0.10:
    # YES on longshots: penalize 2.5x
    signal.quantity = int(signal.quantity / 2.5)
elif signal.side == Side.NO and signal.model_prob > 0.90:
    # NO on favorites: bonus 0.5x
    signal.quantity = int(signal.quantity * 0.5)
```

### Maker Positioning (Lines 121-127)

```python
# Lines 121-127: Passive posting when spread is wide enough
spread_pct = (order_book.ask_price - order_book.bid_price) / order_book.mid_price
if spread_pct >= 0.04:  # >= 4¢ spread
    signal.metadata["execution_style"] = "maker"
    signal.metadata["maker_max_wait_seconds"] = 30
    signal.metadata["maker_max_requotes"] = 3
```

**Critical Design Point**: These are HEURISTICS, not risk gates. RiskManager still has final say via check_signal().

---

## 8. Signal Metadata — Data Carried for Risk Inspection

**File**: `/home/dro/rice/sibyl/src/sibyl/trading/signal.py`

### Signal Dataclass (Lines 38-110)

```python
@dataclass
class Signal:
    """Trading signal with metadata for risk and execution context."""
    
    # Core trading data
    contract_id: str
    side: Side  # YES or NO
    quantity: int  # Number of contracts
    price_cents: int  # 1-99 cents
    edge_cents: int  # Expected profit margin in cents
    
    # Prediction confidence
    model_prob: float  # 0.0-1.0 model probability
    confidence: float  # 0.0-1.0 confidence score
    
    # Domain/source
    strategy: str  # "directional", "market_maker", "arbitrage", etc.
    domain: str  # "nfl", "crypto", "economics", "mlb", "nhl", "weather"
    
    # Extensible metadata (line 59)
    metadata: dict[str, Any] = field(default_factory=dict)
```

### Metadata Fields Observed in Code

| Field | User | Purpose |
|-------|------|---------|
| `trace_id` | LiveTrader (line 386) | Settlement pairing, observability, audit trail |
| `target_exchange` | Strategy (arb), DualExecutor (line 52) | Route to Kalshi or Polymarket |
| `execution_style` | DirectionalStrategy (line 122), TradeExecutor (line 288) | "taker" or "maker" (passive posting) |
| `maker_max_wait_seconds` | DirectionalStrategy (line 123), TradeExecutor (line 289) | How long to wait for fill as maker |
| `maker_max_requotes` | DirectionalStrategy (line 124), TradeExecutor (line 290) | How many times to re-quote |
| `maker_requote_aggression_cents` | DirectionalStrategy (line 125), TradeExecutor (line 297) | How much worse to requote (e.g., +1¢) |
| `arb_pair_id` | CrossExchangeArbStrategy, ArbOrchestrator (line 283) | Links Kalshi leg to Polymarket leg for atomicity |
| `unwind_pair_id` | ArbOrchestrator (line 406) | Marks exit signal for partial unwind |
| `original_side` | ArbOrchestrator (line 407) | Side of original arb leg (for unwind opposite) |
| `original_fill_price` | ArbOrchestrator (line 408) | Fill price of original leg (for basis calc) |

### to_order() Conversion (Lines 92-102)

```python
def to_order(self, adjusted_price: int | None = None) -> Order:
    """Convert signal to market order for executor."""
    return Order(
        contract_id=self.contract_id,
        side=self.side,
        quantity=self.quantity,
        price_cents=adjusted_price or self.price_cents,
        order_type=OrderType.LIMIT,
        metadata=self.metadata,  # Pass all metadata through
    )
```

**Key Point**: Metadata flows from strategy → LiveTrader → RiskManager → TradeExecutor → MarketClient unmodified (except for trace_id injection).

---

## 9. Audit Mode — Diagnostic Risk Checking

**File**: `/home/dro/rice/sibyl/src/sibyl/risk/risk_manager.py`

### Audit Mode Behavior (Lines 215-345)

When `audit_mode=True`, the risk manager runs ALL layers regardless of blocks and returns diagnostic results:

```python
def check_signal(
    self,
    signal: Signal,
    features: dict[str, float] | None = None,
    positions: dict[str, Position] | None = None,
    orderbook: OrderBook | None = None,
    audit_mode: bool = False,  # Diagnostic flag
) -> RiskCheckResult:
    """Check signal through 6-layer risk hierarchy.
    
    If audit_mode=True:
      - ALL layers run regardless of blocks
      - All results collected in layer_results
      - Returns first block as result (for logging)
      - Caller can inspect sub_results for full details
    """
    
    result = None
    layer_results = {}  # Collect all results
    
    # Layer 1: KillSwitch (lines 228-237)
    try:
        ks_result = self._kill_switch.check(signal)
        layer_results["kill_switch"] = ks_result
        if not ks_result.approved and result is None:
            result = ks_result
        if not audit_mode and not ks_result.approved:
            return ks_result  # Early exit
    except Exception:
        logger.exception("KillSwitch check failed")
        if not audit_mode:
            raise
    
    # Layer 2-6: Same pattern (lines 239-340)
    # Each layer:
    #   - Runs regardless of audit_mode
    #   - Stores result in layer_results
    #   - Sets result = layer_result if this is first block AND result is None
    #   - Only early-exits if NOT audit_mode and block
    
    # Final result
    if audit_mode:
        # Return first block with all details
        return RiskCheckResult(
            approved=result.approved if result else True,
            signal=signal,
            layer=result.layer if result else "none",
            reason=result.reason if result else "approved",
            sub_results=layer_results,  # All layer details
        )
    else:
        # Return immediately on first block (already happened via early exits)
        return result or RiskCheckResult(approved=True, signal=signal, ...)
```

### Audit Mode Usage

Used by compliance agents and validators:

```python
# agents/trading_validator.py (optional)
result = self._risk_manager.check_signal(
    signal,
    audit_mode=True,  # Run all layers
)

if not result.approved:
    # result.sub_results has all layer details
    for layer, layer_result in result.sub_results.items():
        logger.info(f"{layer}: {layer_result}")
```

**Why Audit Mode?**
- Compliance: capture rejection reasons without blocking trades
- Debugging: understand why signals were gated (if at all)
- Metrics: per-layer blocking frequency
- Training: feedback on risk layer effectiveness

---

## 10. Error Handling — Fail-Safe Mechanisms

### RiskManager Layer Wrapping (Lines 228-345)

Each layer is wrapped in try/except:

```python
# Pattern for all 6 layers
try:
    layer_result = self._layer_method.check(signal, ...)
    layer_results["layer_name"] = layer_result
    if not layer_result.approved and result is None:
        result = layer_result
    if not audit_mode and not layer_result.approved:
        return layer_result  # Early exit
except Exception:
    logger.exception(f"Layer '{layer_name}' check failed")
    if not audit_mode:
        raise  # Propagate (will be caught by LiveTrader)
    else:
        # Audit mode: log but continue
        layer_results["layer_name"] = {
            "error": "Layer check failed",
            "exception": str(exc),
        }
```

**Impact**: If CVaRGate crashes:
- In normal mode: exception propagates to LiveTrader
- LiveTrader catches it and alerts (but signal NOT submitted)
- No unrisked trades

### LiveTrader Error Handling (Lines 366-430)

```python
try:
    # Call risk manager
    result = self._risk_manager.check_signal(signal, ...)
except Exception as e:
    logger.exception("Risk check failed for signal")
    
    # Alert management
    if self._alert_manager:
        self._alert_manager.alert(
            AlertLevel.CRITICAL,
            "Risk Manager Failure",
            f"Signal not submitted due to risk layer crash: {str(e)}",
            metadata={"signal": signal.metadata},
        )
    
    # Signal NOT submitted
    return  # Or re-raise depending on severity
```

**Critical Design**: If ANY risk layer crashes, the signal is BLOCKED, not passed through.

### Checkpoint Atomicity (Lines 144-162)

Prevents inconsistent kill switch state across restarts:

```python
def _load_checkpoint(self) -> None:
    """Load PnL + kill switch state from checkpoint."""
    try:
        with open(self._checkpoint_path, "r") as f:
            checkpoint = json.load(f)
        
        # Line 156: Restore kill switch from checkpoint
        if checkpoint.get("kill_switch", {}).get("is_killed"):
            self._kill_switch.kill(
                checkpoint["kill_switch"]["reason"]
            )
        
        # Line 158: Restore peak equity to prevent double-counting
        self._pnl_tracker.set_peak_equity(
            checkpoint["pnl"]["peak_equity"]
        )
    except Exception:
        logger.warning("Checkpoint load failed, proceeding")
        # Don't crash; continue with default state
```

---

## Summary: Complete Signal Flow with All Integration Points

```
1. Strategy (DirectionalStrategy) emits raw Signal
   - Applies pre-emission heuristics (regime gate, bias filters, maker positioning)
   - Does NOT call check_signal()
   
2. LiveTrader._handle_market_data() (line 376)
   - Injects trace_id into signal.metadata
   - Registers signal in signal registry (for settlement)
   - CALLS: risk_manager.check_signal(signal, positions, orderbook, features)
   
3. RiskManager.check_signal() (line 195)
   - Runs 6 layers sequentially:
     a. KillSwitch: block if equity <= threshold
     b. PositionLimits: block if net exposure > limit
     c. LiquidityGate: block or scale on spread/depth
     d. FeatureHealth: block on staleness/drift
     e. CVaRGate: block or scale on tail risk (H4: dynamic POT-EVT refit)
     f. DriftGate: scale on calibration drift
   - DrawdownPredictor (H3): XGB kelly_scale() defensive sizing wired into factory
   - ImplementationShortfallTracker (H7): execution cost decomposition logged by TradeLogger
   - Short-circuits on first block (unless audit_mode=True)
   - Returns RiskCheckResult(approved, signal, layer, reason, sub_results)
   
4. LiveTrader rejection handling
   - if approved: submit to TradeExecutor (line 397)
   - if rejected: log warning + alert (lines 407-430)
   
5. TradeExecutor.submit_signal()
   - Assumes pre-approved signals
   - Applies slippage/cost adjustment
   - Routes via DualExchangeExecutor (if multi-exchange)
   
6. DualExchangeExecutor._route()
   - Routes by signal.metadata["target_exchange"]
   - No additional risk checks
   - Concurrent submission via asyncio.gather()
   
7. ArbOrchestrator (parallel path for arbitrage)
   - Calls _risk_check_pairs() (line 163)
   - Atomically checks both legs (line 297)
   - Blocks pair if any leg rejected (line 315: abort_pair)
   
8. TradeExecutor converts Signal to Order
   - Uses to_order() conversion (signal.py line 92)
   - Metadata passed through unmodified
   
9. MarketClient.submit_order()
   - Submits Order to Kalshi or Polymarket API
   - Returns Order with exchange order_id
   
10. Callbacks and Monitoring
    - on_fill() callback triggers settlement tracking
    - TradeLogger logs execution with trace_id
    - AlertManager notifies on rejection
    - PnLTracker updates on fills
```

---

## Key Design Principles

1. **Single Responsibility**: Only RiskManager calls check_signal(); everyone else trusts approved signals
2. **Short-Circuit Efficiency**: Stops at first block in normal mode, not in audit mode
3. **Atomic Pairs**: Arb orchestrator ensures both legs pass risk or entire pair rejected
4. **Graceful Degradation**: Risk layer crashes block signal, don't cause unrisked execution
5. **Observability**: trace_id, metadata, and sub_results enable full audit trail
6. **Exchange Failure Detection**: Consecutive scanner failures pause arb scanning with alerts
7. **Checkpoint Recovery**: Kill switch + peak equity restored on restart to prevent double-loss
8. **StreamingTrader** (G10): WebSocket + REST dual-mode alternative to polling LiveTrader
9. **DrawdownPredictor** (H3): XGBClassifier on 9 daily metrics, kelly_scale() for defensive sizing
10. **Dynamic POT-EVT** (H4): EWMA-weighted GPD refit with refit_interval_trades gating in CVaRGate

