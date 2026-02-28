"""Tests for logit jump-diffusion pricing framework."""

import math

import numpy as np
import pytest

from sibyl.domains.shared.logit_diffusion import (
    LogitDiffusionCalibrator,
    LogitDiffusionParams,
    first_passage_prob,
    implied_belief_vol,
    is_post_jump,
)


class TestLogitDiffusionParams:
    def test_from_defaults(self):
        p = LogitDiffusionParams()
        assert p.sigma > 0
        assert p.jump_intensity >= 0
        assert p.jump_mean_logit == 0.0
        assert p.jump_std_logit > 0

    def test_belief_vol_positive(self):
        p = LogitDiffusionParams(
            sigma=0.5, jump_intensity=0.1, jump_mean_logit=0.0, jump_std_logit=0.3
        )
        assert p.total_vol() > 0

    def test_total_vol_includes_jump_component(self):
        base = LogitDiffusionParams(sigma=0.5, jump_intensity=0.0)
        with_jumps = LogitDiffusionParams(
            sigma=0.5, jump_intensity=1.0, jump_mean_logit=0.0, jump_std_logit=0.5
        )
        assert with_jumps.total_vol() > base.total_vol()


class TestCalibrator:
    def test_fit_pure_diffusion(self):
        """Prices that evolve smoothly -> low jump intensity."""
        rng = np.random.RandomState(42)
        prices = [0.50]
        for _ in range(200):
            prices.append(max(0.01, min(0.99, prices[-1] + rng.normal(0, 0.01))))
        cal = LogitDiffusionCalibrator()
        params = cal.fit(prices, dt=1 / 24)
        assert params.jump_intensity < 0.5

    def test_fit_with_jumps(self):
        """Prices with sudden jumps -> higher jump intensity."""
        rng = np.random.RandomState(42)
        prices = [0.50]
        for i in range(200):
            step = rng.normal(0, 0.01)
            if i in (50, 100, 150):
                step += rng.choice([-0.15, 0.15])
            prices.append(max(0.01, min(0.99, prices[-1] + step)))
        cal = LogitDiffusionCalibrator()
        params = cal.fit(prices, dt=1 / 24)
        assert params.jump_intensity > 0.3

    def test_fit_insufficient_data(self):
        cal = LogitDiffusionCalibrator()
        params = cal.fit([0.5, 0.51], dt=1 / 24)
        assert params is not None

    def test_fit_constant_prices(self):
        cal = LogitDiffusionCalibrator()
        params = cal.fit([0.5] * 50, dt=1 / 24)
        assert params.sigma < 0.1


class TestImpliedBeliefVol:
    def test_atm_vol(self):
        """ATM option: belief vol should be positive."""
        vol = implied_belief_vol(market_prob=0.50, strike_prob=0.50, ttl_hours=24)
        assert vol > 0

    def test_far_otm(self):
        """Far OTM: higher implied vol."""
        vol_atm = implied_belief_vol(market_prob=0.50, strike_prob=0.50, ttl_hours=24)
        vol_otm = implied_belief_vol(market_prob=0.50, strike_prob=0.80, ttl_hours=24)
        assert vol_otm > vol_atm

    def test_zero_ttl(self):
        """Zero time to expiry -> NaN or very high vol."""
        vol = implied_belief_vol(market_prob=0.50, strike_prob=0.60, ttl_hours=0)
        assert math.isnan(vol) or vol > 10.0


class TestFirstPassage:
    def test_50_50_symmetric(self):
        """From 50%, probability of reaching 60% should equal reaching 40%."""
        p_up = first_passage_prob(
            current_prob=0.50, target_prob=0.60, sigma=0.5, ttl_hours=24
        )
        p_down = first_passage_prob(
            current_prob=0.50, target_prob=0.40, sigma=0.5, ttl_hours=24
        )
        assert abs(p_up - p_down) < 0.05

    def test_longer_ttl_higher_prob(self):
        p_short = first_passage_prob(
            current_prob=0.50, target_prob=0.70, sigma=0.5, ttl_hours=6
        )
        p_long = first_passage_prob(
            current_prob=0.50, target_prob=0.70, sigma=0.5, ttl_hours=48
        )
        assert p_long > p_short

    def test_zero_ttl(self):
        p = first_passage_prob(
            current_prob=0.50, target_prob=0.70, sigma=0.5, ttl_hours=0
        )
        assert p == 0.0


class TestIsPostJump:
    def test_smooth_move(self):
        assert not is_post_jump(
            prices=[0.50, 0.505, 0.51, 0.515], sigma=0.5, dt=1 / 24
        )

    def test_sudden_jump(self):
        assert is_post_jump(
            prices=[0.50, 0.505, 0.51, 0.70], sigma=0.5, dt=1 / 24
        )

    def test_single_price(self):
        assert not is_post_jump(prices=[0.50], sigma=0.5, dt=1 / 24)
