# Hierarchical Risk Parity (HRP) for Multi-Domain Portfolio

## Summary
Non-parametric portfolio allocation via hierarchical clustering + recursive bisection. Unlike Black-Litterman (requires covariance inversion) or Markowitz (ill-conditioned for small N), HRP is numerically stable, handles singular covariance matrices, and produces more diversified portfolios out-of-sample.

## Key Papers
- **Lopez de Prado 2016** — "Building Diversified Portfolios that Outperform Out-of-Sample" — https://doi.org/10.3905/jpm.2016.42.4.059
  - Algorithm: (1) Hierarchical clustering on correlation distance, (2) Quasi-diagonalize covariance, (3) Recursive bisection allocating inverse-variance to each branch
  - No matrix inversion → no numerical instability
  - Outperforms equal-weight, inverse-vol, and Markowitz in out-of-sample Sharpe

- **Ramirez-Carrillo et al. 2025** — "Hierarchical Risk Parity for Portfolio Allocation" — https://arxiv.org/abs/2509.03712
  - Validates HRP for multi-asset including crypto
  - Shows robustness under regime changes (critical for Sibyl's 6 heterogeneous domains)

## Why It Works for Sibyl
Sibyl's 6 domains (NFL, crypto, economics, MLB, NHL, weather) are fundamentally different asset classes with very different return distributions. The correlation matrix is small (6×6) but noisy — few overlapping trading periods, seasonal effects (sports domains trade only during seasons). Black-Litterman handles this via views, but its covariance estimate is still fragile.

HRP doesn't invert the covariance matrix at all. It uses hierarchical clustering to identify which domains are most similar (e.g., MLB and NHL might cluster together as sports; crypto and economics might cluster as macro-sensitive), then allocates risk inversely within each cluster branch.

## Implementation Sketch
```python
from scipy.cluster.hierarchy import linkage, to_tree
from scipy.spatial.distance import squareform

class HRPAllocator:
    def allocate(self, returns: pd.DataFrame) -> dict[str, float]:
        # 1. Correlation distance matrix
        corr = returns.corr()
        dist = ((1 - corr) / 2) ** 0.5

        # 2. Hierarchical clustering (single linkage on correlation distance)
        link = linkage(squareform(dist.values), method='single')
        sort_ix = self._get_quasi_diag(link)

        # 3. Recursive bisection
        weights = pd.Series(1.0, index=returns.columns)
        cluster_items = [returns.columns[i] for i in sort_ix]
        weights = self._recursive_bisect(returns, cluster_items)
        return weights.to_dict()

    def _recursive_bisect(self, returns, items):
        weights = pd.Series(1.0, index=items)
        if len(items) <= 1:
            return weights
        mid = len(items) // 2
        left, right = items[:mid], items[mid:]
        var_left = self._cluster_var(returns[left])
        var_right = self._cluster_var(returns[right])
        alpha = 1 - var_left / (var_left + var_right)
        weights[left] *= alpha
        weights[right] *= (1 - alpha)
        weights[left] *= self._recursive_bisect(returns, left)
        weights[right] *= self._recursive_bisect(returns, right)
        return weights
```

## Effort: Low (~300 LOC)
- New file: `src/sibyl/trading/hrp_allocator.py`
- Integrate: alongside `BlackLittermanAllocator` as alternative in `MultiDomainBacktester`
- Deps: scipy.cluster.hierarchy (already available)

## Expected Impact
- More robust cross-domain allocation than Black-Litterman (no covariance inversion)
- Handles seasonal domains (MLB/NHL/NFL only trade during seasons) gracefully
- Foundation for comparing BL vs HRP vs equal-weight in MultiDomainBacktester
