"""Tests for the options-divergence signal in DirectionalStrategy.

Covers:
- options_divergence_edge() method on CryptoPredictionModel
- Agreement boost (model + options agree → larger reported edge)
- Disagreement reduction (model + options disagree → smaller reported edge)
- Disabled by default (use_options_divergence=False → no effect on edge)
- Missing options data → graceful fallback (no crash, no effect)
- Threshold filtering (divergence below min → no effect on edge)
- Signal metadata contains divergence fields when enabled
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.model import CryptoPredictionModel
from sibyl.markets.base import MarketData, Side
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_metadata(
    contract_type: str = "price_above",
    asset: str = "BTC",
    strike: int = 95_000,
) -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type=contract_type,
        raw_id=f"KXBTC-260215-T{strike}",
        extra={
            "asset": asset,
            "strike": strike,
            "expiry_year": 2026,
            "expiry_month": 2,
            "expiry_day": 15,
            "direction": "above",
        },
    )


def _make_market_data(last_price_cents: int = 50) -> MarketData:
    return MarketData(
        contract_id="KXBTC-260215-T95000",
        yes_bid_cents=last_price_cents - 1,
        yes_ask_cents=last_price_cents + 1,
        last_price_cents=last_price_cents,
        volume_24h=100,
        open_interest=0,
    )


def _make_strategy(
    *,
    use_options_divergence: bool = False,
    min_options_divergence_pct: float = 8.0,
    options_divergence_weight: float = 0.5,
    min_edge_cents: int = 5,
) -> DirectionalStrategy:
    cfg = DirectionalConfig(
        min_edge_cents=min_edge_cents,
        cooldown_seconds=0,
        use_meta_labeling=False,
        use_wasserstein_kelly=False,
        bankroll_cents=100_000,
        use_options_divergence=use_options_divergence,
        min_options_divergence_pct=min_options_divergence_pct,
        options_divergence_weight=options_divergence_weight,
    )
    return DirectionalStrategy(config=cfg)


def _inject_prediction(strategy: DirectionalStrategy, full_output: dict) -> None:
    """Inject a pre-built cached prediction so on_market_data skips the model."""
    from datetime import UTC, datetime

    from sibyl.trading.directional import CachedPrediction

    pred = CachedPrediction(
        cache_key="KXBTC-260215-T95000",
        probability=full_output["probability"],
        confidence=full_output.get("confidence", 0.7),
        full_output=full_output,
        predicted_at=datetime.now(UTC),
    )
    strategy._prediction_cache["KXBTC-260215-T95000"] = pred


# ===========================================================================
# CryptoPredictionModel.options_divergence_edge()
# ===========================================================================


class TestOptionsDivergenceEdgeMethod:
    """Unit tests for the standalone options_divergence_edge() helper."""

    def test_returns_none_when_no_options_data(self):
        model = CryptoPredictionModel()
        model._loaded = True
        metadata = _make_metadata()
        result = model.options_divergence_edge(
            metadata,
            context={},
            market_price_cents=50,
        )
        assert result is None

    def test_returns_signal_when_options_available(self):
        model = CryptoPredictionModel()
        model._loaded = True
        # Patch _get_options_implied_prob to return a fixed value
        model._get_options_implied_prob = lambda meta, ctx: 0.70  # type: ignore[method-assign]

        metadata = _make_metadata()
        result = model.options_divergence_edge(
            metadata,
            context={},
            market_price_cents=50,
        )
        assert result is not None
        assert abs(result["options_prob"] - 0.70) < 1e-9
        # divergence = |0.70 - 0.50| * 100 = 20pp
        assert abs(result["divergence_pct"] - 20.0) < 0.01
        assert result["has_signal"] is True  # 20pp >= 8pp default

    def test_has_signal_false_below_threshold(self):
        model = CryptoPredictionModel()
        model._loaded = True
        # Only 5pp divergence
        model._get_options_implied_prob = lambda meta, ctx: 0.55  # type: ignore[method-assign]

        metadata = _make_metadata()
        result = model.options_divergence_edge(
            metadata,
            context={},
            market_price_cents=50,
        )
        assert result is not None
        assert abs(result["divergence_pct"] - 5.0) < 0.01
        assert result["has_signal"] is False  # 5pp < 8pp default

    def test_custom_threshold(self):
        model = CryptoPredictionModel()
        model._loaded = True
        model._get_options_implied_prob = lambda meta, ctx: 0.55  # type: ignore[method-assign]

        metadata = _make_metadata()
        # With threshold=3pp, 5pp divergence should trigger
        result = model.options_divergence_edge(
            metadata,
            context={},
            market_price_cents=50,
            threshold_pct=3.0,
        )
        assert result is not None
        assert result["has_signal"] is True

    def test_price_below_contract_divergence(self):
        """Divergence is based on abs difference — direction doesn't matter for the value."""
        model = CryptoPredictionModel()
        model._loaded = True
        # Options says 30% chance of event — market says 50%
        model._get_options_implied_prob = lambda meta, ctx: 0.30  # type: ignore[method-assign]

        metadata = _make_metadata(contract_type="price_below")
        result = model.options_divergence_edge(
            metadata,
            context={},
            market_price_cents=50,
        )
        assert result is not None
        # |0.30 - 0.50| * 100 = 20pp
        assert abs(result["divergence_pct"] - 20.0) < 0.01
        assert result["has_signal"] is True


