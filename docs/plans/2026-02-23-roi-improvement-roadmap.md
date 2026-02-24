# ROI Improvement Roadmap — Full Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Close all identified ROI gaps in Sibyl's crypto paper trading — from config tuning (done) through defensive risk gates, exit intelligence, multi-strategy portfolios, and research module integration.

**Architecture:** 10 phases across 3 tiers. Tier 1 (config tuning) is already applied. Tier 2 adds code features to DirectionalStrategy and LiveTrader: trailing stop-loss, partial exits, dynamic exit thresholds. Tier 3 completes the F-series (VPIN wiring, sentiment, WebSocket) and adds 4 research modules (CUSUM, LaSCal, multi-strategy portfolio, alpha decay half-life). Each phase is independent or has explicit dependencies.

**Tech Stack:** Python 3.13, XGBoost, structlog, asyncio, TOML config, pytest, ruff, mypy

---

## Phase Dependency Graph

```
G1 (Stop-Loss)     G2 (Partial Exits)     G3 (Dynamic Exits)
         \                |                     /
          \               |                    /
           → All improve DirectionalStrategy exit logic ←
                          |
              G4 (Multi-Strategy Portfolio)
                          |
              G5 (VPIN Gate Wiring)  ←  F3 (PriceHistoryTracker, done)
                          |
              G6 (CUSUM Structural Breaks)
                          |
              G7 (LaSCal Label Shift)
                          |
              G8 (Alpha Decay Half-Life)
                          |
              G9 (Sentiment Pipeline, F5)
                          |
              G10 (WebSocket Streaming, F7)
```

G1-G3 are independent of each other. G4 depends on G1-G3 being stable. G5-G10 are sequential (each builds on prior).

---

## ✅ Tier 1: Config Tuning (DONE)

Already applied to `configs/paper_crypto_v6.toml` and `configs/paper_crypto_v7.toml`:

| Parameter | Old | New | Rationale |
|-----------|-----|-----|-----------|
| `min_edge_cents` | 8 | 6 | Let more profitable signals through |
| `kelly_fraction_cap` | 0.15 | 0.20 | Size positions larger on strong edges |
| `min_meta_prob` | 0.40 | 0.30 | Lower meta-label confidence gate |
| `cooldown_seconds` | 30 | 20 | Faster re-entry after exits |
| `exit_edge_cents` | 0 (missing) | 3 | Exit when edge erodes to 3¢ (biggest leak fix) |
| `group_kelly_cap` | 0.12 | 0.15 | More allocation per underlying |
| `portfolio_kelly_cap` | 0.20 | 0.25 | More total portfolio Kelly |
| `poll_interval_seconds` | 30 | 20 | Fresher market data |

Schema + factory also wired: `exit_edge_cents` now flows from TOML → `DirectionalStrategyConfig` → factory → `DirectionalConfig`.

---

## G1: Trailing Stop-Loss

**Files:**
- Modify: `src/sibyl/trading/directional.py` (DirectionalConfig + `_check_exit`)
- Modify: `src/sibyl/config/schema.py` (DirectionalStrategyConfig)
- Modify: `src/sibyl/cli/factory.py` (wire new field)
- Test: `tests/unit/trading/test_directional.py`

### What

Add a `stop_loss_cents: int = 0` field (0 = disabled). In `_check_exit()`, after checking edge threshold, also check: if position entry price is known and current market price implies a loss > stop_loss_cents, emit an exit signal regardless of edge.

The challenge: `DirectionalStrategy` doesn't track entry prices. Positions from the `LiveTrader` include `average_price_cents` (from `Position` dataclass).

### Step 1: Write failing tests

