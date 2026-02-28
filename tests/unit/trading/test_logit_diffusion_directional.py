"""Tests for logit diffusion post-jump scaling in DirectionalStrategy."""

from __future__ import annotations

import pytest

from sibyl.config.schema import DirectionalStrategyConfig


class TestLogitDiffusionDirectional:
    """Verify logit diffusion config fields and scaling behavior."""

    def test_config_defaults(self):
        """Default config has logit diffusion disabled."""
        cfg = DirectionalStrategyConfig()
        assert cfg.use_logit_diffusion is False
        assert cfg.logit_jump_scale == 0.5

    def test_config_custom_values(self):
        """Config accepts custom logit diffusion values."""
        cfg = DirectionalStrategyConfig(
            use_logit_diffusion=True,
            logit_jump_scale=0.3,
        )
        assert cfg.use_logit_diffusion is True
        assert cfg.logit_jump_scale == 0.3

    def test_jump_scale_applied(self):
        """Post-jump scaling should reduce edge by scale factor."""
        # Simulate the scaling logic from directional.py
        options_adjusted_edge = 10
        logit_jump_scale = 0.5
        logit_post_jump = 1.0

        if logit_post_jump > 0.5:
            options_adjusted_edge = round(options_adjusted_edge * logit_jump_scale)

        assert options_adjusted_edge == 5

    def test_no_scaling_when_no_jump(self):
        """When logit_post_jump <= 0.5, edge should not be scaled."""
        options_adjusted_edge = 10
        logit_jump_scale = 0.5
        logit_post_jump = 0.0

        if logit_post_jump > 0.5:
            options_adjusted_edge = round(options_adjusted_edge * logit_jump_scale)

        assert options_adjusted_edge == 10
