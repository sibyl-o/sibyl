"""Tests for ``sibyl.learning.cross_domain_priors``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.learning.cross_domain_priors import (
    NAMED_TRANSFORMS,
    BridgeRegistry,
    PriorBridge,
    _dotted_get,
    _reset_default_registry,
    all_bridged_priors,
    load_bridges_from_toml,
    read_bridged_prior,
)


@pytest.fixture(autouse=True)
def _reset_registry():
    _reset_default_registry()
    yield
    _reset_default_registry()


# ---------------------------------------------------------------- named transforms


def test_named_transforms_have_identity():
    assert NAMED_TRANSFORMS["identity"](0.7) == 0.7


def test_named_transforms_negate_half():
    assert NAMED_TRANSFORMS["negate_half"](0.6) == pytest.approx(-0.3)


def test_named_transforms_clip_0_1():
    f = NAMED_TRANSFORMS["clip_0_1"]
    assert f(0.5) == 0.5
    assert f(-0.5) == 0.0
    assert f(1.5) == 1.0


def test_named_transforms_signed_square():
    f = NAMED_TRANSFORMS["signed_square"]
    assert f(0.5) == pytest.approx(0.25)
    assert f(-0.5) == pytest.approx(-0.25)


# ---------------------------------------------------------------- registry


def test_registry_register_and_find():
    reg = BridgeRegistry()
    b = PriorBridge(
        source_domain="economics",
        source_artifact="models/x/posterior.json",
        source_field="hawkish_prob",
        target_domain="equities",
        target_field="rate_loading",
    )
    reg.register(b)
    assert reg.find("equities", "rate_loading") is b
    assert reg.find("equities", "nonexistent") is None


def test_registry_rejects_duplicate_target():
    reg = BridgeRegistry()
    b1 = PriorBridge(
        source_domain="economics",
        source_artifact="a.json",
        source_field="x",
        target_domain="equities",
        target_field="rate_loading",
    )
    b2 = PriorBridge(
        source_domain="weather",
        source_artifact="b.json",
        source_field="y",
        target_domain="equities",
        target_field="rate_loading",  # duplicate target
    )
    reg.register(b1)
    with pytest.raises(ValueError, match="duplicate bridge"):
        reg.register(b2)


def test_registry_by_target_domain():
    reg = BridgeRegistry()
    reg.register(PriorBridge("a", "x.json", "f", "equities", "t1"))
    reg.register(PriorBridge("a", "x.json", "f", "equities", "t2"))
    reg.register(PriorBridge("a", "x.json", "f", "crypto", "t3"))
    assert len(reg.by_target_domain("equities")) == 2
    assert len(reg.by_target_domain("crypto")) == 1


# ---------------------------------------------------------------- TOML loader


def test_load_bridges_missing_file_returns_empty(tmp_path):
    reg = load_bridges_from_toml(tmp_path / "nope.toml")
    assert isinstance(reg, BridgeRegistry)
    assert reg.bridges == []


def test_load_bridges_parses_minimal(tmp_path):
    p = tmp_path / "x.toml"
    p.write_text(
        """
[[bridge]]
source_domain = "economics"
source_artifact = "models/econ/posterior.json"
source_field = "hawkish_prob"
target_domain = "equities"
target_field = "rate_loading"
transform = "negate_half"
enabled = true
description = "test"
"""
    )
    reg = load_bridges_from_toml(p)
    assert len(reg.bridges) == 1
    b = reg.bridges[0]
    assert b.source_domain == "economics"
    assert b.transform == "negate_half"
    assert b.enabled is True


def test_load_bridges_defaults_enabled_false(tmp_path):
    p = tmp_path / "x.toml"
    p.write_text(
        """
[[bridge]]
source_domain = "a"
source_artifact = "b.json"
source_field = "c"
target_domain = "d"
target_field = "e"
"""
    )
    reg = load_bridges_from_toml(p)
    assert reg.bridges[0].enabled is False
    assert reg.bridges[0].transform == "identity"


def test_load_bridges_missing_required_key_raises(tmp_path):
    p = tmp_path / "x.toml"
    p.write_text(
        """
[[bridge]]
source_domain = "a"
source_artifact = "b.json"
# missing source_field
target_domain = "d"
target_field = "e"
"""
    )
    with pytest.raises(ValueError, match="missing required key"):
        load_bridges_from_toml(p)


def test_load_bridges_unknown_transform_raises(tmp_path):
    p = tmp_path / "x.toml"
    p.write_text(
        """