# ===========================================================================
# predict_full() options_divergence_pct in result
# ===========================================================================


class TestPredictFullOptionsDivergence:
    """Verify options_divergence_pct is added to predict_full() result."""

    def _build_model_with_mock_xgb(self, options_prob: float | None) -> CryptoPredictionModel:
        """Build a CryptoPredictionModel with mocked XGBoost returning 0.65."""
        import numpy as np

        model = CryptoPredictionModel()
        model._loaded = True

        mock_xgb = MagicMock()
        # predict_proba must return a 2D numpy array so [0, 1] indexing works
        mock_xgb.predict_proba = MagicMock(
            return_value=np.array([[0.35, 0.65]]),
        )
        model._xgb_model = mock_xgb
        model._feature_names = ["f1"]

        mock_extractor = MagicMock()
        mock_extractor.extract = MagicMock(return_value={"f1": 1.0})
        model._extractor = mock_extractor

        model._get_options_implied_full = MagicMock(  # type: ignore[method-assign]
            return_value={
                "consensus": options_prob,
                "options_prob_zscore": options_prob,
                "options_prob_touch": options_prob,
                "options_prob_baw": options_prob,
                "options_prob_vertical": options_prob,
                "options_prob_disagreement": 0.0,
                "options_prob_mean": options_prob,
            }
            if options_prob is not None
            else None
        )
        return model

    def test_options_divergence_pct_present_when_options_available(self):
        import pandas as pd

        model = self._build_model_with_mock_xgb(options_prob=0.80)
        prices = pd.DataFrame({"close": [95000.0] * 35})

        metadata = _make_metadata()
        result = model.predict_full(
            "KXBTC-260215-T95000",
            metadata,
            prices=prices,
        )

        assert "options_implied_prob" in result
        assert "options_divergence_pct" in result
        # options_prob=0.80, ml_prob=~0.65 → divergence ≈ 15pp (varies with calibration)
        assert result["options_divergence_pct"] >= 0.0

    def test_options_divergence_pct_absent_when_no_options(self):
        """When options data unavailable, key should not appear."""
        import pandas as pd

        model = self._build_model_with_mock_xgb(options_prob=None)
        prices = pd.DataFrame({"close": [95000.0] * 35})

        metadata = _make_metadata()
        result = model.predict_full("KXBTC-260215-T95000", metadata, prices=prices)

        assert "options_implied_prob" not in result
        assert "options_divergence_pct" not in result


# ===========================================================================
# DirectionalStrategy options-divergence signal behaviour
# ===========================================================================


class TestDirectionalOptionsDisabledByDefault:
    """use_options_divergence=False (default) — no change in edge."""

    @pytest.mark.anyio
    async def test_options_data_present_but_disabled_no_effect(self):
        strategy = _make_strategy(use_options_divergence=False)

        # Model says 65%, market 50% → YES edge = 15¢
        full_output = {
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.85,  # Would be 35pp divergence if enabled
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(last_price_cents=50),
        )
        assert len(signals) == 1
        sig = signals[0]
        # Edge should be unmodified: model_prob_cents=65, market=50, edge=15
        assert sig.edge_cents == 15
        # No divergence fields in metadata
        assert "options_divergence_pct" not in sig.metadata
        assert "options_signal_agrees" not in sig.metadata


