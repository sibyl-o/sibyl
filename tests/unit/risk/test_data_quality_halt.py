"""#1080-A scoped data-quality halt — module + RiskManager reader.

Verifies the rewrite's safety properties vs the original global #1080 halt:
per-domain scoping (no cross-domain blast radius), TTL auto-expiry (a missed
clear can't hang the book), operator override, per-env namespace, and an
observe-first / opt-in reader that never blocks during soak by default.
"""

from __future__ import annotations

import pytest

from sibyl.markets.base import Side
from sibyl.risk import data_quality_halt as H
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.signal import Signal


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Write halts under a temp dir and clear the override for every test."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SIBYL_DATA_QUALITY_OVERRIDE", raising=False)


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


# --- module: set / clear / is_halted / scoping -----------------------------


def test_set_is_clear_and_per_domain_scoping():
    assert H.is_halted("equities") is False
    assert H.set_halt("equities", reason="bad fetcher") is True  # newly halted
    assert H.is_halted("equities") is True
    assert H.is_halted("crypto") is False  # SCOPED — no cross-domain blast radius
    assert H.set_halt("equities", reason="still bad") is False  # refresh, not newly
    assert H.clear_halt("equities") is True
    assert H.is_halted("equities") is False


def test_ttl_auto_expires():
    H.set_halt("equities", reason="x", ttl_s=-1)  # expires in the past
    assert H.is_halted("equities") is False  # a missed clear-run cannot hang the book


def test_operator_override(monkeypatch):
    H.set_halt("equities", reason="x")
    assert H.is_halted("equities") is True
    monkeypatch.setenv("SIBYL_DATA_QUALITY_OVERRIDE", "1")
    assert H.is_halted("equities") is False  # operator escape


def test_per_env_namespace():
    H.set_halt("equities", env="paper", reason="x")
    assert H.is_halted("equities", env="paper") is True
    assert H.is_halted("equities", env="live") is False


def test_active_halts_lists_unexpired():
    H.set_halt("equities", reason="a")
    H.set_halt("crypto", reason="b")
    H.set_halt("nfl", reason="c", ttl_s=-1)  # expired — excluded
    domains = {h["domain"] for h in H.active_halts()}
    assert domains == {"equities", "crypto"}


# --- RiskManager reader: observe-first, opt-in, scoped ----------------------


def test_reader_observe_only_by_default():
    H.set_halt("equities", env="paper", reason="x")
    rm = RiskManager(bankroll_cents=100_000)  # enforce_data_quality_halt defaults False
    assert rm._check_kill_switch(_signal("equities")) is None  # observed, NOT blocked


def test_reader_blocks_only_scoped_domain_when_enforced():
    H.set_halt("equities", env="paper", reason="x")
    rm = RiskManager(
        bankroll_cents=100_000,
        config=RiskManagerConfig(enforce_data_quality_halt=True),
    )
    blocked = rm._check_kill_switch(_signal("equities"))
    assert blocked is not None
    assert blocked.approved is False
    assert blocked.layer == "kill_switch"
    # a DIFFERENT domain is NOT blocked — the cross-domain detonator is fixed
    assert rm._check_kill_switch(_signal("crypto")) is None


def test_reader_default_config_is_false():
    assert RiskManagerConfig().enforce_data_quality_halt is False
    assert RiskManagerConfig().data_quality_env == "paper"
