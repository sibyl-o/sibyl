# Plan: World-Class OCaml Derivatives Engine — First Trade to Full Production

## Context

The OCaml DX engine has been built over months: 87 lib files, 82 test files, ~1,131 tests, 5 options strategies, 5 pricing models (BS/SVI/SABR/Heston/Rough Heston), Greeks, delta hedging, vol arb, market making. But it has **never executed a single options trade**. It's run 200+ cycles with 0 orders because:

1. **No options chain data** — OCaml can't discover available strikes/expirations
2. **Covered call needs 100 shares** — portfolio has max 11 shares per stock
3. **CSP needs ML signals** — edge scanner produces 0
4. **Iron condor not wired** + no multi-leg order support
5. **No live vol surface** — pricing engines exist but have no market data to calibrate against

Gemini's diagnosis: **"brain-rich, nervous-system-poor"** — brilliant strategy/pricing modules blind to market data.

**Goal**: Execute the first options trade within hours, then build up to a multi-strategy derivatives portfolio.

## Architecture: Core/Satellite Model

**OCaml Core (Brain)**: Pricing, vol modeling, strategy logic, Greeks risk, portfolio construction. Never does I/O.

**Python Satellite (Nervous System)**: Fetches options chains, streams quotes, submits orders, normalizes data. Handles all exchange communication.

**IPC Bridge** (`/tmp/sibyl-dx/`): JSON files for data exchange. Python writes market data, OCaml writes trade decisions, Python executes.

## Phase 1: First Options Trade (Day 1)

### 1.1 Python Options Chain Fetcher → IPC
Create `scripts/options_chain_service.py`:
- Fetch options chain from Alpaca for top tickers (SPY, AAPL, MSFT, etc.)
- Filter: 21-45 DTE, liquid strikes (bid > 0)
- Write to `/tmp/sibyl-dx/options_chain.json`
- Run every 5 minutes as systemd service
- **Schema**: `{tickers: [{underlying, contracts: [{occ_symbol, strike, expiry, type, bid, ask, last, delta, iv, volume, oi}]}]}`
- **Files**: `scripts/options_chain_service.py` (new), `deploy/systemd/sibyl-options-chain.service` (new)
- Uses: `src/sibyl/exchanges/alpaca/client.py` → `get_options_chain()`, `get_options_snapshot()`

### 1.2 OCaml Reads Options Chain from IPC
Add to `ocaml/lib/ipc/bridge.ml`:
- `read_options_chain : unit -> options_chain option`
- Parse the JSON into OCaml records: `{underlying; occ_symbol; strike; expiry; bid_cents; ask_cents; delta; iv; contract_type}`
- **Files**: `ocaml/lib/ipc/bridge.ml`, `ocaml/lib/ipc/message.ml`

### 1.3 CSP Strategy — Bypass ML Signals, Use Chain Data Directly
Modify `ocaml/lib/trading/csp_strategy.ml`:
- Instead of `read_signals` (which returns nothing), read `options_chain.json`
- For each underlying in `options_market_data.json` with IV rank > 50:
  - Find OTM put with delta ≈ -0.25 to -0.35, DTE 30-45
  - Check premium > $0.50 (min_premium_cents = 50)
  - If IV rank > conviction threshold → generate sell-to-open order
- Gate: max 3 concurrent CSP positions, max 5% portfolio per position
- **Files**: `ocaml/lib/trading/csp_strategy.ml`

### 1.4 Wire CSP into Config + Dispatch
- Config: `[strategy] name = "csp"` in `configs/paper_alpaca_delta_hedge.toml`
- Dispatch already wired (added earlier this session)
- Rebuild OCaml on nucbox: `cd ocaml && eval $(opam env) && dune clean && dune build`
- **Files**: `configs/paper_alpaca_delta_hedge.toml`, `ocaml/bin/main.ml`

### 1.5 Options Proxy Multi-Leg Support
Enhance `src/sibyl/execution/options_proxy.py`:
- Add `OrderLeg` support for multi-leg orders (iron condor later)
- For now: single-leg CSP orders work with existing code
- Add fill confirmation tracking: when order fills, write back to IPC
- **Files**: `src/sibyl/execution/options_proxy.py`

### Verification Phase 1:
- OCaml logs show: "CSP candidate: SPY $520P 45DTE premium=$2.50 → SELL 1x"
- Order appears in Alpaca paper account
- Dashboard IPC shows options_chain.json as fresh

## Phase 2: Iron Condor + Multi-Leg (Day 2-3)

### 2.1 Wire Iron Condor into Dispatch
Add to `ocaml/bin/main.ml`:
```
| "iron_condor" ->
    let bridge = Sibyl_ipc.Bridge.create () in
    let strat = Sibyl_trading.Iron_condor_strategy.create_strategy
        ~config:Sibyl_trading.Iron_condor_strategy.default_config ~bridge () in
    (strat, Time_float.Span.of_sec 60.0)
```
- **Files**: `ocaml/bin/main.ml`