```python
# tests/unit/trading/test_directional.py — class TestStopLoss

@pytest.mark.asyncio
async def test_stop_loss_triggers_exit_yes_position(directional_strategy_factory):
    """YES position losing > stop_loss_cents triggers exit."""
    strategy = directional_strategy_factory(
        stop_loss_cents=5,
        exit_edge_cents=0,  # disable normal exit
    )
    # Hold YES at 50¢, market now 44¢ (lost 6¢ > stop_loss 5¢)
    pos = Position(contract_id="C1", side=Side.YES, quantity=10, average_price_cents=50)
    md = MarketData(contract_id="C1", last_price_cents=44)
    signals = await strategy.on_market_data("C1", md, None, [pos])
    assert len(signals) == 1
    assert signals[0].side == Side.NO  # selling YES
    assert signals[0].metadata.get("stop_loss") is True

@pytest.mark.asyncio
async def test_stop_loss_triggers_exit_no_position(directional_strategy_factory):
    """NO position losing > stop_loss_cents triggers exit."""
    strategy = directional_strategy_factory(
        stop_loss_cents=5,
        exit_edge_cents=0,
    )
    # Hold NO at 40¢ (YES was 60¢), now YES=66¢ → NO=34¢ (lost 6¢)
    pos = Position(contract_id="C1", side=Side.NO, quantity=10, average_price_cents=40)
    md = MarketData(contract_id="C1", last_price_cents=66)
    signals = await strategy.on_market_data("C1", md, None, [pos])
    assert len(signals) == 1
    assert signals[0].side == Side.YES  # selling NO
    assert signals[0].metadata.get("stop_loss") is True

@pytest.mark.asyncio
async def test_stop_loss_disabled_by_default(directional_strategy_factory):
    """stop_loss_cents=0 means no stop-loss check."""
    strategy = directional_strategy_factory(stop_loss_cents=0)
    pos = Position(contract_id="C1", side=Side.YES, quantity=10, average_price_cents=50)
    md = MarketData(contract_id="C1", last_price_cents=10)  # huge loss
    signals = await strategy.on_market_data("C1", md, None, [pos])
    # Should NOT trigger stop-loss (disabled), may trigger edge-based exit
    for s in signals:
        assert s.metadata.get("stop_loss") is not True

@pytest.mark.asyncio
async def test_stop_loss_within_threshold_no_exit(directional_strategy_factory):
    """Loss within threshold does not trigger stop-loss."""
    strategy = directional_strategy_factory(stop_loss_cents=10)
    pos = Position(contract_id="C1", side=Side.YES, quantity=10, average_price_cents=50)
    md = MarketData(contract_id="C1", last_price_cents=45)  # only 5¢ loss
    signals = await strategy.on_market_data("C1", md, None, [pos])
    for s in signals:
        assert s.metadata.get("stop_loss") is not True
```

### Step 2: Implement

Add `stop_loss_cents: int = 0` to `DirectionalConfig` after `exit_edge_cents`.
Add `stop_loss_cents: int = 0` to `DirectionalStrategyConfig` in schema.py.
Wire through factory: `stop_loss_cents=strat_cfg.stop_loss_cents`.

In `_check_exit()` after the edge-threshold exit check (before `return None`), add:

```python
# Stop-loss: exit if position has lost more than stop_loss_cents
if self._config.stop_loss_cents > 0 and held_pos.average_price_cents is not None:
    if held_pos.side == Side.YES:
        loss = held_pos.average_price_cents - market_price_cents
    else:  # NO
        current_no_price = 100 - market_price_cents
        loss = held_pos.average_price_cents - current_no_price
    if loss > self._config.stop_loss_cents:
        # Emit stop-loss exit
        ...build Signal with metadata={"stop_loss": True}...
```

### Step 3: Run tests, commit

```bash
uv run pytest tests/unit/trading/test_directional.py -q
git add -A && git commit -m "Add trailing stop-loss to DirectionalStrategy"
```

### Step 4: Update paper configs

Add `stop_loss_cents = 8` to both TOML files.

---

## G2: Partial Position Scaling (Graduated Exits)

**Files:**
- Modify: `src/sibyl/trading/directional.py` (DirectionalConfig + `_check_exit`)
- Modify: `src/sibyl/config/schema.py`
- Modify: `src/sibyl/cli/factory.py`
- Test: `tests/unit/trading/test_directional.py`

