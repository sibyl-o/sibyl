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
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sibyl.config.schema import (
    AllocationConfig,
    AlpacaExchangeConfig,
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
    EquitiesValueStrategyConfig,
    ExecutionMLConfig,
    ExecutionQualityConfig,
    ExecutionTimingConfig,
    FuturesStrategyConfig,
    HawkesConfig,
    IBKRExchangeConfig,
    KalshiExchangeConfig,
    KrakenExchangeConfig,
    LoggingConfig,
    MakerTakerConfig,
    MarketBandFilterConfig,
    MarketMakerStrategyConfig,
    MeanReversionStrategyConfig,
    MonitorConfig,
    MonitoringConfig,
    PolymarketExchangeConfig,
    PortfolioAllocatorConfig,
    PPOTunerConfig,
    PublicExchangeConfig,
    QuoteQualityConfig,
    RiskConfig,
    ServingConfig,
    ShadowPredictorConfig,
    SibylConfig,
    SmartRouterConfig,
    StatArbStrategyConfig,
    StrategyConfigs,
    StreamingConfig,
    TournamentConfig,
    TraderConfig,
    WeatherStrategyConfig,
)
from sibyl.llm_budget import LLMBudgetConfig
from sibyl.trading.festina import FestinaConfig

logger = logging.getLogger(__name__)

# Environment variable pattern: ${VAR_NAME}
_ENV_PATTERN = re.compile(r"\$\{([^}]+)\}")

# Default config file locations (loaded in ascending priority order)
_SYSTEM_CONFIG = Path("/etc/sibyl/config.toml")
_USER_CONFIG = Path.home() / ".config" / "sibyl" / "config.toml"
_PROJECT_CONFIG = Path("sibyl.toml")


def load_config(
    path: str | Path | None = None,
    *,
    strict: bool = False,
    read_source: Callable[[Path], bytes | None] | None = None,
) -> SibylConfig:
    """Load and merge configuration from all sources.

    Args:
        path: Explicit config file path. If None, auto-discovers
              from user and project locations.
        strict: If True, raise ValueError on unknown config keys
                instead of warning and dropping them.
        read_source: Optional snapshot reader for every file layer. Returns None
                only for an absent source; exceptions reject the configuration.
                The returned bytes are parsed directly, without reopening paths.

    Returns:
        Fully resolved SibylConfig with env vars interpolated.

    Raises:
        FileNotFoundError: If an explicit path does not exist.
        ValueError: If strict=True and unknown keys are found.
    """
    raw: dict[str, Any] = {}

    sources = [(_SYSTEM_CONFIG, False), (_USER_CONFIG, False), (_PROJECT_CONFIG, False)]
    if path is not None:
        sources.append((Path(path), True))
    env_config = os.environ.get("SIBYL_CONFIG")
    if env_config:
        sources.append((Path(env_config), False))

    for source, required in sources:
        if read_source is None:
            if not source.exists():
                if required:
                    raise FileNotFoundError(f"Config file not found: {source}")
                continue
            parsed = _load_toml(source)
        else:
            import tomllib

            snapshot = read_source(source)
            if snapshot is None:
                if required:
                    raise FileNotFoundError(f"Config file not found: {source}")
                continue
            parsed = tomllib.loads(snapshot.decode("utf-8"))
        raw = _deep_merge(raw, parsed)
        logger.debug("Loaded config from %s", source)

    # Interpolate env vars
    raw = _interpolate_env(raw)

    # Apply environment variable overrides for common fields
    _apply_env_overrides(raw)

    # Build typed config
    return _build_config(raw, strict=strict)


