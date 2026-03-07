# Session Handoff

## Last Completed (Crypto Alpha Overhaul, 2026-03-06)
- 10-step crypto pipeline overhaul across 3 workstreams (merge 2c1d5c5 + 5 fixup commits → d67fcf6)
- Execution: VPIN BVC side fix, zero-edge filter, paper resting orders (6¢ spread, 1¢ slippage), MakerTaker+Hawkes wiring, cycle summary logging
- Signal quality: NaN 4-tier audit (--nan-filter), edge residual target (--target-mode edge_residual), consensus selector (--consensus), vol-percentile regime fallback, HMM stability_check, 6 cross-domain econ features (164→170)
- Monitoring: /api/execution-quality endpoint (11 total), v14 config+script
- New modules: consensus_selector.py, vol_regime.py (in learning/)
- Prior: MLB v3 inference pipeline, economics FMP expansion, NHL audit, equities gap fill

## Uncommitted Work
- models/equities_v7* and v8/v9 directories (experimental model artifacts)
- reports/equities_hparam_sweep/ and equities_robustness_gate/ (experiment reports)
- scripts/ingest_insider_edgar.py (new script)
- .github/workflows/ci.yml (modified)

## What's Next
- Train crypto v14: `bash scripts/train_crypto_v14.sh` (edge_residual + consensus)
- Paper validate with configs/paper_crypto_v14.toml
- Ingest MLB boxscore data, train MLB v3 model
- Paper trading validation across all venues
- Install ib_async, set KRAKEN env vars, start IB Gateway paper

## Branch State
- On `main`, latest commit d67fcf6
- Python: 500 source files (452 Py + 39 R + 4 SQL + 5 Stan) + 34 deploy, 9925 unit + 113 integration tests
- Research registry: 193 items (171 implemented, 21 proposed, 1 superseded)
- OCaml: 74 lib + 72 test files, 943 tests across 70 suites