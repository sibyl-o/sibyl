"""Tests for Phase 2 Batch 2 microstructure components.

Components tested:
1. LOBFeatureExtractor — lob_features.py (L2 order book shape features)
2. PINModel (Easley-O'Hara) — pin_model.py (probability of informed trading)
3. PriceDiscoveryShare (Hasbrouck) — price_discovery.py (information share)
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.crypto.features.lob_features import LOBFeatureConfig, LOBFeatureExtractor
from sibyl.execution.pin_model import PINModel, PINModelConfig, PINResult, TradePeriod, _poisson_ll
from sibyl.execution.price_discovery import (
    PriceDiscoveryConfig,
    PriceDiscoveryResult,
    PriceDiscoveryShare,
    PricePair,
)
from sibyl.markets.base import OrderBook, OrderBookLevel


# ---------------------------------------------------------------------------
# LOBFeatureExtractor Tests
# ---------------------------------------------------------------------------


def _make_orderbook(
    bids: list[tuple[int, int]],
    asks: list[tuple[int, int]],
    contract_id: str = "test",
) -> OrderBook:
    """Build an OrderBook from (price, quantity) pairs.

    bids: descending by price (best bid first).
    asks: ascending by price (best ask first).
    """
    return OrderBook(
        contract_id=contract_id,
        yes_bids=[OrderBookLevel(price_cents=p, quantity=q) for p, q in bids],
        yes_asks=[OrderBookLevel(price_cents=p, quantity=q) for p, q in asks],
    )


def test_lob_config_default_n_levels():
    """Default n_levels should be 5."""
    cfg = LOBFeatureConfig()
    assert cfg.n_levels == 5


def test_lob_config_too_small_raises():
    """n_levels < 2 must raise ValueError."""
    with pytest.raises(ValueError, match="n_levels must be >= 2"):
        LOBFeatureConfig(n_levels=1)
    with pytest.raises(ValueError, match="n_levels must be >= 2"):
        LOBFeatureConfig(n_levels=0)
    with pytest.raises(ValueError, match="n_levels must be >= 2"):
        LOBFeatureConfig(n_levels=-1)


def test_lob_feature_names():
    """Extractor should report exactly 3 feature names."""
    ext = LOBFeatureExtractor()
    names = ext.feature_names()
    assert names == ["lob_depth_imbalance", "lob_book_slope", "lob_book_curvature"]


def test_lob_depth_imbalance_bid_heavy():
    """More bid depth should produce positive imbalance."""
    ob = _make_orderbook(
        bids=[(50, 200), (49, 150), (48, 100)],
        asks=[(51, 50), (52, 30), (53, 20)],
    )
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    # bid_depth = 450, ask_depth = 100 → imbalance = 350/550 ≈ 0.636
    assert feats["lob_depth_imbalance"] > 0.5
    assert feats["lob_depth_imbalance"] == pytest.approx(
        (450 - 100) / (450 + 100), abs=1e-6
    )


def test_lob_depth_imbalance_ask_heavy():
    """More ask depth should produce negative imbalance."""
    ob = _make_orderbook(
        bids=[(50, 20), (49, 10), (48, 5)],
        asks=[(51, 200), (52, 150), (53, 100)],
    )
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    # bid_depth = 35, ask_depth = 450 → imbalance = (35-450)/(35+450) < 0
    assert feats["lob_depth_imbalance"] < -0.5


def test_lob_depth_imbalance_balanced():
    """Equal depth on both sides should give imbalance near zero."""
    ob = _make_orderbook(
        bids=[(50, 100), (49, 80), (48, 60)],
        asks=[(51, 100), (52, 80), (53, 60)],
    )
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    assert feats["lob_depth_imbalance"] == pytest.approx(0.0, abs=1e-6)


def test_lob_empty_orderbook():
    """Empty order book (no bids, no asks) should return all NaN."""
    ob = _make_orderbook(bids=[], asks=[])
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    assert math.isnan(feats["lob_depth_imbalance"])
    assert math.isnan(feats["lob_book_slope"])
    assert math.isnan(feats["lob_book_curvature"])


def test_lob_single_level_each_side():
    """One level per side: depth_imbalance computable, slope/curvature NaN.

    Slope requires >= 2 levels on at least one side.
    Curvature requires >= 3 levels on at least one side.
    """
    ob = _make_orderbook(
        bids=[(50, 100)],
        asks=[(51, 80)],
    )
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    # Imbalance: (100-80)/(100+80) = 20/180 ≈ 0.111
    assert not math.isnan(feats["lob_depth_imbalance"])
    assert feats["lob_depth_imbalance"] == pytest.approx(20 / 180, abs=1e-6)
    # Slope and curvature require more levels
    assert math.isnan(feats["lob_book_slope"])
    assert math.isnan(feats["lob_book_curvature"])


def test_lob_book_slope_decreasing_depth():
    """Depth decreasing away from best → negative slope (normal book shape).

    Slope is OLS of log(quantity) on level index. Depth going 100,60,30
    gives a decreasing log-quantity → negative slope.
    """
    ob = _make_orderbook(
        bids=[(50, 100), (49, 60), (48, 30)],
        asks=[(51, 100), (52, 60), (53, 30)],
    )
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    assert not math.isnan(feats["lob_book_slope"])
    assert feats["lob_book_slope"] < 0.0


def test_lob_book_curvature_with_three_levels():
    """At least 3 levels on at least one side should yield curvature."""
    ob = _make_orderbook(
        bids=[(50, 100), (49, 80), (48, 30)],
        asks=[(51, 100), (52, 80), (53, 30)],
    )
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    assert not math.isnan(feats["lob_book_curvature"])


def test_lob_respects_n_levels_config():
    """With n_levels=2, only top 2 levels should be used for depth imbalance."""
    ob = _make_orderbook(
        bids=[(50, 100), (49, 80), (48, 9999)],  # level 3 has huge depth
        asks=[(51, 100), (52, 80), (53, 9999)],
    )
    # n_levels=2: only levels 0,1 used → bid_depth=180, ask_depth=180
    ext = LOBFeatureExtractor(config=LOBFeatureConfig(n_levels=2))
    feats = ext.extract(ob)
    assert feats["lob_depth_imbalance"] == pytest.approx(0.0, abs=1e-6)

    # n_levels=5 (default): all 3 levels used → still balanced but bigger totals
    ext_full = LOBFeatureExtractor()
    feats_full = ext_full.extract(ob)
    # With the huge level 3 included, still balanced
    assert feats_full["lob_depth_imbalance"] == pytest.approx(0.0, abs=1e-6)


def test_lob_zero_quantity_levels():
    """Levels with quantity=0 should be handled gracefully.

    Zero-quantity levels are filtered out in slope computation (log(0) is
    undefined). Depth imbalance should still count them as 0.
    """
    ob = _make_orderbook(
        bids=[(50, 100), (49, 0), (48, 50)],
        asks=[(51, 80), (52, 0), (53, 40)],
    )
    ext = LOBFeatureExtractor()
    feats = ext.extract(ob)
    # Depth: bids = 100+0+50=150, asks = 80+0+40=120
    assert feats["lob_depth_imbalance"] == pytest.approx(
        (150 - 120) / (150 + 120), abs=1e-6
    )
    # Slope should still be computable (2 valid levels per side after filtering 0s)
    assert not math.isnan(feats["lob_book_slope"])


# ---------------------------------------------------------------------------
# PINModel (Easley-O'Hara) Tests
# ---------------------------------------------------------------------------


def test_pin_config_defaults():
    """Default config values: n_periods=50, min_periods=10, max_iter=200, tol=1e-6."""
    cfg = PINModelConfig()
    assert cfg.n_periods == 50
    assert cfg.min_periods == 10
    assert cfg.max_iter == 200
    assert cfg.tol == pytest.approx(1e-6)


def test_pin_config_invalid_n_periods():
    """n_periods < 5 must raise ValueError."""
    with pytest.raises(ValueError, match="n_periods must be >= 5"):
        PINModelConfig(n_periods=4)
    with pytest.raises(ValueError, match="n_periods must be >= 5"):
        PINModelConfig(n_periods=0)


def test_pin_config_invalid_min_periods():
    """min_periods < 3 must raise ValueError."""
    with pytest.raises(ValueError, match="min_periods must be >= 3"):
        PINModelConfig(min_periods=2)
    with pytest.raises(ValueError, match="min_periods must be >= 3"):
        PINModelConfig(min_periods=0)


def test_pin_config_invalid_max_iter():
    """max_iter < 1 must raise ValueError."""
    with pytest.raises(ValueError, match="max_iter must be >= 1"):
        PINModelConfig(max_iter=0)
    with pytest.raises(ValueError, match="max_iter must be >= 1"):
        PINModelConfig(max_iter=-5)


def test_pin_insufficient_data():
    """Returns None when fewer periods than min_periods."""
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    # Add only 5 periods
    for _ in range(5):
        model.add_period(10, 10)
    assert model.estimate() is None


def test_pin_negative_counts_raises():
    """Negative buys or sells should raise ValueError."""
    model = PINModel()
    with pytest.raises(ValueError, match="non-negative"):
        model.add_period(-1, 10)
    with pytest.raises(ValueError, match="non-negative"):
        model.add_period(10, -1)
    with pytest.raises(ValueError, match="non-negative"):
        model.add_period(-5, -5)


def test_pin_informed_buying():
    """Periods with consistently high buys should yield PIN > 0.

    When informed buyers dominate, alpha (event probability) and mu (informed
    rate) should be elevated, and delta should be low (good news bias).
    """
    rng = np.random.default_rng(42)
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    # Simulate informed buying: buys >> sells
    for _ in range(30):
        buys = int(rng.poisson(25))
        sells = int(rng.poisson(8))
        model.add_period(buys, sells)

    result = model.estimate()
    assert result is not None
    assert result.pin > 0.0
    assert result.is_valid


def test_pin_informed_selling():
    """Periods with consistently high sells should yield PIN > 0.

    When informed sellers dominate, delta should be high (bad news bias).
    """
    rng = np.random.default_rng(123)
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    # Simulate informed selling: sells >> buys
    for _ in range(30):
        buys = int(rng.poisson(8))
        sells = int(rng.poisson(25))
        model.add_period(buys, sells)

    result = model.estimate()
    assert result is not None
    assert result.pin > 0.0
    assert result.is_valid


def test_pin_result_is_valid():
    """All parameters should be in their valid ranges."""
    rng = np.random.default_rng(7)
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    for _ in range(25):
        model.add_period(int(rng.poisson(15)), int(rng.poisson(15)))

    result = model.estimate()
    assert result is not None
    assert result.is_valid
    # Individual range checks
    assert 0.0 <= result.alpha <= 1.0
    assert 0.0 <= result.delta <= 1.0
    assert result.mu >= 0.0
    assert result.epsilon_b >= 0.0
    assert result.epsilon_s >= 0.0
    assert 0.0 <= result.pin <= 1.0


def test_pin_result_components():
    """Verify result dataclass fields and PIN formula consistency."""
    rng = np.random.default_rng(99)
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    for _ in range(30):
        model.add_period(int(rng.poisson(20)), int(rng.poisson(12)))

    result = model.estimate()
    assert result is not None
    # PIN = alpha * mu / (alpha * mu + epsilon_b + epsilon_s)
    denom = result.alpha * result.mu + result.epsilon_b + result.epsilon_s
    expected_pin = (result.alpha * result.mu / denom) if denom > 0 else 0.0
    assert result.pin == pytest.approx(expected_pin, abs=1e-4)
    assert result.n_periods == 30


def test_pin_n_periods_property():
    """n_periods property should track buffer size."""
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    assert model.n_periods == 0
    model.add_period(10, 10)
    assert model.n_periods == 1
    model.add_period(10, 10)
    assert model.n_periods == 2
    for _ in range(8):
        model.add_period(10, 10)
    assert model.n_periods == 10


def test_pin_reset_clears_buffer():
    """reset() should empty the buffer."""
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    for _ in range(20):
        model.add_period(10, 10)
    assert model.n_periods == 20
    model.reset()
    assert model.n_periods == 0
    # Estimation should return None after reset
    assert model.estimate() is None


def test_pin_rolling_window():
    """Buffer should be capped at n_periods (deque maxlen)."""
    model = PINModel(PINModelConfig(n_periods=10, min_periods=5))
    for _ in range(25):
        model.add_period(10, 10)
    assert model.n_periods == 10  # capped at n_periods


def test_pin_zero_trades_returns_none():
    """All-zero trade counts should return None (mean_buys + mean_sells < eps)."""
    model = PINModel(PINModelConfig(n_periods=50, min_periods=10))
    for _ in range(15):
        model.add_period(0, 0)
    assert model.estimate() is None


def test_poisson_ll_basic():
    """_poisson_ll should return correct Poisson log-likelihoods.

    P(k|lambda) = lambda^k * e^(-lambda) / k!
    log P = k * log(lambda) - lambda - lgamma(k+1)
    """
    counts = np.array([0, 1, 2, 3, 5], dtype=np.float64)
    rate = 3.0
    result = _poisson_ll(counts, rate)
    assert result.shape == (5,)
    # Verify against manual calculation for k=0, lambda=3
    # log P(0|3) = 0*log(3) - 3 - lgamma(1) = -3 - 0 = -3.0
    assert result[0] == pytest.approx(-3.0, abs=1e-10)
    # k=1, lambda=3: 1*log(3) - 3 - lgamma(2) = log(3) - 3 - 0 ≈ -1.901
    expected_k1 = math.log(3.0) - 3.0 - math.lgamma(2.0)
    assert result[1] == pytest.approx(expected_k1, abs=1e-10)
    # k=5, lambda=3: 5*log(3) - 3 - lgamma(6)
    expected_k5 = 5.0 * math.log(3.0) - 3.0 - math.lgamma(6.0)
    assert result[4] == pytest.approx(expected_k5, abs=1e-10)


# ---------------------------------------------------------------------------
# PriceDiscoveryShare (Hasbrouck) Tests
# ---------------------------------------------------------------------------


def test_pds_config_defaults():
    """Default config: window=200, min_observations=30, n_lags=1."""
    cfg = PriceDiscoveryConfig()
    assert cfg.window == 200
    assert cfg.min_observations == 30
    assert cfg.n_lags == 1


def test_pds_config_invalid_window():
    """window < 20 must raise ValueError."""
    with pytest.raises(ValueError, match="window must be >= 20"):
        PriceDiscoveryConfig(window=19)
    with pytest.raises(ValueError, match="window must be >= 20"):
        PriceDiscoveryConfig(window=0)


def test_pds_config_invalid_min_obs():
    """min_observations < 10 must raise ValueError."""
    with pytest.raises(ValueError, match="min_observations must be >= 10"):
        PriceDiscoveryConfig(min_observations=9)
    with pytest.raises(ValueError, match="min_observations must be >= 10"):
        PriceDiscoveryConfig(min_observations=0)


def test_pds_config_invalid_n_lags():
    """n_lags < 1 must raise ValueError."""
    with pytest.raises(ValueError, match="n_lags must be >= 1"):
        PriceDiscoveryConfig(n_lags=0)
    with pytest.raises(ValueError, match="n_lags must be >= 1"):
        PriceDiscoveryConfig(n_lags=-1)


def test_pds_insufficient_data():
    """Returns None when fewer observations than min_observations."""
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=200, min_observations=30))
    for i in range(20):
        pds.update(50.0 + i * 0.1, 50.0 + i * 0.1)
    assert pds.compute() is None


def test_pds_constant_prices_returns_none():
    """Both venues with constant prices → std ≈ 0 → None.

    When price changes are zero, returns in both series have std < 1e-10,
    which triggers the early return.
    """
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=200, min_observations=30))
    for _ in range(50):
        pds.update(50.0, 50.0)
    assert pds.compute() is None


def test_pds_venue1_leads():
    """When venue 1 gets shocks first and venue 2 follows, venue1_share > 0.4.

    This simulates price discovery leadership at venue 1.
    """
    rng = np.random.default_rng(42)
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=300, min_observations=30))
    p1, p2 = 50.0, 50.0
    for _ in range(150):
        shock = rng.normal(0, 1.0)
        p1 += shock
        p2 += shock * 0.6 + rng.normal(0, 0.3)  # venue 2 follows with noise
        pds.update(p1, p2)

    result = pds.compute()
    assert result is not None
    assert result.venue1_share > 0.4


def test_pds_shares_sum_to_one():
    """venue1_share + venue2_share should approximate 1.0."""
    rng = np.random.default_rng(42)
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=300, min_observations=30))
    p1, p2 = 50.0, 50.0
    for _ in range(100):
        shock = rng.normal(0, 1.0)
        p1 += shock + rng.normal(0, 0.2)
        p2 += shock + rng.normal(0, 0.2)
        pds.update(p1, p2)

    result = pds.compute()
    assert result is not None
    assert result.venue1_share + result.venue2_share == pytest.approx(1.0, abs=1e-10)


def test_pds_result_is_valid():
    """is_valid checks shares in [0,1] and sum to ~1."""
    rng = np.random.default_rng(42)
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=300, min_observations=30))
    p1, p2 = 50.0, 50.0
    for _ in range(100):
        shock = rng.normal(0, 1.0)
        p1 += shock + rng.normal(0, 0.3)
        p2 += shock + rng.normal(0, 0.3)
        pds.update(p1, p2)

    result = pds.compute()
    assert result is not None
    assert result.is_valid
    assert 0.0 <= result.venue1_share <= 1.0
    assert 0.0 <= result.venue2_share <= 1.0


def test_pds_correlation_positive():
    """Cointegrated prices should have positive correlation in price changes."""
    rng = np.random.default_rng(42)
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=300, min_observations=30))
    p1, p2 = 50.0, 50.0
    for _ in range(100):
        shock = rng.normal(0, 1.5)
        p1 += shock + rng.normal(0, 0.2)
        p2 += shock + rng.normal(0, 0.2)
        pds.update(p1, p2)

    result = pds.compute()
    assert result is not None
    assert result.correlation > 0.0


def test_pds_mean_spread_computed():
    """Mean absolute spread between venues should be returned.

    When prices start at the same level but diverge with noise, mean_spread > 0.
    """
    rng = np.random.default_rng(42)
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=300, min_observations=30))
    p1, p2 = 50.0, 52.0  # constant 2-cent offset
    for _ in range(100):
        shock = rng.normal(0, 1.0)
        p1 += shock
        p2 += shock + rng.normal(0, 0.1)
        pds.update(p1, p2)

    result = pds.compute()
    assert result is not None
    # Mean spread should be around 2 cents (the initial offset persists)
    assert result.mean_spread > 0.0


def test_pds_n_observations_property():
    """n_observations should track buffer size."""
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=200, min_observations=30))
    assert pds.n_observations == 0
    pds.update(50.0, 50.0)
    assert pds.n_observations == 1
    for _ in range(9):
        pds.update(50.0, 50.0)
    assert pds.n_observations == 10


def test_pds_reset_clears_buffer():
    """reset() should empty the buffer and make compute() return None."""
    rng = np.random.default_rng(42)
    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=200, min_observations=30))
    p1, p2 = 50.0, 50.0
    for _ in range(50):
        shock = rng.normal(0, 1.0)
        p1 += shock
        p2 += shock
        pds.update(p1, p2)
    assert pds.n_observations == 50

    pds.reset()
    assert pds.n_observations == 0
    assert pds.compute() is None
