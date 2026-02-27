# Sibyl-DX Phase 12 Design: Regime-Aware Strategies + Flash Crash Detection

## Goal

Make the OCaml trading engine regime-aware (two-axis: market direction + volatility level) and add flash crash detection as a kill switch enhancement.

## Architecture

```
Python Sibyl                        OCaml Sibyl-DX
  HMMRegimeDetector                   ┌─────────────────────────┐
  NeuralRegimeDetector ──write──►     │  /tmp/sibyl-dx/         │
                                      │    regime.json           │
                                      └──────────┬──────────────┘
                                                  │ read_regime()
                                                  ▼
                                      ┌──── Regime Router ─────┐
                                      │  IPC fresh? → use IPC  │
                                      │  IPC stale? → native   │
                                      │     HMM fallback       │
                                      └──────────┬─────────────┘
                                                  │
                              regime_state (direction + vol_regime)
                                                  │
              ┌───────────────────┬───────────────┼───────────────┐
              ▼                   ▼               ▼               ▼
         Delta Hedge         Vol Arb        Market Maker    Flash Crash
         (tolerance)         (entry_z)      (spread, cap)   (CUSUM+VPIN+spread)
```

## Part A: Regime-Aware Strategies

### Regime State Type

Two independent dimensions:

| Axis | States | Source |
|------|--------|--------|
| **Direction** | Bull (0), Neutral (1), Bear (2) | Python HMM on log returns + 7d vol, via IPC. Fallback: native OCaml HMM inference. |
| **Volatility** | Low (0), Normal (1), High (2) | Computed natively in OCaml from rolling realized vol percentile vs 30-day history. |

```ocaml
type direction = Bull | Neutral | Bear
type vol_level = Low_vol | Normal_vol | High_vol

type regime_state =
  { direction : direction
  ; direction_probs : float * float * float   (* posterior probabilities *)
  ; vol_level : vol_level
  ; realized_vol : float                       (* annualized *)
  ; updated_at : Time_ns.t
  ; source : string                            (* "ipc" | "native" | "default" *)
  }
```

### IPC Protocol

New file: `/tmp/sibyl-dx/regime.json`

```json
{
  "direction": 1,
  "direction_probs": [0.15, 0.70, 0.15],
  "realized_vol_24h": 0.42,
  "updated_at": "2026-02-27T12:00:00Z",
  "source": "hmm_v1"
}
```

Python writes this alongside existing signals.json. OCaml reads each cycle. If stale (>30s), falls back to native HMM.

### Native HMM Fallback

Lightweight HMM inference in OCaml (~100 LOC):
- Python exports fitted model parameters (means, covariances, transition matrix) to `/tmp/sibyl-dx/hmm_params.json`
- OCaml loads params once, runs Gaussian emission + forward algorithm online
- State assignment: `argmax(posterior)` after forward pass on recent price window
- Cold start: defaults to `Neutral` with uniform probs until enough data

### Volatility Regime (Native)

Rolling realized vol computed from orderbook mid-prices:
- 30-minute rolling window of log returns
- Compare to 24-hour historical percentile
- Low: <25th percentile, Normal: 25-75th, High: >75th percentile
- No IPC needed — purely OCaml-side computation

### Strategy Interface Change

```ocaml
(* Current *)
type strategy =
  { name : string
  ; on_tick : orderbook list -> signal list
  ; on_fill : fill -> unit
  ; portfolio_greeks : unit -> Greeks.t
  }

(* Phase 12 *)
type strategy =
  { name : string
  ; on_tick : orderbook list -> regime_state option -> signal list
  ; on_fill : fill -> unit
  ; portfolio_greeks : unit -> Greeks.t
  }
```

The `option` ensures backward compatibility — strategies work fine without regime.

### Strategy Adaptation Matrices

All values are multiplicative scaling factors applied to the strategy's configured parameters.

**Delta Hedge — tolerance multiplier:**

| | Low Vol | Normal Vol | High Vol |
|---|---------|-----------|----------|
| **Bull** | 1.5x | 1.2x | 0.8x |
| **Neutral** | 1.2x | 1.0x | 0.7x |
| **Bear** | 0.8x | 0.6x | 0.5x |

Bear + high vol = tightest hedging (0.5x tolerance). Bull + low vol = most relaxed (1.5x).

**Market Maker — spread multiplier:**

| | Low Vol | Normal Vol | High Vol |
|---|---------|-----------|----------|
| **Bull** | 0.8x | 1.0x | 1.5x |
| **Neutral** | 0.9x | 1.0x | 1.8x |
| **Bear** | 1.2x | 1.5x | 2.5x |

Bear + high vol = widest spreads (2.5x) and max_position halved.

**Market Maker — position cap multiplier:**

| | Low Vol | Normal Vol | High Vol |
|---|---------|-----------|----------|
| **Bull** | 1.0x | 1.0x | 0.8x |
| **Neutral** | 1.0x | 1.0x | 0.6x |
| **Bear** | 0.8x | 0.6x | 0.5x |

**Vol Arb — entry_z multiplier:**

| | Low Vol | Normal Vol | High Vol |
|---|---------|-----------|----------|
| **Bull** | 1.3x | 1.0x | 0.8x |
| **Neutral** | 1.0x | 1.0x | 0.7x |
| **Bear** | 0.8x | 0.7x | 0.6x |