### What

Add `partial_exit_enabled: bool = False` and `partial_exit_edge_cents: int = 5`. When edge erodes below `partial_exit_edge_cents` but is still above `exit_edge_cents`, emit exit signal for 50% of position. This locks in partial gains while maintaining upside.

### Step 1: Write failing tests

```python
@pytest.mark.asyncio
async def test_partial_exit_at_half_edge(directional_strategy_factory):
    """Edge between partial and full thresholds exits 50% of position."""
    strategy = directional_strategy_factory(
        partial_exit_enabled=True,
        partial_exit_edge_cents=5,
        exit_edge_cents=2,
        min_edge_cents=8,
    )
    # Hold YES 20 contracts, edge at 4¢ (between 5 and 2)
    pos = Position(contract_id="C1", side=Side.YES, quantity=20, average_price_cents=50)
    # Need model to return prob that gives 4¢ edge at market_price 50
    # model_prob_cents=54, market=50, edge=4
    signals = await strategy.on_market_data("C1", md_54_at_50, None, [pos])
    assert len(signals) == 1
    assert signals[0].quantity == 10  # 50% of 20
    assert signals[0].metadata.get("partial_exit") is True

@pytest.mark.asyncio
async def test_partial_exit_disabled_no_effect(directional_strategy_factory):
    """When partial_exit_enabled=False, no partial exits."""
    strategy = directional_strategy_factory(
        partial_exit_enabled=False,
        partial_exit_edge_cents=5,
        exit_edge_cents=2,
    )
    # Same scenario as above but no partial exit
    pos = Position(contract_id="C1", side=Side.YES, quantity=20, average_price_cents=50)
    signals = await strategy.on_market_data("C1", md_54_at_50, None, [pos])
    # Should not exit at edge=4 (above exit_edge_cents=2)
    assert len(signals) == 0
```

### Step 2: Implement

In `_check_exit()`, BEFORE the full-exit check, add a partial-exit check:

```python
if self._config.partial_exit_enabled and held_pos.quantity > 1:
    # Check if edge is in the "partial exit" zone
    relevant_edge = edge_cents if held_pos.side == Side.YES else -edge_cents
    if threshold < relevant_edge <= self._config.partial_exit_edge_cents:
        partial_qty = max(1, held_pos.quantity // 2)
        # Don't partial-exit if we already did (track via _partial_exits set)
        if contract_id not in self._partial_exits:
            self._partial_exits.add(contract_id)
            return Signal(..., quantity=partial_qty, metadata={"partial_exit": True})
```

Add `self._partial_exits: set[str] = set()` to `__init__`. Clear on full exit.

### Step 3: Run tests, commit

---

## G3: Dynamic Exit Thresholds (Time-Decay Exits)

**Files:**
- Modify: `src/sibyl/trading/directional.py` (`_check_exit`)
- Modify: `src/sibyl/config/schema.py`
- Modify: `src/sibyl/cli/factory.py`
- Test: `tests/unit/trading/test_directional.py`

### What

Add `dynamic_exit_enabled: bool = False` and `dynamic_exit_ramp_hours: float = 24.0`. As time-to-expiry shrinks below `dynamic_exit_ramp_hours`, linearly increase `exit_edge_cents` up to a max of `min_edge_cents` (i.e., at T=0 you'd exit at the same threshold you'd enter).

Formula: `effective_exit = exit_edge_cents + (min_edge_cents - exit_edge_cents) * (1 - hours_to_expiry / ramp_hours)`

This prevents holding losing positions into settlement hoping for last-minute recovery.

### Step 1: Write failing tests

