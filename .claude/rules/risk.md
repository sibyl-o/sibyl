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
- `RiskManager.check_signal()` — runs all 6 layers, returns `RiskDecision`
- `ExpiryGammaScaler` — adjusts position size near contract expiry
- `DrawdownPredictor` — forecasts drawdown trajectory

## Important Rules
- Risk layers are injectable via `feature_groups` parameter
- VPIN (Volume-synchronized PIN) is optional, sits between PositionLimits and LiquidityGate
- All thresholds are configurable in TOML config
- Risk checks are synchronous and must complete before trade execution
- Never bypass risk checks — if a layer blocks, investigate the cause
