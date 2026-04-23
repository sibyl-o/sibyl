# RAFT Retrieval-Augmented Forecasting — Integration Plan

**Status:** Phase 1 (core library + tests) landed 2026-04-23. Phase 2-3
(trainer integration + live serving) deferred to next session.

## What shipped this session

- `src/sibyl/domains/equities/retrieval.py` — `RaftIndex` + `RaftRetriever`
  built on `faiss-cpu` (cosine via L2-normalized IndexFlatIP).
- `tests/unit/domains/equities/test_retrieval.py` — 8 tests covering
  NaN-drop, self-match, self-exclusion, hit-rate math, save/load.

## Remaining work (8-12 hours)

### Phase 2 — Index build pipeline (~3h)
1. New CLI: `sibyl equities build-raft-index --feature-matrix <...> --output models/raft_v1`.
2. Reads the v7 feature matrix (after Boruta prune) + realized 252d
   forward returns from `EquityDataStore`.
3. Excludes rows where the forward return hasn't elapsed yet
   (as_of > today - 252d).
4. Writes index.faiss + fwd_returns.npy + metadata.json to the output
   directory.

### Phase 3 — Trainer integration (~3-4h)
1. `EquitiesTrainerConfig` gets a new flag `use_retrieval_features: bool`
   (default False; promote to v7.5+ preset only).
2. In `trainer._build_feature_matrix()`:
   - Build the index from the training fold ONLY.
   - For each train row: call `retriever.retrieve(query, exclude_key=(ticker, dt))`.
   - For each val/test row: call without `exclude_key` (query is truly out-of-sample).
3. Add the 6 retrieval features to `features` dict (prefixed `retrieval_`).
4. Boruta will decide whether they survive; expected to be kept based on
   the Arik et al. paper.

### Phase 4 — Live serving (~1-2h)
1. `EquitiesPredictionModel.__init__` loads `models/raft_v1/` lazily.
2. `predict()` computes the query vector, retrieves, appends retrieval
   features before the LightGBM score call.
3. Fail-open: if the index is missing at inference, log warning and
   return NaN retrieval features (ranker handles via mean-impute).

### Phase 5 — Shadow comparison (~1-2h)
1. Train v7.6 with `use_retrieval_features=True` on the same window as
   v7.
2. Compare: IC, IC IR, hit rate, monotonicity on the 12-month test split.
3. Promote only if IC improves ≥ 0.01 AND IC IR ≥ 1.0.

## Expected lift

Paper: Arik et al. arXiv 2505.04163 — +0.01-0.02 Rank IC on multivariate.
Our universe: 460 tickers × ~2500 trading days × 97 features = ~1.15M
vectors. At float32 that's ~450 MB in memory — fits comfortably in GMK's
64 GB.

## Risks

1. **FAISS on ROCm**: `faiss-cpu` only; no GPU acceleration. At 1.15M
   vectors × 97 dim × 50-NN per query, CPU brute-force scan is ~2-5ms
   per query. For the Festina weekly cadence (~300 tickers × 1 query
   each) that's <2 seconds total — negligible.

2. **Temporal leakage**: if `build_raft_index` is called over a window
   that overlaps with the eventual test window, retrieval features
   leak future data into training. Phase 3 mitigates by training the
   index on the training fold only.

3. **Horizon-ahead forward returns**: the index needs realized T+252d
   returns to aggregate. At today = 2026-04-23, only data from before
   ~2025-08 has fully elapsed. Phase 2's cut-off filter handles this.

## Next session ticket

Run the remaining phases in sequence. Target: v7.6-raft trained + IC
compared vs v7 within one session (~6-9h).