```python
@pytest.mark.asyncio
async def test_dynamic_exit_raises_threshold_near_expiry(directional_strategy_factory):
    """Within ramp window, exit threshold increases."""
    strategy = directional_strategy_factory(
        dynamic_exit_enabled=True,
        dynamic_exit_ramp_hours=24.0,
        exit_edge_cents=2,
        min_edge_cents=8,
    )
    # Market data with 12 hours to expiry (50% through ramp)
    # Effective exit = 2 + (8-2) * (1 - 12/24) = 2 + 3 = 5
    # Edge = 4¢ (below effective 5¢) → should exit
    pos = Position(contract_id="C1", side=Side.YES, quantity=10)
    md = make_market_data("C1", last_price=50, expiration_hours=12)
    signals = await strategy.on_market_data("C1", md, None, [pos])
    assert len(signals) == 1

@pytest.mark.asyncio
async def test_dynamic_exit_no_effect_far_from_expiry(directional_strategy_factory):
    """Beyond ramp window, normal exit threshold applies."""
    strategy = directional_strategy_factory(
        dynamic_exit_enabled=True,
        dynamic_exit_ramp_hours=24.0,
        exit_edge_cents=2,
        min_edge_cents=8,
    )
    # 48 hours to expiry (outside ramp) → normal exit_edge_cents=2
    md = make_market_data("C1", last_price=50, expiration_hours=48)
    # Edge=4¢ (above 2) → no exit
    pos = Position(contract_id="C1", side=Side.YES, quantity=10)
    signals = await strategy.on_market_data("C1", md, None, [pos])
    assert len(signals) == 0
```

### Step 2: Implement

Add `dynamic_exit_enabled: bool = False` and `dynamic_exit_ramp_hours: float = 24.0` to configs.

In `_check_exit()`, replace static threshold with dynamic:

```python
threshold = self._config.exit_edge_cents
if self._config.dynamic_exit_enabled and market_data is not None:
    threshold = self._compute_dynamic_exit_threshold(market_data, threshold)
```

Helper:
```python
def _compute_dynamic_exit_threshold(self, market_data: MarketData, base: int) -> int:
    if market_data.expiration is None:
        return base
    hours_left = (market_data.expiration - datetime.now(UTC)).total_seconds() / 3600
    if hours_left >= self._config.dynamic_exit_ramp_hours:
        return base
    ramp_pct = max(0.0, 1.0 - hours_left / self._config.dynamic_exit_ramp_hours)
    ceiling = self._config.min_edge_cents
    return base + round((ceiling - base) * ramp_pct)
```

Note: `_check_exit` currently doesn't receive `market_data`. Must add it as a parameter.

### Step 3: Run tests, commit

---

## G4: Multi-Strategy Portfolio

**Files:**
- Modify: `src/sibyl/cli/factory.py` — `create_strategy()` returns list of strategies when mean_reversion enabled
- Modify: `src/sibyl/config/schema.py` — add `MeanReversionStrategyConfig` section
- Modify: `src/sibyl/execution/live_trader.py` — support multiple strategies
- Test: `tests/unit/execution/test_live_trader.py`, `tests/unit/cli/test_factory.py`

### What

Currently `create_strategy()` returns a single `DirectionalStrategy`. When a `[strategy.mean_reversion]` section is present in config, also create `MeanReversionStrategy` and wrap both in `SignalEnsembleStrategy` (already exists). This doubles signal diversity using existing code.

### Step 1: Write failing tests

```python
def test_factory_creates_ensemble_with_mean_reversion(config_with_mr):
    """When mean_reversion enabled, factory returns SignalEnsembleStrategy."""
    strategy, _ = create_strategy(config_with_mr, "crypto", "models/crypto_v6")
    assert strategy.name == "signal_ensemble"
```

### Step 2: Implement

Add `[strategy.mean_reversion]` schema fields (enabled, entry_z_threshold, exit_z_threshold, lookback_window, min_observations).

In factory, when both directional and mean_reversion are enabled:
1. Create DirectionalStrategy
2. Create MeanReversionStrategy
3. Wrap in SignalEnsembleStrategy

### Step 3: Run tests, commit

### Step 4: Add to paper configs

```toml
[strategy.mean_reversion]
enabled = true
entry_z_threshold = 2.0
exit_z_threshold = 0.5
lookback_window = 50
min_observations = 20
```

