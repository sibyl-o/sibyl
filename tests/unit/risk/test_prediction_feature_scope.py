"""Health decisions belong to the actual contract/domain prediction snapshot."""

from sibyl.markets.base import Side
from sibyl.risk.feature_health import HealthConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.signal import Signal


def signal(domain="nfl", cid="game"):
    return Signal(cid, Side.YES, 1, 40, 20, 0.6, 0.9, "directional", domain=domain)


def manager(scoped=False):
    group = {"prefixes": ["qbr_"], "min_count": 1, "source": "fixture", "critical": True}
    groups = {"qbr": group}
    if scoped:
        groups = {
            "nfl_qbr": dict(group, domain="nfl"),
            "economics_rate": {
                "prefixes": ["rate_"],
                "min_count": 1,
                "source": "fixture",
                "critical": True,
                "domain": "economics",
            },
        }
    return RiskManager(
        100_000,
        config=RiskManagerConfig(health_config=HealthConfig(min_total_features=1)),
        feature_groups=groups,
    )


def test_changed_vector_cannot_reuse_healthy_cache():
    rm = manager()
    assert rm._check_feature_health(signal(), {"qbr_value": 1.0}) is None
    assert rm._check_feature_health(signal(), {"qbr_value": float("nan")}) is not None


def test_another_contract_cannot_borrow_cache_without_features():
    rm = manager()
    assert rm._check_feature_health(signal(), {"qbr_value": 1.0}) is None
    assert rm._check_feature_health(signal(cid="other"), None) is not None


def test_domain_groups_are_independent():
    rm = manager(scoped=True)
    assert rm._check_feature_health(signal("economics"), {"rate_value": 2.0}) is None
    assert rm._check_feature_health(signal(), {"qbr_value": 1.0}) is None
    assert rm._check_feature_health(signal("economics"), {"qbr_value": 1.0}) is not None


def test_unknown_domain_cannot_skip_configured_groups():
    assert manager(scoped=True)._check_feature_health(signal("unknown"), {"x": 1.0}) is not None


def test_missing_snapshot_cannot_borrow_even_same_contract():
    rm = manager()
    assert rm._check_feature_health(signal(), {"qbr_value": 1.0}) is None
    assert rm._check_feature_health(signal(), None) is not None
