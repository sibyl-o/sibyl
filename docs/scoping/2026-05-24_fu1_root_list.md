# FU1 Root Coverage — 2026-05-24

Companion to PR-1 of FU1 (futures specs expansion). Pins the canonical
inventory of futures roots Sibyl needs for Moskowitz-Ooi-Pedersen-style
TSMOM at Phase 2 scale.

ADR-003 refers to "the 58-future basket" from MOP 2012 §2 without
enumerating it. This doc enumerates the 35 roots that ship in the
substrate (PR-1) and 24 deferred roots (PR-2+).

## In the substrate (35 roots, all yfinance-covered)

| Root | Family | Exchange | yfinance | Status before PR-1 |
|---|---|---|---|---|
| ES, MES, NQ, MNQ, RTY, M2K | equity index | CME | `=F` | shipped (Phase 1) |
| YM, MYM | equity index | CBOT | `YM=F` | **added** — were in ROOT_TO_YF but missing from `futures_specs.json` |
| ZB, ZN, ZF, ZT | Treasuries | CBOT | `=F` | shipped (Phase 1) |
| VX, VXM | volatility | CFE | `^VIX` proxy | shipped (Phase 1) |
| CL, NG | energy core | NYMEX | `=F` | shipped (Phase 1) |
| GC, SI, HG | metals core | COMEX | `=F` | shipped (Phase 1) |
| 6E, 6J, 6B | FX core | CME | `=F` | shipped (Phase 1) |
| ZC, ZW, ZS, ZL, ZM | grain complex | CBOT | `=F` | **added** |
| 6A, 6C, 6S | FX cross | CME | `=F` | **added** |
| PL, PA | metals overlay | NYMEX | `=F` | **added** |
| HO, RB, BZ | energy overlay | NYMEX | `=F` | **added** |

## Deferred to PR-2 (~24 roots, yfinance-uncovered or ambiguous)

These need an alternate data source (IBKR historical bars, paid Polygon,
CME settlement files). PR-2 wires per-root fetch and the operator runs
the 252d backfill.

### Softs (ICE) — IBKR historical recommended
| Root | Family | IBKR contract |
|---|---|---|
| `KC` | Coffee | ICE/NYBOT, KC-FUT-MAR-26 etc. |
| `CC` | Cocoa | ICE/NYBOT |
| `SB` | Sugar #11 | ICE/NYBOT |
| `CT` | Cotton #2 | ICE/NYBOT |
| `OJ` | Orange Juice | ICE/NYBOT |

### Livestock (CME) — IBKR historical recommended
| Root | Family | IBKR contract |
|---|---|---|
| `LE` | Live Cattle | CME |
| `GF` | Feeder Cattle | CME |
| `HE` | Lean Hogs | CME |

### Interest rate complex
| Root | Family | Notes |
|---|---|---|
| `TN` | Ultra 10Y T-Note | CBOT — yfinance lacks `TN=F` |
| `UB` | Ultra T-Bond | CBOT — yfinance lacks `UB=F` |
| `SR3` | 3-Month SOFR | CME — successor to GE (Eurodollar, retired 2026) |

### FX cross extras
| Root | Family | Notes |
|---|---|---|
| `6N` | New Zealand Dollar | CME — yfinance carries no `6N=F` |
| `6M` | Mexican Peso | CME — yfinance flaky |
| `DX` | US Dollar Index | ICE/USDX — exists on yfinance as `DX-Y.NYB` (spot index, not future) |

### Other commodities
| Root | Family | Notes |
|---|---|---|
| `LBR` | Lumber | CME — limited yfinance history |
| `NKD` | Nikkei 225 | CME USD-denominated Japanese index |
| `EMD` | S&P MidCap 400 | CME |

### Crypto futures
| Root | Family | Notes |
|---|---|---|
| `BTC` | Bitcoin | CME — `BTC-USD` is spot, not the future |
| `MBT` | Micro Bitcoin | CME — needs fractional-multiplier infrastructure (per phase-0 spec doc) |
| `ETH` | Ether | CME |
| `MET` | Micro Ether | CME — fractional multiplier |

## Why ship 35 not 58 in the substrate

1. **yfinance is the only no-key data source we have today.** Adding spec
   entries for roots yfinance can't backfill means the operator hits the
   builder, gets empty parquets, and FuturesContractRegistry advertises
   roots that have no time series. False capability.
2. **PR-2 is the right gate for the next 24.** The IBKR historical bar
   path needs its own substrate (similar to FU2 chain-fetcher) plus a
   per-root contract-ID mapping. That's PR-1d-style work, not a config
   edit.
3. **MOP basket is a target, not a contract.** The paper achieves Sharpe
   ~1.2 with 58 instruments but the result degrades gracefully — 35
   well-covered instruments still produces a defensible vol-targeted
   portfolio with the multi-horizon signal blender of PR-3.

## Verification

```bash
# Confirm the registry loads all 35 families:
python -c "from sibyl.markets.futures_registry import FuturesContractRegistry; r = FuturesContractRegistry(); print(len(r._families))"
# Expected: 35

# Single-root smoke (Mac-OK, yfinance only, ~22 rows):
.venv/bin/python scripts/build_futures_continuous_parquet.py --roots ZC --lookback-days 30
```

## Critical files

- `configs/futures_specs.json` — extended +15 families
- `scripts/build_futures_continuous_parquet.py` — `ROOT_TO_YF` +13 entries (YM/MYM already present)
- `src/sibyl/markets/futures_registry.py` — `_business_day_before_15th` + `_last_business_day_of_prior_month` rule fns
- `tests/unit/markets/test_futures_specs.py` — spec count + ROOT_TO_YF/spec coverage parity