class TestDirectionalOptionsAgreementBoost:
    """When options agrees with model → edge is boosted."""

    @pytest.mark.anyio
    async def test_agreement_boosts_edge(self):
        strategy = _make_strategy(
            use_options_divergence=True,
            min_options_divergence_pct=8.0,
            options_divergence_weight=0.5,
        )

        # Model: 65%, market: 50% → YES edge = 15¢
        # Options: 80% (above market by 30pp → agrees with YES direction)
        full_output = {
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.80,
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(last_price_cents=50),
        )
        assert len(signals) == 1
        sig = signals[0]
        # Edge boosted: 15 * (1 + 0.5) = round(22.5) = 22 or 23
        assert sig.edge_cents > 15
        assert sig.metadata.get("options_signal_agrees") is True
        assert "options_divergence_pct" in sig.metadata
        # Divergence = |0.80 - 0.50| * 100 = 30pp
        assert abs(sig.metadata["options_divergence_pct"] - 30.0) < 0.5

    @pytest.mark.anyio
    async def test_boost_proportional_to_weight(self):
        """Higher weight → larger edge boost."""
        strategy_low = _make_strategy(
            use_options_divergence=True,
            options_divergence_weight=0.2,
        )
        strategy_high = _make_strategy(
            use_options_divergence=True,
            options_divergence_weight=0.8,
        )

        full_output = {
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.82,  # 32pp divergence, agrees YES
        }
        _inject_prediction(strategy_low, full_output)
        _inject_prediction(strategy_high, full_output)

        sigs_low = await strategy_low.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )
        sigs_high = await strategy_high.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )

        assert len(sigs_low) == 1
        assert len(sigs_high) == 1
        assert sigs_high[0].edge_cents > sigs_low[0].edge_cents


class TestDirectionalOptionsDisagreementReduction:
    """When options disagrees with model → edge is reduced."""

    @pytest.mark.anyio
    async def test_disagreement_reduces_edge(self):
        strategy = _make_strategy(
            use_options_divergence=True,
            min_options_divergence_pct=8.0,
            options_divergence_weight=0.5,
        )

        # Model: 65% (YES edge), but options says only 30% (disagrees with YES)
        # Divergence = |0.30 - 0.50| * 100 = 20pp (≥8pp threshold)
        full_output = {
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.30,
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(last_price_cents=50),
        )
        assert len(signals) == 1
        sig = signals[0]
        # Edge reduced: 15 * (1 - 0.5 * 0.5) = round(15 * 0.75) = 11
        assert sig.edge_cents < 15
        assert sig.metadata.get("options_signal_agrees") is False

    @pytest.mark.anyio
    async def test_disagreement_reduction_never_negative(self):
        """Even large disagreement doesn't flip the edge sign."""
        strategy = _make_strategy(
            use_options_divergence=True,
            min_options_divergence_pct=1.0,  # very low threshold
            options_divergence_weight=0.9,  # aggressive reduction
        )

        full_output = {
            "probability": 0.56,  # Small edge: 56-50=6¢
            "confidence": 0.5,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.20,  # Disagrees strongly
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )
        if signals:
            # Edge should be ≥ 0 (never goes negative)
            assert signals[0].edge_cents >= 0


class TestDirectionalOptionsThresholdFiltering:
    """Divergence below min_options_divergence_pct → no effect."""

    @pytest.mark.anyio
    async def test_small_divergence_no_change(self):
        strategy = _make_strategy(
            use_options_divergence=True,
            min_options_divergence_pct=15.0,  # High threshold
        )

        # Options only 5pp above market (below 15pp threshold)
        full_output = {
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.55,  # |0.55-0.50|*100 = 5pp
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )
        assert len(signals) == 1
        sig = signals[0]
        # Edge unchanged at 15¢ (divergence 5pp < threshold 15pp)
        assert sig.edge_cents == 15
        # No options_signal_agrees key — threshold not reached
        assert "options_signal_agrees" not in sig.metadata
        # But divergence_pct IS recorded (for observability)
        assert "options_divergence_pct" in sig.metadata


