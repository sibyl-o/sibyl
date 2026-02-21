# Combinatorial Purged Cross-Validation

## Summary
Current temporal CV in Sibyl uses expanding windows (3-5 splits), which produces only a handful of backtest paths from the available history. CPCV generates all N-choose-K combinations of contiguous time segments as train/test splits, with purging (gap between train and test to prevent leakage) and embargo periods. With 6 segments and 2-fold testing, C(6,2)=15 paths; with 10 segments: C(10,2)=45 paths. This is the strongest overfitting diagnostic available.

## Key Paper
- "Backtest Overfitting in the ML Era" (Knowledge-Based Systems, 2024)
- de Prado, "Advances in Financial Machine Learning" (AFML) Ch. 12

## Why It Works for Sibyl
If model performance varies wildly across CPCV paths, the strategy is overfit — a few lucky expanding-window splits are hiding poor generalisation. CPCV surfaces this instability before deployment. The purge gap prevents information leakage across train/test boundaries, which is especially important for crypto where features like rolling volatility and momentum span multiple days.

## Implementation Sketch
```python
from itertools import combinations

class CPCVSplitter:
    def __init__(self, n_segments: int = 6, n_test_segments: int = 2, purge_gap: int = 5):
        self.n_segments = n_segments
        self.n_test = n_test_segments
        self.purge_gap = purge_gap

    def split(self, X, dates):
        segments = np.array_split(np.arange(len(X)), self.n_segments)
        for test_combo in combinations(range(self.n_segments), self.n_test):
            test_idx = np.concatenate([segments[i] for i in test_combo])
            train_segments = [i for i in range(self.n_segments) if i not in test_combo]
            train_idx = np.concatenate([segments[i] for i in train_segments])
            # Purge: remove train samples within purge_gap of test boundaries
            train_idx = self._purge(train_idx, test_idx)
            yield train_idx, test_idx
```

## Effort: Medium
- New file: `src/sibyl/domains/shared/cpcv.py` (CPCVSplitter class)
- Modify each trainer to accept a `cv_mode` parameter (`expanding` vs `cpcv`)
- CPCV mode used for diagnostics/research, expanding-window for production training
- No new dependencies (uses itertools + numpy)

## Expected Impact
- Reveals hidden overfitting that expanding-window CV misses
- Produces a distribution of backtest performance metrics (mean + std across paths) rather than a single number
- More reliable AUC and accuracy estimates — reduces the chance of deploying a lucky overfit
- Directly feeds the research registry benchmarks (`research/benchmarks/`)

## Sibyl-Specific Considerations
- Crypto: ~900 daily samples (2.5 years) — CPCV most valuable here due to limited data and high overfitting risk
- NFL: ~500 games/year over 5 seasons (~2500 samples) — CPCV provides strong diagnostic value
- MLB: ~2400 games/year — more data, but CPCV still useful for pitcher-specific models
- Temporal ordering must be preserved — segments are contiguous time blocks, not random shuffles
- `purge_gap` should match the longest lookback window in the feature set (e.g., 20 days for 20-day momentum)
- Code targets: new `src/sibyl/domains/shared/cpcv.py` + all three trainers (`crypto`, `nfl`, `mlb`)
- NHL trainer should also adopt CPCV once the shared splitter exists