---

## G5: VPIN Gate Wiring

**Files:**
- Modify: `src/sibyl/cli/factory.py` — wire VPINEstimator into RiskManager
- Modify: `src/sibyl/risk/risk_manager.py` — integrate VPIN as Layer 2.5
- Modify: `src/sibyl/config/schema.py` — add VPINConfig section
- Modify: `src/sibyl/execution/live_trader.py` — feed trades to VPIN estimator
- Test: `tests/unit/risk/test_vpin_gate.py` (exists), new integration tests

### What

`VPINEstimator` and `VPINConfig` already exist in `src/sibyl/risk/vpin_gate.py` with full unit tests. But they're NOT wired into the risk hierarchy or live trader. Wire them:

1. Add `[risk.vpin]` TOML section with VPINConfig fields
2. In factory `create_risk_manager()`, construct VPINEstimator and inject
3. In RiskManager, add VPIN check between PositionLimits (Layer 2) and LiquidityGate (Layer 3)
4. In LiveTrader, call `vpin_estimator.update()` on every fill

### Step 1: Write failing tests

Test that RiskManager with VPIN blocks signals when toxicity is high.

### Step 2: Implement wiring

### Step 3: Run full test suite, commit

---

## G6: CUSUM Structural Break Detection

**Files:**
- Create: `src/sibyl/monitoring/cusum_detector.py` (~150 LOC)
- Create: `tests/unit/monitoring/test_cusum_detector.py`
- Modify: `src/sibyl/trading/directional.py` — pause entries on break detection
- Modify: `research/registry.json` — mark as implemented

### What

Implement CUSUM (cumulative sum) detector for sequential change-point detection in contract price series. When a structural break is detected, pause entry signals for a configurable cooldown (similar to event cooldown).

### Algorithm

```python
@dataclass
class CUSUMConfig:
    threshold: float = 5.0      # Detection threshold (h)
    drift: float = 0.5          # Expected mean shift (v)
    cooldown_seconds: int = 300  # 5 min pause after break

class CUSUMDetector:
    def __init__(self, config: CUSUMConfig):
        self._pos = 0.0   # Positive CUSUM
        self._neg = 0.0   # Negative CUSUM
        self._mean = None  # Running mean
        self._n = 0

    def update(self, value: float) -> bool:
        """Update with new observation. Returns True if break detected."""
        # Welford online mean
        self._n += 1
        if self._mean is None:
            self._mean = value
            return False
        delta = value - self._mean
        self._mean += delta / self._n

        # Two-sided CUSUM
        self._pos = max(0, self._pos + delta - self._config.drift)
        self._neg = max(0, self._neg - delta - self._config.drift)

        if self._pos > self._config.threshold or self._neg > self._config.threshold:
            self._pos = 0
            self._neg = 0
            return True
        return False
```

### Step 1: Write failing tests (8-10 tests)

- Constant series → no break
- Mean shift → detects break
- Gradual drift → eventually detects
- Reset after detection
- Configurable threshold
- Cooldown integration

### Step 2: Implement CUSUMDetector

### Step 3: Wire into DirectionalStrategy

Add `use_cusum: bool = False`, `cusum_threshold: float = 5.0`, `cusum_cooldown_seconds: int = 300` to config. In `on_market_data`, feed market price to CUSUM detector. If break detected, suppress entries for cooldown period.

### Step 4: Run tests, commit

### Step 5: Update registry

---

## G7: LaSCal Label Shift Recalibration

**Files:**
- Create: `src/sibyl/learning/lascal.py` (~200 LOC)
- Create: `tests/unit/learning/test_lascal.py`
- Modify: `src/sibyl/trading/directional.py` — apply recalibration to model probs
- Modify: `research/registry.json`

### What

When outcome distribution shifts (e.g., crypto market goes from 50/50 → 70/30 bear), model probabilities become miscalibrated. LaSCal (Label Shift Calibration) adjusts predictions using an estimate of the shifted class prior.

### Algorithm

