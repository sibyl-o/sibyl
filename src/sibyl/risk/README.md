# Risk Management

6-layer risk hierarchy (+ VPIN opt-in Layer 2.5) that gates every signal before execution. Layers run in priority order and short-circuit on the first hard block. Layers 1-5 fail closed (exceptions block); Layer 6 always fails open (scaling only).

## Risk Hierarchy

```
Signal
  │
  ▼
┌─────────────────────────────────────────────────────────────┐
│ Layer 1: KILL SWITCH                              O(1) bool │
│   Daily loss > 10%  OR  Drawdown > 20%  OR  10 API errors  │
│   ──▶ HARD BLOCK (cancel all, halt trading)                 │
│   Persists across sessions. Manual reset required.          │
├─────────────────────────────────────────────────────────────┤
│ Layer 2: POSITION LIMITS                         Per-signal │
│   Single position > 5%  |  Total exposure > 25%            │
│   Correlation group > 10%  |  Cash reserve < 50%           │
│   ──▶ BLOCK or REDUCE quantity to fit                       │
├─────────────────────────────────────────────────────────────┤
│ Layer 2.5: VPIN GATE (opt-in)         Order flow toxicity   │
│   VPIN > threshold ──▶ BLOCK                                │
│   VPIN elevated ──▶ SCALE                                   │
│   Requires VPINEstimator with trade data feed.              │
├─────────────────────────────────────────────────────────────┤
│ Layer 3: LIQUIDITY GATE                       Market data   │
│   Spread > 15% mid ──▶ HARD BLOCK                          │
│   Depth < 10 contracts ──▶ HARD BLOCK                      │
│   Spread > 8% mid ──▶ SOFT SCALE (linear 1.0→0.5x)        │
├─────────────────────────────────────────────────────────────┤
│ Layer 4: FEATURE HEALTH                        Cached 60s   │
│   Critical feature group missing ──▶ BLOCK                  │
│   Total features < min ──▶ BLOCK                            │
│   PCA/Autoencoder drift ──▶ WARNING (soft, no block)        │
├─────────────────────────────────────────────────────────────┤
│ Layer 5: CVaR GATE                           EVT-GPD fit    │
│   CVaR > $100 (extreme) ──▶ BLOCK                           │
│   CVaR > $50 (elevated) ──▶ SCALE to 0.5x                  │
│   GPD shape >= 1.0 (infinite mean) ──▶ BLOCK                │
├─────────────────────────────────────────────────────────────┤
│ Layer 6: DRIFT GATE                  Always fails open      │
│   ADWIN calibration drift detected ──▶ SCALE to 0.5x       │
│   No drift ──▶ pass through (1.0x)                          │
│   Exception ──▶ pass through (fail open)                    │
└─────────────────────────────────────────────────────────────┘
  │
  ▼
Approved Signal (possibly with reduced quantity)
```

## Exception Handling

| Layer | On Exception |
|-------|-------------|
| 1 - Kill Switch | Always blocks (fail-closed, hardcoded) |
| 2 - Position Limits | Blocks if `fail_closed=True` (default) |
| 3 - Liquidity Gate | Blocks if `fail_closed=True` (default) |
| 4 - Feature Health | Always blocks (fail-closed, hardcoded) |
| 5 - CVaR Gate | Blocks if `fail_closed=True` (default) |
| 6 - Drift Gate | Always passes (fail-open, hardcoded) |

## Key Thresholds

### Kill Switch (`KillSwitchConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `max_daily_loss_pct` | 0.10 | 10% daily loss triggers shutdown |
| `max_drawdown_pct` | 0.20 | 20% peak-to-trough triggers shutdown |
| `max_consecutive_errors` | 10 | API errors in a row triggers shutdown |
| `max_ruin_loss_pct` | 0.50 | Equity at or below (1 - this) x the constructed bankroll trips `ruin`. Fixed anchor: no rebase moves it, a rebase refuses to clear it, the daily paper reset, the dashboard, Slack and the stale-halt scrubber never clear it. Operator: stop the unit, `sibyl kill-switches clear <book> --ruin`, start it; the boot re-checks equity against the bankroll (a weather book: re-seed through `scripts/restate_paper_books_from_venue.py`) |
| `auto_resume_after_hours` | None | Manual resume only |

