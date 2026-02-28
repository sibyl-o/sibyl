# Phase 2: Production Alpha — Design

**Goal**: Wire 5 existing infrastructure components into production alpha-generating capabilities.

**Architecture**: Each item connects an already-implemented subsystem to the ML/allocation pipeline. Zero new external dependencies — just computation on existing data flows.

**Tech Stack**: Python (scipy for HRP clustering), OCaml (IPC writers), existing DirichletStacker/CryptoFeatureExtractor

---

## Items

### 1. Hierarchical Risk Parity (HRP)

HRP as alternative to BlackLitterman in `portfolio_allocator.py`. Uses hierarchical clustering on correlation matrix → recursive bisection for weight computation. No matrix inversion — numerically stable, works with singular covariance.

- Add `HRPAllocator` class alongside `BlackLittermanAllocator`
- Same interface: `allocate() → AllocationResult`, same persistence
- Config switch: `allocator: "bl" | "hrp"` (default BL for backward compat)
- Lopez de Prado's original algorithm (~80 LOC)

### 2. Adverse Selection Meta-Feature

Feed `AdverseSelectionAnalyzer`'s rolling 5m adverse selection into `DirichletStacker` as context meta-feature. High adverse selection → stacker down-weights primary ML model.

- Add `rolling_adverse_5m` to stacker context (alongside `hmm_regime`, `vol`)
- Persist rolling window of adverse selection scores
- Dependencies: `adverse-selection-cost` + `alpha-decay-monitor` (both implemented)

### 3. Dollar Bar Live Inference

Wire `DollarBarAggregator`'s 4 features into CryptoFeatureExtractor (currently not connected at all):
- `dollar_bar_duration_var` — information arrival irregularity
- `dollar_bar_volume_clock` — trades/sec in volume time
- `dollar_bar_return_autocorr` — lag-1 return correlation
- `dollar_bar_buy_imbalance` — sustained directional order flow

Add `dollar_bar_data` param to `extract()`. Training: compute from historical OHLCV. Live: feed from streaming aggregator.

### 4. OCaml Vol Regime Export

OCaml DX computes high-freq vol percentile from 2-min Deribit tick mid-prices. Export via IPC:
- OCaml: `vol_regime_writer.ml` → `/tmp/sibyl-dx/vol_regime.json`
- Python: `read_vol_regime()` in bridge, `VolRegimeIPC` in message.py
- 2 features: `ocaml_vol_regime`, `ocaml_vol_percentile`

### 5. OCaml Vol Arb Z-Score Export

OCaml SVI fitter z-scores showing market IV vs fitted surface dislocation:
- OCaml: `vol_arb_writer.ml` → `/tmp/sibyl-dx/vol_arb_status.json`
- Python: `read_vol_arb()` in bridge, `VolArbIPC` in message.py
- 2 features: `vol_arb_mean_zscore`, `vol_arb_net_skew`
- Depends on: `vol-surface-fitting` (implemented in DX Phase 12)

## Summary

| Item | New Features | Effort | Key Files |
|------|-------------|--------|-----------|
| HRP | 0 (portfolio) | ~100 LOC | portfolio_allocator.py, config |
| Adverse Selection Meta | 1 (stacker context) | ~40 LOC | dirichlet_stacker.py, model.py |
| Dollar Bars | 4 | ~60 LOC | extractor.py, trainer.py, model.py |
| OCaml Vol Regime | 2 | ~50+40 LOC | bridge.py, message.py, extractor.py, vol_regime_writer.ml |
| OCaml Vol Arb | 2 | ~40+30 LOC | bridge.py, message.py, extractor.py, vol_arb_writer.ml |

Feature count: 143 → 151 (+8). ~360 LOC production + ~300 LOC tests.
