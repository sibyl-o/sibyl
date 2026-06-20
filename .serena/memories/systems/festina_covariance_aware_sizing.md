# Festina covariance-aware name sizing (PR #991, 2026-06-18, main edeba84f)

★ live-money-path roadmap item. Adds a portfolio-variance penalty to the production
equity allocator so it diversifies away from correlated names.

## What shipped (ships DOUBLY DARK)
`ConvictionAllocator` (src/sibyl/trading/festina/allocator.py) SLSQP objective:
`maximize composites·w − turnover·‖w−prior‖₁ − λ·wᵀΣw`.
- Config `AllocatorConfig.covariance_penalty_lambda: float = 0.0` (mirrors `uncertainty_penalty_lambda`).
- `allocate(scores, *, sector_map=None, covariance={ticker:{ticker:cov}}|None)`.
- `_solve` adds `+λ·wᵀΣw` to neg_objective and `+2λΣw` to the gradient (symmetric Σ); convex (Σ PSD).
- INERT unless `λ>0 AND covariance supplied` — the prod caller (festina_cli plan_orders / festina-allocate)
  passes neither and there's NO config/TOML/CLI wiring to λ, so production is byte-identical until an
  operator enables it in-code. Verified by review + 2 dark tests.

## Fail-safe (`_aligned_covariance`)
Returns None (⇒ no penalty, size as today) — never a partial/wrong matrix — on: missing ticker/pair,
non-numeric (incl. bool-is-int), non-finite, OR non-PSD (min eigenvalue < −1e-8). The non-PSD guard
(from adversarial review) closes a "looks-successful-but-wrong" path: an indefinite Σ → non-convex QP →
SLSQP returns success with a concentrated wrong allocation.

## objective_value
Computed from the REPORTED (post-rounding) weights, so `objective_value == f(result.weights)` holds.

## Tests (27 in test_allocator.py)
dark (λ=0 / Σ=None identical), tilts-away-from-correlated-names (behavioral proof), incomplete-Σ
fail-safe, non-PSD fail-safe, constraints-preserved, config-validation, objective_value-with-penalty.

## Follow-up (PR2, NOT built)
Wire a real Σ into `festina/executor.py` (actually the caller is `festina_cli.py` plan_orders): reuse the
existing Ledoit-Wolf/shrinkage estimator (`hrp_allocator.py` / `portfolio_allocator.py`) over the
candidate universe's returns, set a tuned λ (start tiny), validate in the shadow portfolio, then
operator-enable. Same dark→validate→promote discipline. This is on the SIGNAL-BEARING equities surface
(unlike the parked crypto DL ladder).