### Position Limits (`LimitConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `max_position_pct` | 0.05 | 5% bankroll per position |
| `max_exposure_pct` | 0.25 | 25% total exposure (net YES vs NO) |
| `max_correlation_pct` | 0.10 | 10% per correlation group |
| `min_bankroll_reserve_pct` | 0.50 | Keep 50% cash |

### Liquidity Gate (`LiquidityConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `max_spread_pct` | 0.15 | Block if spread > 15% of mid |
| `min_depth_contracts` | 10 | Block if best level < 10 contracts |
| `scale_threshold_pct` | 0.08 | Scale down if spread > 8% of mid |
| `scale_factor` | 0.5 | Reduce to 50% when scaling |

### CVaR Gate (`TailRiskConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `cvar_confidence` | 0.95 | 95% CVaR confidence |
| `threshold_quantile` | 0.90 | POT: top 10% of losses |
| `min_observations` | 30 | Minimum daily returns before fitting |
| `elevated_cvar_cents` | 5000 | CVaR > $50 = scale 0.5x |
| `extreme_cvar_cents` | 10000 | CVaR > $100 = block |
| `window_days` | 60 | Rolling window for GPD fit |

### Feature Health (`HealthConfig`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `min_nonzero_ratio` | 0.30 | Per-group minimum nonzero ratio |
| `min_total_features` | 200 | Minimum total feature count |
| `max_zero_ratio` | 0.50 | Block if >50% features are zero |
| `block_on_critical` | True | Block on critical group failure |

## Audit Mode

Pass `audit_mode=True` to `check_signal()` to run ALL layers regardless of blocking. The result reflects the first blocker but all layer sub-results are populated for diagnostic inspection.

```python
result = risk_manager.check_signal(signal, features, positions, audit_mode=True)
# result.health_result, result.limit_result, result.cvar_result, etc.
```

## Crash Recovery

Kill switch and drawdown monitor serialize state to the PnL checkpoint via `snapshot_state()` / `restore_state()`. This prevents the critical bug where peak equity resets on restart, doubling the permissible daily loss.

## Component Table

| File | Purpose |
|------|---------|
| `risk_manager.py` | Unified orchestrator: runs all 6 layers in sequence, short-circuits, tracks stats |
| `kill_switch.py` | Layer 1: emergency shutdown (daily loss, drawdown, API errors), checkpoint/restore |
| `position_limits.py` | Layer 2: single position, total exposure, correlation group, cash reserve checks |
| `vpin_gate.py` | Layer 2.5 (opt-in): VPIN order flow toxicity gate, block/scale on informed trading |
| `liquidity_gate.py` | Layer 3: spread/depth pre-trade gate with linear interpolation scaling |
| `feature_health.py` | Layer 4: feature pipeline quality monitor (group checks, PCA/AE drift) |
| `tail_risk.py` | Layer 5: EVT-GPD tail risk estimator + CVaR gate (VaR/CVaR from daily returns) |
| `drift_gate.py` | Layer 6: calibration drift scaling via ADWIN detector (always fails open) |
| `drawdown_monitor.py` | Equity analytics: peak/trough tracking, rolling Sharpe/Sortino, recovery factor |
| `expiry_scaler.py` | `ExpiryGammaScaler`: linear ramp scaling position size near contract expiry |
| `drawdown_predictor.py` | `DrawdownPredictor`: XGBClassifier on 9 daily metrics, kelly_scale() for defensive sizing |
| `correlation_stress.py` | `CorrelationStressTest`: Monte Carlo copula VaR/CVaR stress testing |