[[bridge]]
source_domain = "a"
source_artifact = "b.json"
source_field = "c"
target_domain = "d"
target_field = "e"
transform = "evil_eval_lambda"
"""
    )
    with pytest.raises(ValueError, match="unknown transform"):
        load_bridges_from_toml(p)


def test_load_bridges_real_config_file_is_valid():
    """The shipped configs/cross_domain_priors.toml must parse."""
    repo_root = Path(__file__).resolve().parents[3]
    cfg = repo_root / "configs" / "cross_domain_priors.toml"
    reg = load_bridges_from_toml(cfg)
    assert len(reg.bridges) >= 1
    # All shipped bridges should default to disabled per ADR-style soak policy.
    for b in reg.bridges:
        assert b.enabled is False, f"shipped bridge {b.target_field} must default off"


# ---------------------------------------------------------------- _dotted_get


def test_dotted_get_simple():
    assert _dotted_get({"a": 1}, "a") == 1


def test_dotted_get_nested():
    assert _dotted_get({"a": {"b": {"c": 42}}}, "a.b.c") == 42


def test_dotted_get_missing_returns_none():
    assert _dotted_get({"a": 1}, "b") is None
    assert _dotted_get({"a": {"b": 1}}, "a.c") is None


def test_dotted_get_through_non_dict_returns_none():
    assert _dotted_get({"a": [1, 2]}, "a.b") is None


# ---------------------------------------------------------------- read_bridged_prior


def _write_posterior(tmp_path: Path, body: dict) -> Path:
    p = tmp_path / "posterior.json"
    p.write_text(json.dumps(body))
    return p


def _make_registry(tmp_path: Path, **bridge_overrides) -> BridgeRegistry:
    bridge_args = {
        "source_domain": "economics",
        "source_artifact": "posterior.json",
        "source_field": "hawkish_prob",
        "target_domain": "equities",
        "target_field": "rate_loading",
        "transform": "negate_half",
        "enabled": True,
    }
    bridge_args.update(bridge_overrides)
    reg = BridgeRegistry()
    reg.register(PriorBridge(**bridge_args))
    return reg


def test_read_disabled_bridge_returns_none(tmp_path):
    _write_posterior(tmp_path, {"hawkish_prob": 0.8})
    reg = _make_registry(tmp_path, enabled=False)
    assert read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path) is None


def test_read_no_bridge_returns_none(tmp_path):
    reg = BridgeRegistry()
    assert read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path) is None


def test_read_applies_transform(tmp_path):
    _write_posterior(tmp_path, {"hawkish_prob": 0.8})
    reg = _make_registry(tmp_path)
    # negate_half: -0.5 * 0.8 = -0.4
    out = read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path)
    assert out == pytest.approx(-0.4)


def test_read_identity_transform(tmp_path):
    _write_posterior(tmp_path, {"hawkish_prob": 0.8})
    reg = _make_registry(tmp_path, transform="identity")
    assert read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path) == 0.8


def test_read_missing_artifact_returns_none(tmp_path):
    reg = _make_registry(tmp_path, source_artifact="not-here.json")
    assert read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path) is None


def test_read_missing_field_returns_none(tmp_path):
    _write_posterior(tmp_path, {"other_field": 0.5})
    reg = _make_registry(tmp_path)
    assert read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path) is None


def test_read_non_numeric_source_returns_none(tmp_path):
    _write_posterior(tmp_path, {"hawkish_prob": "not a number"})
    reg = _make_registry(tmp_path)
    assert read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path) is None


def test_read_nested_dotted_field(tmp_path):
    _write_posterior(tmp_path, {"regime": {"posterior": {"hawkish": 0.6}}})
    reg = _make_registry(tmp_path, source_field="regime.posterior.hawkish")
    out = read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path)
    assert out == pytest.approx(-0.3)


def test_read_corrupt_json_returns_none(tmp_path):
    (tmp_path / "posterior.json").write_text("{not valid json")
    reg = _make_registry(tmp_path)
    assert read_bridged_prior("equities", "rate_loading", registry=reg, repo_root=tmp_path) is None


# ---------------------------------------------------------------- all_bridged_priors


def test_all_bridged_priors_combines_multiple(tmp_path):
    p1 = tmp_path / "src1.json"
    p1.write_text(json.dumps({"a": 0.5}))
    p2 = tmp_path / "src2.json"
    p2.write_text(json.dumps({"b": 0.3}))

    reg = BridgeRegistry()
    reg.register(
        PriorBridge("d1", "src1.json", "a", "equities", "t1", transform="identity", enabled=True)
    )
    reg.register(
        PriorBridge("d2", "src2.json", "b", "equities", "t2", transform="negate", enabled=True)
    )
    out = all_bridged_priors("equities", registry=reg, repo_root=tmp_path)
    assert out == {"t1": 0.5, "t2": -0.3}


def test_all_bridged_priors_skips_disabled_and_missing(tmp_path):
    p = tmp_path / "src.json"
    p.write_text(json.dumps({"a": 0.5}))

    reg = BridgeRegistry()
    reg.register(PriorBridge("d", "src.json", "a", "equities", "t1", enabled=True))
    reg.register(PriorBridge("d", "src.json", "missing", "equities", "t2", enabled=True))
    reg.register(PriorBridge("d", "src.json", "a", "equities", "t3", enabled=False))
    out = all_bridged_priors("equities", registry=reg, repo_root=tmp_path)
    assert out == {"t1": 0.5}


def test_all_bridged_priors_filters_by_target_domain(tmp_path):
    p = tmp_path / "src.json"
    p.write_text(json.dumps({"a": 0.5}))
    reg = BridgeRegistry()
    reg.register(PriorBridge("d", "src.json", "a", "equities", "t1", enabled=True))
    reg.register(PriorBridge("d", "src.json", "a", "crypto", "t2", enabled=True))
    out_eq = all_bridged_priors("equities", registry=reg, repo_root=tmp_path)
    out_cr = all_bridged_priors("crypto", registry=reg, repo_root=tmp_path)
    assert out_eq == {"t1": 0.5}
    assert out_cr == {"t2": 0.5}
