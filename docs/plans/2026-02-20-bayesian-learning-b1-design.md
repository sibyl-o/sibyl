# Session B1: Bayesian Calibration + ADWIN Drift Detection

**Date:** 2026-02-20
**Status:** Approved
**Scope:** All 5 domains (crypto, nfl, mlb, nhl, economics)

## Summary

Add online Bayesian calibration and ADWIN-based drift detection to Sibyl's live trading pipeline. Settlement outcomes update per-bucket Beta posteriors that adjust model probabilities in real time. When calibration error drifts, a new risk layer scales position sizes to 0.5x automatically.

## Design Decisions

| Decision | Choice | Rationale |
|----------|--------|-----------|
| Drift action | Hard risk gate (0.5x scaling) | Follows FeatureHealth/KillSwitch pattern, toggleable via config |
| Drift algorithm | ADWIN (River library) | Adaptive windowing, no manual tuning, 5-8 future subscribers justify the dep |
| Domain scope | All domains from day one | Domain-agnostic `learning/` module, settlement feed already has `predicted_prob` for all |
| Persistence | JSON sidecar files | Matches existing `platt.json` pattern, versionable alongside model artifacts |
| Architecture | Event-driven (SettlementBus) | 5 confirmed + 3 probable future subscribers (B2: Thompson Kelly, B3: Bayesian Elo, etc.) |

## Architecture

### Settlement Bus

`src/sibyl/learning/settlement_bus.py` — lightweight pub/sub for settlement events.

```python
@dataclass(frozen=True)
class SettlementEvent:
    contract_id: str
    predicted_prob: float       # Model's calibrated probability at trade time
    outcome: bool               # True = YES won
    realized_pnl_cents: int
    side: str                   # "YES" or "NO"
    domain: str                 # "crypto", "nfl", "mlb", "nhl", "economics"
    settled_at: datetime

class SettlementSubscriber(Protocol):
    def on_settlement(self, event: SettlementEvent) -> None: ...

class SettlementBus:
    _subscribers: list[SettlementSubscriber]

    def subscribe(subscriber) -> None
    def publish(event) -> None  # exception-isolated per subscriber
```

- `SettlementEvent` is frozen (immutable) — subscribers cannot corrupt shared state
- `SettlementSubscriber` is a `Protocol` — no inheritance required
- Exception isolation — one subscriber crashing doesn't take down others
- Synchronous — all subscribers do O(1) math updates

### Bayesian Calibration Tracker

`src/sibyl/learning/calibration.py` — per-domain Beta posteriors.

```python
class BayesianCalibrationTracker:
    def __init__(n_buckets=10, prior_strength=2.0, min_observations=10)
    def on_settlement(event: SettlementEvent) -> None      # SettlementSubscriber protocol
    def adjusted_prob(raw_prob: float) -> float             # Posterior mean, fallback if <min_obs
    def ece() -> float                                      # Expected Calibration Error
    def save(path: Path) -> None                            # Persist to calibration_state.json
    @classmethod load(path: Path) -> BayesianCalibrationTracker
```

- 10 buckets (deciles) — standard calibration curve resolution
- `Beta(2, 2)` prior — weak, adapts quickly, prevents division by zero
- Minimum 10 real observations per bucket before overriding model probability
- Chains after Platt: raw → Platt → Bayesian adjustment
- Persisted to `models/<id>/calibration_state.json`

### ADWIN Drift Detector

`src/sibyl/learning/drift_detector.py` — wraps River's ADWIN.

```python
class CalibrationDriftDetector:
    def __init__(delta=0.002, scale_factor=0.5)
    def on_settlement(event: SettlementEvent) -> None       # SettlementSubscriber protocol
    @property is_drifting -> bool
    @property scale_factor -> float                         # 1.0 or 0.5
    def save(path: Path) -> None                            # Persist to drift_state.json
    @classmethod load(path: Path) -> CalibrationDriftDetector
```

- `delta=0.002` — conservative (standard is 0.01), minimizes false alarms on real positions
- Error metric: `|predicted_prob - outcome|` per settlement
- ADWIN auto-adjusts window size — no manual tuning

### Drift Gate (Risk Layer)

`src/sibyl/risk/drift_gate.py` — risk layer following existing pattern.

```python
@dataclass
class DriftGateResult:
    approved: bool      # Always True — scales, doesn't block
    scale: float        # 1.0 or 0.5
    is_drifting: bool
    reason: str

class DriftGate:
    def __init__(detector, alert_manager=None)
    def check(signal: Signal) -> DriftGateResult
```