LaSCal estimates the target-domain class prior π_t from unlabeled predictions using maximum likelihood:

```python
class LaSCalRecalibrator:
    """Bayesian label-shift recalibrator.

    Adjusts model P(Y=1|X) for label shift via:
    P_t(Y=1|X) = P_s(Y=1|X) * (π_t / π_s) / Z
    where Z normalizes.
    """
    def __init__(self, source_prior: float = 0.5, ema_alpha: float = 0.05):
        self._source_prior = source_prior
        self._target_prior = source_prior  # Start at source
        self._alpha = ema_alpha

    def update(self, settlement_outcome: int) -> None:
        """Update target prior with new settlement (0 or 1)."""
        self._target_prior = (
            self._alpha * settlement_outcome +
            (1 - self._alpha) * self._target_prior
        )

    def recalibrate(self, prob: float) -> float:
        """Adjust model probability for label shift."""
        if self._source_prior < 1e-9 or (1 - self._source_prior) < 1e-9:
            return prob
        ratio = self._target_prior / self._source_prior
        inv_ratio = (1 - self._target_prior) / (1 - self._source_prior)
        adjusted = prob * ratio / (prob * ratio + (1 - prob) * inv_ratio)
        return max(0.01, min(0.99, adjusted))
```

### Step 1: Write failing tests (10+ tests)

- Identity when target == source prior
- Shift toward 1 increases high-prob predictions
- Shift toward 0 decreases them
- EMA update converges
- Edge cases (prob near 0/1)
- Serialization (save/load state)

### Step 2: Implement LaSCalRecalibrator

### Step 3: Wire into DirectionalStrategy

SettlementBus subscriber: on settlement, call `lascal.update(outcome)`.
In prediction path: `adjusted_prob = lascal.recalibrate(model_prob)`.

### Step 4: Run tests, commit

---

## G8: Alpha Decay Half-Life (Complete Implementation)

**Files:**
- Modify: `src/sibyl/monitoring/alpha_decay.py` — add exponential fit
- Test: `tests/unit/monitoring/test_alpha_decay.py`
- Modify: `research/registry.json`

### What

`AlphaDecayAnalyzer` already exists but `estimated_half_life_minutes` is hardcoded to `None` with a TODO. Implement the exponential decay fit:

```python
# After computing initial_edges and edge_at_fill:
# Fit: edge(t) = edge_0 * exp(-lambda * t)
# Half-life = ln(2) / lambda
# Use signal_timestamp and fill_timestamp to get t (minutes)
```

Use numpy least-squares or scipy curve_fit. Since this is a monitoring tool (not trading-critical), scipy dependency is acceptable.

### Step 1: Write failing test

```python
def test_half_life_computed():
    """With time-matched signal-fill pairs, half-life is computed."""
    # Create mock log data with known decay pattern
    ...
    report = analyzer.analyze()
    assert report.estimated_half_life_minutes is not None
    assert 5 < report.estimated_half_life_minutes < 60  # Reasonable range
```

### Step 2: Implement exponential fit

### Step 3: Run tests, commit

---

## G9: Crypto Sentiment Pipeline (F5)

**Files:**
- Create: `src/sibyl/domains/crypto/data/sentiment_fetcher.py` (~200 LOC)
- Create: `tests/unit/domains/crypto/data/test_sentiment_fetcher.py`
- Modify: `src/sibyl/domains/crypto/features/extractor.py` — add 5 sentiment features
- Modify: `src/sibyl/trading/directional.py` — sentiment contra-signal filter
- Modify: `src/sibyl/config/schema.py`
- Modify: `src/sibyl/cli/factory.py`
- Modify: `src/sibyl/cli/__init__.py` — `--sentiment` flag

### What

Fetch crypto social/sentiment data (CryptoCompare Social Stats, Fear & Greed index is already fetched). Add 5 features to CryptoFeatureExtractor:
- `sentiment_overall` (normalized [-1,1])
- `sentiment_social_volume_zscore`
- `sentiment_funding_extreme` (1 if funding rate > 2 std)
- `sentiment_fear_greed_momentum` (7-day change in F&G)
- `sentiment_divergence` (price direction vs sentiment direction)

