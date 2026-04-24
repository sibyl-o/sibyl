"""Tests for strategy-specific cost presets (Track C.3)."""

from __future__ import annotations

import pytest

from sibyl.execution.strategy_cost_presets import cost_model_for


class TestPresetsLoadCorrectly:
    def test_crypto_spot_has_percentage_fee(self):
        m = cost_model_for("crypto_spot")
        assert m.exchange_fee_pct == pytest.approx(0.0026)

    def test_crypto_perp_taker_fee_lower_than_spot(self):
        spot = cost_model_for("crypto_spot")
        perp = cost_model_for("crypto_perp")
        assert perp.exchange_fee_pct < spot.exchange_fee_pct

    def test_spx_option_fee_flat_cents_not_pct(self):
        m = cost_model_for("spx_option")
        assert m.exchange_fee_cents == 65
        assert m.exchange_fee_pct == 0.0

    def test_spy_option_has_higher_slippage_than_spx(self):
        # At same ref price, SPY retail paper has wider spread.
        spx = cost_model_for("spx_option", price_cents=200)
        spy = cost_model_for("spy_option", price_cents=200)
        assert spy.slippage_cents > spx.slippage_cents

    def test_us_equity_minimal_slippage(self):
        m = cost_model_for("us_equity")
        assert m.slippage_cents >= 1
        assert m.exchange_fee_cents == 0

    def test_prediction_market_matches_legacy_default(self):
        m = cost_model_for("prediction_market")
        assert m.slippage_cents == 1
        assert m.exchange_fee_cents == 1

    def test_unknown_strategy_raises(self):
        with pytest.raises(ValueError, match="unknown strategy"):
            cost_model_for("nonsense")  # type: ignore[arg-type]


class TestPresetBasedRoundTrip:
    def test_crypto_spot_round_trip_is_meaningful(self):
        # On $50k BTC, 3bps slippage × 2 + 26bps fee × 2 = ~58 bps.
        m = cost_model_for("crypto_spot", price_cents=5_000_000)
        rt = m.round_trip_cost_cents(5_000_000)
        # 58 bps of $50k = ~$290 = 29000 cents; allow wide tolerance.
        assert 20_000 <= rt <= 40_000

    def test_spx_option_round_trip(self):
        # $2 option × 0.5% spread × 2 sides + 65¢ fee × 2 = ~$1.32
        m = cost_model_for("spx_option", price_cents=200)
        rt = m.round_trip_cost_cents(200)
        # 2 × (1 slippage + 65 fee) = 132 cents
        assert rt == 132
