"""#12 — persisted correlation-stress state + the observe-first RiskManager wire."""

from __future__ import annotations

import os

import numpy as np
import pytest

from sibyl.domains.nfl.plugin import NFL_FEATURE_GROUPS as FEATURE_GROUPS
from sibyl.markets.base import Side
from sibyl.risk import correlation_stress_state as S
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.signal import Signal


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    # The module-level _mult_cache key is (multiplier, mtime). When two test
    # files land in the same filesystem-mtime second (1-second resolution), the
    # new file's mtime matches the cached mtime from the previous test → stale
    # cache hit → wrong multiplier returned. Reset the cache on every test so
    # state_path changes are always followed by a fresh file read.
    S._mult_cache = None


def _signal(quantity: int = 10) -> Signal:
    return Signal(
        contract_id="TEST-01",
        side=Side.YES,
        quantity=quantity,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


def _healthy_features() -> dict[str, float]:
    features: dict[str, float] = {}
    for gdef in FEATURE_GROUPS.values():
        prefix = gdef["prefixes"][0]
        for i in range(gdef["min_count"]):
            features[f"{prefix}feat_{i}"] = 1.0
    while len(features) < 210:
        features[f"_pad_{len(features)}"] = 1.0
    return features


# --- state module ----------------------------------------------------------


def test_missing_state_reads_no_stress():
    assert S.read_multiplier() == 1.0
    assert S.read_state() is None


def test_write_and_read_multiplier():
    S.write_state(0.5, "elevated", n_domains=3)
    assert S.read_multiplier() == 0.5
    st = S.read_state()
    assert st and st["intensity"] == "elevated" and st["n_domains"] == 3


def test_stale_state_fails_safe_to_one():
    S.write_state(0.2, "extreme", n_domains=4, ttl_s=-1)  # already expired
    assert S.read_multiplier() == 1.0  # stale → no stress


def test_corrupt_state_fails_safe(tmp_path):
    (tmp_path / "correlation_stress.json").write_text("{not json")
    assert S.read_multiplier() == 1.0


def test_multiplier_clamped_to_unit_interval():
    S.write_state(1.7, "normal", n_domains=2)  # out of range
    assert S.read_multiplier() == 1.0
    S.write_state(-0.5, "extreme", n_domains=2)
    assert S.read_multiplier() == 0.0


def test_write_busts_read_cache_even_at_same_mtime():
    """A second write that lands at the SAME file mtime must still be picked up:
    write_state invalidates the read cache, so read_multiplier never serves a
    stale value when two writes fall within the filesystem's mtime resolution.
    Deterministic guard for the #1090 cache staleness that only surfaced under
    CI timing (a same-mtime write→read returned the stale cached value)."""
    S.write_state(0.5, "elevated", n_domains=3)
    assert S.read_multiplier() == 0.5  # caches (0.5, mtime)
    path = S._state_path()
    mt = path.stat().st_mtime
    S.write_state(0.2, "extreme", n_domains=3)
    os.utime(path, (mt, mt))  # force the SAME mtime the cached read saw
    assert S.read_multiplier() == 0.2  # cache busted on write -> fresh read, not stale 0.5


# --- compute_stress (fail-safe) --------------------------------------------


def test_compute_fewer_than_two_domains_is_no_stress():
    mult, intensity, n = S.compute_stress(np.zeros((30, 1)))
    assert mult == 1.0 and intensity == "normal" and n == 1


def test_compute_returns_a_valid_multiplier():
    rng = np.random.default_rng(0)
    mat = rng.normal(size=(40, 3))
    mult, _intensity, n = S.compute_stress(mat)
    assert mult in (1.0, 0.5, 0.2)  # Monte Carlo → one of the three tiers
    assert n == 3


def test_compute_bad_input_fails_safe():
    mult, intensity, n = S.compute_stress("not a matrix")
    assert mult == 1.0 and intensity == "normal" and n == 0


# --- RiskManager observe-first wire ----------------------------------------


def test_riskmanager_observe_only_by_default():
    S.write_state(0.5, "elevated", n_domains=3)
    rm = RiskManager(bankroll_cents=1_000_000)  # enforce_correlation_stress defaults False
    r = rm.check_signal(_signal(quantity=10), features=_healthy_features())
    assert r.approved
    assert r.signal.quantity == 10  # observed, NOT scaled


def test_riskmanager_scales_when_enforced():
    S.write_state(0.5, "elevated", n_domains=3)
    rm = RiskManager(
        bankroll_cents=1_000_000,
        config=RiskManagerConfig(enforce_correlation_stress=True),
    )
    r = rm.check_signal(_signal(quantity=10), features=_healthy_features())
    assert r.approved
    assert r.signal.quantity == 5  # scaled by the 0.5 multiplier


def test_riskmanager_default_config_is_false():
    assert RiskManagerConfig().enforce_correlation_stress is False