### 2.2 Iron Condor Uses Chain Data
Modify `ocaml/lib/trading/iron_condor_strategy.ml`:
- Read `options_chain.json` for available strikes
- For each high-IV underlying:
  - Find short put (delta -0.20), long put (delta -0.10)
  - Find short call (delta +0.20), long call (delta +0.10)
  - Compute net credit, max loss, risk/reward
  - If credit > threshold → emit 4-leg logical order
- **Files**: `ocaml/lib/trading/iron_condor_strategy.ml`

### 2.3 Python Smart Legger
Enhance `src/sibyl/execution/options_proxy.py`:
- Receive 4-leg `IronCondorOrder` from IPC
- Execute: short legs first, long legs as hedges
- Track net credit vs target credit
- Timeout: if not all 4 legs filled in 30s, cancel and scratch
- **Files**: `src/sibyl/execution/options_proxy.py`

### 2.4 VRP + Protective Put Wiring
Wire remaining strategies into dispatch:
- `vrp_strategy` — sells straddles/strangles when IV >> RV
- `protective_put_strategy` — buys puts to hedge equity portfolio
- Both read from `options_chain.json` for strike selection
- **Files**: `ocaml/bin/main.ml`, respective strategy files

## Phase 3: Vol Surface + Greeks Hedging (Day 4-7)

### 3.1 Live Vol Surface Calibration
- Python fetches full options chain → passes to OCaml via IPC
- OCaml fits SVI surface to market IVs
- Identifies rich/cheap options relative to the surface
- Strategies use surface for strike selection (not just delta)
- **Files**: `ocaml/lib/pricing/svi.ml`, `ocaml/lib/ipc/bridge.ml`

### 3.2 Portfolio-Level Greeks Dashboard
- OCaml computes aggregate: total delta, gamma, vega, theta
- Writes to `/tmp/sibyl-dx/portfolio_greeks.json`
- Dashboard displays real-time Greeks
- **Files**: `ocaml/lib/risk/greeks_risk.ml`, `src/sibyl/monitoring/ops_dashboard.py`

### 3.3 Automated Delta Hedging
- Now that options positions exist, `delta_hedge` strategy has work to do
- Hedges with SPY shares on Alpaca when |portfolio delta| > threshold
- Config: `hedge_tolerance = 0.10`, `rebalance_interval_s = 300`
- **Files**: `ocaml/lib/trading/delta_hedge.ml`, config

## Phase 4: Strategy Composite + Paper Soak (Week 2-3)

### 4.1 Multi-Strategy Mode
- New config section `[strategies]` with booleans for each active strategy
- Composite strategy in `main.ml` runs multiple strategies per cycle
- Each strategy has its own position limits and risk budget
- Priority: CSP → Iron Condor → VRP → Delta Hedge (auto)

### 4.2 Backtesting Framework for Options
- Record all trades to JSONL with full Greeks at entry
- Walk-forward replay with historical option prices
- P&L attribution: theta decay vs delta vs vega

### 4.3 30-Day Paper Soak
- Run all strategies simultaneously
- Target: positive P&L from theta decay
- Monitor: max drawdown < 10%, Greeks within limits

## Key Files

| File | Role |
|------|------|
| `scripts/options_chain_service.py` | NEW — fetches Alpaca chains → IPC |
| `ocaml/lib/ipc/bridge.ml` | Add `read_options_chain` |
| `ocaml/lib/trading/csp_strategy.ml` | Bypass ML signals, use chain data |
| `ocaml/lib/trading/iron_condor_strategy.ml` | 4-leg from chain data |
| `ocaml/bin/main.ml` | Wire iron_condor, vrp, protective_put |
| `src/sibyl/execution/options_proxy.py` | Multi-leg smart legger |
| `configs/paper_alpaca_delta_hedge.toml` | Strategy selection |

## Verification

After Phase 1:
- [ ] Options chain data flowing to IPC every 5 min
- [ ] OCaml CSP strategy finds at least 1 candidate
- [ ] First options order placed on Alpaca paper
- [ ] Dashboard shows options position

After Phase 2:
- [ ] Iron condor 4-leg order executed (all legs filled)
- [ ] VRP strategy evaluating vol spread
- [ ] Portfolio shows mixed options positions

After Phase 3:
- [ ] Vol surface fitted and displayed
- [ ] Portfolio Greeks computed and shown on dashboard
- [ ] Delta hedge auto-executing when |delta| > threshold

After Phase 4:
- [ ] 30 days of multi-strategy paper trading
- [ ] Positive P&L (net theta income > delta/vega losses)
- [ ] Ready for first real-money options trade ($500)
