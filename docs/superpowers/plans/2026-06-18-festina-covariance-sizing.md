# Covariance-aware Festina Name Sizing (λ·wᵀΣw)

> **For agentic workers:** add a covariance (name-correlation) penalty to Festina's `ConvictionAllocator` SLSQP. **Ships DARK** — inert unless `covariance_penalty_lambda > 0` AND a covariance matrix is supplied (doubly-safe). This PR is the allocator math only; wiring a real Σ estimator into the executor is a noted follow-up (PR2).

**Goal:** Let the conviction allocator account for name correlation so it doesn't over-concentrate in names that move together — maximize `composites·w − turnover·‖w−prior‖₁ − λ·wᵀΣw` instead of the correlation-blind linear objective.

**Why:** ★ live-money-path item (roadmap challenger backlog). The allocator currently sizes by conviction + caps but is blind to covariance, so two highly-correlated high-conviction names can both be sized large — a hidden concentrated bet. The penalty is the standard mean-variance shrinkage; at λ=0 it's exactly today's behavior.

**Architecture:** Mirror the existing `uncertainty_penalty_lambda` pattern (a λ-penalty defaulting to 0). Add an optional `covariance` arg to `allocate()`; build the aligned Σ for the candidate set; pass λ + Σ to `_solve`, which adds the convex quadratic term to the objective + gradient. Fail-safe: incomplete/absent Σ → no penalty.

---

### Task 1: Config knob

**File:** `src/sibyl/trading/festina/allocator.py` (`AllocatorConfig`)
- Add `covariance_penalty_lambda: float = 0.0` after `uncertainty_penalty_lambda`.
- `__post_init__`: `if self.covariance_penalty_lambda < 0: raise ValueError(...)` (mirror the uncertainty check).
- Docstring: "Coefficient λ ≥ 0 on the portfolio-variance penalty `wᵀΣw`. Default 0 = correlation-blind (today's behavior). Requires a covariance matrix passed to `allocate(covariance=...)`; absent → no penalty even if λ>0."

### Task 2: `_solve` — the quadratic term

**File:** same. `_solve(...)` gains `covariance: np.ndarray | None = None`, `covariance_penalty_lambda: float = 0.0`.
- Active iff `covariance is not None and covariance_penalty_lambda > 0`. Symmetrize defensively: `Sigma = 0.5 * (covariance + covariance.T)`.
- `neg_objective`: we minimize `−(score − turnover·L1 − λ·wᵀΣw)`, so **add** `+ λ · (w @ Sigma @ w)`.
- `neg_objective_grad`: gradient of `λ·wᵀΣw` is `2λ·Σw`, so **add** `+ 2 * λ * (Sigma @ w)`.
- The term is convex (Σ PSD) → still a convex QP; SLSQP handles it. Constraints unchanged.

```python
def neg_objective(w):
    score = float(composites @ w)
    pen = 0.0
    if turnover_penalty > 0:
        pen += turnover_penalty * float(np.sum(np.sqrt((w - prior) ** 2 + eps**2)))
    if cov_active:
        pen += covariance_penalty_lambda * float(w @ Sigma @ w)
    return -(score - pen)

def neg_objective_grad(w):
    grad = -composites.copy()
    if turnover_penalty > 0:
        diff = w - prior
        grad += turnover_penalty * (diff / np.sqrt(diff**2 + eps**2))
    if cov_active:
        grad += 2.0 * covariance_penalty_lambda * (Sigma @ w)
    return grad
```

### Task 3: `allocate` — accept + align Σ, fail-safe

**File:** same. `allocate(self, scores, *, sector_map=None, covariance=None)` where `covariance: Mapping[str, Mapping[str, float]] | None`.
- After `tickers` (the sorted candidate list) is built: if `config.covariance_penalty_lambda > 0 and covariance is not None`, build `Sigma` (n×n) aligned to `tickers`. If **any** candidate ticker is missing from `covariance` (or a pair entry missing) → log a warning and pass `Sigma=None` (FAIL-SAFE: no penalty rather than a wrong one). Else pass `Sigma` + λ to `_solve`.
- Reported `objective_value`: subtract `λ · wᵀΣw` when the penalty was active (so the reported score matches what was optimized) — compute from the final `weights` aligned to `Sigma`.

### Task 4: Tests

**File:** `tests/unit/trading/festina/test_allocator.py` (or the existing allocator test file)
- [ ] **Dark — λ=0:** passing a covariance changes nothing (weights byte-identical to no-covariance call). Regression guard.
- [ ] **Dark — Σ=None:** λ>0 but no covariance → identical to today.
- [ ] **Active — tilts away from correlated names** (the behavioral proof): 3 names, two of them highly correlated (ρ≈0.95) with equal high conviction + one uncorrelated lower-conviction name. With λ>0 the correlated pair's *combined* weight drops vs λ=0 (the allocator diversifies). Assert `w_corr_pair(λ>0) < w_corr_pair(λ=0)`.
- [ ] **Fail-safe — incomplete Σ:** covariance missing a candidate ticker + λ>0 → no penalty (weights == λ=0 case), no raise.
- [ ] **Constraints still hold** with the quadratic term: max_position, gross_exposure, sector caps all respected.
- [ ] **Config validation:** `covariance_penalty_lambda < 0` raises.
- [ ] **objective_value** reflects the penalty when active.

---

### After all tasks
- [ ] Heavy adversarial review (workflow). Lenses: (1) MATH — the QP term + gradient signs are correct (maximize conviction − variance ⇒ neg_objective adds +λwᵀΣw, grad adds +2λΣw); convexity (Σ PSD); (2) SHIPS-DARK — λ=0 OR Σ=None ⇒ byte-identical to today (the two dark tests prove it); (3) FAIL-SAFE — incomplete/asymmetric Σ never produces a wrong adjustment (symmetrize; fail to no-penalty on gaps); (4) NO live impact — `executor.py` doesn't pass `covariance` yet, so production is unchanged until PR2; (5) constraints preserved.
- [ ] `just pre-push`. PR + `just safe-merge`.

### Follow-up (PR2, noted not built)
Wire a real Σ into `festina/executor.py`'s `allocate(...)` call: reuse the existing Ledoit-Wolf/shrinkage estimator (`hrp_allocator.py` / `portfolio_allocator.py`) over the candidate universe's returns, and set a tuned `covariance_penalty_lambda` (start tiny, validate in the shadow portfolio). Operator-enabled after a soak — same dark→validate→promote discipline. Until then this PR is inert in production.