def config_sources() -> list[tuple[str, Path, bool]]:
    """Return list of (label, path, exists) for all config file locations."""
    sources: list[tuple[str, Path, bool]] = [
        ("system", _SYSTEM_CONFIG, _SYSTEM_CONFIG.exists()),
        ("user", _USER_CONFIG, _USER_CONFIG.exists()),
        ("project", _PROJECT_CONFIG, _PROJECT_CONFIG.exists()),
    ]
    env_config = os.environ.get("SIBYL_CONFIG")
    if env_config:
        p = Path(env_config)
        sources.append(("env (SIBYL_CONFIG)", p, p.exists()))
    return sources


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
                # WARNING: Returning empty string for missing env var.
                # This will silently produce empty credentials, which may
                # cause auth failures at runtime.  Set the variable or
                # remove the ${VAR} reference from the config file.
                logger.error(
                    "Environment variable %s not set — credentials will be empty. "
                    "Set it or remove the ${%s} reference from the config.",
                    var_name,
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
        "KRAKEN_API_KEY": ("exchange", "kraken", "api_key"),
        "KRAKEN_API_SECRET": ("exchange", "kraken", "api_secret"),
        "IBKR_HOST": ("exchange", "ibkr", "host"),
        "IBKR_PORT": ("exchange", "ibkr", "port"),
        "IBKR_CLIENT_ID": ("exchange", "ibkr", "client_id"),
        "IBKR_PAPER": ("exchange", "ibkr", "paper"),
        "ALPACA_API_KEY": ("exchange", "alpaca", "api_key"),
        "ALPACA_API_SECRET": ("exchange", "alpaca", "api_secret"),
        "PUBLIC_API_SECRET": ("exchange", "public", "api_secret"),
        "PUBLIC_ACCOUNT_ID": ("exchange", "public", "account_id"),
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


def _build_config(raw: dict[str, Any], *, strict: bool = False) -> SibylConfig:
    """Build typed SibylConfig from raw dict."""
    exchange_raw = raw.get("exchange", {})
    exchange_kalshi = _build_dataclass(
        KalshiExchangeConfig, exchange_raw.get("kalshi", {}), strict=strict
    )
    exchange_polymarket = _build_dataclass(
        PolymarketExchangeConfig, exchange_raw.get("polymarket", {}), strict=strict
    )
    exchange_kraken = _build_dataclass(
        KrakenExchangeConfig, exchange_raw.get("kraken", {}), strict=strict
    )
    exchange_ibkr = _build_dataclass(
        IBKRExchangeConfig, exchange_raw.get("ibkr", {}), strict=strict
    )
    exchange_alpaca = _build_dataclass(
        AlpacaExchangeConfig, exchange_raw.get("alpaca", {}), strict=strict
    )
    exchange_public = _build_dataclass(
        PublicExchangeConfig, exchange_raw.get("public", {}), strict=strict
    )
    risk = _build_dataclass(RiskConfig, raw.get("risk", {}), strict=strict)
    monitoring = _build_dataclass(MonitoringConfig, raw.get("monitoring", {}), strict=strict)
    logging_cfg = _build_dataclass(LoggingConfig, raw.get("logging", {}), strict=strict)
    claude = _build_dataclass(ClaudeValidatorConfig, raw.get("claude_validator", {}), strict=strict)
    # [trader.market_band_filter] is a NESTED table — the generic _build_dataclass
    # doesn't recurse (a raw dict would land on the field, and strict mode has no
    # nested-key validation), so pop + build it explicitly like the [strategy.*]
    # sub-blocks below.
    trader_raw = dict(raw.get("trader", {}))
    band_raw = trader_raw.pop("market_band_filter", {})
    quote_quality_raw = trader_raw.pop("quote_quality", {})
    shadow_predictor_raw = trader_raw.pop("shadow_predictor", {})
    trader = _build_dataclass(TraderConfig, trader_raw, strict=strict)
    if isinstance(band_raw, dict):
        trader.market_band_filter = _build_dataclass(
            MarketBandFilterConfig, band_raw, strict=strict
        )
    if isinstance(quote_quality_raw, dict):
        trader.quote_quality = _build_dataclass(
            QuoteQualityConfig, quote_quality_raw, strict=strict
        )
    if isinstance(shadow_predictor_raw, dict):
        trader.shadow_predictor = _build_dataclass(
            ShadowPredictorConfig, shadow_predictor_raw, strict=strict
        )
    monitor = _build_dataclass(MonitorConfig, raw.get("monitor", {}), strict=strict)
    ppo_tuner = _build_dataclass(PPOTunerConfig, raw.get("ppo_tuner", {}), strict=strict)
    smart_router = _build_dataclass(SmartRouterConfig, raw.get("smart_router", {}), strict=strict)
    streaming = _build_dataclass(StreamingConfig, raw.get("streaming", {}), strict=strict)
    dx_bridge = _build_dataclass(DXBridgeConfig, raw.get("dx_bridge", {}), strict=strict)
    execution_quality = _build_dataclass(
        ExecutionQualityConfig, raw.get("execution_quality", {}), strict=strict
    )
    hawkes = _build_dataclass(HawkesConfig, raw.get("hawkes", {}), strict=strict)
    execution_timing = _build_dataclass(
        ExecutionTimingConfig, raw.get("execution_timing", {}), strict=strict
    )
    maker_taker = _build_dataclass(MakerTakerConfig, raw.get("maker_taker", {}), strict=strict)
    execution_ml = _build_dataclass(ExecutionMLConfig, raw.get("execution_ml", {}), strict=strict)
    llm_budget = _build_dataclass(LLMBudgetConfig, raw.get("llm_budget", {}), strict=strict)
    allocation = _build_dataclass(AllocationConfig, raw.get("allocation", {}), strict=strict)
    consensus_filter = _build_dataclass(
        ConsensusFilterConfig, raw.get("consensus_filter", {}), strict=strict
    )
    serving = _build_dataclass(ServingConfig, raw.get("serving", {}), strict=strict)
    device = _build_dataclass(DeviceManagerConfig, raw.get("device", {}), strict=strict)
    character_regime = _build_dataclass(
        CharacterRegimeConfig, raw.get("character_regime", {}), strict=strict
    )
    festina = _build_dataclass(FestinaConfig, raw.get("festina", {}), strict=strict)
    tournament = _build_dataclass(TournamentConfig, raw.get("tournament", {}), strict=strict)

    # Strategies
    strat_raw = raw.get("strategy", {})
    strategies = StrategyConfigs(
        directional=_build_dataclass(
            DirectionalStrategyConfig, strat_raw.get("directional", {}), strict=strict
        ),
        arbitrage=_build_dataclass(
            ArbitrageStrategyConfig, strat_raw.get("arbitrage", {}), strict=strict
        ),
        stat_arb=_build_dataclass(
            StatArbStrategyConfig, strat_raw.get("stat_arb", {}), strict=strict
        ),
        market_maker=_build_dataclass(
            MarketMakerStrategyConfig, strat_raw.get("market_maker", {}), strict=strict
        ),
        cross_exchange_arb=_build_dataclass(
            CrossExchangeArbStrategyConfig,
            strat_raw.get("cross_exchange_arb", {}),
            strict=strict,
        ),
        ensemble=_build_dataclass(
            EnsembleStrategyConfig, strat_raw.get("ensemble", {}), strict=strict
        ),
        contextual_bandit=_build_dataclass(
            ContextualBanditStrategyConfig,
            strat_raw.get("contextual_bandit", {}),
            strict=strict,
        ),
        portfolio=_build_dataclass(
            PortfolioAllocatorConfig, strat_raw.get("portfolio", {}), strict=strict
        ),
        mean_reversion=_build_dataclass(
            MeanReversionStrategyConfig,
            strat_raw.get("mean_reversion", {}),
            strict=strict,
        ),
        futures=_build_dataclass(
            FuturesStrategyConfig, strat_raw.get("futures", {}), strict=strict
        ),
        equities_value=_build_dataclass(
            EquitiesValueStrategyConfig,
            strat_raw.get("equities_value", {}),
            strict=strict,
        ),
        weather=_build_dataclass(
            WeatherStrategyConfig, strat_raw.get("weather", {}), strict=strict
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
        exchange_kraken=exchange_kraken,
        exchange_ibkr=exchange_ibkr,
        exchange_alpaca=exchange_alpaca,
        exchange_public=exchange_public,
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
        festina=festina,
        tournament=tournament,
        paper_mode=raw.get("paper_mode", True),
    )


def _build_domain_config(data: dict[str, Any]) -> DomainConfig:
    """Build DomainConfig, routing unknown keys into the ``extra`` dict."""
    return DomainConfig(
        enabled=data.get("enabled", True),
        model_dir=data.get("model_dir", ""),
        extra={k: v for k, v in data.items() if k not in ("enabled", "model_dir", "extra")},
    )


def _build_dataclass(cls: type, data: dict[str, Any], *, strict: bool = False) -> Any:
    """Build a dataclass from a dict, warning on unknown keys.

    Args:
        cls: The dataclass type to instantiate.
        data: Raw dict of config values.
        strict: If True, raise ValueError on unknown keys instead of
                warning and dropping them.

    Raises:
        ValueError: If strict=True and unknown keys are present.
    """
    import dataclasses

    field_names = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data.keys()) - field_names
    if unknown:
        sorted_unknown = sorted(unknown)
        if strict:
            sorted_valid = sorted(field_names)
            raise ValueError(
                f"Config {cls.__name__}: unknown keys {sorted_unknown}. "
                f"Valid fields: {sorted_valid}"
            )
        logger.warning(
            "Config %s: unknown keys ignored: %s",
            cls.__name__,
            ", ".join(sorted_unknown),
        )
    filtered = {k: v for k, v in data.items() if k in field_names}
    return cls(**filtered)
