"""#1078 feature-starvation gate — observe-first shadow counter, opt-in enforce.

The gate lives at the top of RiskManager._check_feature_health. It records a
would-have-blocked SHADOW metric on every starved signal (whether or not
enforcement is on) and only hard-rejects when enforce_feature_starvation is
explicitly enabled. Default OFF so it can't dormant-book a degraded domain
during paper soak before its false-positive rate is measured.
"""

from __future__ import annotations

import time

from sibyl.domains.nfl.plugin import NFL_FEATURE_GROUPS as FEATURE_GROUPS
from sibyl.markets.base import Side
from sibyl.monitoring.feature_starvation import get_counter
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.signal import Signal


def _healthy_features() -> dict[str, float]:
    features: dict[str, float] = {}
    for gdef in FEATURE_GROUPS.values():
        prefix = gdef["prefixes"][0]
        for i in range(gdef["min_count"]):
            features[f"{prefix}feat_{i}"] = 1.0
    while len(features) < 210:
        features[f"_pad_{len(features)}"] = 1.0
    return features


def _signal(domain: str) -> Signal:
    return Signal(
        contract_id="TEST-01",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
        domain=domain,
    )


def _starve(domain: str, n: int = 5):
    c = get_counter()
    c._buckets.clear()
    c._would_block.clear()
    for _ in range(n):
        c._buckets[domain].append(time.time())
    return c


def test_config_default_is_false():
    # matches the opt-in convention of enforce_vpin_gate / enforce_flash_crash
    assert RiskManagerConfig().enforce_feature_starvation is False


def test_blocks_when_enforced_and_starved():
    _starve("nfl")
    rm = RiskManager(
        bankroll_cents=100_000,
        feature_groups=FEATURE_GROUPS,
        config=RiskManagerConfig(enforce_feature_starvation=True),
    )
    result = rm._check_feature_health(_signal("nfl"), _healthy_features())
    assert result is not None
    assert result.approved is False
    assert result.layer == "feature_health"
    assert "starvation" in result.reason.lower()


def test_observe_only_records_shadow_but_does_not_block():
    c = _starve("nfl")
    # default config => enforce_feature_starvation is False (observe-only)
    rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
    result = rm._check_feature_health(_signal("nfl"), _healthy_features())
    assert result is None  # healthy features pass; gate did NOT block
    assert c.would_block_count("nfl") == 1  # but the shadow metric WAS recorded


def test_not_starved_passes_and_records_nothing():
    c = get_counter()
    c._buckets.clear()
    c._would_block.clear()
    rm = RiskManager(
        bankroll_cents=100_000,
        feature_groups=FEATURE_GROUPS,
        config=RiskManagerConfig(enforce_feature_starvation=True),
    )
    result = rm._check_feature_health(_signal("nfl"), _healthy_features())
    assert result is None
    assert c.would_block_count("nfl") == 0
