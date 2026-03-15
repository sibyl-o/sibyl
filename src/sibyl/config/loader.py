"""
TOML configuration loader with environment variable interpolation.

Loads configuration from multiple sources, merged in priority order:
    1. Built-in defaults (SibylConfig dataclass defaults)
    2. User config: ~/.config/sibyl/config.toml
    3. Project config: ./sibyl.toml
    4. Environment variables (override specific fields)

Environment variable interpolation:
    Any string value containing "${VAR_NAME}" is replaced with the
    environment variable's value. Useful for secrets:

        [exchange.kalshi]
        api_key = "${KALSHI_API_KEY}"

Usage:
    from sibyl.config.loader import load_config

    config = load_config()  # Auto-discovers config files
    config = load_config("/path/to/sibyl.toml")  # Explicit path
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

from sibyl.config.schema import (
    AllocationConfig,
    ArbitrageStrategyConfig,
    CharacterRegimeConfig,
    ClaudeValidatorConfig,
    ConsensusFilterConfig,
    ContextualBanditStrategyConfig,
    CrossExchangeArbStrategyConfig,
    DeviceManagerConfig,
    DirectionalStrategyConfig,
    DomainConfig,
    DXBridgeConfig,
    EnsembleStrategyConfig,
    ExecutionMLConfig,
    ExecutionQualityConfig,
    ExecutionTimingConfig,
    HawkesConfig,
    KalshiExchangeConfig,
    LoggingConfig,
    MakerTakerConfig,
    MarketMakerStrategyConfig,
    MeanReversionStrategyConfig,
    MonitorConfig,
    MonitoringConfig,
    PolymarketExchangeConfig,
    PortfolioAllocatorConfig,
    PPOTunerConfig,
    RiskConfig,
    ServingConfig,
    SibylConfig,
    SmartRouterConfig,
    StatArbStrategyConfig,
    StrategyConfigs,
    StreamingConfig,
    TraderConfig,
)
from sibyl.llm_budget import LLMBudgetConfig

logger = logging.getLogger(__name__)

# Environment variable pattern: ${VAR_NAME}
_ENV_PATTERN = re.compile(r"\$\{([^}]+)\}")

# Default config file locations (loaded in ascending priority order)
_SYSTEM_CONFIG = Path("/etc/sibyl/config.toml")
_USER_CONFIG = Path.home() / ".config" / "sibyl" / "config.toml"
_PROJECT_CONFIG = Path("sibyl.toml")


def load_config(path: str | Path | None = None) -> SibylConfig:
    """Load and merge configuration from all sources.

    Args:
        path: Explicit config file path. If None, auto-discovers
              from user and project locations.

    Returns:
        Fully resolved SibylConfig with env vars interpolated.
    """
    raw: dict[str, Any] = {}

    # Load system config (lowest file priority)
    if _SYSTEM_CONFIG.exists():
        raw = _deep_merge(raw, _load_toml(_SYSTEM_CONFIG))
        logger.debug("Loaded system config from %s", _SYSTEM_CONFIG)

    # Load user config
    if _USER_CONFIG.exists():
        raw = _deep_merge(raw, _load_toml(_USER_CONFIG))
        logger.debug("Loaded user config from %s", _USER_CONFIG)

    # Load project config
    if _PROJECT_CONFIG.exists():
        raw = _deep_merge(raw, _load_toml(_PROJECT_CONFIG))
        logger.debug("Loaded project config from %s", _PROJECT_CONFIG)

    # Load explicit path
    if path is not None:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"Config file not found: {p}")
        raw = _deep_merge(raw, _load_toml(p))
        logger.debug("Loaded config from %s", p)

    # SIBYL_CONFIG env var (highest file priority)
    env_config = os.environ.get("SIBYL_CONFIG")
    if env_config:
        env_config_path = Path(env_config)
        if env_config_path.exists():
            raw = _deep_merge(raw, _load_toml(env_config_path))
            logger.debug("Loaded config from SIBYL_CONFIG=%s", env_config)

    # Interpolate env vars
    raw = _interpolate_env(raw)

    # Apply environment variable overrides for common fields
    _apply_env_overrides(raw)

    # Build typed config
    return _build_config(raw)


def _load_toml(path: Path) -> dict[str, Any]:
    """Load a TOML file."""
    import tomllib

    with open(path, "rb") as f:
        return tomllib.load(f)


def _interpolate_env(data: Any) -> Any:
    """Recursively replace ${VAR} with environment variable values."""
    if isinstance(data, str):

        def replacer(match: re.Match) -> str:
            var_name = match.group(1)
            value = os.environ.get(var_name, "")
            if not value:
                logger.error(
                    "Environment variable %s not set — credentials will be empty",
                    var_name,
                )
            return value

        return _ENV_PATTERN.sub(replacer, data)
    elif isinstance(data, dict):
        return {k: _interpolate_env(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [_interpolate_env(v) for v in data]
    return data


def _apply_env_overrides(raw: dict[str, Any]) -> None:
    """Apply well-known environment variable overrides."""
    env_map = {
        "KALSHI_API_KEY": ("exchange", "kalshi", "api_key"),
        "KALSHI_USER_ID": ("exchange", "kalshi", "user_id"),
        "KALSHI_PRIVATE_KEY_PATH": ("exchange", "kalshi", "private_key_path"),
        "POLYMARKET_API_KEY": ("exchange", "polymarket", "api_key"),
        "POLYMARKET_API_SECRET": ("exchange", "polymarket", "api_secret"),
        "POLYMARKET_PASSPHRASE": ("exchange", "polymarket", "passphrase"),
        "POLYMARKET_ADDRESS": ("exchange", "polymarket", "address"),
        "SIBYL_BANKROLL_CENTS": ("risk", "bankroll_cents"),
        "SIBYL_PAPER_MODE": ("paper_mode",),
        "SIBYL_LOG_LEVEL": ("logging", "level"),
        "SIBYL_LOG_FORMAT": ("logging", "json_output"),
        "ANTHROPIC_API_KEY": ("claude_validator", "api_key"),
    }

    for env_var, path in env_map.items():
        value = os.environ.get(env_var)
        if value is not None:
            _set_nested(raw, path, value)


def _set_nested(data: dict, path: tuple[str, ...], value: str) -> None:
    """Set a nested dict value from a key path."""
    for key in path[:-1]:
        data = data.setdefault(key, {})

    final_key = path[-1]
    # Try to preserve types
    if value.lower() in ("true", "false"):
        data[final_key] = value.lower() == "true"
    else:
        try:
            data[final_key] = int(value)
        except ValueError:
            try:
                data[final_key] = float(value)
            except ValueError:
                data[final_key] = value


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep merge two dicts. Override wins on conflicts."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _build_config(raw: dict[str, Any]) -> SibylConfig:
    """Build typed SibylConfig from raw dict."""
    exchange_raw = raw.get("exchange", {})
    exchange_kalshi = _build_dataclass(KalshiExchangeConfig, exchange_raw.get("kalshi", {}))
    exchange_polymarket = _build_dataclass(
        PolymarketExchangeConfig, exchange_raw.get("polymarket", {})
    )
    risk = _build_dataclass(RiskConfig, raw.get("risk", {}))
    monitoring = _build_dataclass(MonitoringConfig, raw.get("monitoring", {}))
    logging_cfg = _build_dataclass(LoggingConfig, raw.get("logging", {}))
    claude = _build_dataclass(ClaudeValidatorConfig, raw.get("claude_validator", {}))
    trader = _build_dataclass(TraderConfig, raw.get("trader", {}))
    monitor = _build_dataclass(MonitorConfig, raw.get("monitor", {}))
    ppo_tuner = _build_dataclass(PPOTunerConfig, raw.get("ppo_tuner", {}))
    smart_router = _build_dataclass(SmartRouterConfig, raw.get("smart_router", {}))
    streaming = _build_dataclass(StreamingConfig, raw.get("streaming", {}))
    dx_bridge = _build_dataclass(DXBridgeConfig, raw.get("dx_bridge", {}))
    execution_quality = _build_dataclass(ExecutionQualityConfig, raw.get("execution_quality", {}))
    hawkes = _build_dataclass(HawkesConfig, raw.get("hawkes", {}))
    execution_timing = _build_dataclass(ExecutionTimingConfig, raw.get("execution_timing", {}))
    maker_taker = _build_dataclass(MakerTakerConfig, raw.get("maker_taker", {}))
    execution_ml = _build_dataclass(ExecutionMLConfig, raw.get("execution_ml", {}))
    llm_budget = _build_dataclass(LLMBudgetConfig, raw.get("llm_budget", {}))
    allocation = _build_dataclass(AllocationConfig, raw.get("allocation", {}))
    consensus_filter = _build_dataclass(ConsensusFilterConfig, raw.get("consensus_filter", {}))
    serving = _build_dataclass(ServingConfig, raw.get("serving", {}))
    device = _build_dataclass(DeviceManagerConfig, raw.get("device", {}))
    character_regime = _build_dataclass(CharacterRegimeConfig, raw.get("character_regime", {}))

    # Strategies
    strat_raw = raw.get("strategy", {})
    strategies = StrategyConfigs(
        directional=_build_dataclass(DirectionalStrategyConfig, strat_raw.get("directional", {})),
        arbitrage=_build_dataclass(ArbitrageStrategyConfig, strat_raw.get("arbitrage", {})),
        stat_arb=_build_dataclass(StatArbStrategyConfig, strat_raw.get("stat_arb", {})),
        market_maker=_build_dataclass(MarketMakerStrategyConfig, strat_raw.get("market_maker", {})),
        cross_exchange_arb=_build_dataclass(
            CrossExchangeArbStrategyConfig,
            strat_raw.get("cross_exchange_arb", {}),
        ),
        ensemble=_build_dataclass(EnsembleStrategyConfig, strat_raw.get("ensemble", {})),
        contextual_bandit=_build_dataclass(
            ContextualBanditStrategyConfig,
            strat_raw.get("contextual_bandit", {}),
        ),
        portfolio=_build_dataclass(PortfolioAllocatorConfig, strat_raw.get("portfolio", {})),
        mean_reversion=_build_dataclass(
            MeanReversionStrategyConfig,
            strat_raw.get("mean_reversion", {}),
        ),
    )

    # Domains — unknown keys go into DomainConfig.extra (not warnings)
    domains: dict[str, DomainConfig] = {}
    for name, domain_raw in raw.get("domains", {}).items():
        if isinstance(domain_raw, dict):
            domains[name] = _build_domain_config(domain_raw)

    return SibylConfig(
        exchange_kalshi=exchange_kalshi,
        exchange_polymarket=exchange_polymarket,
        risk=risk,
        strategies=strategies,
        monitoring=monitoring,
        logging=logging_cfg,
        domains=domains,
        claude_validator=claude,
        trader=trader,
        monitor=monitor,
        ppo_tuner=ppo_tuner,
        smart_router=smart_router,
        streaming=streaming,
        dx_bridge=dx_bridge,
        execution_quality=execution_quality,
        hawkes=hawkes,
        execution_timing=execution_timing,
        maker_taker=maker_taker,
        execution_ml=execution_ml,
        llm_budget=llm_budget,
        allocation=allocation,
        consensus_filter=consensus_filter,
        serving=serving,
        device=device,
        character_regime=character_regime,
        paper_mode=raw.get("paper_mode", True),
    )


def _build_domain_config(data: dict[str, Any]) -> DomainConfig:
    """Build DomainConfig, routing unknown keys into the ``extra`` dict."""
    return DomainConfig(
        enabled=data.get("enabled", True),
        model_dir=data.get("model_dir", ""),
        extra={k: v for k, v in data.items() if k not in ("enabled", "model_dir", "extra")},
    )


def _build_dataclass(cls: type, data: dict[str, Any]) -> Any:
    """Build a dataclass from a dict, warning on unknown keys."""
    import dataclasses

    field_names = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data.keys()) - field_names
    if unknown:
        logger.warning(
            "Config %s: unknown keys ignored: %s",
            cls.__name__,
            ", ".join(sorted(unknown)),
        )
    filtered = {k: v for k, v in data.items() if k in field_names}
    return cls(**filtered)
