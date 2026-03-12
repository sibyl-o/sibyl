"""Configuration for the Architect daemon."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ArchitectLLMConfig:
    """LLM budget and model routing for the Architect."""

    daily_budget_usd: float = 2.00
    tier1_model: str = "claude-haiku-4-5-20251001"
    tier2_model: str = "claude-haiku-4-5-20251001"
    tier3_model: str = "claude-sonnet-4-5-20250929"
    max_reasoning_steps: int = 5
    reserve_pct: float = 0.20  # Keep 20% budget for emergencies


@dataclass
class CrossDomainConfig:
    """Cross-domain correlation analysis settings."""

    pnl_correlation_threshold: float = 0.5
    regime_alignment_window_days: int = 14
    feature_drift_coherence: bool = True


@dataclass
class FeedbackConfig:
    """Feedback loop and causal analysis settings."""

    confounder_window_days: int = 7
    causal_confidence_threshold: float = 0.5
    min_interventions_for_track_record: int = 10


@dataclass
class GuardrailsConfig:
    """Safety guardrails for autonomous actions."""

    max_retrains_per_day: int = 3
    max_param_adjustments_per_day: int = 10
    emergency_drawdown_pct: float = 0.15
    require_confirmation_for: list[str] = field(default_factory=list)


@dataclass
class ArchitectConfig:
    """Top-level Architect daemon configuration.

    Loaded from ``[architect]`` in TOML config or ``configs/architect.toml``.
    Extends the ``SupervisorConfig`` pattern with cross-domain awareness,
    LLM reasoning tiers, and adaptive tick intervals.
    """

    enabled: bool = True
    # Adaptive tick intervals
    tick_interval_base_s: float = 300.0  # 5 min default
    tick_interval_crisis_s: float = 60.0  # 1 min during crisis
    tick_interval_calm_s: float = 1800.0  # 30 min when no positions
    tick_interval_night_s: float = 3600.0  # 1 hr when markets closed
    # Paths
    db_path: str = "data/architect.duckdb"
    log_path: str = "data/architect_log.jsonl"
    data_dir: str = "data"
    # Operational
    dry_run: bool = True  # Default safe
    # Nested configs
    llm: ArchitectLLMConfig = field(default_factory=ArchitectLLMConfig)
    cross_domain: CrossDomainConfig = field(default_factory=CrossDomainConfig)
    feedback: FeedbackConfig = field(default_factory=FeedbackConfig)
    guardrails: GuardrailsConfig = field(default_factory=GuardrailsConfig)

    @classmethod
    def from_dict(cls, data: dict) -> ArchitectConfig:
        """Build from a flat/nested dict (TOML section)."""
        llm_data = data.pop("llm", {})
        cross_data = data.pop("cross_domain", {})
        feedback_data = data.pop("feedback", {})
        guardrails_data = data.pop("guardrails", {})

        # Filter to known fields only
        known = {f.name for f in cls.__dataclass_fields__.values()}
        top = {k: v for k, v in data.items() if k in known}

        return cls(
            **top,
            llm=ArchitectLLMConfig(
                **{
                    k: v
                    for k, v in llm_data.items()
                    if k in {f.name for f in ArchitectLLMConfig.__dataclass_fields__.values()}
                }
            ),
            cross_domain=CrossDomainConfig(
                **{
                    k: v
                    for k, v in cross_data.items()
                    if k in {f.name for f in CrossDomainConfig.__dataclass_fields__.values()}
                }
            ),
            feedback=FeedbackConfig(
                **{
                    k: v
                    for k, v in feedback_data.items()
                    if k in {f.name for f in FeedbackConfig.__dataclass_fields__.values()}
                }
            ),
            guardrails=GuardrailsConfig(
                **{
                    k: v
                    for k, v in guardrails_data.items()
                    if k in {f.name for f in GuardrailsConfig.__dataclass_fields__.values()}
                }
            ),
        )