class TestDirectionalOptionsMissingData:
    """No options data → graceful fallback, no crash, no change."""

    @pytest.mark.anyio
    async def test_no_options_data_no_effect(self):
        strategy = _make_strategy(use_options_divergence=True)

        # Full output without options_implied_prob key
        full_output = {
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            # No options_implied_prob
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )
        assert len(signals) == 1
        sig = signals[0]
        # Edge unchanged
        assert sig.edge_cents == 15
        # No divergence metadata
        assert "options_divergence_pct" not in sig.metadata
        assert "options_signal_agrees" not in sig.metadata

    @pytest.mark.anyio
    async def test_options_prob_none_no_effect(self):
        """options_implied_prob=None explicitly → no divergence computation."""
        strategy = _make_strategy(use_options_divergence=True)

        full_output = {
            "probability": 0.65,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": None,
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )
        assert len(signals) == 1
        assert signals[0].edge_cents == 15


# ===========================================================================
# Config defaults
# ===========================================================================


class TestDirectionalConfigDefaults:
    """New fields should be safely defaulted (disabled)."""

    def test_options_divergence_disabled_by_default(self):
        cfg = DirectionalConfig()
        assert cfg.use_options_divergence is False

    def test_options_divergence_threshold_default(self):
        cfg = DirectionalConfig()
        assert cfg.min_options_divergence_pct == 8.0

    def test_options_divergence_weight_default(self):
        cfg = DirectionalConfig()
        assert cfg.options_divergence_weight == 0.5

    def test_schema_config_defaults(self):
        from sibyl.config.schema import DirectionalStrategyConfig

        cfg = DirectionalStrategyConfig()
        assert cfg.use_options_divergence is False
        assert cfg.min_options_divergence_pct == 8.0
        assert cfg.options_divergence_weight == 0.5

    def test_explicit_enable(self):
        cfg = DirectionalConfig(
            use_options_divergence=True,
            min_options_divergence_pct=10.0,
            options_divergence_weight=0.3,
        )
        assert cfg.use_options_divergence is True
        assert cfg.min_options_divergence_pct == 10.0
        assert cfg.options_divergence_weight == 0.3


# ===========================================================================
# NO-side agreement/disagreement
# ===========================================================================


class TestDirectionalOptionsNOSide:
    """Verify correct agreement direction when signal is on the NO side."""

    @pytest.mark.anyio
    async def test_no_side_options_agrees_boost(self):
        """Model says 30% (NO edge), options says 25% → both bearish → agree."""
        strategy = _make_strategy(
            use_options_divergence=True,
            min_options_divergence_pct=8.0,
            options_divergence_weight=0.5,
        )

        # Model: 30%, market: 50% → NO edge = 20¢ (flipped)
        # Options: 25% (below 50%, so also bearish — divergence |0.25-0.50|=25pp)
        full_output = {
            "probability": 0.30,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.25,
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO
        # Options also bearish (prob_cents=25 < market=50 → direction negative
        # → for NO side that's agreement)
        assert sig.metadata.get("options_signal_agrees") is True
        # Edge boosted
        assert sig.edge_cents > 20

    @pytest.mark.anyio
    async def test_no_side_options_disagrees_reduction(self):
        """Model says 30% (NO edge), options says 75% → disagree on direction."""
        strategy = _make_strategy(
            use_options_divergence=True,
            min_options_divergence_pct=8.0,
            options_divergence_weight=0.5,
        )

        # Model: 30%, market: 50% → NO edge = 20¢
        # Options: 75% (bullish, opposite of NO position)
        full_output = {
            "probability": 0.30,
            "confidence": 0.7,
            "model_type": "crypto_ml",
            "options_implied_prob": 0.75,
        }
        _inject_prediction(strategy, full_output)

        signals = await strategy.on_market_data(
            "KXBTC-260215-T95000",
            _make_market_data(50),
        )
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO
        assert sig.metadata.get("options_signal_agrees") is False
        # Edge reduced
        assert sig.edge_cents < 20
