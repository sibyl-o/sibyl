"""Conviction-driven equity allocator for Festina.

Turns `dict[ticker, ConvictionScore]` into actionable target weights
under operator-chosen constraints. Without this, the gate's
HOLD/WATCH/TRIM/EXIT verdicts answer "should I trade this?" but not
"by how much?". The allocator answers the latter.

Design choices and tradeoffs:

- **Long-only**. Festina is a value-investing system per ADR-002 — no
  shorting. Weights ∈ [0, max_position]. Drops the variance-cone
  complexity that comes with allowing negative positions.
- **scipy SLSQP, not cvxpy**. cvxpy would be cleaner syntactically but
  adds a heavy dependency. The problem is a small QP (≤ 100 vars,
  linear constraints) — SLSQP solves it in <50ms and ships in scipy.
- **Cardinality + threshold as preprocessing**. The plan calls for
  a position-count cap and a min-conviction threshold. Both are
  cardinality-style constraints that would require MILP if embedded
  in the QP. Solved instead by filtering the candidate set up front
  (top-K by composite, drop below threshold). Marginally suboptimal
  but enormously simpler — and the QP itself is then convex with a
  unique solution.
- **Turnover penalty, not hard budget**. A hard turnover budget can
  make the problem infeasible (esp. when prior positions are now
  excluded by the threshold). Penalize ‖w − w_prev‖₁ instead — set
  λ_turnover high to mimic a hard budget effect, low to let the
  optimizer rebalance freely.
- **Sector neutrality is optional and per-sector**. Caller passes
  `sector_caps: dict[sector, max_pct]` rather than a global "neutral"
  flag — explicit beats implicit, and an operator can express "no
  more than 25% in Information Technology" without committing to
  matching a benchmark.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np

from sibyl.trading.festina import ConvictionScore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AllocatorConfig:
    """Constraint bundle for the optimizer.

    All weights are fractions in [0, 1]. Capital units are decided by
    the caller — the optimizer works in fractions; multiply by capital
    after the fact for dollar amounts.

    Attributes:
        max_position: Per-name cap. Default 5% — diversification floor
            that survives a single-name 50% drawdown without taking
            the portfolio below the typical risk-budget threshold.
        max_positions: Cardinality cap. Use `None` for no cap; otherwise
            the universe is preprocessed to the top-N by composite.
            Note: `0` raises ValueError (a "zero positions allowed" cap
            would always return empty). The CLI's `--max-positions 0`
            is a UI affordance that converts to `None` before reaching
            this config.
        min_conviction: Drop tickers with composite below this. Default 0.3.
            Setting this to 0 lets half the universe qualify on noise-driven
            positives alone (composite ≥ 0 covers ~50% of names in a
            symmetric distribution). 0.3 is the "meaningful conviction"
            floor that aligns with the operator gate's WATCH threshold —
            tickers below it should be traded only with explicit override.
        gross_exposure: Sum of weights. 1.0 = fully invested. Set <1.0
            for a cash buffer (e.g. 0.95 for 5% cash).
        sector_caps: Optional dict[sector, max_fraction]. Sectors absent
            from the dict are uncapped. Tickers without a sector mapping
            are routed to a synthetic "_unmapped" bucket.
        turnover_penalty: Coefficient on ‖w − w_prev‖₁ in the objective.
            0 = no penalty (free rebalancing); set higher (e.g. 0.5) to
            discourage churn. The objective is maximized, so the penalty
            is subtracted.
        prior_weights: Current portfolio weights for turnover calc.
            Default empty (assumes flat starting point — first allocation).
        uncertainty_penalty_lambda: Coefficient λ ≥ 0 on prediction uncertainty.
            Each name's effective conviction is shrunk to
            `composite / (1 + λ · uncertainty)` before exclusion gating and
            optimization, so a less-certain name gets less capital. Default 0.0
            ships the feature DARK — at λ=0 the shrink factor is exactly 1.0 and
            allocations are byte-identical to the uncertainty-unaware allocator.
            Uncertainty can only reduce a name's effective *conviction* (the factor
            is in (0, 1]), i.e. its relative priority in the fill — NOT necessarily
            its final weight: total gross and per-name caps are unchanged, so the
            freed budget is redistributed to more-certain names (a different name's
            weight can grow). It reallocates a fixed risk budget, it does not
            monotonically de-risk. Flip λ on only after walk-forward IC validation.
        covariance_penalty_lambda: Coefficient λ ≥ 0 on the portfolio-variance
            penalty `wᵀΣw` in the objective (correlation-aware sizing). Default 0.0
            ships the feature DOUBLY DARK — the penalty is added only when λ>0 AND a
            covariance matrix is supplied to `allocate(covariance=...)`; otherwise the
            allocator is byte-identical to its correlation-blind form. When active it
            discourages over-concentrating in names that move together (the standard
            mean-variance shrinkage). Σ is symmetrized defensively and the term is
            convex (Σ PSD). Flip λ on only after shadow-portfolio validation.

            Operator entry point: the `--covariance-lambda` flag on `sibyl festina
            allocate` / `sibyl festina execute` sets this AND builds a Ledoit-Wolf Σ
            from the held candidates' cached daily returns (`festina/covariance.py`,
            sourced from the local price store — no live fetch). Any data gap falls
            back to correlation-blind sizing. The effect needs allocator slack
            (max_position × max_positions > gross_exposure) AND a λ large enough to
            overcome conviction differences — calibrated λ≈100 at max_position 0.15;
            λ≳500 starts overriding conviction. Enable on the PAPER book first.
        mu_shrinkage: Coefficient k ∈ [0, 1] that pulls the (effective) conviction
            composites toward their cross-sectional mean before the objective:
            ``μ_shrunk = (1−k)·μ + k·mean(μ)``. k=0 (default) ships DARK — μ is
            untouched, byte-identical. k=1 flattens conviction entirely (all names
            equal → the book is then shaped only by the cap / gross / covariance /
            sector constraints). A James-Stein-style global flatten: it sizes LESS
            aggressively on the ranking, hedging a signal we don't fully trust (the
            #16 audit found the 10-source blend statistically unvalidated over its
            ~2-month history). Distinct from ``uncertainty_penalty_lambda``, which
            shrinks each name PER-NAME by its own uncertainty; this shrinks ALL names
            toward the common mean by one global factor.

            IMPORTANT — it only bites alongside a non-linear term: with a purely
            LINEAR objective + box constraints the solution is bang-bang (fill the
            top-composite names to the cap), and shrinkage preserves the ordering for
            k<1, so it leaves that corner solution unchanged. It reshapes the book only
            when a quadratic penalty is active — ``covariance_penalty_lambda`` (prod
            runs λ=100) or ``turnover_penalty`` — by scaling the conviction term DOWN
            relative to the penalty, tilting toward diversification. So it complements
            (does not replace) the covariance penalty: λ weights by correlation; k
            flattens the signal itself (even among uncorrelated names). Operator knob:
            ``--mu-shrinkage`` on `sibyl festina allocate` / `execute`. Enable on the
            PAPER book first; start small (≈0.2–0.4) and watch concentration.
        proportional_sizing_gamma: Coefficient γ ≥ 0 on a convex quadratic anchor
            ``γ·‖w − w_target‖²`` (subtracted from the objective) that pulls the book
            toward a CONVICTION-PROPORTIONAL target ``w_target ∝ composite`` (normalized
            to ``gross_exposure``, cap-clipped to ``max_position`` with the clipped-off
            mass greedily redistributed to still-uncapped names). γ=0 (default) ships
            the feature DARK — no anchor term is added and the allocation is
            BYTE-IDENTICAL to today's. The motivation: with a purely LINEAR objective +
            box constraints the solution is bang-bang — SLSQP pins every held name to
            ``max_position`` and the lowest-ranked names get whatever budget is left,
            so the realized weight std collapses to ~0 and v7's cross-sectional ranking
            is DISCARDED at the sizing stage. γ>0 breaks that equal-weight-at-cap
            corner: the identity-Hessian penalty is PSD, so the problem stays a convex
            QP with a unique solution, and the anchor tilts more capital toward
            higher-conviction names (conviction-monotone) while still respecting the
            cap / gross / sector constraints. Distinct from ``covariance_penalty_lambda``
            (which tilts by correlation) and ``mu_shrinkage`` (which flattens the signal):
            this one SHAPES the book toward the ranking itself. Operator knob:
            ``--proportional-gamma`` on `sibyl festina allocate` / `execute`. Per the
            ADR-002/005 PROMOTE asymmetry this changes live position sizing, so SOAK it
            on the PAPER book first before any production flip.
    """

    max_position: float = 0.05
    max_positions: int | None = None
    min_conviction: float = 0.3
    gross_exposure: float = 1.0
    sector_caps: dict[str, float] = field(default_factory=dict)
    turnover_penalty: float = 0.0
    prior_weights: dict[str, float] = field(default_factory=dict)
    uncertainty_penalty_lambda: float = 0.0
    covariance_penalty_lambda: float = 0.0
    mu_shrinkage: float = 0.0
    proportional_sizing_gamma: float = 0.0

    def __post_init__(self) -> None:
        if not 0 < self.max_position <= 1:
            raise ValueError(f"max_position must be in (0, 1], got {self.max_position}")
        if not 0 < self.gross_exposure <= 1:
            raise ValueError(f"gross_exposure must be in (0, 1], got {self.gross_exposure}")
        if self.max_positions is not None and self.max_positions <= 0:
            raise ValueError(f"max_positions must be positive or None, got {self.max_positions}")
        if self.turnover_penalty < 0:
            raise ValueError(f"turnover_penalty must be >= 0, got {self.turnover_penalty}")
        if self.uncertainty_penalty_lambda < 0:
            raise ValueError(
                f"uncertainty_penalty_lambda must be >= 0, got {self.uncertainty_penalty_lambda}"
            )
        if self.covariance_penalty_lambda < 0:
            raise ValueError(
                f"covariance_penalty_lambda must be >= 0, got {self.covariance_penalty_lambda}"
            )
        if not 0.0 <= self.mu_shrinkage <= 1.0:
            raise ValueError(f"mu_shrinkage must be in [0, 1], got {self.mu_shrinkage}")
        if self.proportional_sizing_gamma < 0:
            raise ValueError(
                f"proportional_sizing_gamma must be >= 0, got {self.proportional_sizing_gamma}"
            )
        for sector, cap in self.sector_caps.items():
            if not 0 < cap <= 1:
                raise ValueError(f"sector_caps[{sector!r}] must be in (0, 1], got {cap}")


@dataclass(frozen=True)
class AllocationResult:
    """Output of `ConvictionAllocator.allocate`.

    Attributes:
        weights: Final ticker → fraction (sums to <= gross_exposure).
            Tickers with weight rounded to 0 are omitted. The caller
            converts to dollar amounts by multiplying by total capital.
        excluded: Tickers that were considered but excluded, with reason.
            Reasons: "below_min_conviction", "non_positive_score",
            "below_max_positions_cutoff", "rounded_to_zero".
        sector_exposures: sector → realized fraction. Includes
            "_unmapped" for tickers without a sector.
        turnover: ‖w_new − w_prev‖₁ — sum of absolute weight changes.
        objective_value: The maximized objective at the reported weights —
            (μ-shrunk) composite · w − turnover_penalty · turnover −
            covariance_penalty_lambda · wᵀΣw −
            proportional_sizing_gamma · ‖w − w_target‖². Matches what the solver
            optimized.
        solver_status: scipy SLSQP status string. "success" or a failure
            reason; callers that auto-execute should check this.
    """

    weights: dict[str, float]
    excluded: dict[str, str]
    sector_exposures: dict[str, float]
    turnover: float
    objective_value: float
    solver_status: str


class ConvictionAllocator:
    """Long-only convex QP allocator driven by composite conviction scores.

    Usage:

        allocator = ConvictionAllocator(AllocatorConfig(max_position=0.08))
        result = allocator.allocate(
            scores={"AAPL": ConvictionScore(...), ...},
            sector_map={"AAPL": "Information Technology", ...},
        )
        for ticker, w in result.weights.items():
            print(f"{ticker}: {w:.2%}")
    """

    def __init__(self, config: AllocatorConfig | None = None) -> None:
        self.config = config or AllocatorConfig()

    def allocate(
        self,
        scores: dict[str, ConvictionScore],
        *,
        sector_map: dict[str, str] | None = None,
        covariance: Mapping[str, Mapping[str, float]] | None = None,
    ) -> AllocationResult:
        """Compute target weights from conviction scores.

        Args:
            scores: Ticker → ConvictionScore. The `composite` field drives
                sizing (positive = bullish; non-positive scores are excluded
                since this is a long-only allocator). The `uncertainty` field
                shrinks each name's effective conviction when
                `config.uncertainty_penalty_lambda > 0` (default 0 = ignored);
                see `_effective_composite`.
            sector_map: Optional ticker → sector. Only consulted if
                `config.sector_caps` is non-empty. Tickers missing from
                the map go into the "_unmapped" sector.
            covariance: Optional `{ticker: {ticker: cov}}` covariance mapping for
                correlation-aware sizing. Used only when
                `config.covariance_penalty_lambda > 0` AND every candidate ticker is
                present with finite, PSD entries; otherwise ignored (fail-safe to the
                correlation-blind allocation). See `covariance_penalty_lambda`.

        Returns:
            AllocationResult with weights, exclusions, sector exposures,
            turnover, and solver status.
        """
        sector_map = sector_map or {}
        candidates, excluded = self._select_candidates(scores)

        if not candidates:
            return self._empty_result(excluded)

        tickers = sorted(candidates)
        # Effective composite per candidate (post per-name uncertainty shrink).
        eff = {t: self._effective_composite(candidates[t]) for t in tickers}
        # μ-shrinkage (dark at k=0): pull composites toward their cross-sectional mean
        # so the book sizes less aggressively on a ranking we may not fully trust.
        # Applied to the SAME `eff` used by the reported objective_value below, so
        # `objective_value == f(weights)` still holds.
        k = self.config.mu_shrinkage
        if k > 0.0 and eff:
            mu_bar = sum(eff.values()) / len(eff)
            eff = {t: (1.0 - k) * v + k * mu_bar for t, v in eff.items()}
        composites = np.array([eff[t] for t in tickers], dtype=float)
        prior = np.array(
            [self.config.prior_weights.get(t, 0.0) for t in tickers],
            dtype=float,
        )

        # Conviction-proportional anchor (dark at γ=0): build a cap-clipped target
        # ∝ composite so the convex `γ·‖w − w_target‖²` penalty can break the
        # equal-weight-at-cap bang-bang and tilt the book toward v7's ranking. Only
        # built when γ>0 — at γ=0 nothing is passed and the allocation is unchanged.
        prop_gamma = self.config.proportional_sizing_gamma
        prop_target: np.ndarray | None = None
        if prop_gamma > 0:
            prop_target = _proportional_target(
                composites,
                max_position=self.config.max_position,
                gross_exposure=self.config.gross_exposure,
            )

        # Correlation-aware sizing: build Σ aligned to the candidate order. Fail-safe —
        # if λ=0, no covariance supplied, or Σ is incomplete for ANY candidate, pass
        # None (no penalty) rather than a partial/wrong matrix.
        sigma: np.ndarray | None = None
        if self.config.covariance_penalty_lambda > 0 and covariance is not None:
            sigma = _aligned_covariance(covariance, tickers)
            if sigma is None:
                logger.warning(
                    "covariance_penalty_lambda>0 but covariance is incomplete for the "
                    "candidate set (%d names) — sizing without the variance penalty.",
                    len(tickers),
                )

        w_opt, status = _solve(
            composites=composites,
            prior=prior,
            max_position=self.config.max_position,
            gross_exposure=self.config.gross_exposure,
            turnover_penalty=self.config.turnover_penalty,
            sector_caps=self.config.sector_caps,
            sector_for_index=[sector_map.get(t, "_unmapped") for t in tickers],
            covariance=sigma,
            covariance_penalty_lambda=self.config.covariance_penalty_lambda,
            proportional_target=prop_target,
            proportional_gamma=prop_gamma if prop_target is not None else 0.0,
        )

        weights: dict[str, float] = {}
        for ticker, w in zip(tickers, w_opt, strict=True):
            if w < 1e-6:
                excluded[ticker] = "rounded_to_zero"
                continue
            weights[ticker] = float(w)

        sector_exposures = _sector_exposures(weights, sector_map)
        turnover = _turnover(weights, self.config.prior_weights)
        objective_value = float(
            # Use the shrunk `eff` (not a fresh _effective_composite) so the reported
            # objective matches the one the solver optimized when mu_shrinkage > 0.
            sum(eff[t] * w for t, w in weights.items()) - self.config.turnover_penalty * turnover
        )
        # Subtract the variance penalty, computed from the REPORTED weights (aligned
        # to `tickers`, post rounding-to-zero) so `objective_value == f(weights)` holds
        # for any caller cross-checking it. The quadratic form sees only Σ's symmetric
        # part, so using the raw (un-symmetrized) sigma here is exact.
        if sigma is not None:
            w_masked = np.array([weights.get(t, 0.0) for t in tickers])
            objective_value -= float(
                self.config.covariance_penalty_lambda * (w_masked @ sigma @ w_masked)
            )
        # Subtract the conviction-proportional anchor from the REPORTED weights (aligned
        # to `tickers`, post rounding-to-zero) and the SAME `prop_target` the solver saw,
        # so `objective_value == f(weights)` still holds for any caller cross-checking it.
        if prop_target is not None and prop_gamma > 0:
            w_masked = np.array([weights.get(t, 0.0) for t in tickers])
            diff = w_masked - prop_target
            objective_value -= float(prop_gamma * (diff @ diff))

        return AllocationResult(
            weights=weights,
            excluded=excluded,
            sector_exposures=sector_exposures,
            turnover=turnover,
            objective_value=objective_value,
            solver_status=status,
        )

    def _select_candidates(
        self, scores: dict[str, ConvictionScore]
    ) -> tuple[dict[str, ConvictionScore], dict[str, str]]:
        """Apply the threshold + cardinality preprocessing (top-K by effective
        composite, drop below ``min_conviction`` / non-positive).

        Shared by :meth:`allocate` and :meth:`candidate_tickers` so both agree on
        exactly which names enter the QP. Returns ``(kept_candidates, exclusions)``
        where ``exclusions`` maps every dropped ticker to its reason.
        """
        excluded = self._initial_exclusions(scores)
        candidates = {t: s for t, s in scores.items() if t not in excluded}

        if self.config.max_positions is not None and len(candidates) > self.config.max_positions:
            sorted_candidates = sorted(
                candidates.items(),
                key=lambda kv: self._effective_composite(kv[1]),
                reverse=True,
            )
            keep = dict(sorted_candidates[: self.config.max_positions])
            for ticker in candidates:
                if ticker not in keep:
                    excluded[ticker] = "below_max_positions_cutoff"
            candidates = keep

        return candidates, excluded

    def candidate_tickers(self, scores: dict[str, ConvictionScore]) -> list[str]:
        """The tickers this allocator will actually weight, sorted (post threshold +
        cardinality filter).

        Lets a caller scope an expensive per-name covariance read to exactly the
        held set (≤ ``max_positions``) rather than the full candidate universe: the
        ``λ·wᵀΣw`` penalty only ever acts on weighted names, so building Σ over the
        universe is both wasteful and — at hundreds of names — rate-limit-prone.
        Returns ``[]`` when nothing clears the conviction gate.
        """
        return sorted(self._select_candidates(scores)[0])

    def _effective_composite(self, score: ConvictionScore) -> float:
        """Conviction shrunk by prediction uncertainty.

        Returns ``composite / (1 + λ · uncertainty)``. With λ=0 (the default)
        this is ``composite`` unchanged, so the allocator is byte-identical to
        its uncertainty-unaware form. Because uncertainty is a non-negative
        width and λ ≥ 0, the factor is in (0, 1] — a name can only be sized
        DOWN by being less certain, never up. Applied consistently to the
        exclusion gate, the max-positions cut, the optimizer objective, and the
        reported objective value so the whole allocation shares one notion of
        effective conviction.
        """
        lam = self.config.uncertainty_penalty_lambda
        if lam <= 0.0:
            return score.composite
        return score.composite / (1.0 + lam * max(0.0, score.uncertainty))

    def _initial_exclusions(self, scores: dict[str, ConvictionScore]) -> dict[str, str]:
        out: dict[str, str] = {}
        for ticker, score in scores.items():
            eff = self._effective_composite(score)
            if eff <= 0:
                # Long-only: a non-positive score has no place in the portfolio.
                out[ticker] = "non_positive_score"
            elif eff < self.config.min_conviction:
                out[ticker] = "below_min_conviction"
        return out

    def _empty_result(self, excluded: dict[str, str]) -> AllocationResult:
        return AllocationResult(
            weights={},
            excluded=excluded,
            sector_exposures={},
            turnover=_turnover({}, self.config.prior_weights),
            objective_value=0.0,
            solver_status="success",
        )


def _aligned_covariance(
    covariance: Mapping[str, Mapping[str, float]], tickers: list[str]
) -> np.ndarray | None:
    """Build the n×n covariance matrix aligned to ``tickers``, or ``None`` if incomplete.

    Fail-safe: returns ``None`` (⇒ caller skips the variance penalty entirely, rather
    than optimizing against a partial/degenerate matrix) when any candidate ticker is
    missing as a row, any ``(i, j)`` pair entry is missing/non-numeric, any value is
    non-finite, OR the (symmetrized) matrix is not positive semi-definite. The PSD
    check matters: an indefinite Σ makes ``wᵀΣw`` non-convex, and SLSQP would return
    ``success`` with a finite-but-WRONG (concentrated) allocation — so a degenerate
    estimator degrades to today's behavior instead of silently mis-sizing.
    """
    n = len(tickers)
    sigma = np.empty((n, n), dtype=float)
    for i, ti in enumerate(tickers):
        row = covariance.get(ti)
        if row is None:
            return None
        for j, tj in enumerate(tickers):
            v = row.get(tj)
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                return None
            sigma[i, j] = float(v)
    if not np.all(np.isfinite(sigma)):
        return None
    # PSD on the symmetric part (the only part the quadratic form sees). A valid
    # covariance has min eigenvalue ≥ 0; allow a tiny negative for float noise.
    sym = 0.5 * (sigma + sigma.T)
    if float(np.linalg.eigvalsh(sym).min()) < -1e-8:
        return None
    return sigma


def _solve(
    *,
    composites: np.ndarray,
    prior: np.ndarray,
    max_position: float,
    gross_exposure: float,
    turnover_penalty: float,
    sector_caps: dict[str, float],
    sector_for_index: list[str],
    covariance: np.ndarray | None = None,
    covariance_penalty_lambda: float = 0.0,
    proportional_target: np.ndarray | None = None,
    proportional_gamma: float = 0.0,
) -> tuple[np.ndarray, str]:
    """Solve the long-only allocator QP.

    Maximize  composites · w  −  turnover_penalty · ||w − prior||₁  −  λ_cov · wᵀΣw
              −  γ · ‖w − w_target‖²
    subject to:
        sum(w) == gross_exposure
        0 ≤ w_i ≤ max_position
        sum_{i ∈ sector S} w_i ≤ cap_S  (per sector with a cap)

    The L1 turnover term is non-smooth but small enough at the typical
    scales (≤ 100 vars) that SLSQP handles it via the smooth approximation
    `sqrt((w − prior)² + ε²)`. ε=1e-6 is small enough to not bias the
    solution and large enough to give SLSQP a usable gradient.

    The `γ · ‖w − w_target‖²` term is the conviction-proportional anchor (active
    only when `proportional_target is not None` AND `proportional_gamma > 0`). Its
    Hessian is `2γ·I` (PSD), so the problem stays a convex QP. `w_target` is the
    cap-clipped conviction-proportional vector built by the caller — see
    `_proportional_target`.
    """
    from scipy.optimize import minimize

    n = len(composites)
    if n == 0:
        return np.zeros(0), "success"

    # Initial guess must be feasible for SLSQP to handle equality + sector
    # constraints reliably. Naive equal-weight x0 violates sector caps
    # whenever a sector has many high-conviction names. Build x0 that
    # respects caps up front.
    x0 = _feasible_x0(
        n=n,
        max_position=max_position,
        gross_exposure=gross_exposure,
        sector_caps=sector_caps,
        sector_for_index=sector_for_index,
    )

    eps = 1e-6  # smoothing for L1 turnover

    # Correlation-aware variance penalty. Active only when both a covariance matrix
    # is supplied AND λ>0 (doubly dark). Symmetrize defensively so a slightly
    # asymmetric input can't make wᵀΣw mis-behave; a covariance matrix is PSD, so
    # the term is convex and the problem stays a convex QP.
    if covariance is not None and covariance_penalty_lambda > 0:
        sigma: np.ndarray | None = 0.5 * (covariance + covariance.T)
        cov_active = True
    else:
        sigma = None
        cov_active = False

    # Conviction-proportional anchor. Active only when both a target is supplied AND
    # γ>0 (dark at γ=0). The penalty is `γ·‖w − target‖²` — identity Hessian, PSD, so
    # the problem stays a convex QP with a unique solution.
    prop_active = proportional_target is not None and proportional_gamma > 0

    def neg_objective(w: np.ndarray) -> float:
        # Maximize composites·w − turnover·‖w−prior‖₁ − λ·wᵀΣw − γ·‖w−target‖²
        # ↔ minimize the negation.
        score = float(composites @ w)
        penalty = 0.0
        if turnover_penalty > 0:
            penalty += turnover_penalty * float(np.sum(np.sqrt((w - prior) ** 2 + eps**2)))
        if cov_active:
            penalty += covariance_penalty_lambda * float(w @ sigma @ w)
        if prop_active:
            d = w - proportional_target
            penalty += proportional_gamma * float(d @ d)
        return -(score - penalty)

    def neg_objective_grad(w: np.ndarray) -> np.ndarray:
        grad = -composites.copy()
        if turnover_penalty > 0:
            diff = w - prior
            grad += turnover_penalty * (diff / np.sqrt(diff**2 + eps**2))
        if cov_active:
            # d/dw (λ·wᵀΣw) = 2λ·Σw  (Σ symmetric).
            grad += 2.0 * covariance_penalty_lambda * (sigma @ w)
        if prop_active:
            # d/dw (γ·‖w−target‖²) = 2γ·(w−target).
            grad += 2.0 * proportional_gamma * (w - proportional_target)
        return grad

    # Inequality, not equality: when sector caps + max_position make
    # gross_exposure unreachable (e.g. 4 names × 10% cap = 0.40 max < 1.0
    # gross), an equality constraint makes the problem structurally
    # infeasible and SLSQP returns success=False — misleading any
    # downstream auto-executor that gates on solver_status. The linear
    # objective already incentivizes full investment, so SLSQP fills to
    # the ceiling whenever the constraint set permits.
    constraints: list[dict] = [
        {"type": "ineq", "fun": lambda w: float(gross_exposure - w.sum())},
    ]
    for sector, cap in sector_caps.items():
        idxs = [i for i, s in enumerate(sector_for_index) if s == sector]
        if not idxs:
            continue
        idxs_arr = np.array(idxs, dtype=int)
        # Capture by default-arg trick to avoid late-binding bug in lambdas.
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w, idxs=idxs_arr, cap=cap: float(cap - w[idxs].sum()),
            }
        )

    bounds = [(0.0, max_position)] * n

    result = minimize(
        neg_objective,
        x0,
        jac=neg_objective_grad,
        bounds=bounds,
        constraints=constraints,
        method="SLSQP",
        options={"maxiter": 200, "ftol": 1e-9},
    )

    # Clip tiny numerical violations of bounds. Don't rescale to hit
    # gross_exposure: rescaling silently breaks sector caps when the
    # constraint set makes gross unreachable (e.g. tech-cap=0.30 +
    # other-cap=0.50 = 0.80 < gross=1.0). Better to under-invest and
    # let the caller see the gap than to over-allocate to a sector.
    w = np.clip(result.x, 0.0, max_position)

    status = "success" if result.success else result.message
    return w, status


def _proportional_target(
    composites: np.ndarray,
    *,
    max_position: float,
    gross_exposure: float,
) -> np.ndarray:
    """Conviction-proportional target weights, cap-clipped to ``max_position``.

    Builds ``t = gross_exposure · composites / sum(composites)`` — the weight vector
    proportional to conviction that sums to ``gross_exposure`` — then CLIPS each name
    to ``max_position`` and greedily redistributes the clipped-off mass to the names
    still below their cap (same loop shape as :func:`_feasible_x0`). Clipping first
    matters: a raw ∝composite target can exceed the cap for the top name and pull the
    convex anchor OUTSIDE the feasible box, which would tilt the solution toward an
    infeasible point. The returned vector is always inside ``[0, max_position]`` and
    sums to ``min(gross_exposure, n · max_position)``.

    All candidates entering here are positive (the exclusion gate dropped non-positive
    scores), so ``sum(composites) > 0`` in practice; a non-positive sum (degenerate
    edge) falls back to an equal-weight cap-clipped target rather than dividing by zero.
    """
    n = len(composites)
    if n == 0:
        return np.zeros(0, dtype=float)
    total = float(composites.sum())
    if total <= 0:
        # Degenerate (shouldn't happen post-exclusion): fall back to equal weight.
        raw = np.full(n, gross_exposure / n, dtype=float)
    else:
        raw = gross_exposure * np.asarray(composites, dtype=float) / total
    # Clip to the per-name cap, then redistribute the clipped-off mass to names that
    # still have headroom — proportional within the remaining names so the target stays
    # conviction-tilted, bounded by the cap.
    t: np.ndarray = np.minimum(raw, max_position)
    for _ in range(n):  # at most n redistribution rounds
        leftover = min(gross_exposure, n * max_position) - t.sum()
        if leftover < 1e-12:
            break
        slack = max_position - t
        slots = np.where(slack > 1e-12)[0]
        if len(slots) == 0:
            break
        # Redistribute proportionally to the uncapped names' conviction so the leftover
        # preserves the ranking; fall back to equal split if their composites sum to 0.
        sub = composites[slots]
        sub_total = float(sub.sum())
        share = sub / sub_total if sub_total > 0 else np.full(len(slots), 1.0 / len(slots))
        t[slots] = np.minimum(t[slots] + leftover * share, max_position)
    return t


def _feasible_x0(
    *,
    n: int,
    max_position: float,
    gross_exposure: float,
    sector_caps: dict[str, float],
    sector_for_index: list[str],
) -> np.ndarray:
    """Build a starting point that respects max_position + sector caps.

    Algorithm:
    1. For each name, the per-name cap is min(max_position, sector_cap_per_name).
    2. Distribute gross_exposure greedily by allocating equal weight per
       slot, then redistributing leftover to slots not yet at their cap.

    The resulting point may not equal gross_exposure if the constraints
    make that target unreachable — in which case x0 is the maximum
    feasible mass and SLSQP will keep it there (the equality constraint
    will be slack but the bounds and sector caps are honored).
    """
    # Per-name effective cap: min of max_position and the sector's per-name
    # share. For uncapped sectors, the cap is just max_position.
    counts = {s: 0 for s in sector_caps}
    for s in sector_for_index:
        if s in counts:
            counts[s] += 1
    per_name_cap = np.empty(n, dtype=float)
    for i, sector in enumerate(sector_for_index):
        sector_cap = sector_caps.get(sector)
        if sector_cap is None or counts.get(sector, 0) == 0:
            per_name_cap[i] = max_position
        else:
            per_name_cap[i] = min(max_position, sector_cap / counts[sector])

    # Greedy fill: target equal weight, but bound each by per_name_cap.
    target = gross_exposure / n
    x = np.minimum(per_name_cap, target)
    # Try to redistribute leftover up to per-name caps.
    for _ in range(n):  # at most n redistribution rounds
        leftover = gross_exposure - x.sum()
        if leftover < 1e-12:
            break
        slack = per_name_cap - x
        slots = np.where(slack > 1e-12)[0]
        if len(slots) == 0:
            break
        add = leftover / len(slots)
        x[slots] = np.minimum(x[slots] + add, per_name_cap[slots])
    return x


def _sector_exposures(weights: dict[str, float], sector_map: dict[str, str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for ticker, w in weights.items():
        sector = sector_map.get(ticker, "_unmapped")
        out[sector] = out.get(sector, 0.0) + w
    return out


def _turnover(new: dict[str, float], prior: dict[str, float]) -> float:
    tickers = set(new) | set(prior)
    return float(sum(abs(new.get(t, 0.0) - prior.get(t, 0.0)) for t in tickers))
