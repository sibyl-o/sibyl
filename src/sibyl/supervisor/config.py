"""Configuration for the autonomous supervisor."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RemoteTrainingConfig:
    """Remote GPU worker for SSH-based training dispatch."""

    enabled: bool = False
    host: str = ""
    port: int = 22
    user: str = ""
    key_path: str = ""  # SSH private key (empty = default)
    remote_project_dir: str = "~/sibyl"
    remote_python: str = "uv run"
    sync_data: bool = True
    sync_timeout: int = 300  # seconds
    train_timeout: int = 7200  # seconds


@dataclass
class SupervisorConfig:
    """Supervisor thresholds and paths.

    Loaded from ``[supervisor]`` in TOML config or ``configs/supervisor.toml``.
    """

    enabled: bool = False
    watch_interval_seconds: float = 300.0  # 5 min
    default_accuracy_threshold: float = 0.52
    default_min_observations: int = 30
    domain_cooldown_hours: dict[str, float] = field(
        default_factory=lambda: {
            "crypto": 48,
            "nfl": 168,
            "economics": 24,
            "weather": 72,
            "nhl": 168,
            "mlb": 168,
            "equities": 72,
        }
    )
    emergency_drawdown_pct: float = 0.15
    # Suppress duplicate emergency interventions for the same (domain, trigger)
    # within this window. Keeps supervisor_log + audit trail readable when a
    # drawdown persists across many 5-min watch cycles. 6h is calibrated so a
    # chronically-paused domain (kill_switch already on) emits at most ~4
    # rows/day instead of ~288.
    emergency_intervention_cooldown_hours: float = 6.0
    dry_run: bool = True  # Default safe — no actions until explicitly enabled
    state_path: str = "data/supervisor_state.json"
    log_path: str = "data/supervisor_log.jsonl"
    # Retrainer
    max_concurrent_retrains: int = 1
    retrain_nice: int = 10
    # Analyst
    analyst_model: str = "claude-haiku-4-5-20251001"
    analyst_max_tokens: int = 800
    analyst_daily_budget_usd: float = 0.01
    # Remote GPU training
    remote_training: RemoteTrainingConfig = field(default_factory=RemoteTrainingConfig)
