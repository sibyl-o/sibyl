# Target Permutation Feature Test

## Summary
For each feature, train the model on a permuted target to generate a null distribution of "random" importances. Compare each feature's real importance to its null distribution and assign a p-value: features whose real importance does not significantly exceed the null are provably noise. This replaces Sibyl's current arbitrary importance threshold with a statistically principled, distribution-free test that adapts to the specific model and dataset combination.

## Key Paper
- "Target Permutation Test for Statistical Significance of Feature Importance" (Electronics, 2025)

## Why It Works for Sibyl
Current feature pruning in Sibyl trainers uses a fixed threshold: keep features with importance above X, discard the rest. This threshold is arbitrary and does not account for the fact that on small datasets (NFL ~500 games, crypto ~900 samples), even noise features can accumulate non-zero importance just by chance. The permutation test corrects for this by explicitly modeling what "chance importance" looks like on the actual dataset size, making it far more conservative on small data and more permissive on large data where chance importances are lower.

## Implementation Sketch
```python
def target_permutation_test(model_cls, X, y, n_permutations=20):
    """Returns dict of feature_name -> p_value."""
    real_model = model_cls().fit(X, y)
    real_importance = real_model.feature_importances_

    null_importances = np.zeros((n_permutations, X.shape[1]))
    for i in range(n_permutations):
        y_perm = np.random.permutation(y)
        null_model = model_cls().fit(X, y_perm)
        null_importances[i] = null_model.feature_importances_

    p_values = {}
    for j, name in enumerate(X.columns):
        # Fraction of null importances >= real importance
        p_values[name] = np.mean(null_importances[:, j] >= real_importance[j])
    return p_values
```

## Effort: Low
- ~30 LOC, no new dependencies (XGBoost already required)
- Main cost is training N models: ~10 minutes for 20 permutations, ~50 minutes for 100
- Can parallelize permutation fits across CPU cores with `joblib.Parallel`
- Code targets: `shared/feature_testing.py` (new), `crypto/trainer.py` (replace threshold pruning with p-value pruning)

## Expected Impact
- More principled feature selection — removes noise features that survive current threshold by chance
- Smaller, cleaner feature sets that generalize better out of sample
- Reduced overfitting on small datasets (NFL, crypto) where chance importances are highest relative to real importances
- Directly integrates into existing training pipelines by replacing `_prune_features()` logic

## Sibyl-Specific Considerations
- With 20 permutations, minimum achievable p-value is 1/20 = 0.05; use 100 permutations for finer granularity (p_min = 0.01) at the cost of longer training time
- Can run during the training pipeline: replace current importance-threshold pruning in `crypto/trainer.py` and `mlb/trainer.py` with p-value pruning (keep features with p < 0.05)
- Complementary to Boruta-SHAP (also P1 in research registry): target permutation is simpler (no SHAP, no shadow features, ~30 LOC), Boruta-SHAP is more powerful (handles correlated features better via SHAP values)
- Recommended workflow: use target permutation as a fast first-pass filter, then Boruta-SHAP as confirmation on the surviving feature set
- The test is distribution-free — no assumptions about feature distributions, making it valid for Sibyl's mixed numeric/categorical-encoded features
- Save p-values as a model artifact alongside feature importances so feature selection decisions are auditable
- NFL application: with only ~500 training samples, chance importances are elevated — expect this test to be more aggressive than the current threshold, potentially pruning 10-20 additional features