- Scales rather than blocks (`approved=True` always, `scale=0.5` when drifting)
- Alerts once per drift episode via AlertManager WARNING
- Check order: FeatureHealth → DriftGate → KillSwitch → PositionLimits

## Wiring & Lifecycle

### Startup

1. Load model artifacts (model.json, platt.json, features.json)
2. Load or create calibration state (`calibration_state.json` or fresh tracker)
3. Load or create drift state (`drift_state.json` or fresh detector)
4. Wire SettlementBus: subscribe calibration_tracker, drift_detector
5. Wire RiskManager: add DriftGate layer
6. Wire model inference: pass calibration_tracker to domain model

### Runtime

```
_settle_expired():
  for each settled contract:
    pnl_tracker.settle_contract(...)
    trade_logger.log_settlement(...)
    settlement_bus.publish(SettlementEvent(...))
                    ├─ calibration_tracker.on_settlement()
                    └─ drift_detector.on_settlement()

_handle_market_data():
  model.predict(features)
    → raw_prob → platt → calibration_tracker.adjusted_prob()
  risk_manager.check_signal(...)
    → feature_health → drift_gate.check() → kill_switch → position_limits
```

### Shutdown

```
calibration_tracker.save(models/<id>/calibration_state.json)
drift_detector.save(models/<id>/drift_state.json)
```

## Config Additions

`RiskManagerConfig`:
```python
enforce_drift_gate: bool = True
drift_scale_factor: float = 0.5
adwin_delta: float = 0.002
```

TOML (`sibyl.toml` or `~/.config/sibyl/config.toml`):
```toml
[learning]
bayesian_calibration = true
calibration_buckets = 10
calibration_prior_strength = 2.0
min_bucket_observations = 10
```

## New Files

| File | Purpose | ~LOC |
|------|---------|------|
| `src/sibyl/learning/__init__.py` | Package init, exports | 10 |
| `src/sibyl/learning/settlement_bus.py` | SettlementEvent + Bus + Protocol | 60 |
| `src/sibyl/learning/calibration.py` | BayesianCalibrationTracker | 120 |
| `src/sibyl/learning/drift_detector.py` | CalibrationDriftDetector (ADWIN) | 90 |
| `src/sibyl/risk/drift_gate.py` | DriftGate risk layer | 60 |
| `tests/unit/learning/__init__.py` | Test package | 0 |
| `tests/unit/learning/test_settlement_bus.py` | Bus publish/subscribe/isolation | 80 |
| `tests/unit/learning/test_calibration.py` | Beta updates, adjusted_prob, ECE, persistence | 150 |
| `tests/unit/learning/test_drift_detector.py` | ADWIN drift detection, scaling, persistence | 120 |
| `tests/unit/risk/test_drift_gate.py` | Risk layer check, alert firing, scaling | 80 |
| **Total** | | **~770** |

## Modifications to Existing Files

| File | Change |
|------|--------|
| `pyproject.toml` | Add `river>=0.21` to dependencies |
| `execution/live_trader.py` | Accept `settlement_bus`, call `bus.publish()` in `_settle_expired()`, save state in `stop()` |
| `risk/risk_manager.py` | Add `DriftGate` layer, apply `scale` to quantity, `enforce_drift_gate` config field |
| `domains/crypto/model.py` | Optional `calibration_tracker` in predict path after Platt |
| `domains/nfl/model.py` | Optional `calibration_tracker` in predict path |
| `domains/mlb/model.py` | Optional `calibration_tracker` in predict path |
| `domains/nhl/model.py` | Optional `calibration_tracker` in predict path |
| `domains/economics/model.py` | Optional `calibration_tracker` in predict path |

## Future Subscribers (B2-B4)

| Session | Subscriber | Purpose |
|---------|-----------|---------|
| B2 | `ThompsonKellySizer` | Updates Beta(wins, losses) posterior for adaptive position sizing |
| B3 | Bayesian Elo refit trigger | Flags NFL/NHL Elo model for weekly refit |
| B3 | Economics Bayesian refit trigger | Flags economics model for refit on macro settlements |
| B4 | `OnlineModelUpdater` orchestrator | Coordinates all subscribers, exposes aggregate health metrics |
| Research | Autoencoder drift detector | Neural drift detection (alternative to ADWIN) |
| Research | Venn-ABERS calibrator | Conformal prediction intervals for Kelly integration |