In DirectionalStrategy: when `use_sentiment_filter=True` and sentiment contradicts signal direction, reduce Kelly by 50%.

### Tests: ~35

---

## G10: WebSocket Streaming (F7)

**Files:**
- Create: `src/sibyl/execution/streaming_trader.py` (~300 LOC)
- Test: `tests/unit/execution/test_streaming_trader.py`
- Modify: `src/sibyl/cli/factory.py`
- Modify: `src/sibyl/cli/__init__.py` — `--streaming` flag
- Modify: `src/sibyl/config/schema.py`

### What

Wire Kalshi's existing WebSocket (`exchanges/kalshi/websocket.py`) into a `StreamingTrader` that:
1. Subscribes to contract tickers via WS
2. On each WS message, feeds PriceHistoryTracker.record() + dispatches strategy.on_market_data()
3. Falls back to REST polling when WS disconnects (exponential backoff reconnect)

This replaces the 20-second poll with real-time data for subscribed contracts.

### Tests: ~25

---

## Registry Updates

After all phases, update `research/registry.json`:

| Key | Title | Status Change |
|-----|-------|---------------|
| `cusum-structural-breaks` | CUSUM Structural Break Detection | proposed → implemented |
| `lascal-label-shift` | LaSCal Label Shift Recalibration | proposed → implemented |

Add new entries for:
- `trailing-stop-loss` (category: execution, status: implemented)
- `partial-exit-scaling` (category: execution, status: implemented)
- `dynamic-exit-threshold` (category: execution, status: implemented)
- `multi-strategy-portfolio` (category: strategy, status: implemented)
- `vpin-gate-wiring` (category: risk, status: implemented)
- `alpha-decay-halflife` (category: monitoring, status: implemented)
- `crypto-sentiment-pipeline` (category: feature_engineering, status: implemented)
- `websocket-streaming` (category: execution, status: implemented)

---

## TOML Config Additions (final state)

```toml
[strategy.directional]
# ... existing fields ...
exit_edge_cents = 3
stop_loss_cents = 8
partial_exit_enabled = true
partial_exit_edge_cents = 5
dynamic_exit_enabled = true
dynamic_exit_ramp_hours = 24.0
use_cusum = true
cusum_threshold = 5.0
cusum_cooldown_seconds = 300
use_sentiment_filter = false  # Enable after F5

[strategy.mean_reversion]
enabled = true
entry_z_threshold = 2.0
exit_z_threshold = 0.5
lookback_window = 50
min_observations = 20

[risk.vpin]
enabled = true
bucket_volume = 50
n_buckets = 50
toxicity_threshold = 0.7
scale_threshold = 0.5
min_scale = 0.3
```

---

## Verification (per phase)

```bash
uv run pytest tests/ -q                              # All tests pass
uv run ruff check src/ tests/                         # 0 errors
uv run mypy src/sibyl/ --ignore-missing-imports       # 0 errors
```

## Summary

| Phase | What | New Files | Tests | Priority |
|-------|------|-----------|-------|----------|
| G1 | Trailing stop-loss | 0 | ~4 | Critical |
| G2 | Partial exits | 0 | ~4 | High |
| G3 | Dynamic exit thresholds | 0 | ~4 | High |
| G4 | Multi-strategy portfolio | 0 | ~6 | High |
| G5 | VPIN gate wiring | 0 | ~6 | High |
| G6 | CUSUM structural breaks | 1 | ~10 | Medium-High |
| G7 | LaSCal label shift | 1 | ~10 | Medium-High |
| G8 | Alpha decay half-life | 0 | ~4 | Medium |
| G9 | Sentiment pipeline (F5) | 1 | ~35 | Medium |
| G10 | WebSocket streaming (F7) | 1 | ~25 | Medium |
| **Total** | | **4 new** | **~108** | |
