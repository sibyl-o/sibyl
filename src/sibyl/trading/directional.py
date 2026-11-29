"""
Edge-based directional trading strategy for prediction markets.

Domain-agnostic: delegates contract parsing and probability estimation to
the DomainRegistry, which routes each contract to the correct domain plugin
(NFL, crypto, etc.). The strategy itself handles only domain-agnostic logic:

    contract_id
    → DomainRegistry.parse_contract()         → ContractMetadata
    → DomainRegistry.get_model_for_contract()  → PredictionModel
    → model.predict_full()                     → {probability, confidence, ...}
    → edge = model_prob - market_price
    → meta-labeling filter (trade quality gate)
    → Kelly sizing (position size)
    → Signal

Signal flow:
    MarketData update
    → Parse contract via registry (identifies domain + type)
    → Check cooldown (no spam)
    → Get model prediction (cached per cache_key with TTL)
    → Calculate edge in cents
    → If |edge| >= threshold:
        → Run meta-labeling quality filter
        → Calculate Kelly-optimal position size
        → Emit Signal for risk layer

Usage:
    from sibyl.trading.directional import DirectionalStrategy, DirectionalConfig
    from sibyl.domains.registry import DomainRegistry

    registry = DomainRegistry()
    registry.register(NFLDomainPlugin(model_dir="models/nfl_v3"))

    strategy = DirectionalStrategy(config=config, registry=registry)
    await strategy.on_start()
    signals = await strategy.on_market_data("KXSB-26-KC", market_data)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.base import PredictionRefusedError
from sibyl.execution.trade_executor import CostModel
from sibyl.learning.prob_convention import (
    ProbConvention,
    attestation_of,
    declare,
    directional_basis,
)
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.regime_tactics import RegimeExecutionTactics, RegimeTacticsConfig
from sibyl.trading.signal import REFUSED_FLATTEN_KEY, Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry
    from sibyl.risk.prediction_quality_gate import PredictionQualityGate

logger = logging.getLogger(__name__)

#: ``domains.weather.theta_serving.THETA_SERVED_KEY``, spelled here so the strategy does not
#: import the weather package (a test pins the two equal).
THETA_SERVED_KEY = "theta_served"


def compute_touchable_edge(model_prob_cents: int, bid_cents: int, ask_cents: int) -> int:
    """Signed gross edge vs the TOUCHABLE price (quote-fix, panel-mandated).

    Edge-vs-mid overstates edge by half the spread on every entry: you cannot
    trade at mid. The tradeable edges are

    - YES entry: ``model − ask`` (a YES buy pays the ask);
    - NO entry:  ``bid − model`` (a NO buy costs ``100 − bid`` and is worth
      ``100 − model`` ⇒ edge = ``bid − model``).

    Returned in the codebase's signed convention (positive → YES candidate,
    negative → NO candidate with magnitude = the NO edge). At most one side can
    be positive (bid <= ask); when the model sits INSIDE the spread both are
    non-positive and the result is 0 — no touchable edge on either side (this
    also drives the exit path's "no edge left" semantics honestly).
    """
    yes_gross = model_prob_cents - ask_cents
    no_gross = bid_cents - model_prob_cents
    if yes_gross > 0:
        return yes_gross
    if no_gross > 0:
        return -no_gross
    return 0


def _regime_state_throttle_enabled() -> bool:
    """SIBYL_REGIME_STATE_THROTTLE — overlay the nightly macro/credit/VIX regime
    onto the per-signal HMM Kelly throttle via ``adjust_from_state``. Dark by
    default; flag-off keeps the per-signal-HMM-only ``adjust()`` behaviour
    byte-identical. (workstream-4: the live consumer of the nightly regime.)"""
    import os

    return os.environ.get("SIBYL_REGIME_STATE_THROTTLE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


# Default production model directory (legacy — kept for config compat)
DEFAULT_MODEL_DIR = "models/production/game_outcome_v2"


@dataclass
class KellyConfig:
    """Kelly criterion sizing parameters."""

    kelly_fraction_cap: float = 0.25  # Max Kelly fraction (quarter-Kelly default)
    use_kelly_sizing: bool = True  # Size positions with Kelly criterion

    # Correlation-aware Kelly sizing
    # Group budget: max Kelly fraction for all contracts sharing an underlying
    # (e.g., all BTC binary contracts at different strikes)
    group_kelly_cap: float = 0.15
    # Portfolio budget: max effective Kelly allocation across all groups
    portfolio_kelly_cap: float = 0.25
    # Cross-group correlation (e.g., BTC/ETH ≈ 0.6-0.8)
    cross_group_correlation: float = 0.7

    # Vol-targeting overlay (Ch. 6.5, 151 Trading Strategies)
    # When > 0, scale Kelly size by vol_target / realized_vol (capped at 2x).
    # Keeps portfolio variance roughly constant across market regimes.
    # 0.0 disables vol-targeting.
    vol_target: float = 0.0

    # Baker-McHale shrinkage: effective sample size default when model
    # doesn't provide calibration_n or Venn-ABERS intervals.
    # 500 balances edge preservation vs. overconfidence: 5¢ edges keep
    # ~80% of Kelly (vs. only 20% at the old 2000 default).
    # Edges < 3¢ are still zeroed out (appropriate for thin edges).
    default_n_effective: float = 500.0

    # Cross-asset correlation scaling: when correlation exceeds threshold,
    # scale Kelly down linearly to min_scale at correlation=1.0.
    correlation_scale_threshold: float = 0.85
    correlation_min_scale: float = 0.3

    # Wasserstein-Kelly: DRO sizing (replaces fixed kelly_fraction_cap when enabled)
    use_wasserstein_kelly: bool = False
    wasserstein_default_radius: float = 0.05
    wasserstein_min_radius: float = 0.01

    # HMM regime-dependent Kelly caps: maps regime index (0=bear, 1=neutral,
    # 2=bull) to max Kelly fraction.  Enables sizing smaller in bear
    # regimes and larger in bull regimes for ~5-10% Sharpe improvement.
    # NB: the index convention is the detector's (0=bear..2=bull); a prior
    # default had these values inverted (bear getting the biggest cap).
    regime_kelly_caps: dict[int, float] | None = field(
        default_factory=lambda: {0: 0.15, 1: 0.25, 2: 0.33}
    )

    # Wasserstein-Kelly radius scaling per regime: maps regime index to
    # multiplier applied to the DRO radius (0=bear, 1=neutral, 2=bull).
    # Bear (0) = larger radius (more conservative), bull (2) = smaller (more
    # aggressive).  None = no scaling.
    regime_radius_multipliers: dict[int, float] | None = None


@dataclass
class ExitConfig:
    """Exit signal parameters."""

    enable_exits: bool = True  # Generate exit signals when edge reverses
    exit_edge_cents: int = 0  # Close when edge drops to this (0 = no edge left)
    stop_loss_cents: int = 0  # Exit if position loss exceeds this (0 = disabled)
    partial_exit_enabled: bool = False  # Enable graduated position exits
    partial_exit_edge_cents: int = 5  # Partial exit when edge drops below this

    # Dynamic exit: ramp up exit threshold near expiry
    dynamic_exit_enabled: bool = False  # Ramp up exit threshold near expiry
    dynamic_exit_ramp_hours: float = 24.0  # Hours before expiry to start ramping


@dataclass
class BiasConfig:
    """Favorite-longshot bias and YES/NO asymmetry correction."""

    # Favorite-longshot bias filter (Burgi, Deng & Whelan 2025)
    # Longshots (<15¢) have severe overpricing; require higher edge to trade.
    # Favorites (>85¢) are slightly underpriced; lower edge threshold acceptable.
    longshot_threshold_cents: int = 15  # Below this: penalize
    longshot_edge_multiplier: float = 2.0  # Multiply min_edge_cents by this for longshots
    favorite_threshold_cents: int = 85  # Above this: bonus
    favorite_edge_multiplier: float = 0.6  # Multiply min_edge_cents by this for favorites

    # 7-bucket price regime edge multipliers (Burgi et al. 2025 + 11K-match
    # empirical data from r/algobetting Acidic92 soft-book vs SBOBET study).
    # When non-empty, takes priority over longshot/favorite 2-threshold system.
    # Keys are "lo-hi" cent ranges, values are multipliers on min_edge_cents.
    price_bucket_edges: dict[str, float] = field(
        default_factory=lambda: {
            "0-5": 4.0,  # Extreme longshots: ~65% loss rate, severe overpricing
            "5-15": 2.2,  # Longshots: significant FLB, ~45% losses
            "15-30": 1.4,  # Low-mid: moderate overpricing
            "30-70": 1.0,  # Mid-range: standard (best-calibrated zone)
            "70-85": 0.6,  # Favorites: structurally underpriced per Burgi
            "85-95": 0.8,  # Strong favorites: slightly underpriced, thinner books
            "95-100": 1.5,  # Near-certainties: low liquidity, wide spreads, high cost
        }
    )

    # Per-domain bucket overrides: domain name -> bucket dict.
    # When a contract's domain matches, uses that domain's buckets instead of default.
    domain_price_bucket_overrides: dict[str, dict[str, float]] = field(default_factory=dict)

    # YES/NO asymmetry correction (Becker 2025)
    # YES at low prices is structurally disadvantaged; NO at high prices has structural edge.
    yes_lowprice_threshold_cents: int = 10  # YES below this requires extra edge
    yes_lowprice_edge_multiplier: float = 2.5  # YES edge multiplier at low prices
    no_highprice_threshold_cents: int = 90  # NO above this gets edge bonus
    no_highprice_edge_multiplier: float = 0.5  # NO edge multiplier at high prices


@dataclass
class MakerConfig:
    """Maker positioning parameters (Becker 2025)."""

    maker_enabled: bool = True
    maker_spread_threshold_cents: int = 4  # Post passively when spread >= this
    maker_offset_cents: int = 0  # Cents inside BBO (0 = at BBO)
    maker_max_wait_seconds: float = 60.0  # Cancel-replace timeout
    maker_requote_aggression_cents: int = 1  # Price improvement per requote
    maker_max_requotes: int = 3  # Max requotes before giving up


@dataclass
class CalibrationConfig:
    """Calibration regime gate parameters."""

    calibration_regime_filter: bool = False
    calibration_audit_path: str = ""  # Path to calibration audit JSON
    overconfident_scale: float = 0.5  # Scale quantity for overconfident buckets
    underconfident_scale: float = 0.5  # Scale quantity for underconfident buckets


@dataclass
class OverlayConfig:
    """Signal overlay and filter parameters."""

    # Options-divergence signal: use options-implied probability as a
    # secondary alpha source when it diverges significantly from the market
    # price.  Disabled by default — opt-in to avoid changing v6/v7 behavior.
    use_options_divergence: bool = False
    min_options_divergence_pct: float = 8.0  # Min divergence (pp) to act
    options_divergence_weight: float = 0.5  # How much to weight options signal

    # Settlement zone edge boost: increase edge near settlement for
    # high-confidence crypto predictions (SettlementRuleEngine, F2)
    use_settlement_boost: bool = False
    settlement_zone_hours: float = 4.0
    settlement_edge_boost: float = 0.5  # Max boost multiplier at settlement time

    # Expiry gamma scaling: reduce position near expiry to limit gamma risk
    # (binary contracts have extreme delta/gamma as TTE → 0).
    use_expiry_gamma_scaler: bool = False
    expiry_min_tte_hours: float = 1.0  # Hard block below this TTE
    expiry_ramp_start_hours: float = 24.0  # Start scaling at this TTE
    expiry_min_scale: float = 0.25  # Min scale at min_tte_hours

    # Event-driven calendar integration (F4)
    use_event_scaling: bool = False
    event_edge_multipliers: dict[str, float] | None = None  # Maps EventType name → edge multiplier
    event_cooldown_hours: float = 2.0  # Pause entry signals N hours after major event
    event_approach_boost: float = 0.2  # Boost edge by this factor when event approaching
    event_approach_hours: float = 4.0  # Hours before event to start approach boost

    # CUSUM structural break detection (G6): suppress new entries when a
    # change-point is detected in the contract's price series.
    use_cusum: bool = False
    cusum_threshold: float = 5.0  # Detection threshold (h)
    cusum_drift: float = 0.5  # Expected mean shift allowance (v)
    cusum_cooldown_seconds: int = 300  # 5 min pause after break

    # LaSCal label-shift recalibration (G7): Bayesian adjustment of model
    # probabilities when the deployment class prior drifts from training.
    # Target prior is estimated via EMA of observed market prices.
    use_lascal: bool = False
    lascal_source_prior: float = 0.5  # Training-time class prior P(Y=1)
    lascal_ema_alpha: float = 0.05  # EMA smoothing for target prior update

    # Sentiment contra-signal filter (G9): when sentiment contradicts the
    # model's predicted direction, scale down Kelly fraction to reduce
    # exposure during disagreement periods.  Disabled by default.
    use_sentiment_filter: bool = False
    sentiment_contra_scale: float = 0.5  # Scale Kelly by this when sentiment contradicts

    # Logit jump-diffusion: post-jump edge scaling (Task 6 execution wiring).
    # When enabled and logit_post_jump > 0.5, scale options_adjusted_edge down
    # to dampen signals immediately after detected jumps.
    use_logit_diffusion: bool = False
    logit_jump_scale: float = 0.5

    # PIN-based entry filtering: pause directional entries when the
    # probability of informed trading exceeds a threshold. Prevents
    # adverse selection by detecting toxic order flow.
    use_pin_filter: bool = False
    pin_pause_threshold: float = 0.40  # Pause when PIN > this

    # Weather NWP consensus Kelly scaling (Phase 2B): boost/reduce position
    # size based on GFS-ECMWF forecast agreement.  When NWP models agree
    # (disagreement < consensus_threshold), boost Kelly by consensus_scale.
    # When they disagree (> disagreement_threshold), reduce by disagreement_scale.
    use_weather_consensus: bool = False
    weather_consensus_scale: float = 1.5  # Multiplier when GFS/ECMWF agree
    weather_disagreement_scale: float = 0.5  # Multiplier when they disagree
    weather_consensus_threshold_f: float = 2.0  # Max disagreement for consensus boost
    weather_disagreement_threshold_f: float = 5.0  # Min disagreement for reduction


@dataclass
class RegimeConfig:
    """Regime execution tactics and volatility tracking parameters."""

    # Regime execution tactics (N2): multiplicative scaling of min_edge + kelly_cap
    # based on HMM regime state.  Complementary to regime_kelly_caps (absolute
    # caps): tactics adjusts first (multiplicative), then caps constrain (absolute min).
    use_regime_tactics: bool = True
    bull_min_edge_mult: float = 1.25
    neutral_min_edge_mult: float = 1.0
    bear_min_edge_mult: float = 0.75
    bull_kelly_scale: float = 0.8
    neutral_kelly_scale: float = 1.0
    bear_kelly_scale: float = 0.6
    unknown_regime_mult: float = 1.0
    unknown_kelly_scale: float = 1.0

    # VolatilityTracker: EWMA realized-vol from settlement P&L, reduces Kelly
    # when vol spikes above target.  Subscribes to SettlementBus.
    use_vol_tracker: bool = False
    vol_tracker_window: int = 50
    vol_tracker_halflife: float = 24.0
    vol_tracker_target_vol: float = 0.10
    vol_tracker_min_kelly_scale: float = 0.3


# Mapping from flat field names to (sub-config group, field name).
# Used by DirectionalConfig.__init__ for backward-compatible construction.
_FLAT_FIELD_MAP: dict[str, tuple[str, str]] = {}


def _build_flat_field_map() -> dict[str, tuple[str, str]]:
    """Build flat-field-name -> (group, field) mapping from sub-config dataclasses."""
    import dataclasses as _dc

    mapping: dict[str, tuple[str, str]] = {}
    for group_name, cls in [
        ("kelly", KellyConfig),
        ("exits", ExitConfig),
        ("bias", BiasConfig),
        ("maker", MakerConfig),
        ("calibration", CalibrationConfig),
        ("overlay", OverlayConfig),
        ("regime", RegimeConfig),
    ]:
        for f in _dc.fields(cls):
            mapping[f.name] = (group_name, f.name)
    return mapping


_FLAT_FIELD_MAP = _build_flat_field_map()

# Sub-config group name -> class mapping
_SUB_CONFIG_CLASSES: dict[str, type] = {
    "kelly": KellyConfig,
    "exits": ExitConfig,
    "bias": BiasConfig,
    "maker": MakerConfig,
    "calibration": CalibrationConfig,
    "overlay": OverlayConfig,
    "regime": RegimeConfig,
}


@dataclass
class DirectionalConfig(StrategyConfig):
    """Configuration specific to directional edge trading.

    Extends base StrategyConfig with edge thresholds and sizing parameters.
    Fields are organized into sub-config groups for clarity:
    - kelly: Kelly criterion sizing (caps, correlation, shrinkage, Wasserstein)
    - exits: Exit signal parameters (stop-loss, partial, dynamic)
    - bias: Favorite-longshot bias and YES/NO asymmetry correction
    - maker: Passive maker positioning
    - calibration: Calibration regime gate
    - overlay: Signal overlays and filters (options, settlement, expiry, events, etc.)
    - regime: Regime execution tactics and volatility tracking

    Backward compatible: flat field names (e.g. ``kelly_fraction_cap``) can
    still be passed as kwargs to ``__init__`` and are routed to the correct
    sub-config group.  Property accessors ensure ``config.kelly_fraction_cap``
    reads/writes are equivalent to ``config.kelly.kelly_fraction_cap``.
    """

    model_dir: str = DEFAULT_MODEL_DIR
    min_edge_cents: int = 5  # Higher than base (3) — directional needs more edge
    max_contracts_per_signal: int = 50  # Conservative for directional
    prediction_cache_seconds: int = 300  # Cache model predictions for 5 min
    use_meta_labeling: bool = True  # Filter trades through meta-label quality gate
    bankroll_cents: int = 100_000  # Default bankroll for sizing ($1,000)

    # Cost model: deduct transaction costs from edge before gating.
    # None = no cost deduction (legacy behavior).
    cost_model: CostModel | None = None

    # Diagnostic mode: log every signal evaluation with full context
    # (model_prob, market_price, edge, side, cost deduction, gating reasons).
    # Enable for specific domains to diagnose prediction/execution issues.
    diagnostic_mode: bool = False

    # Touchable-price edge (quote-fix, [trader.quote_quality].use_touchable_edge):
    # when True and a sane two-sided book exists, entry edge is computed against
    # the price actually TRADEABLE — YES: model − ask (you pay the ask); NO:
    # bid − model (a NO buy costs 100 − bid, and its value is 100 − model, so
    # edge = (100 − model) − (100 − bid) = bid − model) — and the entry order is
    # priced to CROSS the spread (YES at ask, NO at 100 − bid) so paper fills
    # are spread-true. False (default) keeps the legacy edge-vs-mid math
    # byte-identical for every other domain.
    use_touchable_edge: bool = False

    # Maximum prediction cache entries (H2: prevent unbounded growth)
    prediction_cache_max_entries: int = 500

    # Sub-config groups
    kelly: KellyConfig = field(default_factory=KellyConfig)
    exits: ExitConfig = field(default_factory=ExitConfig)
    bias: BiasConfig = field(default_factory=BiasConfig)
    maker: MakerConfig = field(default_factory=MakerConfig)
    calibration: CalibrationConfig = field(default_factory=CalibrationConfig)
    overlay: OverlayConfig = field(default_factory=OverlayConfig)
    regime: RegimeConfig = field(default_factory=RegimeConfig)

    def __init__(self, **kwargs: Any) -> None:
        """Initialize with backward-compatible flat kwargs support.

        Flat field names (e.g. ``kelly_fraction_cap=0.3``) are automatically
        routed to the correct sub-config group.  Sub-config objects can also
        be passed directly (e.g. ``kelly=KellyConfig(...)``).
        """
        import dataclasses as _dc

        # Separate flat kwargs destined for sub-configs from direct fields
        sub_kwargs: dict[str, dict[str, Any]] = {g: {} for g in _SUB_CONFIG_CLASSES}
        direct_kwargs: dict[str, Any] = {}

        for key, value in kwargs.items():
            if key in _FLAT_FIELD_MAP and key not in _SUB_CONFIG_CLASSES:
                group, fname = _FLAT_FIELD_MAP[key]
                # Only route to sub-config if group not passed as object
                if group not in kwargs or not isinstance(kwargs[group], _SUB_CONFIG_CLASSES[group]):
                    sub_kwargs[group][fname] = value
                else:
                    # Sub-config object was passed; ignore conflicting flat kwarg
                    pass
            else:
                direct_kwargs[key] = key if False else value  # noqa: SIM211

        # Build sub-configs from flat kwargs when no sub-config object was passed
        for group, flat_kw in sub_kwargs.items():
            if group not in direct_kwargs and flat_kw:
                direct_kwargs[group] = _SUB_CONFIG_CLASSES[group](**flat_kw)

        # Set all dataclass fields (own + inherited from StrategyConfig)
        for f in _dc.fields(self.__class__):
            if f.name in direct_kwargs:
                val = direct_kwargs[f.name]
            elif f.default is not _dc.MISSING:
                val = f.default
            elif f.default_factory is not _dc.MISSING:
                val = f.default_factory()
            else:
                raise TypeError(f"Missing required argument: {f.name!r}")
            object.__setattr__(self, f.name, val)

        self.__post_init__()

    def __post_init__(self) -> None:
        """Validate configuration parameters (H1: config validation)."""
        if self.min_edge_cents < 0:
            raise ValueError(f"min_edge_cents must be >= 0, got {self.min_edge_cents}")
        if self.max_contracts_per_signal < 1:
            raise ValueError(
                f"max_contracts_per_signal must be >= 1, got {self.max_contracts_per_signal}"
            )
        if not (0.0 < self.kelly.kelly_fraction_cap <= 1.0):
            raise ValueError(
                f"kelly_fraction_cap must be in (0, 1], got {self.kelly.kelly_fraction_cap}"
            )
        if self.bankroll_cents <= 0:
            raise ValueError(f"bankroll_cents must be > 0, got {self.bankroll_cents}")
        if self.prediction_cache_seconds < 0:
            raise ValueError(
                f"prediction_cache_seconds must be >= 0, got {self.prediction_cache_seconds}"
            )
        if not (0.0 < self.kelly.group_kelly_cap <= 1.0):
            raise ValueError(f"group_kelly_cap must be in (0, 1], got {self.kelly.group_kelly_cap}")
        if not (0.0 < self.kelly.portfolio_kelly_cap <= 1.0):
            raise ValueError(
                f"portfolio_kelly_cap must be in (0, 1], got {self.kelly.portfolio_kelly_cap}"
            )
        if not (0.0 <= self.kelly.cross_group_correlation <= 1.0):
            raise ValueError(
                "cross_group_correlation must be in [0, 1], "
                f"got {self.kelly.cross_group_correlation}"
            )

    # Backward-compatible attribute access for flat field names.
    # ``__getattr__`` and ``__setattr__`` delegate to the appropriate
    # sub-config group so that external code (PPO tuner, config adjuster,
    # tests) using e.g. ``config.kelly_fraction_cap`` continues to work.

    def __getattr__(self, name: str) -> Any:
        """Delegate flat field reads to the correct sub-config group."""
        if name in _FLAT_FIELD_MAP:
            group, fname = _FLAT_FIELD_MAP[name]
            return getattr(object.__getattribute__(self, group), fname)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        """Route flat field writes to the correct sub-config group."""
        if name in _FLAT_FIELD_MAP:
            group, fname = _FLAT_FIELD_MAP[name]
            setattr(object.__getattribute__(self, group), fname, value)
        else:
            object.__setattr__(self, name, value)


@dataclass
class CachedPrediction:
    """Cached prediction from a PredictionModel.

    Stores the full prediction output, reusable across multiple market
    data updates for the same contract key within the TTL window.
    """

    cache_key: str
    probability: float
    confidence: float
    full_output: dict[str, Any]
    predicted_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class DirectionalStrategy(TradingStrategy):
    """Edge-based directional trading strategy.

    Generates buy signals when the model's probability estimate exceeds
    the market price by more than the configured edge threshold, and sell
    signals when the market overprices an outcome.

    Domain-agnostic: uses DomainRegistry to parse contracts and get
    predictions from the appropriate domain model.

    The strategy:
    1. Asks the registry to parse contract_id → ContractMetadata
    2. Gets the domain's model via registry → PredictionModel
    3. Calls model.predict_full() for probability + confidence
    4. Calculates edge = model_prob_cents - market_price_cents
    5. Filters through meta-labeling for trade quality
    6. Sizes positions using Kelly criterion

    Thread-safe: predictions are cached per cache_key with a TTL.
    """

    def __init__(
        self,
        config: DirectionalConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
        contract_registry: Any | None = None,
        allocator: Any | None = None,
        event_calendar: Any | None = None,
        pin_model: Any | None = None,
        # Allow dependency injection for testing (legacy interface)
        model: Any | None = None,
        meta_classifier: Any | None = None,
        # Optional PredictionQualityGate override — pass a permissive gate for
        # backtesting where options-chain NaN ratios and absent DL experts are
        # expected and should not suppress predictions
        # (see walk_forward_live._build_trading_stack).
        quality_gate: PredictionQualityGate | None = None,
    ):
        cfg = config or DirectionalConfig()
        super().__init__(cfg)
        self._config: DirectionalConfig = cfg

        # Domain registry for contract routing
        self._registry = registry

        # Cross-exchange contract registry (for signal metadata enrichment)
        self._contract_registry = contract_registry

        # Black-Litterman cross-domain capital allocator
        self._allocator = allocator

        # Event calendar for macro-event-aware trading (F4)
        self._event_calendar = event_calendar

        # Legacy: direct model injection (for testing without registry)
        self._model = model
        self._meta_classifier = meta_classifier

        # Prediction cache: cache_key → CachedPrediction (bounded by prediction_cache_max_entries)
        self._prediction_cache: dict[str, CachedPrediction] = {}
        # contract -> when the model refused it. Held for prediction_cache_seconds,
        # like a price, so a refused contract does not rebuild its prediction context
        # (live FMP/FRED fetches) on every poll.
        self._refused_at: dict[str, datetime] = {}

        # Context for models that need it (e.g. NFL week)
        self._context: dict[str, Any] = {}

        # Phase-1 shadow forecaster sidecar (ADR-023 Option B). None unless
        # LiveTrader.set_shadow_forecaster() attaches one; a bare None-check
        # in _get_prediction is the entire enable/disable switch.
        self._shadow_forecaster: Any = None

        # RSI S3: the weather book's θ serving sidecar
        # (``domains/weather/theta_serving.py``). None unless LiveTrader.set_theta_server()
        # attaches one; with none, or in its INCUMBENT mode, nothing below changes.
        self._theta_server: Any = None

        # Prediction quality gate — pre-signal quality chokepoint.
        # Callers may inject a custom gate (e.g. permissive thresholds for
        # backtesting where options NaN ratios are structurally expected).
        from sibyl.risk.prediction_quality_gate import PredictionQualityGate

        self._quality_gate = quality_gate if quality_gate is not None else PredictionQualityGate()

        # Correlation-aware Kelly: tracks Kelly allocation per group per cycle
        self._group_kelly_used: dict[str, float] = {}

        # Partial exit tracking: contracts that have had a partial exit
        self._partial_exits: set[str] = set()

        # CUSUM structural break detectors: per-contract
        self._cusum_detectors: dict[str, Any] = {}

        # LaSCal label-shift recalibrator
        self._lascal: Any | None = None
        if cfg.use_lascal:
            try:
                from sibyl.learning.lascal import LaSCalConfig, LaSCalRecalibrator

                self._lascal = LaSCalRecalibrator(
                    LaSCalConfig(
                        source_prior=cfg.lascal_source_prior,
                        ema_alpha=cfg.lascal_ema_alpha,
                    )
                )
            except Exception:
                logger.warning(
                    "Failed to create LaSCalRecalibrator, LaSCal filter disabled",
                    exc_info=True,
                )

        # Live bankroll: updated by LiveTrader after each equity snapshot.
        # Defaults to config value; overwritten by update_bankroll().
        self._live_bankroll_cents: int = cfg.bankroll_cents

        # Sentiment filter (G9): fetch once per cycle, cache snapshot
        self._sentiment_fetcher: Any | None = None
        self._sentiment_cache: dict[str, Any] = {}  # asset → SentimentSnapshot
        if cfg.use_sentiment_filter:
            try:
                from sibyl.domains.crypto.data.sentiment_fetcher import (
                    CryptoSentimentFetcher,
                )

                self._sentiment_fetcher = CryptoSentimentFetcher()
                logger.info(
                    "Sentiment contra-signal filter enabled (scale=%.2f)",
                    cfg.sentiment_contra_scale,
                )
            except Exception:
                logger.warning(
                    "Failed to create CryptoSentimentFetcher, sentiment filter disabled",
                    exc_info=True,
                )

        # Regime execution tactics (N2): multiplicative min_edge + kelly scaling
        self._regime_tactics: RegimeExecutionTactics | None = None
        if cfg.use_regime_tactics:
            self._regime_tactics = RegimeExecutionTactics(
                RegimeTacticsConfig(
                    bull_min_edge_mult=cfg.bull_min_edge_mult,
                    neutral_min_edge_mult=cfg.neutral_min_edge_mult,
                    bear_min_edge_mult=cfg.bear_min_edge_mult,
                    bull_kelly_scale=cfg.bull_kelly_scale,
                    neutral_kelly_scale=cfg.neutral_kelly_scale,
                    bear_kelly_scale=cfg.bear_kelly_scale,
                    unknown_regime_mult=cfg.unknown_regime_mult,
                    unknown_kelly_scale=cfg.unknown_kelly_scale,
                )
            )
            logger.info("Regime execution tactics enabled")

        # PIN model: probability of informed trading (adverse selection filter)
        self._pin_model = pin_model
        if cfg.use_pin_filter and pin_model is not None:
            logger.info(
                "PIN entry filter enabled (threshold=%.2f)",
                cfg.pin_pause_threshold,
            )

        # VolatilityTracker: EWMA settlement vol → Kelly scaling
        self._vol_tracker: Any | None = None
        if cfg.use_vol_tracker:
            try:
                from sibyl.trading.volatility_tracker import (
                    VolatilityTracker,
                    VolatilityTrackerConfig,
                )

                self._vol_tracker = VolatilityTracker(
                    VolatilityTrackerConfig(
                        window=cfg.vol_tracker_window,
                        halflife=cfg.vol_tracker_halflife,
                        target_vol=cfg.vol_tracker_target_vol,
                        min_kelly_scale=cfg.vol_tracker_min_kelly_scale,
                    )
                )
                logger.info(
                    "VolatilityTracker kelly scaling enabled (target_vol=%.3f, min_scale=%.2f)",
                    cfg.vol_tracker_target_vol,
                    cfg.vol_tracker_min_kelly_scale,
                )
            except Exception:
                logger.warning(
                    "Failed to create VolatilityTracker, vol tracker disabled",
                    exc_info=True,
                )

        # Calibration regime gate
        self._regime_map: dict[str, str] = {}
        if cfg.calibration_regime_filter and cfg.calibration_audit_path:
            try:
                from sibyl.monitoring.calibration_audit import load_regime_map

                self._regime_map = load_regime_map(cfg.calibration_audit_path)
                logger.info(
                    "Loaded calibration regime map from %s (%d buckets)",
                    cfg.calibration_audit_path,
                    len(self._regime_map),
                )
            except Exception:
                logger.warning(
                    "Failed to load calibration audit from %s, regime gate disabled",
                    cfg.calibration_audit_path,
                    exc_info=True,
                )

    def _evict_prediction_cache(self) -> None:
        """Evict oldest entries when prediction cache exceeds max size (H2)."""
        max_entries = getattr(self.config, "prediction_cache_max_entries", 500)
        if len(self._prediction_cache) <= max_entries:
            return
        # Evict oldest entries (by insertion order in Python 3.7+ dicts)
        excess = len(self._prediction_cache) - max_entries
        keys_to_remove = list(self._prediction_cache.keys())[:excess]
        for key in keys_to_remove:
            del self._prediction_cache[key]

    @property
    def name(self) -> str:
        return "directional"

    def set_context(self, **kwargs: Any) -> None:
        """Set context for model predictions (e.g., season, week).

        Clears the prediction cache when context changes.
        """
        if kwargs != self._context:
            self._prediction_cache.clear()
            self._refused_at.clear()
            logger.info("Context changed to %s, cleared prediction cache", kwargs)
        self._context = kwargs

    def set_week(self, season: int, week: int) -> None:
        """Set the current season/week for feature extraction.

        Convenience wrapper around set_context() for NFL compatibility.
        """
        self.set_context(season=season, week=week)

    def set_shadow_forecaster(self, forecaster: Any) -> None:
        """Attach (or detach, with ``None``) the Phase-1 ShadowForecaster
        sidecar (ADR-023 Option B). Called by ``LiveTrader.set_shadow_forecaster``.
        """
        self._shadow_forecaster = forecaster

    def set_theta_server(self, server: Any) -> bool:
        """Attach (or detach, with ``None``) the weather θ serving sidecar (RSI S3). It
        reads the incumbent's prediction through ``_get_prediction``, the number this
        strategy acts on. Returns True: this strategy applies what it serves."""
        self._theta_server = server
        if server is not None:
            server.bind_predictor(self._get_prediction)
        return True

    def update_bankroll(self, equity_cents: int) -> None:
        """Update live bankroll for Kelly sizing from current equity."""
        if equity_cents > 0:
            self._live_bankroll_cents = equity_cents

    async def on_cycle_start(self, positions: list[Position] | None = None) -> None:
        """Reset per-cycle correlation allocation and sentiment cache.

        Seeds ``_group_kelly_used`` from existing positions so that the
        correlation-aware Kelly budget accounts for capital already committed.
        Without this, the strategy would "forget" all prior allocations each
        cycle, allowing over-allocation to a single group across cycles.
        """
        self._group_kelly_used.clear()
        # L2: Sentiment cache is cleared per-cycle (not per-contract). Within a
        # single cycle, contracts in the same correlation group share sentiment
        # lookups. This is intentional: sentiment fetches are expensive (API
        # calls) and sentiment doesn't change within a single poll cycle.
        self._sentiment_cache.clear()
        # Seed from existing positions
        if positions:
            bankroll = self._live_bankroll_cents or 100_000
            for pos in positions:
                group = self._get_correlation_group(pos.contract_id)
                if group is not None:
                    cost = pos.avg_entry_cents * pos.quantity
                    self._group_kelly_used[group] = (
                        self._group_kelly_used.get(group, 0.0) + cost / bankroll
                    )

    async def on_start(self) -> None:
        """Initialize model components on strategy start."""
        await super().on_start()
        if self._registry is None and self._model is None:
            logger.warning(
                "DirectionalStrategy has no registry or model. "
                "Inject a DomainRegistry or model via the constructor."
            )

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Generate directional trade signals from market data.

        Returns 0 or more signals per market data update. Entry signals are
        generated when edge exceeds threshold; exit signals when edge on an
        existing position has reversed or shrunk below exit_edge_cents.
        """
        # Get prediction via registry or legacy model
        prediction = self._get_prediction(contract_id)
        if prediction is None:
            # A REFUSAL (not any other missing prediction) on a held contract closes
            # it (#2593/#2594): the position was opened on a price for a different
            # event, and with no prediction _check_exit below can never run.
            # `_get_prediction` drops an expired refusal before it re-predicts, so an
            # entry here is one this call just made or one still cached.
            if contract_id in self._refused_at:
                flatten = self._refused_flatten(contract_id, market_data, orderbook, positions)
                if flatten is not None:
                    return [flatten]
            return []

        # Skip signals on expired/zero/missing-confidence contracts
        if prediction.confidence is None or prediction.confidence <= 0.0:
            logger.debug("%s: skipped (confidence=%s)", contract_id, prediction.confidence)
            return []

        # RSI S3: a served weather θ. None is the incumbent, unchanged. Otherwise the leg
        # prices with θ's P(YES), or keeps the incumbent's for EXITS only and takes no new
        # entry (a HOLD, an unquoted leg, past the forecast cutoff). A fault holds too.
        entries_allowed = True
        if self._theta_server is not None:
            try:
                served = self._theta_server.serve(contract_id, prediction)
            except Exception:  # noqa: BLE001 — fail closed: exits only on this leg
                logger.exception("%s: θ serving failed; no new entry", contract_id)
                served = None
                entries_allowed = False
            if served is not None:
                prediction = served.prediction
                entries_allowed = bool(served.entries_allowed)

        # PIN filter: block entries when informed trading probability is high
        if self._config.use_pin_filter and self._pin_model is not None:
            try:
                pin_result = self._pin_model.estimate()
                if pin_result is not None and pin_result.pin > self._config.pin_pause_threshold:
                    logger.debug(
                        "%s: PIN filter blocked (pin=%.3f > threshold=%.3f)",
                        contract_id,
                        pin_result.pin,
                        self._config.pin_pause_threshold,
                    )
                    return []
            except Exception:
                logger.warning("PIN model failed — skipping PIN filter (non-fatal)")

        # A book the producer has DECLARED invented is not tradeable at ANY price
        # on this path, so refuse before pricing rather than after.
        #
        # Refusing only the touch is worse than doing nothing. `(None, None)`
        # routes the caller to `model_prob_cents - market_price_cents`, and on a
        # stale paper book that mid IS the synthetic number the fabricated
        # bid/ask were derived from. The touchable path has to clear the spread
        # and the mid path does not, so the fallback is strictly MORE optimistic:
        # book (45, 55) / mid 50 / model 65 gives a touchable edge of 10 but a mid
        # edge of 15. It would take MORE trades on invented prices, and swap a
        # visibly-synthetic ledger row (45/55 recorded) for one with NULL quote
        # columns, indistinguishable from a genuine legacy row. Detectable
        # corruption traded for invisible corruption.
        #
        # Scoped to `use_touchable_edge` deliberately. Every domain but crypto
        # runs with it off, and all 27,582 existing directional rows took the
        # legacy mid path; this is a prerequisite for turning the flag ON, not a
        # change to what the flag-off books already do.
        #
        # Direct attribute access, not `getattr(..., None)`: `MarketData` carries
        # the field, so a substitute that lacks it is a contract violation that
        # should fail loudly rather than be handed the permissive branch.
        if self._config.use_touchable_edge and market_data.quote_fresh is False:
            logger.debug(
                "%s: book declared invented (quote_fresh=False) — no signal",
                contract_id,
            )
            return []

        # Get market price (mid-point or last trade)
        market_price_cents = self._get_market_price(market_data, orderbook)
        if market_price_cents is None:
            logger.debug(
                "%s: no market price (last=%s, bid=%s, ask=%s)",
                contract_id,
                market_data.last_price_cents,
                market_data.yes_bid_cents,
                market_data.yes_ask_cents,
            )
            return []

        # Calculate edge (clamp to valid probability range — audit C6)
        model_prob = max(0.01, min(0.99, prediction.probability))

        # LaSCal label-shift recalibration: update target prior from
        # market price and adjust model probability for distribution shift
        if self._lascal is not None:
            self._lascal.update_from_market(market_price_cents / 100.0)
            model_prob = self._lascal.recalibrate(model_prob)

        model_prob_cents = round(model_prob * 100)

        # Touchable-price edge (quote-fix): when enabled and a sane two-sided
        # book exists, gross edge is computed vs the price we can actually
        # TRADE at (YES: ask, NO: bid) instead of the untouchable mid, and the
        # entry order (below) is priced to CROSS the spread. Falls back to the
        # legacy mid-based math when quotes are missing/degenerate.
        # market_price_cents itself stays mid/microprice for the
        # price-bucket/meta/overlay logic downstream.
        touch_bid, touch_ask = (
            self._get_touchable_quotes(market_data, orderbook)
            if self._config.use_touchable_edge
            else (None, None)
        )
        if touch_bid is not None and touch_ask is not None:
            gross_edge_cents = compute_touchable_edge(model_prob_cents, touch_bid, touch_ask)
        else:
            gross_edge_cents = model_prob_cents - market_price_cents

        # Deduct transaction costs from edge when cost model is configured.
        # This gates signals on *net* edge — a 5¢ gross edge with 4¢ round-trip
        # cost is only 1¢ net, which may not justify the trade.
        cost_model = self._config.cost_model
        if cost_model is not None:
            rt_cost = cost_model.round_trip_cost_cents(market_price_cents)
            # Preserve sign: net edge has same direction as gross but reduced magnitude
            if gross_edge_cents > 0:
                edge_cents = max(0, gross_edge_cents - rt_cost)
            elif gross_edge_cents < 0:
                edge_cents = min(0, gross_edge_cents + rt_cost)
            else:
                edge_cents = 0
        else:
            rt_cost = 0
            edge_cents = gross_edge_cents

        logger.debug(
            "%s: model=%d¢ market=%d¢ gross_edge=%+d¢ net_edge=%+d¢ cost=%d¢ type=%s conf=%.2f",
            contract_id,
            model_prob_cents,
            market_price_cents,
            gross_edge_cents,
            edge_cents,
            rt_cost,
            prediction.full_output.get("model_type", "?"),
            prediction.confidence,
        )

        if self._config.diagnostic_mode:
            logger.info(
                "DIAGNOSTIC %s: model_prob=%.4f model_cents=%d market=%d "
                "gross_edge=%+d net_edge=%+d rt_cost=%d side=%s conf=%.3f "
                "regime=%s",
                contract_id,
                model_prob,
                model_prob_cents,
                market_price_cents,
                gross_edge_cents,
                edge_cents,
                rt_cost,
                "YES" if edge_cents > 0 else "NO" if edge_cents < 0 else "SKIP",
                prediction.confidence,
                prediction.full_output.get("hmm_regime", "?"),
            )

        # Check for exit signals BEFORE cooldown (exits should be immediate)
        exit_signal = self._check_exit(
            contract_id,
            edge_cents,
            market_price_cents,
            prediction,
            positions,
            market_data,
        )
        if exit_signal is not None:
            return [exit_signal]

        if not entries_allowed:
            logger.debug("%s: no new entry (weather θ serving holds this leg)", contract_id)
            return []

        # Cooldown check (only for entries)
        if not self._check_cooldown(contract_id):
            return []

        # CUSUM structural break detection: suppress new entries during cooldown
        if self._config.use_cusum:
            if contract_id not in self._cusum_detectors:
                from sibyl.monitoring.cusum_detector import CUSUMConfig, CUSUMDetector

                self._cusum_detectors[contract_id] = CUSUMDetector(
                    CUSUMConfig(
                        threshold=self._config.cusum_threshold,
                        drift=self._config.cusum_drift,
                        cooldown_seconds=self._config.cusum_cooldown_seconds,
                    )
                )
            detector = self._cusum_detectors[contract_id]
            broke = detector.update(float(market_data.last_price_cents or 0))
            if broke:
                logger.info(
                    "%s: CUSUM structural break detected, entering %ds cooldown",
                    contract_id,
                    self._config.cusum_cooldown_seconds,
                )
            if detector.in_cooldown():
                logger.debug(
                    "%s: CUSUM cooldown active, suppressing entry",
                    contract_id,
                )
                return []

        # Determine side and edge magnitude with bias-corrected thresholds
        # First pass: determine candidate side from raw edge direction
        if edge_cents > 0:
            candidate_side = Side.YES
        elif edge_cents < 0:
            candidate_side = Side.NO
        else:
            return []  # Zero edge

        # Compute price-dependent min edge for this side (with domain override)
        contract_domain = (prediction.full_output or {}).get("domain")
        if contract_domain is None and self._registry is not None:
            meta = self._registry.parse_contract(contract_id)
            if meta is not None:
                contract_domain = meta.domain
        min_edge = self._compute_effective_min_edge(
            market_price_cents, candidate_side, domain=contract_domain
        )

        # Regime execution tactics: scale min_edge by HMM regime multiplier
        if self._regime_tactics is not None:
            hmm_regime = (prediction.full_output or {}).get("hmm_regime")
            regime_min_edge, _ = self._regime_tactics.adjust(
                min_edge,
                self._config.kelly_fraction_cap,
                hmm_regime,
            )
            min_edge = regime_min_edge

        # ADR-021 #24: snapshot the calibrated P(YES) forecast BEFORE the NO-side flip
        # below (``model_prob = 1 - model_prob``). The flip makes model_prob the
        # TRADED-side bet-confidence — correct for Kelly sizing, but the measurement
        # ledger must record the calibrated FORECAST. Recording the flipped value is why
        # a crypto partition's recorded Σp ran 4.5–21 (not ~1) and the mlb binary Brier
        # froze on clustered >0.5 confidences. Stamped onto the signal as forecast_prob.
        forecast_prob = model_prob

        if candidate_side == Side.YES and edge_cents >= min_edge:
            side = Side.YES
            # Touchable pricing: a YES entry must pay the ask to fill.
            price_cents = touch_ask if touch_ask is not None else market_price_cents
            effective_edge = edge_cents
        elif candidate_side == Side.NO and abs(edge_cents) >= min_edge:
            side = Side.NO
            # Touchable pricing: a NO entry costs 100 − bid to fill.
            price_cents = (100 - touch_bid) if touch_bid is not None else (100 - market_price_cents)
            effective_edge = abs(edge_cents)
            model_prob = 1.0 - model_prob
        else:
            logger.debug(
                "%s: edge %+d¢ below bias-adjusted threshold %d¢ (%s side, market=%d¢)",
                contract_id,
                edge_cents,
                min_edge,
                candidate_side.value,
                market_price_cents,
            )
            return []  # Edge below bias-adjusted threshold

        logger.debug(
            "%s: bias-adjusted min_edge=%d¢ (base=%d¢, market=%d¢, side=%s)",
            contract_id,
            min_edge,
            self._config.min_edge_cents,
            market_price_cents,
            side.value,
        )

        # Calibration regime gate: scale down if model is in a poorly-calibrated bucket
        regime_scale = 1.0
        if self._regime_map and self._config.calibration_regime_filter:
            from sibyl.monitoring.calibration_audit import get_regime_for_prob

            regime = get_regime_for_prob(prediction.probability, self._regime_map)
            if regime == "overconfident":
                regime_scale = self._config.overconfident_scale
                logger.debug(
                    "%s: overconfident regime at p=%.2f, scaling %.1fx",
                    contract_id,
                    prediction.probability,
                    regime_scale,
                )
            elif regime == "underconfident":
                regime_scale = self._config.underconfident_scale
                logger.debug(
                    "%s: underconfident regime at p=%.2f, scaling %.1fx",
                    contract_id,
                    prediction.probability,
                    regime_scale,
                )

        # Skip if already holding a position on this contract+side
        if positions:
            for pos in positions:
                if pos.contract_id == contract_id and pos.side == side and pos.quantity > 0:
                    return []

        # Meta-labeling quality filter
        meta_prob = 1.0
        if self._config.use_meta_labeling and self._meta_classifier is not None:
            meta_prob = self._compute_meta_prob(
                prediction.full_output,
                market_price_cents,
            )
            if meta_prob < self._config.min_meta_prob:
                logger.debug(
                    "Meta-label rejected %s: prob=%.2f < %.2f",
                    contract_id,
                    meta_prob,
                    self._config.min_meta_prob,
                )
                return []

        # Kelly sizing (correlation-aware when registry available)
        # Flip Venn-ABERS intervals for NO side (don't mutate full_output)
        raw_lo = prediction.full_output.get("prob_lower")
        raw_hi = prediction.full_output.get("prob_upper")
        if side == Side.NO:
            prob_lower = (1.0 - raw_hi) if raw_hi is not None else None
            prob_upper = (1.0 - raw_lo) if raw_lo is not None else None
        else:
            prob_lower = raw_lo
            prob_upper = raw_hi

        group = self._get_correlation_group(contract_id)
        quantity = self._compute_quantity(
            model_prob=model_prob,
            price_cents=price_cents,
            meta_prob=meta_prob,
            group=group,
            realized_vol=prediction.full_output.get("vol"),
            full_output=prediction.full_output,
            prob_lower=prob_lower,
            prob_upper=prob_upper,
        )
        # Apply calibration regime scaling
        if regime_scale < 1.0:
            quantity = max(1, round(quantity * regime_scale))

        # Expiry gamma scaling: reduce near expiry to limit gamma risk
        if self._config.use_expiry_gamma_scaler:
            from sibyl.risk.expiry_scaler import ExpiryGammaScaler, ExpiryScalerConfig

            tte_days = prediction.full_output.get("tte_days")
            tte_hours = tte_days * 24.0 if tte_days is not None else None
            scaler = ExpiryGammaScaler(
                ExpiryScalerConfig(
                    min_tte_hours=self._config.expiry_min_tte_hours,
                    ramp_start_hours=self._config.expiry_ramp_start_hours,
                    min_scale=self._config.expiry_min_scale,
                )
            )
            quantity = scaler.scale_quantity(quantity, tte_hours)
            if quantity <= 0:
                logger.info(
                    "%s: blocked by expiry gamma scaler (TTE=%.1fh)",
                    contract_id,
                    tte_hours or 0,
                )
                return []

        if quantity <= 0:
            return []

        # Sentiment contra-signal filter (G9): scale down quantity when
        # social sentiment contradicts the model's predicted direction.
        sentiment_meta: dict[str, Any] = {}
        if self._config.use_sentiment_filter and self._sentiment_fetcher is not None:
            sentiment_scale = self._get_sentiment_scale(side, contract_id, prediction)
            sentiment_meta["sentiment_scale"] = round(sentiment_scale, 3)
            if sentiment_scale < 1.0:
                pre_sentiment_qty = quantity
                quantity = max(1, round(quantity * sentiment_scale))
                sentiment_meta["pre_sentiment_qty"] = pre_sentiment_qty
                logger.debug(
                    "%s: sentiment contra-signal → qty %d→%d (scale=%.2f)",
                    contract_id,
                    pre_sentiment_qty,
                    quantity,
                    sentiment_scale,
                )

        if quantity <= 0:
            return []

        # Options-divergence boost/reduction (opt-in)
        options_adjusted_edge = effective_edge
        options_divergence_meta: dict[str, Any] = {}
        if self._config.use_options_divergence:
            options_prob = prediction.full_output.get("options_implied_prob")
            if options_prob is not None:
                # Divergence between options-implied prob and current market price
                options_divergence_pct = abs(options_prob - market_price_cents / 100.0) * 100.0
                options_divergence_meta["options_divergence_pct"] = round(
                    options_divergence_pct,
                    2,
                )
                if options_divergence_pct >= self._config.min_options_divergence_pct:
                    # Determine whether options signal agrees with model direction
                    options_prob_cents = round(options_prob * 100)
                    options_edge_direction = options_prob_cents - market_price_cents
                    if side == Side.NO:
                        options_edge_direction = -options_edge_direction
                    signal_agrees = options_edge_direction > 0
                    options_divergence_meta["options_signal_agrees"] = signal_agrees

                    weight = self._config.options_divergence_weight
                    if signal_agrees:
                        # Options confirms model view — boost effective edge
                        options_adjusted_edge = round(
                            effective_edge * (1.0 + weight),
                        )
                        logger.debug(
                            "%s: options divergence %.1fpp agrees → edge %d¢→%d¢ (+%.0f%%)",
                            contract_id,
                            options_divergence_pct,
                            effective_edge,
                            options_adjusted_edge,
                            weight * 100,
                        )
                    else:
                        # Options contradicts model — reduce effective edge
                        reduction = 1.0 - weight * 0.5
                        options_adjusted_edge = round(effective_edge * reduction)
                        logger.debug(
                            "%s: options divergence %.1fpp disagrees → edge %d¢→%d¢ (-%.0f%%)",
                            contract_id,
                            options_divergence_pct,
                            effective_edge,
                            options_adjusted_edge,
                            weight * 50,
                        )

        # Settlement zone edge boost: increase edge near settlement for
        # high-confidence crypto predictions
        settlement_meta: dict[str, Any] = {}
        if self._config.use_settlement_boost:
            from sibyl.domains.crypto.settlement_rules import SettlementRuleEngine

            engine = SettlementRuleEngine(
                settlement_zone_hours=self._config.settlement_zone_hours,
            )
            hours = engine.hours_to_settlement(contract_id)
            if hours is not None:
                settlement_meta["hours_to_settlement"] = round(hours, 2)
                boost = engine.settlement_edge_boost(
                    hours,
                    prediction.confidence,
                    boost_factor=self._config.settlement_edge_boost,
                )
                # M1: Cap boost at 2.0 to prevent unbounded edge multiplication
                boost = min(boost, 2.0)
                if boost > 1.0:
                    pre_boost = options_adjusted_edge
                    options_adjusted_edge = round(options_adjusted_edge * boost)
                    settlement_meta["settlement_boost"] = round(boost, 3)
                    settlement_meta["pre_settlement_edge"] = pre_boost
                    logger.debug(
                        "%s: settlement boost %.2fx → edge %d¢→%d¢ (%.1fh to settlement)",
                        contract_id,
                        boost,
                        pre_boost,
                        options_adjusted_edge,
                        hours,
                    )

        # Event calendar scaling (F4)
        event_meta: dict[str, Any] = {}
        if self._config.use_event_scaling and self._event_calendar is not None:
            from datetime import UTC as _UTC
            from datetime import datetime as _dt

            from sibyl.domains.shared.event_engine import EventCalendar

            now = _dt.now(_UTC)
            cal: EventCalendar = self._event_calendar

            # 1. Cooldown: skip entry if major event just passed
            recent = cal.get_recent_events(now, hours_behind=self._config.event_cooldown_hours)
            if recent:
                cooldown_event = recent[-1]  # Most recent
                event_meta["event_cooldown"] = True
                event_meta["cooldown_event_type"] = cooldown_event.event_type.value
                event_meta["cooldown_hours_ago"] = round(
                    -cooldown_event.hours_until(now),
                    2,
                )
                logger.debug(
                    "%s: event cooldown active (%s %.1fh ago)",
                    contract_id,
                    cooldown_event.event_type.value,
                    -cooldown_event.hours_until(now),
                )
                return []

            # 2. Approach boost: boost edge when event is approaching
            upcoming = cal.get_upcoming_events(
                now,
                hours_ahead=self._config.event_approach_hours,
            )
            if upcoming:
                next_evt = upcoming[0]
                hours_until = next_evt.hours_until(now)
                # Linear boost: max at event time, zero at approach_hours
                approach_factor = 1.0 - (hours_until / self._config.event_approach_hours)
                boost = 1.0 + self._config.event_approach_boost * approach_factor

                # Apply per-event-type multiplier if configured
                if self._config.event_edge_multipliers:
                    type_mult = self._config.event_edge_multipliers.get(
                        next_evt.event_type.value,
                        1.0,
                    )
                    boost *= type_mult

                if boost > 1.0:
                    pre_boost = options_adjusted_edge
                    options_adjusted_edge = round(options_adjusted_edge * boost)
                    event_meta["event_type"] = next_evt.event_type.value
                    event_meta["event_hours_until"] = round(hours_until, 2)
                    event_meta["event_boost"] = round(boost, 3)
                    event_meta["pre_event_edge"] = pre_boost
                    logger.debug(
                        "%s: event approach boost %.2fx → edge %d¢→%d¢ (%s in %.1fh)",
                        contract_id,
                        boost,
                        pre_boost,
                        options_adjusted_edge,
                        next_evt.event_type.value,
                        hours_until,
                    )

        # Logit diffusion post-jump scaling: reduce edge after detected jumps
        _fo = prediction.full_output or {}
        _feats = _fo.get("_features") or _fo
        logit_post = _feats.get("logit_post_jump", 0.0)
        if (
            self._config.use_logit_diffusion
            and isinstance(logit_post, (int, float))
            and logit_post > 0.5
        ):
            pre_jump = options_adjusted_edge
            options_adjusted_edge = round(
                options_adjusted_edge * self._config.logit_jump_scale,
            )
            logger.debug(
                "%s: post-jump scaling %.2fx → edge %d¢→%d¢",
                contract_id,
                self._config.logit_jump_scale,
                pre_jump,
                options_adjusted_edge,
            )

        # Build signal
        signal_metadata = self._build_signal_metadata(prediction, contract_id)
        signal_metadata["gross_edge_cents"] = abs(gross_edge_cents)
        signal_metadata["net_edge_cents"] = effective_edge
        signal_metadata["round_trip_cost_cents"] = rt_cost
        if touch_bid is not None and touch_ask is not None:
            # Touchable-edge provenance: the exact book this edge was computed
            # against. LiveTrader adds quote_source/quote_age_s from the paper
            # client (setdefault — spread_cents here wins as the priced value).
            signal_metadata["touchable_edge"] = True
            signal_metadata["quote_bid_cents"] = touch_bid
            signal_metadata["quote_ask_cents"] = touch_ask
            signal_metadata["spread_cents"] = touch_ask - touch_bid
        if options_divergence_meta:
            signal_metadata.update(options_divergence_meta)
        if settlement_meta:
            signal_metadata.update(settlement_meta)
        if event_meta:
            signal_metadata.update(event_meta)
        if sentiment_meta:
            signal_metadata.update(sentiment_meta)
        # ADR-021 #24: the calibrated P(YES) FORECAST (pre-flip) for the measurement
        # ledger — distinct from model_prob (the traded-side prob used for sizing). The
        # alpha_event_ledger records this so scored forecasts are calibrated probabilities
        # (a partition sums to ~1; binary Brier reflects real prediction variance).
        signal_metadata["forecast_prob"] = float(forecast_prob)
        # prob_convention (migration 071): forecast_prob is always P(YES) of SOMETHING, but
        # only the model knows whether that something is this contract's event (economics
        # CPI and MLB away tickers stamp a forecast_prob of a different event;
        # MEASUREMENT_TABLE.md, #2315). So the declaration is the model's attestation or
        # nothing, in which case the ledger records 'unknown'. Exits apply the same rule in
        # `_exit_signal` (#2165 b).
        attested_by = attestation_of(prediction.full_output)
        if attested_by is not None:
            declare(signal_metadata, ProbConvention.P_YES, directional_basis(attested_by))
        signal = Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=price_cents,
            edge_cents=options_adjusted_edge,
            model_prob=model_prob,
            confidence=prediction.confidence,
            strategy=self.name,
            domain=contract_domain or "",
            meta_prob=meta_prob,
            metadata=signal_metadata,
        )

        # Maker positioning: post passively when spread is wide enough
        if (
            self._config.maker_enabled
            and orderbook is not None
            and orderbook.spread_cents is not None
            and orderbook.spread_cents >= self._config.maker_spread_threshold_cents
        ):
            passive_price = self._compute_maker_price(
                side,
                orderbook,
                model_prob_cents,
                min_edge,
            )
            if passive_price is not None:
                signal.price_cents = passive_price
                signal.metadata["execution_style"] = "maker"
                signal.metadata["maker_max_wait_seconds"] = self._config.maker_max_wait_seconds
                signal.metadata["maker_max_requotes"] = self._config.maker_max_requotes
                signal.metadata["maker_requote_aggression_cents"] = (
                    self._config.maker_requote_aggression_cents
                )

        self._record_signal(contract_id)

        logger.info(
            "signal_emitted: %s %s %dx @%d¢ edge=%d¢ model=%.1f%% meta=%.2f",
            side.value.upper(),
            contract_id,
            quantity,
            price_cents,
            options_adjusted_edge,
            model_prob * 100,
            meta_prob,
            extra={
                "contract_id": contract_id,
                "side": side.value,
                "qty": quantity,
                "price_cents": price_cents,
                "edge_cents": options_adjusted_edge,
                "model_prob": round(model_prob, 4),
                "meta_prob": round(meta_prob, 4),
            },
        )

        return [signal]

    # ------------------------------------------------------------------
    # Internal methods
    # ------------------------------------------------------------------

    def _compute_dynamic_exit_threshold(self, market_data: MarketData) -> int:
        """Compute time-adjusted exit edge threshold.

        Linearly ramps from exit_edge_cents to min_edge_cents as
        time-to-expiry approaches zero within the ramp window.
        """
        base = self._config.exit_edge_cents
        if not self._config.dynamic_exit_enabled:
            return int(base)
        expiration = market_data.expiration
        if expiration is None:
            return int(base)
        hours_left = (expiration - datetime.now(UTC)).total_seconds() / 3600.0
        if hours_left <= 0:
            return self._config.min_edge_cents
        if hours_left >= self._config.dynamic_exit_ramp_hours:
            return int(base)
        ramp_pct = 1.0 - hours_left / self._config.dynamic_exit_ramp_hours
        ceiling = self._config.min_edge_cents
        return int(base + round((ceiling - base) * ramp_pct))

    def _check_exit(
        self,
        contract_id: str,
        edge_cents: int,
        market_price_cents: int,
        prediction: CachedPrediction,
        positions: list[Position] | None,
        market_data: MarketData | None = None,
    ) -> Signal | None:
        """Check if an existing position should be closed.

        Generates a closing signal when:
        - We hold a YES position and edge has dropped to/below exit_edge_cents
        - We hold a NO position and inverted edge has dropped to/below exit_edge_cents

        Exits bypass cooldown — they should be immediate when edge disappears.
        """
        if not self._config.enable_exits or not positions:
            return None

        # Find our position in this contract
        held_pos: Position | None = None
        for pos in positions:
            if pos.contract_id == contract_id and pos.quantity > 0:
                held_pos = pos
                break

        if held_pos is None:
            return None

        if market_data is not None:
            threshold = self._compute_dynamic_exit_threshold(market_data)
        else:
            threshold = self._config.exit_edge_cents

        # Partial exit: when edge is eroding but not yet at full-exit level.
        # M3: Note — check-then-act on held_pos.quantity is not atomic: the
        # position could change between the read here and the eventual order
        # submission. This is acceptable because: (a) LiveTrader processes
        # contracts sequentially per cycle, (b) the risk manager re-validates
        # quantity before execution, and (c) worst case is a rejected order,
        # not a safety violation.
        if (
            self._config.partial_exit_enabled
            and held_pos.quantity > 1
            and contract_id not in self._partial_exits
        ):
            # Determine the relevant edge for this position's side
            if held_pos.side == Side.YES:
                relevant_edge = edge_cents
            else:
                relevant_edge = -edge_cents  # Invert for NO positions

            full_exit_threshold = threshold
            partial_threshold = self._config.partial_exit_edge_cents

            if full_exit_threshold < relevant_edge <= partial_threshold:
                partial_qty = max(1, held_pos.quantity // 2)
                self._partial_exits.add(contract_id)

                if held_pos.side == Side.YES:
                    exit_side = Side.NO
                    exit_price = 100 - market_price_cents
                else:
                    exit_side = Side.YES
                    exit_price = market_price_cents

                logger.info(
                    "Partial exit: %s %s %d/%dx @%d¢ (edge=%d¢, partial_threshold=%d¢)",
                    exit_side.value.upper(),
                    contract_id,
                    partial_qty,
                    held_pos.quantity,
                    exit_price,
                    relevant_edge,
                    partial_threshold,
                )
                self._record_signal(contract_id)
                meta = self._build_signal_metadata(prediction, contract_id)
                meta["partial_exit"] = True
                meta["partial_qty"] = partial_qty
                meta["remaining_qty"] = held_pos.quantity - partial_qty
                return self._exit_signal(
                    prediction,
                    contract_id,
                    exit_side,
                    meta,
                    quantity=partial_qty,
                    price_cents=exit_price,
                    edge_cents=abs(edge_cents),
                )

        if held_pos.side == Side.YES:
            # We hold YES. Edge = model_prob_cents - market_price.
            # Positive edge means our YES position is still good.
            # Exit when edge drops to/below threshold.
            if edge_cents <= threshold:
                sell_price = market_price_cents
                no_price = 100 - sell_price
                logger.info(
                    "Exit: SELL YES %s %dx @%d¢ NO (edge=%d¢ <= %d¢)",
                    contract_id,
                    held_pos.quantity,
                    no_price,
                    edge_cents,
                    threshold,
                )
                self._record_signal(contract_id)
                self._partial_exits.discard(contract_id)
                # Tag the full exit or PositionLimits treats the complement-
                # side buy as a fresh entry (reduces/blocks the close and can
                # trap an over-cap position — 2026-07-16 MLB NYMPHI).
                meta = self._build_signal_metadata(prediction, contract_id)
                meta["exit"] = True
                return self._exit_signal(
                    prediction,
                    contract_id,
                    Side.NO,  # Selling YES = buying NO
                    meta,
                    quantity=held_pos.quantity,
                    price_cents=no_price,
                    edge_cents=abs(edge_cents),
                )
        elif held_pos.side == Side.NO:
            # We hold NO. Inverted edge = -edge_cents.
            # Positive inverted edge means our NO position is still good.
            # Exit when inverted edge drops to/below threshold.
            inverted_edge = -edge_cents
            if inverted_edge <= threshold:
                sell_price = 100 - market_price_cents
                logger.info(
                    "Exit: SELL NO %s %dx @%d¢ (inv_edge=%d¢ <= %d¢)",
                    contract_id,
                    held_pos.quantity,
                    sell_price,
                    inverted_edge,
                    threshold,
                )
                self._record_signal(contract_id)
                self._partial_exits.discard(contract_id)
                meta = self._build_signal_metadata(prediction, contract_id)
                meta["exit"] = True
                return self._exit_signal(
                    prediction,
                    contract_id,
                    Side.YES,  # Selling NO = buying YES
                    meta,
                    quantity=held_pos.quantity,
                    price_cents=market_price_cents,
                    edge_cents=abs(edge_cents),
                )

        # Stop-loss: exit if unrealized loss exceeds stop_loss_cents
        if self._config.stop_loss_cents > 0 and held_pos.avg_entry_cents > 0:
            if held_pos.side == Side.YES:
                # YES position: loss = entry_price - current_market_price
                loss = held_pos.avg_entry_cents - market_price_cents
            else:
                # NO position: entry was at (100 - yes_price), current likewise
                current_no_price = 100 - market_price_cents
                loss = held_pos.avg_entry_cents - current_no_price

            if loss > self._config.stop_loss_cents:
                if held_pos.side == Side.YES:
                    exit_side = Side.NO
                    exit_price = 100 - market_price_cents
                else:
                    exit_side = Side.YES
                    exit_price = market_price_cents

                logger.info(
                    "Stop-loss: %s %s %dx @%d¢ (loss=%d¢ > %d¢)",
                    exit_side.value.upper(),
                    contract_id,
                    held_pos.quantity,
                    exit_price,
                    loss,
                    self._config.stop_loss_cents,
                )
                self._record_signal(contract_id)
                self._partial_exits.discard(contract_id)
                meta = self._build_signal_metadata(prediction, contract_id)
                meta["stop_loss"] = True
                meta["loss_cents"] = loss
                return self._exit_signal(
                    prediction,
                    contract_id,
                    exit_side,
                    meta,
                    quantity=held_pos.quantity,
                    price_cents=exit_price,
                    edge_cents=abs(edge_cents),
                )

        return None

    def _refused_flatten(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None,
        positions: list[Position] | None,
    ) -> Signal | None:
        """The full exit of a held contract the model REFUSED to price (#2593/#2594).

        One complement-side signal for the whole held quantity, tagged ``exit`` (so
        PositionLimits' verified exit bypass and the executor's one-live-exit guard
        treat it as a close) and ``refused_flatten``. Priced to TAKE: buying NO pays
        ``100 - bid`` and buying YES pays the ask, the prices a paper fill crosses at,
        so the close does not rest at a microprice the book never trades.

        It carries no probability. ``model_prob=0.5`` and ``confidence=0.0`` are the
        placeholders the Signal type requires; no forecast_prob or convention is
        declared, and LiveTrader records none of it (no alpha_event_ledger row, no
        signal-registry entry, no tournament rec; see ``is_refused_flatten``).

        With no position, nothing. A remainder (a LiquidityGate scale-down or a
        partial fill) is still held next cycle and gets its own exit then; while an
        exit order is live the executor skips the duplicate.
        """
        if not self._config.enable_exits or not positions:
            return None
        held = next(
            (p for p in positions if p.contract_id == contract_id and p.quantity > 0),
            None,
        )
        if held is None or held.side not in (Side.YES, Side.NO):
            return None

        def _cents(value: int | None) -> int | None:
            return value if value is not None and 1 <= value <= 99 else None

        bid = _cents(orderbook.best_bid_cents if orderbook is not None else None)
        ask = _cents(orderbook.best_ask_cents if orderbook is not None else None)
        if bid is None:
            bid = _cents(market_data.yes_bid_cents)
        if ask is None:
            ask = _cents(market_data.yes_ask_cents)

        side = Side.NO if held.side == Side.YES else Side.YES
        price: int | None
        if side == Side.NO:
            price = 100 - bid if bid is not None else None
        else:
            price = ask
        if price is None:
            market = self._get_market_price(market_data, orderbook)
            # The fallback goes through the same 1..99 rule: a microprice that rounds
            # to 0 or 100 would take at 100 cents. No signal; the exit retries next cycle.
            price = None if market is None else _cents(100 - market if side == Side.NO else market)
            if price is None:
                logger.debug("%s: refused and held, but no 1..99 price to exit at", contract_id)
                return None

        logger.warning(
            "REFUSED_FLATTEN contract=%s held=%s %d exit=%s %d @%d¢ (%s)",
            contract_id,
            held.side.value.upper(),
            held.quantity,
            side.value.upper(),
            held.quantity,
            price,
            "#2593/#2594",
        )
        self._partial_exits.discard(contract_id)
        return Signal(
            contract_id=contract_id,
            side=side,
            quantity=held.quantity,
            price_cents=price,
            edge_cents=0,
            model_prob=0.5,
            confidence=0.0,
            strategy=self.name,
            metadata={"exit": True, REFUSED_FLATTEN_KEY: "#2593/#2594"},
        )

    def _exit_signal(
        self,
        prediction: CachedPrediction,
        contract_id: str,
        side: Side,
        meta: dict[str, Any],
        *,
        quantity: int,
        price_cents: int,
        edge_cents: int,
    ) -> Signal:
        """An exit reports its probability the way every Signal does (#2165 b).

        ``model_prob`` is SIDE-RELATIVE: the settle bus (``SettlementEvent.prob_yes``) flips
        a ``side="no"`` value back to P(YES), so an exit that sells YES (buys NO) carries
        1 - P(YES). The P(YES) itself goes in ``metadata["forecast_prob"]``, which the ledger
        and ``compute_yes_prob`` read, under the entry's declaration rule: the model's
        attestation, or no declaration. The exits used to emit P(YES) whatever side they
        traded, so a NO exit settled and scored as the complement of its forecast.
        """
        p_yes = float(prediction.probability)
        meta["forecast_prob"] = p_yes
        attested_by = attestation_of(prediction.full_output)
        if attested_by is not None:
            declare(meta, ProbConvention.P_YES, directional_basis(attested_by))
        return Signal(
            contract_id=contract_id,
            side=side,
            quantity=quantity,
            price_cents=price_cents,
            edge_cents=edge_cents,
            model_prob=p_yes if side == Side.YES else 1.0 - p_yes,
            confidence=prediction.confidence,
            strategy=self.name,
            metadata=meta,
        )

    def _build_signal_metadata(
        self,
        prediction: CachedPrediction,
        contract_id: str = "",
    ) -> dict[str, Any]:
        """Extract model context from a prediction for JSONL logging."""
        out = prediction.full_output
        meta: dict[str, Any] = {
            "model_type": out.get("model_type", ""),
            "spot": out.get("spot"),
            "strike": out.get("strike"),
            "vol": out.get("vol"),
            "tte_years": out.get("tte_years"),
            "top_features": out.get("top_features", {}),
        }
        # RSI S3: a served θ's identity and the incumbent's P(YES) for this leg (P(YES),
        # not side-relative), so the ledger attributes the row to θ and keeps both numbers.
        theta = out.get(THETA_SERVED_KEY)
        if isinstance(theta, dict):
            meta[THETA_SERVED_KEY] = dict(theta)

        # Enrich with cross-exchange data when available
        if contract_id and self._contract_registry is not None:
            entry = self._contract_registry.get_by_exchange_id(contract_id)
            if entry is not None and entry.is_matched:
                k_info = entry.exchanges.get("kalshi")
                p_info = entry.exchanges.get("polymarket")
                meta["cross_exchange"] = {
                    "matched": True,
                    "kalshi_yes_cents": k_info.price_yes_cents if k_info else None,
                    "polymarket_yes_cents": p_info.price_yes_cents if p_info else None,
                    "price_diff_cents": entry.price_diff_cents,
                }

        return meta

    def _get_prediction(self, contract_id: str) -> CachedPrediction | None:
        """Get or compute a cached prediction for this contract.

        Routes through DomainRegistry if available, falls back to
        legacy direct model injection.
        """
        # Check cache first
        # Use contract_id directly as cache key; the model handles
        # game-level dedup internally (e.g. same game, different contract types
        # may share underlying predictions, but we cache at contract level
        # for simplicity — TTL keeps it fresh)
        cache_key = contract_id
        cached = self._prediction_cache.get(cache_key)
        if cached is not None:
            age = (datetime.now(UTC) - cached.predicted_at).total_seconds()
            if age < self._config.prediction_cache_seconds:
                return cached
        refused_at = self._refused_at.get(cache_key)
        if refused_at is not None:
            age = (datetime.now(UTC) - refused_at).total_seconds()
            if age < self._config.prediction_cache_seconds:
                return None
            del self._refused_at[cache_key]

        # Try registry path first
        if self._registry is not None:
            metadata = self._registry.parse_contract(contract_id)
            if metadata is None:
                return None  # No domain handles this contract

            model = self._registry.get_model_for_contract(contract_id)
            if model is None:
                return None

            try:
                # Merge strategy context with domain-specific context
                plugin = self._registry.get_plugin(contract_id)
                domain_ctx = plugin.get_prediction_context(metadata) if plugin else {}
                context = {**self._context, **domain_ctx}
                result = model.predict_full(contract_id, metadata, **context)

                # Phase-1 shadow forecaster (ADR-023 Option B): run the domain's
                # shadow_production model on the IDENTICAL context object built
                # above — NEVER re-call get_prediction_context (it mutates EWMA
                # state, so a second call would double its effect). Record-only,
                # domain-scoped to the forecaster's own domain. The try/except
                # here is pure defense-in-depth: ShadowForecaster.observe() is
                # already fail-soft and never raises, but a bug in a future
                # observe() implementation must still be unable to cost
                # production its signal — hence the guard isn't "beyond a
                # None-check" in spirit, it just can never fire in practice.
                if (
                    self._shadow_forecaster is not None
                    and metadata.domain == self._shadow_forecaster.domain
                ):
                    try:
                        if metadata.domain == "crypto":
                            # P1b (ADR-023): WARM the shadow's full-ladder memo
                            # (compute-only) on the IDENTICAL context — recording
                            # moved to LiveTrader's end-of-cycle single-writer pass
                            # (record_event_ladder), so all brackets of an event share
                            # ONE snapshot and the recorded partition telescopes to
                            # Σp≈1. No per-contract row (hence no geometry) is written
                            # here.
                            self._shadow_forecaster.warm(contract_id, metadata, **context)
                        else:
                            # Non-crypto shadow forecaster (out of P1b scope): the
                            # pre-P1b path — observe() records this contract now.
                            # market_price_cents is unavailable at this seam (market
                            # data/orderbook are on_market_data()'s parameters, resolved
                            # later); None lets observe() apply its own documented
                            # unknown-price placeholder so the row still lands, scoreable.
                            self._shadow_forecaster.observe(
                                contract_id,
                                metadata,
                                context,
                                market_price_cents=None,
                            )
                    except Exception:
                        logger.debug(
                            "shadow forecaster seam failed for %s", contract_id, exc_info=True
                        )

                # Prediction quality gate: checks should_trade flag, data
                # freshness, NaN ratio, and expert failure ratio.
                # Fail-open on gate exceptions to avoid blocking trading.
                try:
                    qc = self._quality_gate.check(
                        result,
                        context={
                            "data_freshness": context.get("data_freshness", {}),
                        },
                    )
                    if not qc.passed:
                        logger.warning(
                            "Quality gate blocked %s: %s (score=%.2f)",
                            contract_id,
                            qc.reason,
                            qc.quality_score,
                        )
                        return None
                except Exception:
                    logger.debug(
                        "Quality gate error for %s, failing open",
                        contract_id,
                        exc_info=True,
                    )

                prob = float(result.get("probability", 0.5))
                conf = float(result.get("confidence", 0.0))

                # Observe-only feature-starvation tripwire (never blocks). The
                # model already returns the neutral 0.5/conf-0 stub when its
                # feature pipeline is starved; surface that loudly instead of
                # letting the book go silently dark. Reads, never mutates.
                try:
                    from sibyl.monitoring.feature_starvation import (
                        classify_prediction,
                        get_counter,
                    )

                    _verdict = classify_prediction(result, prob, conf)
                    if _verdict is not None:
                        _groups = plugin.get_feature_groups() if plugin else None
                        get_counter().observe(
                            metadata.domain,
                            contract_id,
                            _verdict,
                            feature_groups=_groups,
                        )
                except Exception:
                    logger.debug(
                        "feature-starvation observe failed for %s",
                        contract_id,
                        exc_info=True,
                    )

                pred = CachedPrediction(
                    cache_key=cache_key,
                    probability=prob,
                    confidence=conf,
                    full_output=result,
                )
                self._prediction_cache[cache_key] = pred
                self._evict_prediction_cache()
                logger.debug(
                    "Predicted %s: prob=%.3f conf=%.2f",
                    contract_id,
                    prob,
                    conf,
                )
                return pred

            except PredictionRefusedError:
                # No prediction exists for this contract; the model logged why once.
                self._refused_at[cache_key] = datetime.now(UTC)
                return None
            except Exception:
                logger.exception("Prediction failed for %s", contract_id)
                return None

        # Legacy path: direct model injection (for testing)
        if self._model is not None:
            return self._get_prediction_legacy(contract_id)

        return None

    def _get_prediction_legacy(self, contract_id: str) -> CachedPrediction | None:
        """Legacy prediction path using directly injected model.

        Supports the old interface where model.predict() returns a dict
        with home_spread, total_points, home_win_probability keys.
        Used only when no registry is configured (testing).
        """
        assert self._model is not None  # Caller checks this

        # Use the old NFL-style parsing for legacy compatibility
        from sibyl.trading._legacy_parsing import parse_contract_id

        parsed = parse_contract_id(contract_id)
        if parsed is None:
            return None

        if not parsed.away_team:
            return None

        season = self._context.get("season", parsed.season)
        week = self._context.get("week")
        if week is None:
            return None

        cache_key = contract_id
        try:
            result = self._model.predict(
                home_team=parsed.home_team,
                away_team=parsed.away_team,
                season=season,
                week=week,
            )

            # Convert legacy dict to probability
            from sibyl.trading._legacy_parsing import contract_probability

            prob = contract_probability(parsed, result)
            if prob is None:
                return None

            conf = max(0.1, 1.0 - (result.get("spread_std", 13.5) / 20.0))

            pred = CachedPrediction(
                cache_key=cache_key,
                probability=prob,
                confidence=conf,
                full_output=result,
            )
            self._prediction_cache[cache_key] = pred
            self._evict_prediction_cache()
            return pred

        except Exception:
            logger.exception("Legacy prediction failed for %s", contract_id)
            return None

    def _get_touchable_quotes(
        self, market_data: MarketData, orderbook: OrderBook | None
    ) -> tuple[int | None, int | None]:
        """Best (bid, ask) for touchable-edge math, or (None, None).

        Prefers the order book's top-of-book, falls back to the market-data
        snapshot. Only a sane two-sided binary book (1 <= bid <= ask <= 99)
        qualifies — one-sided/crossed/degenerate quotes return (None, None) so
        the caller falls back to the legacy mid-based path rather than
        computing edge against garbage.
        """
        from sibyl.markets.paper_client import two_sided_quote_ok

        # Refuse a book the producer has DECLARED invented. A paper book always
        # looks two-sided -- it substitutes a synthetic `mid +- half_spread` when
        # no fresh quote is installed -- so (45, 55) off an untouched mid of 50
        # passes `two_sided_quote_ok` exactly like a real venue touch. Computing
        # edge against it prices the trade at a level neither side can trade, and
        # the caller stamps these very values into the alpha ledger's
        # `quote_bid_cents`/`quote_ask_cents`, whose whole contract is "this
        # decision priced against a real market".
        #
        # This must sit ABOVE the orderbook branch, not inside the market-data
        # one: `PaperMarketClient.to_orderbook` is by its own docstring "a
        # synthetic order book snapshot" generated from the same numbers, so a
        # guard below would be bypassed by the branch that runs first.
        #
        # Only a POSITIVE claim of staleness refuses. Nine of the ten `MarketData`
        # construction sites are real-exchange adapters that leave the field
        # unasserted, and demanding a `True` here would disable touchable edge for
        # every live venue -- silently, with the paper book still working and all
        # tests green, which is the exact failure shape this guard exists to stop.
        if market_data.quote_fresh is False:
            return None, None

        if orderbook is not None:
            bid, ask = orderbook.best_bid_cents, orderbook.best_ask_cents
            if two_sided_quote_ok(bid, ask):
                return bid, ask
        bid, ask = market_data.yes_bid_cents, market_data.yes_ask_cents
        if two_sided_quote_ok(bid, ask):
            return bid, ask
        return None, None

    def _get_market_price(self, market_data: MarketData, orderbook: OrderBook | None) -> int | None:
        """Extract the market price in cents for edge calculation.

        Prefers microprice from the order book (volume-weighted), falls
        back to midpoint, last trade price, then to yes_ask.
        """
        if orderbook is not None:
            bid = orderbook.best_bid_cents
            ask = orderbook.best_ask_cents
            if bid is not None and ask is not None:
                bid_size = orderbook.yes_bids[0].quantity if orderbook.yes_bids else 0
                ask_size = orderbook.yes_asks[0].quantity if orderbook.yes_asks else 0
                if bid_size > 0 and ask_size > 0:
                    from sibyl.execution.microprice import compute_microprice

                    return round(compute_microprice(bid, ask, bid_size, ask_size))
                mid = orderbook.mid_price_cents
                if mid is not None:
                    return round(mid)
                # No fallback to 50 — unknown price must not create phantom edge (audit C5)
                return None
        if market_data.last_price_cents and 1 <= market_data.last_price_cents <= 99:
            return market_data.last_price_cents
        if market_data.yes_ask_cents and 1 <= market_data.yes_ask_cents <= 99:
            return market_data.yes_ask_cents
        return None

    def _compute_effective_min_edge(
        self,
        market_price_cents: int,
        side: Side | None = None,
        domain: str | None = None,
    ) -> int:
        """Compute price-dependent min edge threshold.

        Applies favorite-longshot bias correction (Burgi, Deng & Whelan 2025,
        recalibrated with 11K-match empirical data) and YES/NO asymmetry
        correction (Becker 2025).

        When ``domain`` is provided and a matching entry exists in
        ``domain_price_bucket_overrides``, those buckets are used instead
        of the default ``price_bucket_edges``.

        Returns adjusted min_edge_cents (always >= 1).
        """
        base = self._config.min_edge_cents
        multiplier = 1.0

        # Resolve bucket table: domain override > default buckets
        buckets = self._config.price_bucket_edges
        if domain and self._config.domain_price_bucket_overrides:
            domain_buckets = self._config.domain_price_bucket_overrides.get(domain)
            if domain_buckets:
                buckets = domain_buckets

        # 7-bucket system takes priority when configured
        if buckets:
            for bucket, mult in buckets.items():
                lo_s, hi_s = bucket.split("-")
                lo, hi = int(lo_s), int(hi_s)
                if lo <= market_price_cents < hi or (hi == 100 and market_price_cents == 100):
                    multiplier = mult
                    break
        # Fallback: legacy 2-threshold system
        elif market_price_cents <= self._config.longshot_threshold_cents:
            multiplier = self._config.longshot_edge_multiplier
        elif market_price_cents >= self._config.favorite_threshold_cents:
            multiplier = self._config.favorite_edge_multiplier

        # YES/NO asymmetry (applied on top of bucket multiplier)
        if side == Side.YES and market_price_cents <= self._config.yes_lowprice_threshold_cents:
            multiplier = max(multiplier, self._config.yes_lowprice_edge_multiplier)
        elif side == Side.NO and market_price_cents >= self._config.no_highprice_threshold_cents:
            multiplier = min(multiplier, self._config.no_highprice_edge_multiplier)

        return max(1, round(base * multiplier))

    def _get_sentiment_scale(
        self,
        side: Side,
        contract_id: str,
        prediction: CachedPrediction,
    ) -> float:
        """Compute sentiment-based Kelly scaling factor.

        Returns 1.0 if sentiment agrees with the model direction (no
        adjustment), or ``sentiment_contra_scale`` if sentiment contradicts
        the predicted direction.

        Sentiment is fetched once per cycle per asset and cached.
        """
        if self._sentiment_fetcher is None:
            return 1.0

        # Extract asset from prediction context or contract ID
        asset = prediction.full_output.get("asset", "")
        if not asset:
            # Try extracting from contract ID (e.g. "KXBTC-..." → BTC)
            upper = contract_id.upper()
            for candidate in ("BTC", "ETH"):
                if candidate in upper:
                    asset = candidate
                    break
        if not asset:
            return 1.0

        # Fetch sentiment (cached per cycle via on_cycle_start clearing)
        if asset not in self._sentiment_cache:
            self._sentiment_cache[asset] = self._sentiment_fetcher.fetch(asset)
        snapshot = self._sentiment_cache[asset]

        # Default snapshot (all zeros) means no data — don't penalize
        if snapshot.is_default:
            return 1.0

        # Determine sentiment direction:
        #   reddit_engagement_ratio > 0 → bullish
        #   reddit_engagement_ratio < 0 → bearish
        #   reddit_engagement_ratio == 0 → neutral (no penalty)
        sentiment = snapshot.reddit_engagement_ratio
        if sentiment == 0.0:
            return 1.0

        # Model direction: YES = bullish, NO = bearish
        model_bullish = side == Side.YES

        # Sentiment agrees with model → no scaling
        if (sentiment > 0 and model_bullish) or (sentiment < 0 and not model_bullish):
            return 1.0

        # Sentiment contradicts model → scale down
        return float(self._config.sentiment_contra_scale)

    def _compute_maker_price(
        self,
        side: Side,
        orderbook: OrderBook,
        model_prob_cents: int,
        min_edge: int,
    ) -> int | None:
        """Compute passive maker price at/near the BBO.

        When the spread is wide enough, posting passively saves the
        half-spread (~+2.24pp per trade, Becker 2025) vs crossing.

        Returns a price in cents for the given side, or None if:
        - Order book lacks best_bid or best_ask
        - Passive price would violate the minimum edge requirement
        """
        best_bid = orderbook.best_bid_cents
        best_ask = orderbook.best_ask_cents
        if best_bid is None or best_ask is None:
            return None

        offset = self._config.maker_offset_cents

        if side == Side.YES:
            # YES buy: join bid side, offset moves toward ask
            passive_price = best_bid + offset
            # Edge check: model_prob_cents - passive_price >= min_edge
            if passive_price > model_prob_cents - min_edge:
                return None
            return int(max(1, min(99, passive_price)))

        # Side.NO: NO buy price = 100 - ask price, offset goes toward aggressive
        passive_price = (100 - best_ask) + offset
        # NO prob = 100 - model_prob_cents; edge = no_prob - passive_price >= min_edge
        no_prob_cents = 100 - model_prob_cents
        if passive_price > no_prob_cents - min_edge:
            return None
        return int(max(1, min(99, passive_price)))

    def _compute_meta_prob(self, full_output: dict[str, Any], market_price_cents: int) -> float:
        """Run meta-labeling classifier on this trade opportunity.

        Supports two interfaces:
        - Domain-agnostic MetaLabeler (preferred): uses extract_meta_features()
          to build meta-features from any domain's full_output dict.
        - Legacy NFL path: uses compute_meta_features_from_prediction() for
          backward compatibility with NFL-specific classifiers.
        """
        if self._meta_classifier is None:
            return 1.0

        try:
            # Domain-agnostic: MetaLabeler.extract_meta_features works
            # with any domain's full_output dict
            if hasattr(self._meta_classifier, "extract_meta_features"):
                meta_features = self._meta_classifier.extract_meta_features(
                    full_output,
                    market_price_cents,
                )
                return float(self._meta_classifier.predict_proba(meta_features))

            # Legacy NFL path (compute_meta_features_from_prediction)
            prediction_dict = {
                "predicted_spread": full_output.get("home_spread", 0.0),
                "probability": full_output.get("home_win_probability", 0.5),
                "vegas_spread": 0.0,
                "uncertainty": full_output.get("spread_std", 13.5),
            }
            meta_features = self._meta_classifier.compute_meta_features_from_prediction(
                prediction=prediction_dict,
                game_features=full_output.get("features", {}),
            )
            return float(self._meta_classifier.predict_probability(meta_features))
        except Exception:
            logger.warning("Meta-labeling failed, using conservative default 0.0")
            return 0.0

    def _get_correlation_group(self, contract_id: str) -> str | None:
        """Derive the correlation group from a contract ID.

        Uses the registry parser to extract the underlying asset (e.g., "BTC",
        "ETH") or domain-specific grouping (e.g., "KC" for NFL team).
        Returns None if no registry or contract unrecognized.
        """
        if self._registry is None:
            return None
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None:
            return None
        # Crypto: group by underlying asset
        asset = metadata.extra.get("asset")
        if asset:
            return str(asset)
        # NFL: group by game (team pair or single team)
        team = metadata.extra.get("team")
        if team:
            return str(team)
        return metadata.domain

    def _effective_portfolio_risk(self) -> float:
        """Compute portfolio risk accounting for cross-group correlation.

        Uses the standard portfolio variance formula:
            σ² = Σfᵢ² + 2ρ·Σ_{i<j} fᵢ·fⱼ

        Returns the square root (effective risk level).
        """
        allocs = list(self._group_kelly_used.values())
        n = len(allocs)
        if n == 0:
            return 0.0
        if n == 1:
            return allocs[0]

        rho = self._config.cross_group_correlation
        sum_sq = sum(f * f for f in allocs)
        sum_cross = sum(allocs[i] * allocs[j] for i in range(n) for j in range(i + 1, n))
        variance = sum_sq + 2 * rho * sum_cross
        return float(max(0.0, variance) ** 0.5)

    @staticmethod
    def _bounded_kelly(p: float, c: float) -> float:
        """Kelly fraction for bounded [0,1] prediction market contract.

        Uses KL divergence: f* = D_KL(p || c) / -log(c)
        where c = price_cents / 100 (market implied probability).

        Only valid for buying (p > c). Returns 0 when p <= c because
        the caller handles the NO side flip separately.
        """
        import math

        p = max(1e-6, min(1 - 1e-6, p))
        c = max(1e-6, min(1 - 1e-6, c))

        if p <= c:
            return 0.0

        kl = p * math.log(p / c) + (1 - p) * math.log((1 - p) / (1 - c))
        normalizer = -math.log(c)

        if normalizer < 1e-9:
            return 0.0
        return max(0.0, kl / normalizer)

    @staticmethod
    def _apply_shrinkage(kelly_frac: float, edge: float, n_effective: float) -> float:
        """Baker-McHale shrinkage: kelly * max(0, 1 - 1/(n·edge²)).

        Shrinks Kelly fraction based on estimation uncertainty.
        Small edge + small sample → heavy shrinkage toward zero.
        """
        if edge <= 0 or n_effective <= 0:
            return 0.0
        denom = n_effective * edge * edge
        if denom < 1e-300:
            return 0.0  # edge underflows — full shrinkage
        shrinkage = max(0.0, 1.0 - 1.0 / denom)
        return kelly_frac * shrinkage

    def _get_n_effective(self, full_output: dict[str, Any] | None) -> float:
        """Estimate effective sample size from model output.

        Priority: explicit calibration_n > Venn-ABERS interval width > config default.
        """
        if full_output is None:
            return float(self._config.default_n_effective)
        n = full_output.get("calibration_n")
        if n is not None and n > 0:
            return float(n)
        p_lo = full_output.get("prob_lower")
        p_hi = full_output.get("prob_upper")
        if p_lo is not None and p_hi is not None:
            width = max(float(p_hi) - float(p_lo), 1e-6)
            return 1.0 / (width * width)
        return float(self._config.default_n_effective)

    def _bayesian_kelly(
        self,
        p_lower: float,
        p_upper: float,
        market_prob: float,
        n_points: int = 50,
    ) -> float:
        """Kelly fraction integrated over Venn-ABERS interval.

        Assumes uniform posterior over [p_lower, p_upper].
        Trapezoidal quadrature of bounded Kelly.
        """
        if p_lower >= p_upper:
            return max(0.0, self._bounded_kelly(p_lower, market_prob))
        dp = (p_upper - p_lower) / (n_points - 1)
        total = 0.0
        for i in range(n_points):
            p = p_lower + i * dp
            k = max(0.0, self._bounded_kelly(p, market_prob))
            weight = 0.5 if (i == 0 or i == n_points - 1) else 1.0
            total += k * weight
        total *= dp
        return total / (p_upper - p_lower)

    def _nightly_regime_state(self) -> Any:
        """Cached nightly ``RegimeState`` for the ``adjust_from_state`` throttle.

        Returns ``None`` when ``SIBYL_REGIME_STATE_THROTTLE`` is off, the
        snapshot is missing, or on any error (→ the per-signal ``adjust()`` path
        runs unchanged). Loads ``data/regime/state.json`` at most every 300s so
        the per-signal hot path never does disk I/O.
        """
        if not _regime_state_throttle_enabled():
            return None
        import time

        now = time.monotonic()
        if now - getattr(self, "_nightly_regime_ts", 0.0) < 300.0:
            return getattr(self, "_nightly_regime", None)
        try:
            from sibyl.learning.regime_state import load_nightly_regime_state

            state = load_nightly_regime_state()
        except Exception:  # noqa: BLE001 — never let regime loading break sizing
            state = None
        self._nightly_regime = state
        self._nightly_regime_ts = now
        return state

    def _compute_quantity(
        self,
        model_prob: float,
        price_cents: int,
        meta_prob: float,
        group: str | None = None,
        realized_vol: float | None = None,
        full_output: dict[str, Any] | None = None,
        prob_lower: float | None = None,
        prob_upper: float | None = None,
    ) -> int:
        """Compute position size using bounded Kelly criterion.

        Uses KL-divergence Kelly for bounded [0,100]¢ contracts with:
        - Bayesian integration over Venn-ABERS intervals (when available)
        - Baker-McHale shrinkage for estimation uncertainty
        - Correlation-aware group/portfolio budget constraints
        - Vol-targeting overlay
        """
        if price_cents <= 0 or price_cents >= 100:
            return 0

        p = model_prob
        c = price_cents / 100.0

        # Conformal intervals: tighter bounds when available
        conformal_lower = full_output.get("conformal_lower") if full_output else None
        conformal_upper = full_output.get("conformal_upper") if full_output else None

        if conformal_lower is not None and conformal_upper is not None:
            if prob_lower is not None and prob_upper is not None:
                # Intersect conformal with Venn-ABERS for tightest valid interval
                new_lower = max(prob_lower, conformal_lower)
                new_upper = min(prob_upper, conformal_upper)
                if new_lower <= new_upper:
                    prob_lower = new_lower
                    prob_upper = new_upper
                else:
                    # M2: Intervals don't overlap — use conformal (typically more
                    # calibrated on recent data via ACI updates). The alternative
                    # would be union, but that produces uninformatively wide
                    # intervals. Discarding Venn-ABERS here is intentional:
                    # conformal intervals are adaptively recalibrated on
                    # settlements, while Venn-ABERS are static from training.
                    prob_lower = conformal_lower
                    prob_upper = conformal_upper
            else:
                # No Venn-ABERS — use conformal directly
                prob_lower = conformal_lower
                prob_upper = conformal_upper

        # Wasserstein-Kelly: DRO sizing uses worst-case probability directly
        if self._config.use_wasserstein_kelly:
            from sibyl.trading.wasserstein_kelly import (
                estimate_radius,
                wasserstein_kelly,
            )

            ensemble_std = full_output.get("ensemble_std") if full_output else None
            # Regime-aware radius scaling: widen in bear, tighten in bull
            hmm_regime_val = full_output.get("hmm_regime") if full_output else None
            radius = estimate_radius(
                prob_lower=prob_lower,
                prob_upper=prob_upper,
                ensemble_std=ensemble_std,
                default_radius=self._config.wasserstein_default_radius,
                min_radius=self._config.wasserstein_min_radius,
                hmm_regime=hmm_regime_val,
                regime_multipliers=self._config.regime_radius_multipliers,
            )
            kelly_raw = wasserstein_kelly(p, c, radius)
        elif prob_lower is not None and prob_upper is not None:
            # Bayesian Kelly when intervals available
            kelly_raw = self._bayesian_kelly(prob_lower, prob_upper, c)
        else:
            kelly_raw = self._bounded_kelly(p, c)

        if kelly_raw <= 0:
            return 0

        # Baker-McHale shrinkage
        edge = abs(p - c)
        n_eff = self._get_n_effective(full_output)
        # roadmap B2: feature drift inflates estimation uncertainty. A model
        # output may carry a drift_scale (>= 1.0) from its PSI monitor; treat
        # drift as a reduction in the effective sample size (n_eff /= scale^2),
        # so drift de-levers Kelly via the existing shrinkage. At drift_scale=1.0
        # (no drift / signal absent) this is an exact no-op — Kelly-only channel.
        drift_scale = 1.0
        if full_output is not None:
            try:
                drift_scale = max(1.0, float(full_output.get("drift_scale", 1.0)))
            except (TypeError, ValueError):
                drift_scale = 1.0
        if drift_scale > 1.0:
            n_eff = n_eff / (drift_scale * drift_scale)
        kelly_raw = self._apply_shrinkage(kelly_raw, edge, n_eff)

        if kelly_raw <= 0:
            return 0

        # Cross-asset correlation scaling: reduce Kelly when assets are highly correlated
        corr = full_output.get("cross_asset_correlation") if full_output else None
        if corr is not None and abs(corr) > self._config.correlation_scale_threshold:
            corr_scale = max(
                self._config.correlation_min_scale,
                1.0
                - (abs(corr) - self._config.correlation_scale_threshold)
                / (1.0 - self._config.correlation_scale_threshold),
            )
            kelly_raw *= corr_scale

        if kelly_raw <= 0:
            return 0

        # Regime execution tactics: multiplicative kelly_cap scaling
        kelly_cap = self._config.kelly_fraction_cap
        if self._regime_tactics is not None and full_output is not None:
            hmm_regime = full_output.get("hmm_regime")
            nightly = self._nightly_regime_state()
            if nightly is not None:
                # Overlay the nightly macro/credit/VIX regime on top of the
                # per-signal HMM (which is more current for crypto). adjust_from_state
                # compounds crisis/risk-off/panic Kelly reductions the per-signal
                # adjust() can't see. Dark flag; merge keeps the live HMM authority.
                from dataclasses import replace

                merged_hmm = (
                    int(hmm_regime)
                    if hmm_regime is not None
                    and not (isinstance(hmm_regime, float) and hmm_regime != hmm_regime)
                    else nightly.hmm_regime
                )
                _, kelly_cap = self._regime_tactics.adjust_from_state(
                    self._config.min_edge_cents,
                    kelly_cap,
                    replace(nightly, hmm_regime=merged_hmm),
                )
            else:
                _, kelly_cap = self._regime_tactics.adjust(
                    self._config.min_edge_cents,
                    kelly_cap,
                    hmm_regime,
                )

        # Regime-dependent Kelly cap: absolute caps constrain further (take min)
        if self._config.regime_kelly_caps is not None and full_output is not None:
            hmm_regime = full_output.get("hmm_regime")
            if hmm_regime is not None and not (
                isinstance(hmm_regime, float) and hmm_regime != hmm_regime
            ):
                regime_int = int(hmm_regime)
                if regime_int in self._config.regime_kelly_caps:
                    kelly_cap = min(kelly_cap, self._config.regime_kelly_caps[regime_int])

        kelly_capped = min(kelly_raw, kelly_cap)

        # Scale by meta-labeling quality
        if self._config.use_meta_labeling:
            if meta_prob < 0.4:
                meta_mult = 0.0
            elif meta_prob > 0.6:
                meta_mult = 1.0
            else:
                meta_mult = (meta_prob - 0.4) / 0.2
            kelly_capped *= meta_mult

        # Correlation-aware budget constraints
        if group is not None:
            # Group budget: cap allocation to this underlying
            group_used = self._group_kelly_used.get(group, 0.0)
            group_remaining = max(0.0, self._config.group_kelly_cap - group_used)
            kelly_capped = min(kelly_capped, group_remaining)

            # Portfolio budget: cap total effective risk across groups
            # Marginal risk of adding Δ to group g:
            # d(risk)/d(fg) ≈ (fg + ρ·Σfj) / risk
            current_risk = self._effective_portfolio_risk()
            portfolio_remaining = self._config.portfolio_kelly_cap - current_risk
            if portfolio_remaining <= 0:
                kelly_capped = 0.0
            elif current_risk > 0:
                rho = self._config.cross_group_correlation
                other_allocs = sum(v for k, v in self._group_kelly_used.items() if k != group)
                marginal = (group_used + rho * other_allocs) / current_risk
                max_kelly = portfolio_remaining / max(marginal, 0.01)
                kelly_capped = min(kelly_capped, max_kelly)

        # Vol-targeting overlay: scale Kelly by vol_target / realized_vol
        if self._config.vol_target > 0 and realized_vol is not None and realized_vol > 0:
            vol_scalar = min(self._config.vol_target / realized_vol, 2.0)
            kelly_capped *= vol_scalar

        # VolatilityTracker: reduce Kelly when realized settlement vol is elevated
        if self._vol_tracker is not None:
            kelly_capped *= self._vol_tracker.kelly_scale()

        # Weather NWP consensus scaling: boost when GFS/ECMWF agree, reduce when they disagree
        if self._config.use_weather_consensus and full_output is not None:
            nwp_disagree = full_output.get("nwp_disagreement_f")
            if nwp_disagree is not None and isinstance(nwp_disagree, (int, float)):
                if nwp_disagree <= self._config.weather_consensus_threshold_f:
                    kelly_capped *= self._config.weather_consensus_scale
                elif nwp_disagree >= self._config.weather_disagreement_threshold_f:
                    kelly_capped *= self._config.weather_disagreement_scale
                # Re-enforce Kelly cap — weather scaling must not exceed the cap (audit C1)
                kelly_capped = min(kelly_capped, kelly_cap)

        # Scale bankroll by domain weight from BL allocator
        effective_bankroll_cents = self._live_bankroll_cents
        if self._allocator is not None and group is not None:
            domain_weight = self._allocator.get_domain_weight(group)
            effective_bankroll_cents = round(
                self._live_bankroll_cents * domain_weight,
            )

        # M4: Guard against zero/negative bankroll — allocation weight could
        # theoretically reduce bankroll to 0. Minimum $1 prevents division
        # by zero and ensures we never size trades against a zero bankroll.
        effective_bankroll_cents = max(effective_bankroll_cents, 100)

        bankroll_dollars = effective_bankroll_cents / 100.0
        dollars_to_risk = kelly_capped * bankroll_dollars
        quantity = int(dollars_to_risk / c)

        quantity = min(quantity, self._config.max_contracts_per_signal)
        quantity = max(0, quantity)

        # Record allocation for correlation tracking.
        # Safe in async single-threaded context (live_trader processes contracts
        # sequentially). Budget is seeded from positions in on_cycle_start().
        if group is not None and quantity > 0:
            actual_fraction = (quantity * c) / bankroll_dollars
            new_total = self._group_kelly_used.get(group, 0.0) + actual_fraction
            # Hard cap: never exceed group_kelly_cap even if calculation drifts (audit C2)
            if new_total > self._config.group_kelly_cap * 1.5:
                logger.warning(
                    "Group %s allocation %.2f would exceed 1.5x cap %.2f — reducing qty to 0",
                    group,
                    new_total,
                    self._config.group_kelly_cap,
                )
                return 0
            self._group_kelly_used[group] = new_total

        return quantity
