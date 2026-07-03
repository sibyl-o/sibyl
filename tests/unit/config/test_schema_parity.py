"""Verify DirectionalStrategyConfig has all DirectionalConfig fields.

Guards against schema drift where new fields are added to DirectionalConfig
(runtime, directional.py) but not to DirectionalStrategyConfig (schema.py).
The TOML loader uses schema.py, so missing fields get silently dropped.
"""

import dataclasses


def test_schema_covers_all_directional_config_fields():
    """Every field in DirectionalConfig should have a corresponding
    field in DirectionalStrategyConfig (except injected-only fields)."""
    from sibyl.config.schema import DirectionalStrategyConfig
    from sibyl.trading.directional import DirectionalConfig

    schema_fields = {f.name for f in dataclasses.fields(DirectionalStrategyConfig)}
    config_fields = {f.name for f in dataclasses.fields(DirectionalConfig)}

    # Fields injected by factory (not from TOML):
    # - model_dir: set from domain config, not strategy config
    # - bankroll_cents: set from risk config
    # - cost_model: set by factory (KALSHI_COSTS or None)
    # Sub-config groups are structural (DirectionalConfig only, not in schema):
    # - kelly, exits, bias, maker, calibration, overlay, regime
    injected = {
        "model_dir",
        "bankroll_cents",
        "cost_model",
        "kelly",
        "exits",
        "bias",
        "maker",
        "calibration",
        "overlay",
        "regime",
        # Injected from [trader.quote_quality].use_touchable_edge (quote-fix):
        # a TRADER-level knob (it pairs with the trader's quote-quality gate),
        # deliberately not a [strategy.directional] field.
        "use_touchable_edge",
    }

    missing = config_fields - schema_fields - injected
    assert missing == set(), f"DirectionalStrategyConfig missing fields: {missing}"