High vol regimes = more vol mispricing → lower z thresholds (more aggressive).

### Regime Adaptation Module

New file `lib/trading/regime_adapter.ml` (~80 LOC):

```ocaml
type adaptation =
  { tolerance_mult : float       (* delta hedge *)
  ; spread_mult : float          (* market maker *)
  ; position_cap_mult : float   (* market maker *)
  ; entry_z_mult : float        (* vol arb *)
  }

val adapt : regime_state -> adaptation
(** Look up multipliers from the 3x3 matrices above. *)

val default_adaptation : adaptation
(** All 1.0x — no regime effect. *)
```

Each `create_strategy` function accepts an optional `~regime_adapter` that the trader loop updates each cycle.

## Part B: Flash Crash Detection

### Design

Kill switch enhancement — not a new risk layer. Detects flash crashes via three independent microstructure signals firing simultaneously.

### Three Signals

1. **CUSUM structural break** — Page's two-sided detector on price changes
   - Threshold: 8.0 (stricter than trading CUSUM's 5.0 to avoid false positives)
   - Drift: 0.5
   - Resets after trigger

2. **VPIN toxicity** — reads from existing VPIN estimator
   - Threshold: 0.8 (higher than normal gating's 0.7)
   - No new computation — just reads existing VPIN state

3. **Spread blow-out** — bid-ask spread vs rolling baseline
   - Multiplier: 3.0x rolling median spread
   - Baseline window: 50 observations

### Trigger Logic

- 0 signals active → OK (normal operation)
- 1 signal active → WARNING (log only, no action)
- 2+ signals active → CRITICAL → trip kill switch with reason "flash_crash"
- After CRITICAL: 600-second cooldown period

### Integration

```
trader.ml run_strategy_cycle:
  ... kill switch check ...
  ... flash crash check (new — reads VPIN + OB spread + CUSUM) ...
  ... VPIN gate ...
  ... liquidity gate ...
  ... strategy.on_tick(orderbooks, regime_state) ...
```

### Module

New file `lib/risk/flash_crash.ml` (~150 LOC):

```ocaml
type config =
  { cusum_threshold : float       (* default 8.0 *)
  ; cusum_drift : float           (* default 0.5 *)
  ; vpin_threshold : float        (* default 0.8 *)
  ; spread_multiplier : float    (* default 3.0 *)
  ; cooldown_s : float           (* default 600.0 *)
  ; spread_baseline_window : int  (* default 50 *)
  }

type level = Ok | Warning | Critical

type status =
  { level : level
  ; active_signals : string list
  ; in_cooldown : bool
  }

type t  (* mutable state: CUSUM accumulators, spread deque, cooldown timer *)

val create : config -> t
val update : t -> price:float -> spread_bps:float -> vpin:float -> status
val in_cooldown : t -> bool
val reset : t -> unit
```

### CUSUM Sub-module

Inline within flash_crash.ml (~40 LOC):

```ocaml
type cusum_state =
  { mutable s_pos : float
  ; mutable s_neg : float
  ; mutable mean : float
  ; mutable n : int
  ; drift : float
  ; threshold : float
  }

val cusum_update : cusum_state -> float -> bool
(** Update with new observation, return true if threshold breached. *)
```

## Scope Summary

| Component | New File | LOC | Tests |
|-----------|----------|-----|-------|
| Regime state types | `lib/trading/regime.ml` | ~40 | 5 |
| Regime adapter (multiplier lookup) | `lib/trading/regime_adapter.ml` | ~80 | 12 |
| HMM inference (native fallback) | `lib/trading/hmm.ml` | ~100 | 10 |
| Vol regime (realized vol) | `lib/trading/vol_regime.ml` | ~60 | 8 |
| IPC regime read/write | `lib/ipc/message.ml` + `bridge.ml` | ~40 | 5 |
| Strategy interface change | `lib/trading/strategy_intf.ml` | ~5 | — |
| Delta hedge adaptation | `lib/trading/delta_hedge.ml` | ~20 | 3 |
| Vol arb adaptation | `lib/trading/vol_arb.ml` | ~20 | 3 |
| Market maker adaptation | `lib/trading/market_maker.ml` | ~30 | 4 |
| Trader loop wiring | `lib/trading/trader.ml` | ~40 | 3 |
| Flash crash detector | `lib/risk/flash_crash.ml` | ~150 | 15 |
| Config schema | `lib/config/schema.ml` | ~30 | — |
| bin/main.ml wiring | `bin/main.ml` | ~20 | — |
| **Total** | | **~635** | **~68** |

## Dependency Graph

```
12a (regime types + IPC)
  → 12b (HMM fallback + vol regime)
    → 12c (regime adapter)
      → 12d (strategy adaptations + trader wiring)
12e (flash crash detector) — independent of 12a-d
  → 12f (flash crash wiring into trader loop + config)
```

12a-d and 12e can be developed in parallel.

## Testing Strategy

- Unit tests for each module (regime types, HMM math, vol regime percentiles, adapter lookup, CUSUM, flash crash trigger logic)
- Integration tests: trader loop with regime state → verify strategy parameter scaling
- Edge cases: stale IPC (>30s → fallback), cold start (no regime → neutral), all-neutral regime (no adaptation), flash crash cooldown expiry
- Backward compat: existing tests pass unchanged (regime_state = None)
