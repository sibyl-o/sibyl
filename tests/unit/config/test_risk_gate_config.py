"""Config wiring + validation for the observe-first risk gates (#1078/#1080-A/#1090).

These gates shipped on ``RiskManagerConfig`` but were not reachable from a TOML
``[risk]`` section, so an operator could never flip them on after the soak. This
suite locks in (a) the new ``RiskConfig`` fields + their safe defaults, (b) the
TOML -> ``RiskConfig`` propagation, and (c) loud validation of the one enum-like
field (``data_quality_env``) — a typo there must fail fast, not silently
mis-namespace a halt.
"""

from __future__ import annotations

import pytest

from sibyl.config.loader import load_config
from sibyl.config.schema import RiskConfig


class TestRiskConfigGateDefaults:
    def test_new_gate_flags_default_off(self):
        c = RiskConfig()
        assert c.enforce_feature_starvation is False
        assert c.enforce_data_quality_halt is False
        assert c.enforce_correlation_stress is False
        assert c.data_quality_env == "paper"

    def test_gate_flags_are_settable(self):
        c = RiskConfig(
            enforce_feature_starvation=True,
            enforce_data_quality_halt=True,
            enforce_correlation_stress=True,
            data_quality_env="live",
        )
        assert c.enforce_feature_starvation is True
        assert c.enforce_data_quality_halt is True
        assert c.enforce_correlation_stress is True
        assert c.data_quality_env == "live"


class TestDataQualityEnvValidation:
    @pytest.mark.parametrize("env", ["paper", "live"])
    def test_valid_envs_accepted(self, env):
        assert RiskConfig(data_quality_env=env).data_quality_env == env

    @pytest.mark.parametrize("bad", ["papr", "PAPER", "prod", "", "live "])
    def test_typo_env_raises_loud(self, bad):
        # A mis-namespaced halt is a silent-failure trap: the gate would read a
        # halt file under the wrong env prefix and never match. Fail at load.
        with pytest.raises(ValueError, match="data_quality_env"):
            RiskConfig(data_quality_env=bad)


class TestTomlPropagation:
    def test_gate_flags_propagate_from_toml(self, tmp_path):
        toml = b"""
[risk]
enforce_feature_starvation = true
enforce_data_quality_halt = true
enforce_correlation_stress = true
data_quality_env = "live"
"""
        path = tmp_path / "gates.toml"
        path.write_bytes(toml)
        cfg = load_config(path)
        assert cfg.risk.enforce_feature_starvation is True
        assert cfg.risk.enforce_data_quality_halt is True
        assert cfg.risk.enforce_correlation_stress is True
        assert cfg.risk.data_quality_env == "live"

    def test_bad_env_in_toml_raises(self, tmp_path):
        toml = b"""
[risk]
data_quality_env = "papr"
"""
        path = tmp_path / "bad.toml"
        path.write_bytes(toml)
        with pytest.raises(ValueError, match="data_quality_env"):
            load_config(path)
