---
paths:
  - "src/sibyl/risk/**"
---

# Risk Management

## 6-Layer Hierarchy (checked in order)
1. **KillSwitch** — Emergency halt (max drawdown, manual trigger)
2. **PositionLimits** — Max positions per domain, max exposure
3. **LiquidityGate** — Minimum order book depth, spread limits
4. **FeatureHealth** — PSI drift detection, feature staleness
5. **CVaRGate** — Conditional Value-at-Risk threshold
6. **DriftGate** — Model drift detection (ADWIN, PCA)

## Key Classes
- `RiskManager.check_signal()` (`src/sibyl/risk/risk_manager.py`) — runs all 6
  layers, returns **`RiskCheckResult`** (`.approved`, `.signal`, `.reason`,
  `.layer`, `.original_quantity`, `.reduced`). It carries typed sub-results for
  SOME layers only — `health_result` / `limit_result` / `liquidity_result` /
  `cvar_result` / `drift_result` / `margin_result` — plus a bare
  `kill_switch_active` bool. **VPIN has no stored sub-result**, so do not expect
  one object per layer.
- `ExpiryGammaScaler` (`expiry_scaler.py`) — adjusts position size near contract expiry
- `DrawdownPredictor` (`drawdown_predictor.py`) — forecasts drawdown trajectory

## Important Rules
- Risk layers are injectable via `feature_groups` parameter
- Two optional sub-layers insert between PositionLimits and LiquidityGate:
  **Layer 2.5 VPIN** (Volume-synchronized PIN order-flow toxicity, opt-in) and
  **Layer 2.6 Margin gate** (futures-only, ADR-003 — no-op when `margin_gate is None`)
- All thresholds are configurable in TOML config
- Risk checks are synchronous and must complete before trade execution
- Never bypass risk checks — if a layer blocks, investigate the cause
