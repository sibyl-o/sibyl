"""LLM-based signal extraction for crypto prediction.

Provides Claude-powered news analysis, narrative regime detection,
and contract understanding as features for the crypto prediction pipeline.

Modules:
    signal_cache  — Thread-safe TTL cache with background refresh.
    news_analyzer — Batch headline analysis via Claude API.
    narrative_regime — Regime classification from detected events.
    contract_parser — LLM-powered contract description parser.
"""
