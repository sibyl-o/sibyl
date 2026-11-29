"""
Configuration schema for Sibyl trading system.

Defines typed configuration dataclasses that mirror the TOML config file
structure. Supports environment variable interpolation for secrets.

Sections:
    [exchange.kalshi] — Kalshi API credentials and endpoints
    [exchange.polymarket] — Polymarket API credentials and endpoints
    [risk] — Risk management parameters
    [strategy.*] — Per-strategy configuration
    [monitoring] — Alerting and logging
    [domains.*] — Per-domain plugin configuration
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sibyl.architect.config import ArchitectConfig
from sibyl.constants import IPC_BASE_DIR
from sibyl.llm_budget import LLMBudgetConfig
from sibyl.trading.festina import FestinaConfig

logger = logging.getLogger(__name__)


@dataclass
class KalshiExchangeConfig:
    """Kalshi exchange connection settings."""

    api_key: str = ""
    user_id: str = ""
    private_key_path: str = ""
    base_url: str = "https://trading-api.kalshi.com"
    ws_url: str = "wss://trading-api.kalshi.com/trade-api/ws/v2"


@dataclass
class PolymarketExchangeConfig:
    """Polymarket CLOB exchange connection settings."""

    api_key: str = ""
    api_secret: str = ""
    passphrase: str = ""
    address: str = ""
    clob_url: str = "https://clob.polymarket.com"
    ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


@dataclass
class RiskConfig:
    """Global risk management parameters."""

    bankroll_cents: int = 100_000  # $1,000 default
    max_daily_loss_pct: float = 0.10  # 10% daily loss → kill switch
    max_drawdown_pct: float = 0.20  # 20% drawdown → kill switch
    max_consecutive_errors: int = 10
    # Which civil day this book's daily-loss budget runs on, by name:
    # KALSHI_ET, NYSE_SESSION, CME_TRADE_DATE, VENUE_UTC or INTERNAL_UTC.
    # None means "use the domain table in risk/kill_switch.py", which is the
    # right default for the Python books; the OCaml dx books declare it because
    # they run four venues and have no domain to derive it from.
    day_basis: str | None = None
    # Rolling-realized-loss kill switch (opt-in): sum of last N days' PnL%.
    # Catches alternating-sign drawdowns that streak/sharpe checks miss.
    rolling_realized_loss_enabled: bool = False
    rolling_realized_loss_window_days: int = 5
    max_rolling_realized_loss_pct: float = 0.07  # 7% over window → kill switch
    # Ruin: equity <= (1 - this) x bankroll_cents → kill switch "ruin". A FRACTION.
    # Measured against the bankroll, which no rebase moves; not cleared by the
    # daily paper reset.
    max_ruin_loss_pct: float = 0.50
    max_position_per_contract: int = 200
    max_total_exposure_pct: float = 0.50  # 50% of bankroll max exposed
    max_position_pct: float = 0.0  # Per-contract position limit (0 = auto: exposure/num_contracts)
    max_correlation_pct: float = 0.10  # Max 10% in correlated group
    enforce_feature_health: bool = True
    enforce_kill_switch: bool = True
    enforce_position_limits: bool = True
    enforce_cvar_gate: bool = True
    cvar_confidence: float = 0.95
    cvar_threshold_quantile: float = 0.90
    cvar_min_observations: int = 30
    cvar_elevated_cents: int = 5000
    cvar_extreme_cents: int = 10000
    cvar_refit_interval: int = 50
    cvar_ewma_halflife_days: float = 30.0
    # VPIN toxicity gate (opt-in)
    enforce_vpin_gate: bool = False
    vpin_bucket_volume: int = 50
    vpin_n_buckets: int = 50
    vpin_toxicity_threshold: float = 0.7
    vpin_scale_threshold: float = 0.5
    vpin_min_scale: float = 0.3
    vpin_classification: str = "tick"  # "tick" or "bvc" (Bulk Volume Classification)
    # Margin gate (opt-in, Layer 2.6, ADR-003 — futures-only, no-op for non-futures)
    enable_margin_gate: bool = False
    margin_warning_utilization_pct: float = 0.50
    margin_soft_block_utilization_pct: float = 0.70
    margin_kill_switch_utilization_pct: float = 0.85
    margin_overnight_buffer_pct: float = 0.20
    margin_enable_cross_product_offsets: bool = True
    # Drawdown predictor (opt-in, NOT a risk layer — scales Kelly via strategy)
    enable_drawdown_predictor: bool = False
    drawdown_target_pct: float = 0.05
    drawdown_forecast_days: int = 7
    drawdown_kelly_min_scale: float = 0.3
    # Flash crash detector (opt-in, enhances kill switch — NOT a separate layer)
    enforce_flash_crash: bool = False
    flash_crash_cusum_threshold: float = 8.0
    flash_crash_vpin_threshold: float = 0.6
    flash_crash_spread_multiplier: float = 3.0
    flash_crash_cooldown_seconds: int = 600
    # Domain-degradation + data-quality + correlation-stress gates (opt-in, all
    # observe-first; see RiskManagerConfig for the per-gate rationale). DEFAULT
    # FALSE — flip per-book only after the observe soak shows ~0 false-positives.
    enforce_feature_starvation: bool = False  # #1078: feature-starved domain
    enforce_data_quality_halt: bool = False  # #1080-A: scoped data-quality halt
    data_quality_env: str = "paper"  # data-quality halt namespace (paper|live)
    enforce_correlation_stress: bool = False  # #1090: correlation-stress sizing
    # Option-strategy caps (paper_alpaca / kalshi / ibkr DX configs).
    # Read by the OCaml option-strategy harness via the config TOML;
    # Python-side risk gate is a follow-up. None = unset (no enforcement).
    # All fields nullable so equity-only configs are unaffected.
    initial_balance_cents: int | None = None
    max_abs_delta: float | None = None
    max_abs_gamma: float | None = None
    max_abs_vega: float | None = None
    max_concentration: float | None = None
    max_exposure_pct: float | None = None

    def __post_init__(self) -> None:
        # Validate enum-like config loudly at load — a typo'd value must fail
        # fast, not silently mis-namespace a halt or quietly disable a gate.
        if self.data_quality_env not in ("paper", "live"):
            raise ValueError(
                f"RiskConfig.data_quality_env must be 'paper' or 'live', "
                f"got {self.data_quality_env!r}"
            )


@dataclass
class CharacterRegimeConfig:
    """VIX × Correlation character regime classification."""

    enabled: bool = False
    vix_low_percentile: float = 33.0
    vix_high_percentile: float = 67.0
    vix_window: int = 252
    calm_edge_mult: float = 1.0
    calm_kelly_scale: float = 1.0
    trending_edge_mult: float = 0.9
    trending_kelly_scale: float = 0.9
    volatile_edge_mult: float = 1.3
    volatile_kelly_scale: float = 0.6
    crisis_edge_mult: float = 1.5
    crisis_kelly_scale: float = 0.3


@dataclass
class ConsensusFilterConfig:
    """Expert consensus gating configuration (model-expert layer).

    Applied pre-combine in DirichletStacker/NeuralStacker: requires K-of-N
    experts to agree on direction before combining predictions.
    """

    enabled: bool = False
    min_expert_agreement: float = 0.6  # Fraction of experts that must agree (0.6 = 60%)
    consensus_rejection_action: str = "skip"  # "skip" = skip trade, "scale" = scale Kelly down


@dataclass
class DirectionalStrategyConfig:
    """Directional strategy parameters."""

    enabled: bool = True
    min_edge_cents: int = 5
    max_contracts_per_signal: int = 50
    kelly_fraction_cap: float = 0.25
    use_meta_labeling: bool = True
    min_meta_prob: float = 0.40
    prediction_cache_seconds: int = 300
    prediction_cache_max_entries: int = 500  # H2: LRU eviction threshold
    cooldown_seconds: int = 60
    # Exit signal parameters
    exit_edge_cents: int = 0  # Close when edge drops to this (0 = no edge left)
    # Correlation-aware Kelly sizing
    group_kelly_cap: float = 0.15
    portfolio_kelly_cap: float = 0.25
    cross_group_correlation: float = 0.7
    # Vol-targeting: scale Kelly by vol_target / realized_vol (0 = disabled)
    vol_target: float = 0.0
    # Per-trade round-trip cost in cents (commissions/fees folded into edge net).
    # 0 disables; equities default 0 (commissions handled separately),
    # prediction markets default 4-10 depending on venue. Used by
    # paper_equities_{30d,60d,90d,120d,250d} + kraken/public configs.
    round_trip_cost_cents: int = 0
    # Base strategy fields (inherited by DirectionalConfig from StrategyConfig)
    min_confidence: float = 0.50
    enabled_sports: list[str] = field(default_factory=lambda: ["nfl"])

    # Kelly sizing
    use_kelly_sizing: bool = True
    enable_exits: bool = True

    # Baker-McHale shrinkage default sample size
    default_n_effective: float = 250.0

    # Cross-asset correlation scaling
    correlation_scale_threshold: float = 0.85
    correlation_min_scale: float = 0.3

    # Favorite-longshot bias filter
    longshot_threshold_cents: int = 15
    longshot_edge_multiplier: float = 2.0
    favorite_threshold_cents: int = 85
    favorite_edge_multiplier: float = 0.6

    # 7-bucket price regime edge multipliers (Burgi et al. 2025 + 11K-match empirical)
    price_bucket_edges: dict[str, float] = field(
        default_factory=lambda: {
            "0-5": 4.0,
            "5-15": 2.2,
            "15-30": 1.4,
            "30-70": 1.0,
            "70-85": 0.6,
            "85-95": 0.8,
            "95-100": 1.5,
        }
    )

    # Per-domain bucket overrides: domain name -> bucket dict.
    # When a contract's domain matches, uses that domain's buckets instead of default.
    # Example: {"crypto": {"0-10": 3.5, "10-30": 1.5, "30-70": 1.0, "70-90": 0.7, "90-100": 1.3}}
    domain_price_bucket_overrides: dict[str, dict[str, float]] = field(default_factory=dict)

    # YES/NO asymmetry correction
    yes_lowprice_threshold_cents: int = 10
    yes_lowprice_edge_multiplier: float = 2.5
    no_highprice_threshold_cents: int = 90
    no_highprice_edge_multiplier: float = 0.5

    # Maker positioning
    maker_enabled: bool = True
    maker_spread_threshold_cents: int = 4
    maker_offset_cents: int = 0
    maker_max_wait_seconds: float = 60.0
    maker_requote_aggression_cents: int = 1
    maker_max_requotes: int = 3

    # Calibration regime gate
    calibration_regime_filter: bool = False
    calibration_audit_path: str = ""
    overconfident_scale: float = 0.5
    underconfident_scale: float = 0.5

    # Wasserstein-Kelly DRO sizing
    use_wasserstein_kelly: bool = False
    wasserstein_default_radius: float = 0.05
    wasserstein_min_radius: float = 0.01

    # Exit: stop-loss on unrealized position loss (0 = disabled)
    stop_loss_cents: int = 0
    partial_exit_enabled: bool = False
    partial_exit_edge_cents: int = 5

    # Dynamic exit: ramp up exit threshold near expiry
    dynamic_exit_enabled: bool = False
    dynamic_exit_ramp_hours: float = 24.0

    # Options-divergence signal (opt-in, disabled by default)
    use_options_divergence: bool = False
    min_options_divergence_pct: float = 8.0
    options_divergence_weight: float = 0.5

    # Settlement zone boost (F2)
    use_settlement_boost: bool = False
    settlement_zone_hours: float = 4.0
    settlement_edge_boost: float = 0.5

    # HMM regime-dependent Kelly caps: {0: bull_cap, 1: neutral_cap, 2: bear_cap}
    # None = disabled (uses static kelly_fraction_cap)
    regime_kelly_caps: dict[int, float] | None = None
    # Wasserstein-Kelly regime radius multipliers: {0: bull_mult, 1: neutral_mult, 2: bear_mult}
    regime_radius_multipliers: dict[int, float] | None = None

    # Expiry gamma scaling
    use_expiry_gamma_scaler: bool = False
    expiry_min_tte_hours: float = 1.0
    expiry_ramp_start_hours: float = 24.0
    expiry_min_scale: float = 0.25

    # Event-driven calendar (F4)
    use_event_scaling: bool = False
    event_edge_multipliers: dict[str, float] | None = None
    event_cooldown_hours: float = 2.0
    event_approach_boost: float = 0.2
    event_approach_hours: float = 4.0

    # CUSUM structural break detection (G6)
    use_cusum: bool = False
    cusum_threshold: float = 5.0
    cusum_drift: float = 0.5
    cusum_cooldown_seconds: int = 300

    # LaSCal label-shift recalibration (G7)
    use_lascal: bool = False
    lascal_source_prior: float = 0.5
    lascal_ema_alpha: float = 0.05

    # Sentiment contra-signal filter (G9)
    use_sentiment_filter: bool = False
    sentiment_contra_scale: float = 0.5

    # Propagator impact model (H8)
    use_propagator_model: bool = False

    # Cost model: use order-book-aware dynamic slippage estimation
    use_dynamic_cost_model: bool = False

    # PIN-based entry filtering: pause when informed trading probability is high
    use_pin_filter: bool = False
    pin_pause_threshold: float = 0.40

    # Diagnostic mode: log every signal evaluation with full context
    diagnostic_mode: bool = False

    # Regime execution tactics (N2): multiplicative scaling of min_edge + kelly_cap
    use_regime_tactics: bool = False
    bull_min_edge_mult: float = 1.25
    neutral_min_edge_mult: float = 1.0
    bear_min_edge_mult: float = 0.75
    bull_kelly_scale: float = 0.8
    neutral_kelly_scale: float = 1.0
    bear_kelly_scale: float = 0.6
    unknown_regime_mult: float = 1.0
    unknown_kelly_scale: float = 1.0

    # Logit diffusion post-jump edge scaling
    use_logit_diffusion: bool = False
    logit_jump_scale: float = 0.5

    # VolatilityTracker: EWMA realized-vol from settlement P&L
    use_vol_tracker: bool = False
    vol_tracker_window: int = 50
    vol_tracker_halflife: float = 24.0
    vol_tracker_target_vol: float = 0.10
    vol_tracker_min_kelly_scale: float = 0.3

    # Weather consensus: boost/reduce Kelly when GFS/ECMWF models agree/disagree
    use_weather_consensus: bool = False
    weather_consensus_scale: float = 1.5
    weather_disagreement_scale: float = 0.5
    weather_consensus_threshold_f: float = 2.0
    weather_disagreement_threshold_f: float = 5.0


@dataclass
class ArbitrageStrategyConfig:
    """Arbitrage strategy parameters."""

    enabled: bool = True
    min_edge_cents: int = 3
    max_contracts_per_signal: int = 100
    cooldown_seconds: int = 10


@dataclass
class StatArbStrategyConfig:
    """Statistical arbitrage parameters."""

    enabled: bool = False  # Off by default — needs pair definitions
    z_score_threshold: float = 2.0
    lookback_window: int = 100
    min_observations: int = 20
    max_contracts_per_signal: int = 50


@dataclass
class MarketMakerStrategyConfig:
    """Market maker parameters."""

    enabled: bool = False
    base_spread_cents: int = 2
    max_inventory: int = 100
    quote_size: int = 10
    uncertainty_multiplier: float = 4.0


@dataclass
class CrossExchangeArbStrategyConfig:
    """Cross-exchange arbitrage parameters (Kalshi ↔ Polymarket)."""

    enabled: bool = False  # Off by default — requires both exchange credentials
    min_edge_cents: int = 5
    max_contracts_per_leg: int = 50
    cooldown_seconds: int = 10
    max_open_pairs: int = 20
    scan_interval_seconds: float = 15.0
    unhedged_timeout_seconds: float = 60.0


@dataclass
class EnsembleStrategyConfig:
    """Signal ensemble (multi-strategy voting) parameters."""

    enabled: bool = False
    strategies: list[str] = field(default_factory=lambda: ["directional", "longshot_fader"])
    min_agreement: float = 0.5
    combination_method: str = "confidence_weighted"
    require_unanimous_edge: bool = True


@dataclass
class PortfolioAllocatorConfig:
    """Black-Litterman cross-domain portfolio allocation parameters."""

    enabled: bool = False  # Off by default — requires multiple active domains
    risk_aversion: float = 2.5
    tau: float = 0.05
    min_weight: float = 0.05
    max_weight: float = 0.60
    equilibrium_method: str = "equal"  # "equal" or "tracker"
    denoise_covariance: bool = True  # Marchenko-Pastur RMT denoising


@dataclass
class ContextualBanditStrategyConfig:
    """Contextual bandit strategy selector parameters."""

    enabled: bool = False  # Off by default (requires market data)
    alpha: float = 1.0
    context_dim: int = 7
    fallback_to_thompson: bool = True
    min_context_updates: int = 10


@dataclass
class MeanReversionStrategyConfig:
    """Mean-reversion strategy parameters."""

    enabled: bool = False  # Off by default — opt-in strategy
    entry_z_threshold: float = 2.0
    exit_z_threshold: float = 0.5
    lookback_window: int = 50
    velocity_lookback: int = 5
    min_observations: int = 20
    min_days_to_expiry: float = 1.0
    reversion_confidence: float = 0.6
    kelly_fraction_cap: float = 0.10
    max_contracts_per_signal: int = 50
    cooldown_seconds: int = 120


@dataclass
class WeatherStrategyConfig:
    """Weather strategy parameters.

    Maps to ``[strategy.weather]`` in TOML. Controls the
    ``WeatherStrategyWrapper`` that drives ``WeatherForecastFeeder`` each
    cycle. Enabled by default so both the directional and ensemble weather
    books get live forecasts without requiring an explicit config change.
    """

    use_forecast_feeder: bool = True  # wrap weather strategies in WeatherStrategyWrapper


@dataclass
class FuturesStrategyConfig:
    """Futures-overlay strategy parameters (TSMOM + equity-index beta hedge).

    Maps to ``[strategy.futures]`` in TOML. Used by
    ``create_strategy("futures", ...)`` in ``cli/factory.py`` to instantiate
    a :class:`sibyl.trading.futures.tsmom_strategy.TSMOMStrategy` for paper
    trading. The beta-hedge overlay is opt-in via ``beta_hedge_enabled``.

    Phase 1 of ADR-003. Defaults track Moskowitz-Ooi-Pedersen (2012).
    """

    enabled: bool = False  # Off by default — opt-in
    enabled_roots: list[str] = field(
        default_factory=lambda: ["ES", "MES", "ZN", "ZB", "VX"],
    )
    lookback_observations: int = 252
    target_vol_annualized: float = 0.10
    max_leverage_per_family: float = 2.0
    max_contracts_per_family: int = 10
    base_capital_cents: int = 10_000_000
    min_signal_magnitude: float = 0.02
    rebalance_cooldown_seconds: int = 86_400 * 27  # ~monthly
    # Beta-hedge overlay knobs (consumed by EquityIndexBetaHedge when
    # wired in a follow-up PR — currently no-op).
    beta_hedge_enabled: bool = False
    beta_hedge_underlying: str = "SPY"
    beta_hedge_target_beta: float = 0.0
    # Source for the continuous-series fetcher. "parquet" reads
    # ``data/futures/<root>_continuous.parquet`` (per-family); "none"
    # disables fetching (strategy emits no signals — useful for boot
    # smoke-testing before the parquet pipeline exists).
    series_source: str = "none"


@dataclass
class EquitiesValueStrategyConfig:
    """Per-cycle equities value-rebalance parameters (holding-horizon soak).

    Maps to ``[strategy.equities_value]`` in TOML. When ``enabled``, the equities
    paper trader uses :class:`sibyl.trading.equities_value.
    EquitiesValueRebalanceStrategy` instead of the prediction-market
    DirectionalStrategy. The 6 ``sibyl-paper-equities*`` services share one model
    and differ ONLY by ``max_holding_days`` (the holding horizon under test). The
    strategy keeps its own isolated dollar NAV ledger (``state_path``) and places
    no broker orders, so it never conflicts with Festina's shared Alpaca book.
    """

    enabled: bool = False  # opt-in — when False the equities trader stays directional
    model_dir: str = "models/equities_v7"
    top_n: int = 20
    max_holding_days: int = 252  # the per-horizon knob (30/60/90/120/250)
    min_piotroski: int = 5
    min_altman_z: float = 2.0
    max_sector_pct: float = 0.25
    include_adrs: bool = False
    bankroll_dollars: float = 25_000.0
    round_trip_cost_bps: float = 5.0  # per-side cost; keeps short vs long horizons honest
    state_path: str = ""  # isolated ledger JSON; e.g. data/paper_equities_30d_state.json


@dataclass
class StrategyConfigs:
    """All strategy configurations."""

    directional: DirectionalStrategyConfig = field(default_factory=DirectionalStrategyConfig)
    arbitrage: ArbitrageStrategyConfig = field(default_factory=ArbitrageStrategyConfig)
    stat_arb: StatArbStrategyConfig = field(default_factory=StatArbStrategyConfig)
    market_maker: MarketMakerStrategyConfig = field(default_factory=MarketMakerStrategyConfig)
    cross_exchange_arb: CrossExchangeArbStrategyConfig = field(
        default_factory=CrossExchangeArbStrategyConfig,
    )
    ensemble: EnsembleStrategyConfig = field(default_factory=EnsembleStrategyConfig)
    contextual_bandit: ContextualBanditStrategyConfig = field(
        default_factory=ContextualBanditStrategyConfig,
    )
    portfolio: PortfolioAllocatorConfig = field(
        default_factory=PortfolioAllocatorConfig,
    )
    mean_reversion: MeanReversionStrategyConfig = field(
        default_factory=MeanReversionStrategyConfig,
    )
    futures: FuturesStrategyConfig = field(default_factory=FuturesStrategyConfig)
    equities_value: EquitiesValueStrategyConfig = field(
        default_factory=EquitiesValueStrategyConfig,
    )
    weather: WeatherStrategyConfig = field(default_factory=WeatherStrategyConfig)


@dataclass
class LoggingConfig:
    """Structured logging configuration."""

    level: str = "INFO"
    json_output: bool | None = None  # None = auto-detect (TTY→pretty, non-TTY→JSON)
    log_dir: str = ""
    domain_levels: dict[str, str] = field(default_factory=dict)


@dataclass
class MonitoringConfig:
    """Monitoring and alerting configuration."""

    log_trades: bool = True
    log_dir: str = ""
    alert_on_kill_switch: bool = True
    alert_on_drawdown_pct: float = 0.10  # Alert at 10% drawdown
    pnl_snapshot_interval_seconds: int = 60


@dataclass
class DomainConfig:
    """Per-domain plugin configuration."""

    enabled: bool = True
    model_dir: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class ClaudeValidatorConfig:
    """Claude signal validator configuration."""

    enabled: bool = False
    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    timeout_seconds: float = 10.0


@dataclass
class MLflowConfig:
    """MLflow experiment tracking configuration."""

    enabled: bool = False
    tracking_uri: str = ""  # Empty = default local ./mlruns
    experiment_name: str = "sibyl-training"


@dataclass
class IntegrationsConfig:
    """Optional integrations configuration."""

    mlflow: MLflowConfig = field(default_factory=MLflowConfig)


@dataclass
class StreamingConfig:
    """WebSocket streaming configuration (maps to [streaming] in TOML)."""

    enabled: bool = False
    poll_slowdown_factor: float = 3.0
    max_signals_per_second: float = 10.0
    subscribe_orderbook: bool = False
    reconnect_delay_seconds: float = 5.0
    max_reconnect_attempts: int = 10


@dataclass
class MonitorConfig:
    """Autonomous paper trading monitor configuration (maps to [monitor] in TOML)."""

    enabled: bool = False
    check_interval_seconds: float = 1800.0  # 30 minutes
    overrides_path: str = "data/monitor_overrides.json"
    experiment_log_path: str = "data/monitor_experiment.jsonl"
    # Safety bounds for auto-adjustments
    min_edge_floor: int = 3  # Never set min_edge_cents below this
    min_edge_ceiling: int = 15  # Never set min_edge_cents above this
    kelly_cap_floor: float = 0.02
    kelly_cap_ceiling: float = 0.25
    cooldown_cycles: int = 2  # Min cycles between adjustments


@dataclass
class PPOTunerConfig:
    """PPO strategy tuner configuration (maps to [ppo_tuner] in TOML)."""

    enabled: bool = False
    update_every_n_cycles: int = 50
    min_edge_floor: int = 3
    min_edge_ceiling: int = 15
    kelly_cap_floor: float = 0.05
    kelly_cap_ceiling: float = 0.25
    edge_step_cents: int = 1
    kelly_step: float = 0.02
    model_path: str = ""
    offline_log_dir: str = ""
    offline_training_steps: int = 10_000
    sharpe_window_hours: float = 24.0


@dataclass
class SmartRouterConfig:
    """Smart order routing configuration (maps to [smart_router] in TOML)."""

    enabled: bool = False  # Off by default — requires both exchange credentials
    min_price_advantage_cents: int = 1
    cache_ttl_seconds: float = 5.0
    use_price_discovery_tiebreak: bool = True
    min_is_advantage: float = 0.05
    use_latency_adjustment: bool = True


@dataclass
class DXBridgeConfig:
    """Configuration for OCaml derivatives engine IPC bridge."""

    enabled: bool = False
    base_dir: str = IPC_BASE_DIR + "/"
    heartbeat_interval_s: float = 5.0
    position_stale_s: float = 30.0
    signal_instruments: list[str] = field(default_factory=list)


@dataclass
class ExecutionQualityConfig:
    """Execution quality monitoring and retrain trigger."""

    enabled: bool = False
    min_trades: int = 50
    edge_capture_threshold: float = 0.3


@dataclass
class HawkesConfig:
    """Hawkes self-exciting point process for order flow."""

    enabled: bool = False
    mu: float = 1.0
    alpha: float = 0.3
    beta: float = 1.0


@dataclass
class ExecutionTimingConfig:
    """Execution timing analyzer — defer to liquid windows."""

    enabled: bool = False
    max_deferral_hours: int = 6
    liquidity_threshold: float = 0.3


@dataclass
class MakerTakerConfig:
    """Maker/taker optimizer — limit vs market order selection."""

    enabled: bool = False
    fee_cents: float = 1.0
    expected_queue_hours: float = 0.5


@dataclass
class ExecutionMLConfig:
    """XGBoost execution ML selector — learned order type."""

    enabled: bool = False
    model_path: str = ""


@dataclass
class AllocationConfig:
    """Portfolio allocation parameters (maps to [allocation] in TOML)."""

    enabled: bool = False
    total_bankroll_cents: int = 2_000_000  # $20K default
    rebalance_interval_days: int = 30
    use_entropy_pooling: bool = False
    correlation_regime_scaling: bool = True
    high_corr_exposure_factor: float = 0.7  # 30% reduction in high-corr regime
    allocation_path: str = "data/allocation.json"
    min_history_days: int = 30


@dataclass
class ServingConfig:
    """gRPC model serving configuration."""

    enabled: bool = False
    server_address: str = "localhost:50051"
    timeout_seconds: float = 5.0
    retry_count: int = 2
    remote_experts: list[str] = field(default_factory=list)


@dataclass
class DeviceManagerConfig:
    """GPU device selection configuration."""

    force_device: str = ""
    prefer_gpu: bool = True
    probe_matmul: bool = True
    memory_budget_mb: int = 0


@dataclass
class KrakenExchangeConfig:
    """Kraken exchange connection settings."""

    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://api.kraken.com"


@dataclass
class IBKRExchangeConfig:
    """Interactive Brokers TWS/Gateway connection settings."""

    host: str = "localhost"
    port: int = 4002
    client_id: int = 1
    paper: bool = True


@dataclass
class AlpacaExchangeConfig:
    """Alpaca exchange connection settings."""

    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://paper-api.alpaca.markets"
    feed: str = "iex"


@dataclass
class PublicExchangeConfig:
    """Public.com exchange connection settings."""

    api_secret: str = ""
    account_id: str = ""
    validity_minutes: int = 15


@dataclass
class EventBusConfig:
    """PostgreSQL event bus configuration (maps to [event_bus] in TOML)."""

    enabled: bool = True
    replay_hours: int = 24
    retention_days: int = 30


@dataclass
class MarketBandFilterConfig:
    """Mid-band trade filter (maps to [trader.market_band_filter] in TOML).

    Domain-scoped signal gate applied in LiveTrader AFTER the pre-gate ledger
    record and BEFORE the risk/approval pipeline: for signals whose domain is
    in ``domains``, trading is rejected (measurement/recording never is) when
    band = |price_cents/100 - 0.5| < band_min or > band_max.

    Default band provenance — S1 skill map, live gmk, n=384 side-reconstructed
    settled v16b contracts: v16b skill vs Kalshi mid = +0.017 overall; +0.105
    with 80.6% hit in the MID band |market_prob - 0.5| in [0.15, 0.35] (n=103);
    ~zero near-money (<0.15); NEGATIVE (-0.065) far-OTM (>0.35). Disabled by
    default per the overlays-off repo convention; enable per-book in TOML.
    """

    enabled: bool = False
    domains: list[str] = field(default_factory=lambda: ["crypto"])
    band_min: float = 0.15
    band_max: float = 0.35


@dataclass
class QuoteQualityConfig:
    """Real-quote provenance gate (maps to [trader.quote_quality] in TOML).

    Root cause (quote-fix, 2026-07): the crypto paper book never traded
    against real Kalshi quotes — model-seeded quotes gave edge ≡ 0 (signal
    drought), 50¢ defaults gave fantasy 35-45¢ edges (1300 signals/hr). The
    paper client now carries per-contract quote provenance
    (kalshi_live / model_seed / default) + a freshness timestamp; this block
    configures the fail-honest ENTRY gate and the touchable-price edge.

    - ``require_real_quotes``: skip signal → trade for contracts whose quote
      is not (kalshi_live AND age <= max_quote_age_s AND spread <=
      max_spread_cents). Measurement is NEVER skipped — the pre-gate ledger
      record still fires for skipped contracts (ADR-021 measure-everything).
    - ``use_touchable_edge``: DirectionalStrategy computes edge against the
      price actually TRADEABLE (YES: model − ask; NO: bid − model) and prices
      entries to cross the spread, instead of edge-vs-mid.
    - ``sweep_interval_s``: minimum interval between full public-endpoint
      quote sweeps (floored at 120s by the factory).

    Defaults OFF (overlays-off repo convention); the crypto paper book enables
    require_real_quotes + use_touchable_edge in its TOML.
    """

    require_real_quotes: bool = False
    domains: list[str] = field(default_factory=lambda: ["crypto"])
    max_quote_age_s: float = 240.0
    max_spread_cents: int = 20
    use_touchable_edge: bool = False
    sweep_interval_s: float = 120.0


@dataclass
class ShadowPredictorConfig:
    """In-process shadow forecaster (maps to [trader.shadow_predictor] in TOML).

    Phase 1 (ADR-023, panel Option B): a domain's ``shadow_production`` model
    predicts IN-PROCESS alongside the live strategy, on the identical
    prediction ``context``, and records to the alpha event ledger under its
    OWN explicit identity — record-only, never trading, never blocking the
    production cycle. This is what lets a ledger-backed paired comparison
    accrue for the mandatory live-gate without a separate shadow trading
    service (see ``docs/superpowers/plans/2026-07-04-phase1-shadow-forecaster.md``).

    Crypto-only in Phase 1 — other domains (weather/economics record-only
    shadows) fan out "after crypto proves the lap" (plan Out of Scope).
    Disabled by default per the overlays-off repo convention.
    """

    enabled: bool = False
    domains: list[str] = field(default_factory=lambda: ["crypto"])


@dataclass
class TraderConfig:
    """Live trader runtime configuration (maps to [trader] in TOML)."""

    mode: str = "paper"
    domain: str = ""
    # Explicit model ID override. Empty → load the `production` registry entry
    # for `domain` (existing behavior). Non-empty → load that exact model,
    # which lets the A/B tournament and autopilot canary flow run variants
    # against the same domain concurrently. See plan item S2.
    model_id: str = ""
    poll_interval_seconds: float = 5.0
    equity_snapshot_interval_seconds: float = 60.0
    max_contracts_per_cycle: int = 50
    reconciliation_interval_seconds: float = 3600.0
    contract_ids: list[str] = field(default_factory=list)
    auto_generate_contracts: bool = False
    contract_refresh_interval_seconds: float = 0.0  # 0 = disabled
    checkpoint_path: str = ""
    empty_cycle_warn_threshold: int = 10
    reconciliation_auto_fix: bool = False
    reconciliation_auto_fix_max_qty: int = 1
    reconciliation_escalation_threshold: int = 3
    allocation_path: str = ""  # Path to allocation.json for per-domain bankroll caps
    paper_spread_cents: int = 6  # Realistic spread for paper mode (0 = zero spread)
    paper_slippage_cents: int = 1  # Slippage cost model for paper mode
    ipc_heartbeat_interval_seconds: float = 30.0
    """Cadence for writing /tmp/sibyl-dx/heartbeat.json sibyl_last_seen.

    Anchor for the cross-runtime liveness signal: OCaml DX writes
    dx_last_seen on its event loop; Python paper traders write
    sibyl_last_seen here. Set to 0 to disable (e.g., in tests).
    """

    heartbeat_path: str = ""
    """Process-liveness heartbeat file path (HeartbeatMonitor).

    Set to a unique per-trader path so the
    sibyl-heartbeat-watcher.timer can detect a hung trader by mtime.
    Example: "/tmp/sibyl-heartbeat-nhl". Empty disables the
    HeartbeatMonitor entirely (the IPC heartbeat above is a separate,
    DX-engine-facing thing).
    """

    heartbeat_alert_path: str = "data/alerts.jsonl"
    """JSONL file the HeartbeatMonitor appends alerts to (kill-switch
    triggers, custom alerts). Read by the dashboard alerts pane.
    """

    exchange: str = ""
    """Primary exchange routing hint for this trader (multi-horizon
    equities + DX configs read by the runner factory). Empty = legacy
    default per domain. Validated downstream against the registered
    exchange clients.
    """

    market_band_filter: MarketBandFilterConfig = field(default_factory=MarketBandFilterConfig)
    """Mid-band trade filter ([trader.market_band_filter] nested block).

    Built explicitly by the loader (nested tables aren't handled by the
    generic _build_dataclass) and plumbed through cli/factory.py into
    LiveTraderConfig.market_band_filter_* so the knob reaches the running
    trader. See MarketBandFilterConfig for the S1 evidence provenance.
    """

    quote_quality: QuoteQualityConfig = field(default_factory=QuoteQualityConfig)
    """Real-quote provenance gate ([trader.quote_quality] nested block).

    Built explicitly by the loader (nested table, like market_band_filter)
    and plumbed through cli/factory.py into LiveTraderConfig.quote_quality_*
    (gate) + DirectionalConfig.use_touchable_edge (edge math) so the knobs
    reach the running trader. See QuoteQualityConfig for provenance.
    """

    shadow_predictor: ShadowPredictorConfig = field(default_factory=ShadowPredictorConfig)
    """In-process shadow forecaster ([trader.shadow_predictor] nested block).

    Built explicitly by the loader (nested table, like market_band_filter)
    and plumbed through cli/factory.py into LiveTraderConfig.shadow_predictor_*,
    which the factory itself reads back to decide whether to construct a
    ShadowForecaster and attach it via ``trader.set_shadow_forecaster()``. See
    ShadowPredictorConfig for the ADR-023 Phase-1 design.
    """


@dataclass
class TournamentConfig:
    """Materialized by ``scripts/tournament_runner.py`` into each variant TOML
    as the ``[tournament]`` block. Empty ``variant_name`` means this trader
    is NOT running under the tournament harness — the publisher path in
    ``LiveTrader`` is a no-op and nothing is appended to the rec queue.

    Pre-fix (2026-05-23): the block was silently dropped because no
    dataclass existed here, so every variant ran for 13 days emitting
    zero recs. The leaderboard + soak monitor read zero fills and the
    autopilot canary couldn't compare shadow vs production.
    """

    variant_name: str = ""
    domain: str = ""
    model_id: str = ""


@dataclass
class SibylConfig:
    """Top-level configuration for the Sibyl trading system.

    Maps 1:1 with the TOML config file structure.
    """

    exchange_kalshi: KalshiExchangeConfig = field(default_factory=KalshiExchangeConfig)
    exchange_polymarket: PolymarketExchangeConfig = field(default_factory=PolymarketExchangeConfig)
    exchange_kraken: KrakenExchangeConfig = field(default_factory=KrakenExchangeConfig)
    exchange_ibkr: IBKRExchangeConfig = field(default_factory=IBKRExchangeConfig)
    exchange_alpaca: AlpacaExchangeConfig = field(default_factory=AlpacaExchangeConfig)
    exchange_public: PublicExchangeConfig = field(default_factory=PublicExchangeConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategies: StrategyConfigs = field(default_factory=StrategyConfigs)
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    domains: dict[str, DomainConfig] = field(default_factory=dict)
    claude_validator: ClaudeValidatorConfig = field(default_factory=ClaudeValidatorConfig)
    integrations: IntegrationsConfig = field(default_factory=IntegrationsConfig)
    trader: TraderConfig = field(default_factory=TraderConfig)
    monitor: MonitorConfig = field(default_factory=MonitorConfig)
    streaming: StreamingConfig = field(default_factory=StreamingConfig)
    ppo_tuner: PPOTunerConfig = field(default_factory=PPOTunerConfig)
    smart_router: SmartRouterConfig = field(default_factory=SmartRouterConfig)
    dx_bridge: DXBridgeConfig = field(default_factory=DXBridgeConfig)
    execution_quality: ExecutionQualityConfig = field(default_factory=ExecutionQualityConfig)
    hawkes: HawkesConfig = field(default_factory=HawkesConfig)
    execution_timing: ExecutionTimingConfig = field(default_factory=ExecutionTimingConfig)
    maker_taker: MakerTakerConfig = field(default_factory=MakerTakerConfig)
    execution_ml: ExecutionMLConfig = field(default_factory=ExecutionMLConfig)
    allocation: AllocationConfig = field(default_factory=AllocationConfig)
    llm_budget: LLMBudgetConfig = field(default_factory=LLMBudgetConfig)
    serving: ServingConfig = field(default_factory=ServingConfig)
    device: DeviceManagerConfig = field(default_factory=DeviceManagerConfig)
    consensus_filter: ConsensusFilterConfig = field(default_factory=ConsensusFilterConfig)
    character_regime: CharacterRegimeConfig = field(default_factory=CharacterRegimeConfig)
    supervisor: dict = field(default_factory=dict)  # Loaded via configs/supervisor.toml
    architect: ArchitectConfig = field(default_factory=ArchitectConfig)
    event_bus: EventBusConfig = field(default_factory=EventBusConfig)
    festina: FestinaConfig = field(default_factory=FestinaConfig)
    tournament: TournamentConfig = field(default_factory=TournamentConfig)
    paper_mode: bool = True  # Default to paper trading (safe)

    # Hot-reload tracking (not part of TOML — runtime-only)
    _reload_count: int = field(default=0, repr=False)
    _last_reload_at: datetime | None = field(default=None, repr=False)

    # ------------------------------------------------------------------ #
    # Hot-reload support
    # ------------------------------------------------------------------ #

    # Fields that are safe to hot-reload at runtime (trading parameters).
    # Exchange credentials, domain configs, and structural fields are
    # intentionally excluded — they require a full restart.
    _RELOADABLE_SECTIONS: frozenset[str] = field(
        default=frozenset(
            {
                "risk",
                "strategies",
                "monitoring",
                "trader.poll_interval_seconds",
                "trader.paper_spread_cents",
                "trader.paper_slippage_cents",
            }
        ),
        init=False,
        repr=False,
    )

    def reload_from(self, other: SibylConfig) -> list[str]:
        """Copy mutable (hot-reloadable) fields from *other* into this config.

        Only trading-safe sections are updated — exchange credentials, domain
        configs, logging, and structural fields are left untouched.

        Args:
            other: A freshly-loaded ``SibylConfig`` to pull values from.

        Returns:
            A list of human-readable change descriptions (empty if nothing changed).
        """
        changes: list[str] = []

        # 1. risk.* — copy all fields
        changes.extend(self._reload_dataclass("risk", self.risk, other.risk))

        # 2. strategies.directional.*
        changes.extend(
            self._reload_dataclass(
                "strategies.directional",
                self.strategies.directional,
                other.strategies.directional,
            )
        )

        # 3. strategies.market_maker.*
        changes.extend(
            self._reload_dataclass(
                "strategies.market_maker",
                self.strategies.market_maker,
                other.strategies.market_maker,
            )
        )

        # 4. strategies.mean_reversion.*
        changes.extend(
            self._reload_dataclass(
                "strategies.mean_reversion",
                self.strategies.mean_reversion,
                other.strategies.mean_reversion,
            )
        )

        # 5. trader — only specific mutable fields
        for attr in ("poll_interval_seconds", "paper_spread_cents", "paper_slippage_cents"):
            old_val = getattr(self.trader, attr)
            new_val = getattr(other.trader, attr)
            if old_val != new_val:
                setattr(self.trader, attr, new_val)
                changes.append(f"trader.{attr}: {old_val!r} -> {new_val!r}")

        # 6. monitoring.*
        changes.extend(self._reload_dataclass("monitoring", self.monitoring, other.monitoring))

        # Update reload tracking
        self._reload_count += 1
        self._last_reload_at = datetime.now(UTC)

        if changes:
            logger.info(
                "Config hot-reload #%d applied %d change(s)",
                self._reload_count,
                len(changes),
            )
        else:
            logger.info("Config hot-reload #%d: no changes detected", self._reload_count)

        return changes

    @staticmethod
    def _reload_dataclass(prefix: str, target: object, source: object) -> list[str]:
        """Copy all fields from *source* to *target*, returning change descriptions."""
        changes: list[str] = []
        for f in dataclasses.fields(target):  # type: ignore[arg-type]
            old_val = getattr(target, f.name)
            new_val = getattr(source, f.name)
            if old_val != new_val:
                setattr(target, f.name, new_val)
                changes.append(f"{prefix}.{f.name}: {old_val!r} -> {new_val!r}")
        return changes
