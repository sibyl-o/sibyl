"""Tests for architect config."""

from sibyl.architect.config import (
    ArchitectConfig,
    ArchitectLLMConfig,
    CrossDomainConfig,
    FeedbackConfig,
    GuardrailsConfig,
)


class TestArchitectConfig:
    def test_defaults(self):
        cfg = ArchitectConfig()
        assert cfg.enabled is True
        assert cfg.tick_interval_base_s == 300.0
        assert cfg.tick_interval_crisis_s == 60.0
        assert cfg.tick_interval_calm_s == 1800.0
        assert cfg.tick_interval_night_s == 3600.0
        assert cfg.dry_run is True
        assert cfg.db_path == "data/architect.duckdb"

    def test_nested_defaults(self):
        cfg = ArchitectConfig()
        assert cfg.llm.daily_budget_usd == 2.00
        assert cfg.llm.tier1_model == "claude-haiku-4-5-20251001"
        assert cfg.llm.tier3_model == "claude-sonnet-4-5-20250929"
        assert cfg.llm.reserve_pct == 0.20
        assert cfg.cross_domain.pnl_correlation_threshold == 0.5
        assert cfg.feedback.confounder_window_days == 7
        assert cfg.guardrails.max_retrains_per_day == 3

    def test_from_dict_empty(self):
        cfg = ArchitectConfig.from_dict({})
        assert cfg.enabled is True
        assert cfg.dry_run is True

    def test_from_dict_overrides(self):
        cfg = ArchitectConfig.from_dict(
            {
                "enabled": False,
                "tick_interval_base_s": 600.0,
                "dry_run": False,
                "llm": {"daily_budget_usd": 5.0},
                "cross_domain": {"pnl_correlation_threshold": 0.8},
                "feedback": {"confounder_window_days": 14},
                "guardrails": {"max_retrains_per_day": 5},
            }
        )
        assert cfg.enabled is False
        assert cfg.tick_interval_base_s == 600.0
        assert cfg.dry_run is False
        assert cfg.llm.daily_budget_usd == 5.0
        assert cfg.cross_domain.pnl_correlation_threshold == 0.8
        assert cfg.feedback.confounder_window_days == 14
        assert cfg.guardrails.max_retrains_per_day == 5

    def test_from_dict_ignores_unknown_keys(self):
        cfg = ArchitectConfig.from_dict(
            {
                "unknown_field": 42,
                "llm": {"unknown_llm_field": True},
            }
        )
        assert cfg.enabled is True
        assert not hasattr(cfg.llm, "unknown_llm_field")

    def test_llm_config_defaults(self):
        llm = ArchitectLLMConfig()
        assert llm.max_reasoning_steps == 5

    def test_cross_domain_config(self):
        cd = CrossDomainConfig(regime_alignment_window_days=30)
        assert cd.regime_alignment_window_days == 30

    def test_feedback_config(self):
        fb = FeedbackConfig(min_interventions_for_track_record=20)
        assert fb.min_interventions_for_track_record == 20

    def test_guardrails_config(self):
        gr = GuardrailsConfig(require_confirmation_for=["retrain"])
        assert "retrain" in gr.require_confirmation_for
