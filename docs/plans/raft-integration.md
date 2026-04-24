# RAFT Retrieval-Augmented Forecasting — Integration Plan

**Status:** Phases 1–3 shipped 2026-04-23.
- Phase 1 (core library): `RaftIndex` + `RaftRetriever` + 8 tests.
- Phase 2 (build pipeline): `scripts/build_raft_index.py`.
- Phase 3 (trainer adapter): `RetrievalAdapter.load_or_none(path)` +
  `adapter.query(ticker, as_of, feature_vector, exclude_self)` + 5 tests.
  Config flags on `EquitiesTrainerConfig`: `use_retrieval_features`,
  `retrieval_index_path`, `retrieval_k`.

Phases 4–5 (trainer-loop integration + shadow validation) deferred to
next session — requires a pytest run with full feature matrix that
might be > the 5-minute ceiling we keep for test runs.

## What shipped this session

- `src/sibyl/domains/equities/retrieval.py` — `RaftIndex` + `RaftRetriever`
  built on `faiss-cpu` (cosine via L2-normalized IndexFlatIP).
- `tests/unit/domains/equities/test_retrieval.py` — 8 tests covering
  NaN-drop, self-match, self-exclusion, hit-rate math, save/load.

## Remaining work (8-12 hours)

### Phase 2 — Index build pipeline ✅ SHIPPED
`scripts/build_raft_index.py`:
- Reads `feature_names.json` from the source model dir (pins column set).
- Rebuilds the feature matrix via `EquitiesModelTrainer._build_feature_matrix()`.
- Filters to `[--min-as-of, --max-as-of]`. Default max is today − horizon
  so no row leaks its own forward-return horizon.
- Writes `index.faiss` + `fwd_returns.npy` + `metadata.json`.
- Fails loudly if `faiss-cpu` isn't installed.

Typical invocation:
```bash
uv run python scripts/build_raft_index.py \
  --model-dir models/equities_v7 \
  --output models/raft_v1 \
  --horizon-days 252 \
  --min-as-of 2020-01-01
```

### Phase 3 — Trainer adapter ✅ SHIPPED (config + helper; loop-integration deferred to Phase 4)
- `EquitiesTrainerConfig.use_retrieval_features` (default False).
- `EquitiesTrainerConfig.retrieval_index_path` = "models/raft_v1".
- `EquitiesTrainerConfig.retrieval_k` = 50.
- `src/sibyl/domains/equities/retrieval_adapter.py`:
  - `RetrievalAdapter.load_or_none(path)` — non-raising loader.
  - `adapter.query(ticker, as_of, feature_vector, exclude_self=True)`
    returns the 6 `retrieval_*` features as a dict ready to merge into
    the extract() output.

### Phase 4 — Trainer loop integration (~2h)
The config flag exists but the trainer doesn't yet read it. Needed:
1. In `trainer._build_feature_matrix`, after the main extract():
   ```python
   if cfg.use_retrieval_features:
       adapter = RetrievalAdapter.load_or_none(
           cfg.retrieval_index_path, k=cfg.retrieval_k
       )
       if adapter is not None:
           retrieval_feats = adapter.query(
               ticker=ticker, as_of=dt,
               feature_vector=features,  # the dict from extract()
               exclude_self=True,
           )
           features.update(retrieval_feats)
   ```
2. Run a tier-2 smoke test: train v7.6 on a small universe (~50 tickers)
   with `use_retrieval_features=True` and confirm the 6 `retrieval_*`
   columns show up in `feature_importance.json`.

### Phase 5 — Live serving (~1-2h)
1. `EquitiesPredictionModel.__init__` loads `models/raft_v1/` lazily.
2. `predict()` computes the query vector, retrieves, appends retrieval
   features before the LightGBM score call.
3. Fail-open: if the index is missing at inference, log warning and
   return NaN retrieval features (ranker handles via mean-impute).

### Phase 6 — Shadow comparison (~1-2h)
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
