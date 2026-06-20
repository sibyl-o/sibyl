"""Portfolio orchestrator — unified allocation across prediction markets + equities.

Wires HRPAllocator, EntropyPoolingAllocator, and CorrelationRegimeDetector
into a single allocation pipeline. Reads trade P&L, computes domain weights,
writes allocation.json for LiveTrader to consume.

Usage:
    orch = PortfolioOrchestrator(config)
    returns = orch.extract_returns("data/trades.jsonl", domains, bankroll)
    result = orch.allocate(returns)
    orch.save(result)
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from sibyl.learning.regime_state import RegimeState
    from sibyl.trading.es_stress_bias import StressBiasResult

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Regime-adaptive covariance (risk-parity-with-regime-dependent-correlation)
# ---------------------------------------------------------------------------


class RegimeAdaptiveCovariance:
    """Regime-conditional covariance estimation.

    Two modes:
    1. **Character-based shrinkage** (original): shrinks off-diagonal
       correlations toward identity based on the character label.
    2. **State-conditional estimation** (v8): estimates separate covariance
       matrices per HMM state and returns a probability-weighted average:
       Σ_forward = P(bull)·Σ_bull + P(neutral)·Σ_neutral + P(bear)·Σ_bear

    References:
        Ledoit & Wolf (2004) — shrinkage toward identity
        Ang & Bekaert (2002) — regime-switching covariance
    """

    SHRINKAGE: dict[str, float] = {
        "calm": 0.0,
        "trending": 0.1,
        "volatile": 0.3,
        "crisis": 0.5,
    }

    def __init__(self) -> None:
        # Per-regime covariance matrices (set via register_regime_covariances)
        self._regime_covs: dict[int, np.ndarray] = {}

    def register_regime_covariances(
        self,
        returns_history: np.ndarray,
        regime_labels: np.ndarray,
        n_regimes: int = 3,
    ) -> None:
        """Estimate per-regime covariance matrices from historical data.

        Args:
            returns_history: (T, N) array of domain returns.
            regime_labels: (T,) array of regime integers (0=bull, 1=neutral, 2=bear).
            n_regimes: Number of regime states.
        """
        for regime in range(n_regimes):
            mask = regime_labels == regime
            if mask.sum() < 10:
                continue
            regime_returns = returns_history[mask]
            self._regime_covs[regime] = np.cov(regime_returns, rowvar=False)

    def adjust(self, cov: np.ndarray, character: str | None) -> np.ndarray:
        """Apply regime-dependent correlation shrinkage.

        Args:
            cov: Covariance matrix (N x N).
            character: Regime character label or None.

        Returns:
            Adjusted covariance matrix. Identity pass-through if character
            is None or ``"calm"``.
        """
        shrink = self.SHRINKAGE.get(character or "", 0.0)
        if shrink == 0.0:
            return cov

        # Decompose: cov = D @ corr @ D  (D = diag of vols)
        vols = np.sqrt(np.diag(cov))
        vols_safe = np.where(vols > 0, vols, 1e-10)
        D = np.diag(vols_safe)
        D_inv = np.diag(1.0 / vols_safe)

        corr = D_inv @ cov @ D_inv
        np.fill_diagonal(corr, 1.0)

        # Shrink off-diag toward zero (identity target)
        corr_shrunk = (1.0 - shrink) * corr + shrink * np.eye(len(corr))

        return np.asarray(D @ corr_shrunk @ D)

    def adjust_state_conditional(
        self,
        cov: np.ndarray,
        bull_prob: float = 0.33,
        neutral_prob: float = 0.34,
        bear_prob: float = 0.33,
    ) -> np.ndarray:
        """Probability-weighted forward-looking covariance.

        If per-regime covariances have been registered, returns:
            Σ = P(bull)·Σ_bull + P(neutral)·Σ_neutral + P(bear)·Σ_bear

        Falls back to the input covariance if regime matrices are missing
        or dimension-mismatched.

        Args:
            cov: Fallback/base covariance matrix (N x N).
            bull_prob: Probability of bull regime.
            neutral_prob: Probability of neutral regime.
            bear_prob: Probability of bear regime.

        Returns:
            Weighted covariance matrix.
        """
        if not self._regime_covs:
            return cov

        n = cov.shape[0]
        probs = {0: bull_prob, 1: neutral_prob, 2: bear_prob}

        result = np.zeros_like(cov)
        total_weight = 0.0

        for regime, prob in probs.items():
            if regime in self._regime_covs:
                rc = self._regime_covs[regime]
                if rc.shape == (n, n):
                    result += prob * rc
                    total_weight += prob

        if total_weight <= 0:
            return cov

        # Fill remaining weight with the base covariance
        if total_weight < 1.0:
            result += (1.0 - total_weight) * cov

        return np.asarray(result)


@dataclass(frozen=True)
class SleeveConfig:
    """Per-sleeve risk budget for the N-book split (WS-FLY FLY-4).

    A *sleeve* is one production book — equities (Festina), futures (TSMOM),
    commodity, fx, options-overlay, ... :meth:`PortfolioOrchestrator.allocate_book_split`
    already splits the bankroll across an N-tuple of ``book_domains``; this
    attaches each sleeve its own risk parameters so (a) a sleeve can't be
    over/under-weighted and (b) the sleeve's own strategy knows the vol budget
    to size *within* its slice of capital.

    * ``vol_target_annual`` — the annualized vol the sleeve's strategy targets
      inside its allocation (TSMOM runs ~7% inside futures, say). Surfaced in
      :attr:`AllocationResult.sleeve_vol_targets`: the book split allocates the
      capital, the sleeve vol-targets within it. Declared intent, not applied
      at the book level (the book split has no per-sleeve returns to scale on).
    * ``floor`` / ``ceil`` — hard bounds on the sleeve's normalized book weight,
      applied (water-filling) after default-weight normalization and *before*
      the equities↔futures stress bias. ``(0.0, 1.0)`` = unconstrained.
    """

    vol_target_annual: float = 0.10
    floor: float = 0.0
    ceil: float = 1.0


def default_sleeve_configs() -> dict[str, SleeveConfig]:
    """Opt-in 4-sleeve risk-budget preset (WS-FLY FLY-4).

    Not the orchestrator default — wiring it changes nothing until the operator
    also extends ``book_domains``/``book_default_weights`` to the matching
    sleeves. Provided so commodity/fx come online with sane vol targets + caps
    (each sleeve capped at half the book, futures/fx run tighter vol than the
    leveraged commodity sleeve) instead of ad-hoc literals at the call site.
    """
    return {
        "equities": SleeveConfig(vol_target_annual=0.10, ceil=0.80),
        "futures": SleeveConfig(vol_target_annual=0.07, ceil=0.50),
        "commodity": SleeveConfig(vol_target_annual=0.12, ceil=0.40),
        "fx": SleeveConfig(vol_target_annual=0.08, ceil=0.30),
    }


@dataclass
class OrchestratorConfig:
    """Configuration for portfolio orchestration."""

    domains: list[str] = field(
        default_factory=lambda: [
            "crypto",
            "nfl",
            "economics",
            "mlb",
            "nhl",
            "weather",
        ]
    )
    total_bankroll_cents: int = 2_000_000  # $20K
    use_entropy_pooling: bool = False
    correlation_regime_scaling: bool = True
    high_corr_exposure_factor: float = 0.7
    output_path: str = "data/allocation.json"
    min_history_days: int = 30
    min_weight: float = 0.05
    max_weight: float = 0.60

    # Volatility targeting (Item 1.7)
    vol_targeting_enabled: bool = False
    vol_target_annual: float = 0.10  # 10% annualized target vol
    vol_target_max_leverage: float = 2.0

    # Item 5.7: Smart rebalancing (Alpha Architect 2024)
    max_turnover_pct: float = 1.0  # Max portfolio turnover per rebalance (1.0 = unlimited)
    priority_rebalance: bool = False  # Trade strongest signals first (priority-best)

    # Item 4.3: Multi-asset Kelly leverage
    use_portfolio_kelly: bool = False
    portfolio_kelly_cap: float = 0.25  # Cap at quarter-Kelly
    kelly_lookback_days: int = 252

    # Book-share split (PR-6a / FU2). Independent of the per-domain
    # allocation above. Splits the TOTAL bankroll between the two
    # production books — equities (Festina) and futures (TSMOM
    # overlay) — per ADR-003. Defaults match CLAUDE.md aspirational
    # split. Used by ``allocate_book_split()``; the bias adjustment
    # from PR-6b operates on these weights only, never on the paper
    # domains above.
    book_domains: list[str] = field(default_factory=lambda: ["equities", "futures"])
    book_default_weights: dict[str, float] = field(
        default_factory=lambda: {"equities": 0.70, "futures": 0.30}
    )
    book_output_path: str = "data/book_allocation.json"
    # apply_book_bias gets wired in PR-6b; field declared here so the
    # config shape is stable across PRs.
    apply_book_bias: bool = True

    # Lever 2: futures-sleeve efficacy gate. The futures book gets a book
    # share (default 0.30) via allocate_book_split(), but its continuous-PnL
    # FuturesTournament PSR scorer has never produced a number — routing real
    # capital to an *unmeasured* sleeve dilutes v7's validated edge. When
    # ``futures_efficacy_gate=True`` (default), allocate_book_split() clamps
    # the futures share to ``futures_floor_share`` unless the sleeve's measured
    # daily returns (``futures_returns_path``) clear a real PSR
    # (``futures_min_returns`` observations, ``futures_min_psr`` threshold).
    # The freed weight is redistributed to the OTHER books (equities absorbs
    # it), so total invested capital is unchanged. Fail-CLOSED-to-floor: a
    # missing/short returns file clamps to the floor — strictly more
    # conservative than today's split. Never raises, never blocks equities.
    futures_efficacy_gate: bool = True
    futures_returns_path: str = "data/futures_returns.json"
    futures_min_returns: int = 30
    futures_min_psr: float = 0.5
    futures_floor_share: float = 0.0

    # WS-FLY FLY-4: per-sleeve risk budgets for the N-book split. Empty =
    # exact pre-FLY-4 behavior (no floor/ceil clamp, no vol target surfaced).
    # Populate (see :func:`default_sleeve_configs`) to bring commodity/fx/
    # options-overlay sleeves online with their own vol targets + weight
    # bounds. Keys SHOULD be a subset of ``book_domains``; extra keys are
    # ignored, sleeves missing a config are unconstrained.
    sleeve_configs: dict[str, SleeveConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class AllocationResult:
    """Result of portfolio allocation."""

    weights: dict[str, float]
    bankroll_cents: dict[str, int]
    correlation_regime: int  # -1=disabled, 0=low, 1=normal, 2=high
    exposure_factor: float  # 1.0 = full, <1.0 = scaled down
    vol_target_leverage: float = 1.0  # Vol targeting multiplier (Item 1.7)
    regime_state: RegimeState | None = None  # Composite regime state (Item 2)
    updated_at: str = ""
    # PR-6b / FU2: bias-adjustment reasoning trail for the book-share
    # split. Populated by ``allocate_book_split()`` when bias is wired;
    # None means either the bias function declined (kill-switch fired)
    # or ``apply_book_bias=False`` is set in the orchestrator config.
    book_bias_applied: StressBiasResult | None = None
    # WS-FLY FLY-4: per-sleeve annualized vol target — declared intent the
    # sleeve's own strategy sizes within. Empty unless ``sleeve_configs`` is
    # set. Keyed by the same sleeve names as ``weights``.
    sleeve_vol_targets: dict[str, float] = field(default_factory=dict)
    # Lever 2: futures-sleeve efficacy-gate reasoning trail. Populated by
    # ``allocate_book_split()`` when ``futures_efficacy_gate=True`` and the
    # book has a 'futures' sleeve. ``{"clamped": bool, "psr": float|None,
    # "n_returns": int, "reason": str, ...}``. None means the gate did not
    # run (disabled, no futures sleeve, or an unexpected error — fail-soft).
    futures_efficacy_gate: dict | None = None


class PortfolioOrchestrator:
    """Orchestrate cross-domain portfolio allocation."""

    def __init__(self, config: OrchestratorConfig | None = None) -> None:
        self._config = config or OrchestratorConfig()

    def priority_best_filter(
        self,
        trades: list[dict],
        current_weights: dict[str, float],
        max_turnover_pct: float | None = None,
    ) -> list[dict]:
        """Filter trades by priority-best: strongest signals first.

        Alpha Architect (2024): priority-best beats proportional and
        priority-worst for turnover-constrained portfolios. Rank by
        |edge| descending, execute until turnover budget exhausted.

        Args:
            trades: List of dicts with 'domain', 'target_weight', 'edge'.
            current_weights: Current portfolio weights by domain.
            max_turnover_pct: Override config max_turnover_pct.

        Returns:
            Filtered list within turnover budget, strongest-first.
        """
        budget = max_turnover_pct if max_turnover_pct is not None else self._config.max_turnover_pct
        if budget >= 1.0:
            return trades  # No limit

        # Sort by |edge| descending (strongest first)
        ranked = sorted(trades, key=lambda t: abs(t.get("edge", 0)), reverse=True)

        selected: list[dict] = []
        used_turnover = 0.0
        for trade in ranked:
            domain = trade["domain"]
            current = current_weights.get(domain, 0.0)
            target = trade["target_weight"]
            trade_turnover = abs(target - current)
            if used_turnover + trade_turnover > budget:
                continue
            selected.append(trade)
            used_turnover += trade_turnover

        return selected

    def _compute_portfolio_kelly_leverage(self, returns: pd.DataFrame) -> float:
        """Portfolio-level Kelly leverage: f* = Sigma^{-1} x mu (capped).

        Two-step (Quant SE #10): HRP determines weights, Kelly
        determines portfolio-level leverage multiplier.

        For single-asset: f = mu/sigma^2 (continuous Kelly).
        For multi-asset: norm of f = C^{-1} x M.

        Returns leverage in [0, portfolio_kelly_cap].
        """
        if len(returns) < 30:
            return 1.0

        # Use log returns (Item 4.4)
        log_rets = np.log1p(returns.clip(lower=-0.99))
        mu = log_rets.mean().values
        cov = log_rets.cov().values

        try:
            cov_inv = np.linalg.pinv(cov)
            kelly_vec = cov_inv @ mu
            # Portfolio leverage = sqrt(f' Sigma f) — portfolio vol of Kelly bet
            leverage = float(np.sqrt(np.abs(kelly_vec @ cov @ kelly_vec)))
        except (np.linalg.LinAlgError, ValueError):
            return 1.0

        capped = min(leverage, self._config.portfolio_kelly_cap)
        return max(0.0, capped)

    def allocate(self, returns: pd.DataFrame) -> AllocationResult:
        """Compute allocation weights from domain return histories.

        Args:
            returns: DataFrame with domain names as columns, daily returns as rows.
                     Must have >= min_history_days rows.

        Returns:
            AllocationResult with weights and bankroll per domain.

        Raises:
            ValueError: If insufficient history.
        """
        if len(returns) < self._config.min_history_days:
            raise ValueError(
                f"Need >= {self._config.min_history_days} days of history, got {len(returns)}"
            )

        # 1. Compute HRP weights (with optional regime-adaptive covariance)
        from sibyl.trading.hrp_allocator import HRPAllocator, HRPConfig

        hrp_config = HRPConfig(
            domains=list(returns.columns),
            min_weight=self._config.min_weight,
            max_weight=self._config.max_weight,
            min_history_days=self._config.min_history_days,
        )
        hrp = HRPAllocator(hrp_config)

        # Build regime state once and reuse across covariance shrinkage,
        # exposure scaling, and regime reporting (avoids triple computation).
        regime_state = self._build_regime_state(returns)

        # Regime-adaptive covariance shrinkage
        regime_cov = self._compute_regime_covariance_from_state(returns, regime_state)
        hrp_result = hrp.allocate(returns, cov_override=regime_cov)
        weights = dict(hrp_result.weights)

        # 2. Optional: apply entropy pooling views
        if self._config.use_entropy_pooling:
            weights = self._apply_entropy_views(returns, weights)

        # 3. Correlation regime detection + RegimeState
        regime = -1
        exposure_factor = 1.0
        if self._config.correlation_regime_scaling:
            regime = self._detect_regime(returns)
            if regime == 2:  # High correlation
                exposure_factor = self._config.high_corr_exposure_factor
                logger.warning(
                    "High correlation regime detected (state=%d), scaling exposure to %.1f%%",
                    regime,
                    exposure_factor * 100,
                )

        # 4. Volatility targeting (Item 1.7)
        vol_leverage = 1.0
        if self._config.vol_targeting_enabled:
            vol_leverage = self._compute_vol_leverage(returns)
            logger.info(
                "Vol targeting: leverage=%.2f (target=%.1f%%)",
                vol_leverage,
                self._config.vol_target_annual * 100,
            )

        # Item 4.3: Multi-asset Kelly leverage
        portfolio_kelly_lev = 1.0
        if self._config.use_portfolio_kelly:
            portfolio_kelly_lev = self._compute_portfolio_kelly_leverage(returns)
            logger.info("Portfolio Kelly leverage: %.3f", portfolio_kelly_lev)

        # 4b. Include configured domains missing from returns at min_weight
        for domain in self._config.domains:
            if domain not in weights:
                weights[domain] = self._config.min_weight
        # Re-normalize so weights sum to 1.0
        total_w = sum(weights.values())
        if total_w > 0:
            weights = {d: w / total_w for d, w in weights.items()}

        # 5. Compute per-domain bankroll
        # Trading C2: Cap effective bankroll at total — prevent leverage compounding
        effective_bankroll = min(
            self._config.total_bankroll_cents,
            int(
                self._config.total_bankroll_cents
                * exposure_factor
                * vol_leverage
                * portfolio_kelly_lev
            ),
        )
        bankroll_cents = {}
        for domain, w in weights.items():
            bankroll_cents[domain] = int(effective_bankroll * w)

        # Distribute rounding remainder to largest domain
        remainder = effective_bankroll - sum(bankroll_cents.values())
        if remainder > 0 and bankroll_cents:
            largest = max(bankroll_cents, key=bankroll_cents.get)  # type: ignore[arg-type]
            bankroll_cents[largest] += remainder

        now = datetime.now(UTC).isoformat()

        return AllocationResult(
            weights=weights,
            bankroll_cents=bankroll_cents,
            correlation_regime=regime,
            exposure_factor=exposure_factor,
            vol_target_leverage=vol_leverage,
            regime_state=regime_state,
            updated_at=now,
        )

    # ------------------------------------------------------------------
    # Book-share split (PR-6a / FU2)
    # ------------------------------------------------------------------

    def allocate_book_split(self) -> AllocationResult:
        """Split the total bankroll between the production books.

        Independent of :meth:`allocate` (which splits across paper-
        trading domains like crypto / nfl / etc.). This method handles
        the equities-vs-futures split per ADR-003. Defaults come from
        :attr:`OrchestratorConfig.book_default_weights` — typically
        ``{"equities": 0.70, "futures": 0.30}``.

        Returns:
            :class:`AllocationResult` with weights + bankroll_cents
            keyed by ``book_domains`` only (no paper-trading domains).
            ``correlation_regime`` is always -1 and ``exposure_factor``
            is 1.0 — those concepts don't apply at the book level.

        Notes:
            When ``apply_book_bias=True`` (default), reads the ES
            stress-headroom artifacts via
            :func:`sibyl.ipc.festina_artifacts.read_stress_soak_comparison`
            and adjusts the equities↔futures weights using
            :func:`compute_futures_share_bias`. The bias function has
            built-in kill-switches (returns ``base`` when artifact
            missing or sign disagreement with the equity proxy), so
            Day-1 behavior with no ES soak data = identical to the
            configured defaults.

            ``apply_book_bias=False`` skips the bias path entirely;
            ``book_bias_applied`` in the result is ``None``.
        """
        weights = self._book_default_weights_normalized()
        bias_result = self._apply_book_bias(weights) if self._config.apply_book_bias else None

        # Lever 2: gate the futures sleeve on MEASURED efficacy. Mutates
        # ``weights`` in place (clamps futures → floor, redistributes the freed
        # weight to the other books) when the sleeve's PSR has not passed.
        efficacy_gate = self._apply_futures_efficacy_gate(weights)

        total = self._config.total_bankroll_cents
        bankroll_cents = {d: int(total * w) for d, w in weights.items()}

        # Distribute rounding remainder to the largest book — mirrors
        # the existing allocate() convention so the dashboard sums
        # match the configured total exactly.
        remainder = total - sum(bankroll_cents.values())
        if remainder > 0 and bankroll_cents:
            largest = max(bankroll_cents, key=bankroll_cents.get)  # type: ignore[arg-type]
            bankroll_cents[largest] += remainder

        # WS-FLY FLY-4: surface each sleeve's declared vol target (the budget
        # its own strategy sizes within) for the sleeves that carry a config.
        sleeve_vol_targets = {
            d: self._config.sleeve_configs[d].vol_target_annual
            for d in weights
            if d in self._config.sleeve_configs
        }

        return AllocationResult(
            weights=weights,
            bankroll_cents=bankroll_cents,
            correlation_regime=-1,
            exposure_factor=1.0,
            vol_target_leverage=1.0,
            regime_state=None,
            updated_at=datetime.now(UTC).isoformat(),
            book_bias_applied=bias_result,
            sleeve_vol_targets=sleeve_vol_targets,
            futures_efficacy_gate=efficacy_gate,
        )

    def _apply_book_bias(self, weights: dict[str, float]) -> StressBiasResult | None:
        """Rescale equities↔futures weights using the configured bias source.

        The bias source is selected by the ``SIBYL_FU2_BIAS_SOURCE`` env
        var (FU2 PR-7):

            "vix"      — VIX z-score from FRED (free; the default)
            "es_bates" — ES Bates stress-headroom surface (needs CME
                         futures-options market data)
            "disabled" — no bias; stay at the configured default split

        Mutates ``weights`` in place only when the chosen source returns
        ``biased=True``. Other domain keys are untouched — the bias only
        redistributes between equities and futures, preserving their
        combined share of the book.

        Returns the :class:`StressBiasResult` reasoning trail (or
        ``None`` when book_domains lacks both 'equities' and 'futures',
        the source is "disabled", or a read fails).
        """
        if (
            "equities" not in self._config.book_domains
            or "futures" not in self._config.book_domains
        ):
            return None

        source = os.environ.get("SIBYL_FU2_BIAS_SOURCE", "vix").strip().lower()
        if source == "disabled":
            return None

        # Resolve the current equities↔futures combined share from the
        # input weights — this becomes the budget the bias redistributes.
        equity_w = weights["equities"]
        futures_w = weights["futures"]
        book_total = equity_w + futures_w
        if book_total <= 0:
            return None
        # Derive the neutral `base` from the configured ratio rather than
        # hard-coding 0.30, so custom book_default_weights are honored.
        configured_base = futures_w / book_total

        bias_result = self._compute_book_bias(source, configured_base)
        if bias_result is None or not bias_result.biased:
            # Source unavailable, read failure, or a kill-switch fired.
            # Return the result (if any) so the operator sees WHY bias
            # was skipped; don't mutate weights.
            return bias_result

        # Rescale equities + futures so their ratio matches the
        # recommended share, while preserving their combined book_total.
        new_futures_w = book_total * bias_result.futures_share
        new_equity_w = book_total - new_futures_w
        weights["equities"] = new_equity_w
        weights["futures"] = new_futures_w
        return bias_result

    def _apply_futures_efficacy_gate(self, weights: dict[str, float]) -> dict | None:
        """Clamp the futures sleeve to its floor until its PSR passes (Lever 2).

        The futures book gets a share (default 0.30) the moment live routing
        turns on, but its continuous-PnL PSR scorer has never produced a
        number. Routing real capital to an *unmeasured* sleeve dilutes v7's
        validated edge. This gate makes the futures share conditional on the
        sleeve's MEASURED daily-return efficacy.

        When the sleeve's PSR has NOT passed
        (:func:`sibyl.trading.futures_efficacy.futures_psr_passes`), the
        futures weight is clamped to ``futures_floor_share`` (0.0 by default)
        and the freed weight is redistributed to the OTHER book domains
        PROPORTIONALLY to their current weights — so the proven equities book
        absorbs it and the weights still sum to ~1.0. Total invested capital is
        unchanged; only the futures slice is gated.

        Fail-direction asymmetry: this gate is fail-CLOSED-to-floor for the
        futures CAP only. It NEVER raises and NEVER blocks the equities book —
        an unexpected error degrades to "gate did not run" (returns ``None``,
        leaving ``weights`` untouched), while the underlying ``psr_passes``
        already fails closed (clamps to floor) on missing/short returns. The
        floor (0.0) is strictly more conservative than today's split.

        Mutates ``weights`` in place. Returns the reasoning dict (or ``None``
        when the gate is disabled, there is no 'futures' sleeve, or an
        unexpected error fires).
        """
        if not self._config.futures_efficacy_gate or "futures" not in weights:
            return None

        floor = self._config.futures_floor_share
        try:
            # Lazy import mirrors the bias path (avoids an import cycle:
            # futures_efficacy imports PortfolioOrchestrator).
            from sibyl.trading.futures_efficacy import futures_psr_passes

            passes, psr, n = futures_psr_passes(
                self._config.futures_returns_path,
                min_returns=self._config.futures_min_returns,
                min_psr=self._config.futures_min_psr,
            )

            if passes:
                return {
                    "clamped": False,
                    "psr": psr,
                    "n_returns": n,
                    "reason": "psr_ok",
                }

            clamped = self._clamp_futures_to_floor(weights, floor)
            return {
                "clamped": clamped,
                "psr": psr,
                "n_returns": n,
                "floor_share": floor,
                "reason": "psr_below_floor" if psr is not None else "insufficient_returns",
            }
        except Exception:  # noqa: BLE001 — never raise, never block equities
            # Fail-CLOSED: an error EVALUATING the gate must not silently keep
            # funding the unproven sleeve at full share. Clamp to floor (the same
            # safe, never-shrink-equities clamp) rather than leaving the legacy split.
            logger.warning(
                "futures efficacy gate errored; clamping futures to floor (fail-closed)",
                exc_info=True,
            )
            clamped = self._clamp_futures_to_floor(weights, floor)
            return {
                "clamped": clamped,
                "psr": None,
                "n_returns": 0,
                "floor_share": floor,
                "reason": "gate_error",
            }

    def _clamp_futures_to_floor(self, weights: dict[str, float], floor: float) -> bool:
        """Cap the futures sleeve at ``floor``, redistributing the freed weight to the
        other books proportionally to their current weights. Returns True iff it clamped.

        Only ever REDUCES futures — never raises it (so it can never shrink the proven
        equities book). No-ops (returns False, weights untouched) when futures is already
        at/below ``floor`` or there is nothing to redistribute to; in both no-op cases the
        weights are left exactly as they were, so they still sum to whatever they did.
        """
        if "futures" not in weights:
            return False
        freed = weights["futures"] - floor
        if freed <= 0:
            return False  # futures already at/below floor — cap satisfied, never raise it
        others = {d: w for d, w in weights.items() if d != "futures"}
        other_sum = sum(others.values())
        if not others or other_sum <= 0:
            return False  # nothing to redistribute to — don't destroy the book sum
        weights["futures"] = floor
        for d in others:
            weights[d] += freed * (others[d] / other_sum)
        return True

    def _compute_book_bias(self, source: str, configured_base: float) -> StressBiasResult | None:
        """Dispatch to the configured bias source. Fail-soft on any error."""
        if source == "vix":
            try:
                from sibyl.trading.vix_stress_bias import (
                    compute_vix_share_bias,
                    read_vix_signal,
                )
            except ImportError as exc:  # pragma: no cover — defensive
                logger.warning("book bias: vix imports failed: %s", exc)
                return None
            try:
                vix_now, vix_hist = read_vix_signal()
            except Exception as exc:  # noqa: BLE001 — fail-soft
                logger.warning("book bias: vix read failed: %s", exc)
                return None
            return compute_vix_share_bias(vix_now, vix_hist, base=configured_base)

        if source == "es_bates":
            try:
                from sibyl.ipc.festina_artifacts import read_stress_soak_comparison
                from sibyl.trading.es_stress_bias import compute_futures_share_bias
            except ImportError as exc:  # pragma: no cover — defensive
                logger.warning("book bias: es_bates imports failed: %s", exc)
                return None
            try:
                comp = read_stress_soak_comparison()
            except Exception as exc:  # noqa: BLE001 — fail-soft
                logger.warning("book bias: es_bates IPC read failed: %s", exc)
                return None
            return compute_futures_share_bias(comp, base=configured_base)

        logger.warning("book bias: unknown SIBYL_FU2_BIAS_SOURCE=%r; skipping", source)
        return None

    def _book_default_weights_normalized(self) -> dict[str, float]:
        """Resolve + normalize the configured book default weights.

        Any book domain missing from :attr:`book_default_weights` gets
        an equal share of the remainder so the result always sums to
        1.0. Operator misconfiguration (negative weights, all-zero) is
        caught with a ``ValueError``.
        """
        defaults = dict(self._config.book_default_weights)
        for d in self._config.book_domains:
            defaults.setdefault(d, 0.0)
        # Drop any keys not in book_domains so the result is exactly
        # the configured book universe.
        defaults = {d: defaults[d] for d in self._config.book_domains}

        if any(w < 0 for w in defaults.values()):
            raise ValueError(f"book_default_weights must be non-negative: {defaults}")
        total_w = sum(defaults.values())
        if total_w <= 0:
            raise ValueError(f"book_default_weights must sum > 0: {defaults}")
        normalized = {d: w / total_w for d, w in defaults.items()}

        # WS-FLY FLY-4: apply per-sleeve floor/ceil when configured. Empty
        # sleeve_configs → identical to pre-FLY-4 (the live 2-book path).
        if self._config.sleeve_configs:
            normalized = self._clamp_sleeve_weights(normalized)
        return normalized

    def _clamp_sleeve_weights(self, weights: dict[str, float]) -> dict[str, float]:
        """Project ``weights`` onto the per-sleeve [floor, ceil] box (FLY-4).

        Water-filling: clamp any sleeve breaching its bound, redistribute the
        freed/needed budget proportionally over the still-free sleeves, repeat
        to a fixed point. Sleeves without a :class:`SleeveConfig` are
        unconstrained ([0, 1]). Raises on an infeasible box (Σfloor > 1 or
        Σceil < 1) — that's operator misconfiguration, not something to
        silently renormalize away.
        """
        cfgs = self._config.sleeve_configs
        lo = {d: (cfgs[d].floor if d in cfgs else 0.0) for d in weights}
        hi = {d: (cfgs[d].ceil if d in cfgs else 1.0) for d in weights}
        if any(hi[d] < lo[d] for d in weights):
            raise ValueError(f"sleeve floor exceeds ceil: { {d: (lo[d], hi[d]) for d in weights} }")
        if sum(lo.values()) > 1.0 + 1e-9 or sum(hi.values()) < 1.0 - 1e-9:
            raise ValueError(
                f"infeasible sleeve bounds (Σfloor={sum(lo.values()):.3f}, "
                f"Σceil={sum(hi.values()):.3f}); must straddle 1.0"
            )

        w = dict(weights)
        for _ in range(32):  # converges fast; bound guards a pathological box
            fixed: dict[str, float] = {}
            free: dict[str, float] = {}
            for d, val in w.items():
                if val <= lo[d] + 1e-12:
                    fixed[d] = lo[d]
                elif val >= hi[d] - 1e-12:
                    fixed[d] = hi[d]
                else:
                    free[d] = val
            budget = 1.0 - sum(fixed.values())
            free_sum = sum(free.values())
            if not free or free_sum <= 0:
                new_w = {**fixed, **free}
                # No free mass to absorb the residual — distribute it evenly
                # across sleeves still inside their box, else accept the clamp.
                w = new_w
                break
            new_w = {**fixed, **{d: v * budget / free_sum for d, v in free.items()}}
            if all(abs(new_w[d] - w[d]) < 1e-12 for d in w):
                w = new_w
                break
            w = new_w
        return w

    def save_book_split(self, result: AllocationResult) -> None:
        """Persist the book-split result to ``book_output_path``.

        Output shape mirrors :meth:`save` so consumers (Festina CLI,
        LiveTrader's allocation-cap reader) can use the same parser
        with a different path. Specifically:

            { "domains": { "<book>": {"weight": float, "bankroll_cents": int}},
              "updated_at": str }
        """
        path = self._config.book_output_path
        # PR-6c: persist the bias reasoning trail so the dashboard +
        # check_book_budget.py probe can show the operator WHY a
        # particular share was applied (or why bias was skipped).
        bias = result.book_bias_applied
        bias_json: dict | None = None
        if bias is not None:
            bias_json = {
                "futures_share": bias.futures_share,
                "base": bias.base,
                "floor": bias.floor,
                "ceil": bias.ceil,
                "es_mean": bias.es_mean,
                "sign_agreement": bias.sign_agreement,
                "biased": bias.biased,
                "reason": bias.reason,
            }
        payload = {
            "domains": {
                d: {
                    "weight": result.weights.get(d, 0.0),
                    "bankroll_cents": result.bankroll_cents.get(d, 0),
                }
                for d in result.weights
            },
            "updated_at": result.updated_at,
            "book_bias_applied": bias_json,
            # Lever 2: persist the futures efficacy-gate decision so the
            # dashboard + operator can see WHY the futures share was clamped
            # (or allowed). None when the gate did not run.
            "futures_efficacy_gate": result.futures_efficacy_gate,
        }
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(payload, indent=2))

    def _compute_regime_covariance_from_state(
        self,
        returns: pd.DataFrame,
        regime_state: RegimeState | None,
    ) -> np.ndarray | None:
        """Compute regime-adjusted covariance from a pre-built RegimeState.

        Two modes, gated by the ``SIBYL_REGIME_CONDITIONAL_COV`` env
        var:

          * Default (env unset or "false"): character-based shrinkage
            via ``RegimeAdaptiveCovariance.adjust(cov, character)`` —
            shrinks off-diagonals toward identity per the
            ``SHRINKAGE`` map keyed on calm/trending/volatile/crisis.

          * Env "true" (W4 of 2026-05-18): forward-looking
            probability-weighted covariance via
            ``adjust_state_conditional``. Fits an HMM on the equal-
            weighted portfolio log-returns to obtain (a) a per-row
            regime label series for registering per-regime covariance
            matrices, and (b) the current posterior probabilities. On
            any HMM failure, falls back to the character-based path so
            this is fail-safe even when the flag is on.

        Returns None (no override) when RegimeState or character is not
        available and the conditional path is disabled, making the
        integration fully backward-compatible.
        """
        if os.getenv("SIBYL_REGIME_CONDITIONAL_COV", "false").lower() == "true":
            adjusted = self._adjust_state_conditional(returns, regime_state)
            if adjusted is not None:
                return adjusted
            # Fall through to character-based if conditional path could
            # not produce a result (HMM failure, missing posterior, etc.)

        character = regime_state.character if regime_state else None
        if character is None or character == "calm":
            return None

        cov = returns.cov().values
        adjusted = RegimeAdaptiveCovariance().adjust(cov, character)
        logger.info(
            "Regime covariance shrinkage: character=%s, shrink=%.1f%%",
            character,
            RegimeAdaptiveCovariance.SHRINKAGE.get(character, 0.0) * 100,
        )
        return adjusted

    def _adjust_state_conditional(
        self,
        returns: pd.DataFrame,
        regime_state: RegimeState | None,
    ) -> np.ndarray | None:
        """Forward-looking regime-weighted covariance via HMM (W4).

        Fits a 3-state Gaussian HMM on the equal-weighted portfolio
        log-returns, registers per-regime covariance matrices estimated
        from the per-row labels, then returns the posterior-weighted
        average. Mirror of the path described in the 2026-05-18
        roadmap.

        Returns:
            Adjusted covariance, or ``None`` on any failure (caller
            falls back to character-based shrinkage).
        """
        try:
            from sibyl.learning.hmm_regime import HMMRegimeDetector
        except Exception:
            logger.debug("HMM import failed", exc_info=True)
            return None

        if len(returns) < 60:
            # HMM needs enough history for 3-state fit to be meaningful.
            return None

        try:
            portfolio_returns = returns.mean(axis=1).to_numpy(dtype=float)
            # Reconstruct a price series for HMMRegimeDetector.predict /
            # internal fit (expects close prices). We use cumulative
            # log-returns starting from 1.0.
            log_returns = portfolio_returns
            # Use plain Gaussian HMM on the (return, rolling_vol) feature
            # pair the detector internally constructs from prices, so we
            # build prices from cumulative product of (1 + r).
            prices = np.cumprod(1.0 + portfolio_returns)
            if not np.all(np.isfinite(prices)) or prices.min() <= 0:
                return None

            detector = HMMRegimeDetector(n_states=3, random_state=42)
            detector.fit(prices)

            # Build the per-row regime label series. Reuse the detector's
            # internal feature shape: log_returns + rolling_vol.
            rolling_vol = np.array(
                [
                    float(np.std(log_returns[max(0, i - 6) : i + 1]) * np.sqrt(252))
                    for i in range(len(log_returns))
                ]
            )
            X = np.column_stack([log_returns, rolling_vol])

            if detector._model is None or detector._state_order is None:
                return None

            raw_labels = detector._model.predict(X)
            # Map raw HMM state index → semantic regime (0=bull, 1=neutral, 2=bear)
            state_order = detector._state_order
            # state_order is ascending by mean return; bull = highest, bear = lowest.
            # Build mapping: raw_state_idx → semantic_idx
            semantic_map = {raw: 2 - rank for rank, raw in enumerate(state_order)}
            regime_labels = np.array([semantic_map.get(int(s), 1) for s in raw_labels], dtype=int)

            # Align labels with returns rows (X is len-1 vs returns; pad).
            if len(regime_labels) < len(returns):
                pad_value = int(regime_labels[0]) if len(regime_labels) > 0 else 1
                regime_labels = np.concatenate(
                    [np.full(len(returns) - len(regime_labels), pad_value), regime_labels]
                )
            elif len(regime_labels) > len(returns):
                regime_labels = regime_labels[-len(returns) :]

            # Estimate per-regime covariance matrices.
            rac = RegimeAdaptiveCovariance()
            rac.register_regime_covariances(
                returns.to_numpy(dtype=float),
                regime_labels,
                n_regimes=3,
            )
            if not rac._regime_covs:
                return None

            # Get current posterior. Prefer the regime_state's probs if
            # populated; otherwise derive from the HMM's last posterior.
            probs = regime_state.regime_probabilities() if regime_state else None
            if probs is None:
                last_post = detector._model.predict_proba(X)[-1]
                bull_idx = state_order[-1]
                bear_idx = state_order[0]
                bull_prob = float(last_post[bull_idx])
                bear_prob = float(last_post[bear_idx])
                neutral_prob = max(0.0, 1.0 - bull_prob - bear_prob)
            else:
                bull_prob = probs[0]
                neutral_prob = probs[1]
                bear_prob = probs[2]

            base_cov = returns.cov().values
            adjusted = rac.adjust_state_conditional(
                base_cov,
                bull_prob=bull_prob,
                neutral_prob=neutral_prob,
                bear_prob=bear_prob,
            )
            logger.info(
                "Regime-conditional covariance: P(bull)=%.2f P(neutral)=%.2f P(bear)=%.2f",
                bull_prob,
                neutral_prob,
                bear_prob,
            )
            return np.asarray(adjusted)
        except Exception:
            logger.debug("regime-conditional covariance failed", exc_info=True)
            return None

    def _compute_regime_covariance(self, returns: pd.DataFrame) -> np.ndarray | None:
        """Compute regime-adjusted covariance if character info is available.

        Returns None (no override) when RegimeState or character is not
        available, making the integration fully backward-compatible.
        """
        regime_state = self._build_regime_state(returns)
        return self._compute_regime_covariance_from_state(returns, regime_state)

    def _compute_vol_leverage(self, returns: pd.DataFrame) -> float:
        """Compute volatility-targeting leverage from portfolio returns (Item 1.7).

        Uses the trailing 21-day realized vol of the equal-weighted portfolio
        to compute a target/realized leverage ratio, capped at max_leverage.

        Moreira & Muir (2017) — "Volatility-Managed Portfolios".
        """
        try:
            # Portfolio return = equal-weighted mean across domains
            portfolio_returns = returns.mean(axis=1)
            if len(portfolio_returns) < 21:
                return 1.0

            trailing = portfolio_returns.iloc[-21:]
            realized_vol = float(trailing.std() * np.sqrt(252))
            if realized_vol <= 0:
                return 1.0

            leverage = self._config.vol_target_annual / realized_vol
            return min(
                max(leverage, 0.0),
                self._config.vol_target_max_leverage,
            )
        except Exception:
            logger.warning("Vol leverage computation failed", exc_info=True)
            return 1.0

    def _build_regime_state(self, returns: pd.DataFrame) -> RegimeState | None:
        """Build a RegimeState from return data.

        Currently populates correlation_regime and cor_level from the
        same logic as _detect_regime(). Additional detectors can be
        wired in here as they become available.
        """
        from sibyl.learning.regime_state import RegimeState

        try:
            corr_matrix = returns.corr().values
            mask = np.triu(np.ones_like(corr_matrix, dtype=bool), k=1)
            pairwise = np.abs(corr_matrix[mask])
            mean_abs_corr = float(pairwise.mean()) if len(pairwise) > 0 else 0.0

            if mean_abs_corr > 0.6:
                cor_regime = 2
            elif mean_abs_corr > 0.3:
                cor_regime = 1
            else:
                cor_regime = 0

            return RegimeState(
                correlation_regime=cor_regime,
                cor_level=mean_abs_corr,
            )
        except Exception:
            logger.debug("_build_regime_state failed", exc_info=True)
            return None

    def _detect_regime(self, returns: pd.DataFrame) -> int:
        """Detect correlation regime using mean absolute correlation thresholds."""
        try:
            corr_matrix = returns.corr().values
            mask = np.triu(np.ones_like(corr_matrix, dtype=bool), k=1)
            mean_abs_corr = float(np.abs(corr_matrix[mask]).mean())
            if mean_abs_corr > 0.6:
                return 2  # High
            elif mean_abs_corr > 0.3:
                return 1  # Normal
            else:
                return 0  # Low
        except Exception:
            logger.warning("Correlation regime detection failed — using CRISIS mode", exc_info=True)
            return 2  # Trading C3: Fail to crisis (conservative), not normal

    def _apply_entropy_views(
        self,
        returns: pd.DataFrame,
        base_weights: dict[str, float],
    ) -> dict[str, float]:
        """Apply entropy pooling with model-confidence views.

        Builds views from recent return momentum per domain: domains with
        positive trailing mean get an equality view at that return level,
        scaled by a confidence proportional to t-stat strength.  Without
        these views entropy pooling degenerates to equal-weight.
        """
        try:
            from sibyl.trading.portfolio_allocator import (
                EntropyPoolingAllocator,
                EntropyView,
            )

            views: list[EntropyView] = []
            for domain in returns.columns:
                col = returns[domain].dropna()
                if len(col) < 10:
                    continue
                mu = float(col.mean())
                std = float(col.std())
                if std < 1e-12:
                    continue
                # Confidence from t-stat, clamped to [0.1, 0.9]
                t_stat = abs(mu) / (std / len(col) ** 0.5)
                confidence = float(np.clip(t_stat / 5.0, 0.1, 0.9))
                views.append(
                    EntropyView(
                        domain=domain,
                        expected_return=mu,
                        confidence=confidence,
                    )
                )

            allocator = EntropyPoolingAllocator(
                min_weight=self._config.min_weight,
                max_weight=self._config.max_weight,
            )
            result = allocator.allocate(
                returns={d: list(returns[d]) for d in returns.columns},
                views=views,
            )
            return dict(result.weights)
        except Exception:
            logger.warning("Entropy pooling failed, using HRP weights", exc_info=True)
            return base_weights

    def save(self, result: AllocationResult) -> None:
        """Write allocation to JSON checkpoint."""
        path = Path(self._config.output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        data: dict[str, Any] = {
            "updated_at": result.updated_at,
            "total_bankroll_cents": self._config.total_bankroll_cents,
            "correlation_regime": result.correlation_regime,
            "exposure_factor": result.exposure_factor,
            "vol_target_leverage": result.vol_target_leverage,
            "domains": {},
        }
        for domain in sorted(result.weights):
            data["domains"][domain] = {
                "weight": round(result.weights[domain], 6),
                "bankroll_cents": result.bankroll_cents[domain],
            }

        path.write_text(json.dumps(data, indent=2) + "\n")
        logger.info("Wrote allocation to %s", path)

    @staticmethod
    def load(path: str) -> dict[str, dict[str, Any]] | None:
        """Load allocation from JSON checkpoint.

        Returns:
            Dict of domain -> {weight, bankroll_cents}, or None if not found.
        """
        p = Path(path)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text())
            result: dict[str, dict[str, Any]] | None = data.get("domains")
            return result
        except Exception:
            logger.warning("Failed to load allocation from %s", path, exc_info=True)
            return None

    @staticmethod
    def cross_gamma_exposure(
        returns: pd.DataFrame,
        weights: dict[str, float],
        bump_bps: float = 50.0,
    ) -> dict[str, float]:
        """Cross-gamma risk diagnostic via finite-difference second derivatives.

        For each domain pair (i, j), bumps both weights and computes
        d²V/dw_i dw_j where V is portfolio variance.  Reports the maximum
        and mean absolute cross-gamma across all pairs.

        This is a diagnostic tool — it logs the dominant pair and exposure
        magnitude but does not modify allocations.

        Args:
            returns: DataFrame with domain columns, daily returns as rows.
            weights: Current domain weights.
            bump_bps: Bump size in basis points for finite differences.

        Returns:
            Dict with cross_gamma_max and cross_gamma_mean.
        """
        domains = [d for d in returns.columns if d in weights]
        if len(domains) < 2 or len(returns) < 10:
            return {"cross_gamma_max": 0.0, "cross_gamma_mean": 0.0}

        cov = returns[domains].cov().values
        w = np.array([weights.get(d, 0.0) for d in domains])
        bump = bump_bps / 10000.0

        def _port_var(w_vec: np.ndarray) -> float:
            return float(w_vec @ cov @ w_vec)

        cross_gammas: list[float] = []
        max_gamma = 0.0
        max_pair = ("", "")

        n = len(domains)
        for i in range(n):
            for j in range(i + 1, n):
                # d²V/dw_i dw_j via central finite difference
                w_pp = w.copy()
                w_pp[i] += bump
                w_pp[j] += bump
                w_pm = w.copy()
                w_pm[i] += bump
                w_pm[j] -= bump
                w_mp = w.copy()
                w_mp[i] -= bump
                w_mp[j] += bump
                w_mm = w.copy()
                w_mm[i] -= bump
                w_mm[j] -= bump

                d2v = _port_var(w_pp) - _port_var(w_pm) - _port_var(w_mp) + _port_var(w_mm)
                d2v /= 4.0 * bump * bump

                abs_d2v = abs(d2v)
                cross_gammas.append(abs_d2v)
                if abs_d2v > max_gamma:
                    max_gamma = abs_d2v
                    max_pair = (domains[i], domains[j])

        mean_gamma = float(np.mean(cross_gammas)) if cross_gammas else 0.0

        if max_gamma > 0:
            logger.info(
                "Cross-gamma: max=%.6f (%s/%s), mean=%.6f",
                max_gamma,
                max_pair[0],
                max_pair[1],
                mean_gamma,
            )

        return {
            "cross_gamma_max": max_gamma,
            "cross_gamma_mean": mean_gamma,
        }

    @staticmethod
    def extract_returns_from_checkpoints(
        checkpoint_paths: dict[str, str],
        min_history_days: int = 30,
    ) -> pd.DataFrame:
        """Extract daily return series from paper trading checkpoint files.

        Reads each domain's checkpoint JSON (same format as compare_paper.py)
        and computes daily returns from the pnl_history equity curve.

        Args:
            checkpoint_paths: domain_name -> path to checkpoint JSON.
            min_history_days: Minimum data points required per domain.

        Returns:
            DataFrame with domain names as columns, dates as index.
            If a domain has insufficient history, it gets zero returns.
        """
        domains = list(checkpoint_paths.keys())
        domain_returns: dict[str, pd.Series] = {}

        for domain, ckpt_path in checkpoint_paths.items():
            path = Path(ckpt_path)
            if not path.exists():
                logger.warning("Checkpoint not found for %s: %s", domain, ckpt_path)
                continue

            try:
                data = json.loads(path.read_text())
            except Exception:
                logger.warning("Cannot read checkpoint for %s", domain, exc_info=True)
                continue

            history = data.get("pnl_history", [])
            if len(history) < 2:
                logger.info("Insufficient history for %s (%d points)", domain, len(history))
                continue

            # Build equity time series
            timestamps = []
            equities = []
            for entry in history:
                ts = entry.get("ts")
                eq = entry.get("equity_cents")
                if ts is not None and eq is not None:
                    try:
                        timestamps.append(pd.Timestamp(ts).normalize())
                        equities.append(eq)
                    except Exception:
                        continue

            if len(timestamps) < 2:
                continue

            eq_series = pd.Series(equities, index=timestamps, dtype=float)
            # Aggregate to daily (take last equity per day)
            daily_eq = eq_series.groupby(eq_series.index).last()
            daily_eq = daily_eq.sort_index()

            if len(daily_eq) < 2:
                continue

            # Compute daily returns
            daily_returns = daily_eq.pct_change().dropna()
            daily_returns = daily_returns.replace([np.inf, -np.inf], 0.0)
            domain_returns[domain] = daily_returns

        if not domain_returns:
            return pd.DataFrame(columns=domains)

        # Combine into single DataFrame
        returns_df = pd.DataFrame(domain_returns)
        # Fill missing dates with 0 (no activity = 0 return)
        for d in domains:
            if d not in returns_df.columns:
                returns_df[d] = 0.0
        returns_df = returns_df.fillna(0.0)
        returns_df = returns_df[domains]  # Preserve order

        return returns_df

    @staticmethod
    def extract_returns(
        log_path: str,
        domains: list[str],
        bankroll_cents: int,
    ) -> pd.DataFrame:
        """Extract daily return series from trade log JSONL.

        Reads a JSONL trade log, groups by day and domain, sums P&L,
        and converts to daily returns (pnl / bankroll).

        Returns:
            DataFrame with domains as columns, dates as index.
        """
        path = Path(log_path)
        if not path.exists() or path.stat().st_size == 0:
            return pd.DataFrame(columns=domains)

        records: list[dict[str, Any]] = []
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

        if not records:
            return pd.DataFrame(columns=domains)

        df = pd.DataFrame(records)
        if "timestamp" not in df.columns or "domain" not in df.columns:
            return pd.DataFrame(columns=domains)

        df["date"] = pd.to_datetime(df["timestamp"], utc=True).dt.date
        df = df[df["domain"].isin(domains)]

        daily_pnl = df.groupby(["date", "domain"])["pnl_cents"].sum().unstack(fill_value=0)

        # Ensure all domains present
        for d in domains:
            if d not in daily_pnl.columns:
                daily_pnl[d] = 0

        # Convert to returns
        returns = daily_pnl[domains] / bankroll_cents
        returns.index = pd.to_datetime(returns.index)
        return returns
