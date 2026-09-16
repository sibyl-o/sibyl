"""Factory-to-artifact regressions for the economics and weather paper books."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sibyl.cli.factory import create_domain_plugin
from sibyl.config.schema import DomainConfig, SibylConfig


@pytest.mark.parametrize(
    "model_dir", ["@production", "registry", "registry:production", "@paper_active", "pin"]
)
@pytest.mark.parametrize("domain", ["economics", "weather"])
def test_factory_loads_the_selected_environment_artifact(monkeypatch, tmp_path, domain, model_dir):
    """A registry label must reach the artifact loader, not become a literal path."""
    monkeypatch.chdir(tmp_path)
    artifact = tmp_path / "selected_model"
    artifact.mkdir()
    if domain == "economics":
        bayesian = artifact / "bayesian"
        bayesian.mkdir()
        (bayesian / "posterior.json").write_text(
            json.dumps(
                {
                    "feature_names": ["vix"],
                    "n_draws": 2,
                    "regimes": [
                        {"intercept": [0.0, 0.0], "vix": [0.0, 0.0]},
                        {"intercept": [0.0, 0.0], "vix": [0.0, 0.0]},
                    ],
                }
            )
        )
    else:
        (artifact / "bias_corrections.json").write_text(
            json.dumps(
                {
                    "CHI": {
                        "summer": {
                            "city": "CHI",
                            "season": "summer",
                            "bias_mean": 7.0,
                            "bias_std": 2.0,
                            "n_observations": 100,
                        }
                    },
                }
            )
        )

    entry = SimpleNamespace(model_id="selected_model", path=str(artifact))
    registry = SimpleNamespace(get_production=lambda _: entry, get_paper_active=lambda _: entry)
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda: registry)
    cfg = SibylConfig(
        paper_mode=True,
        domains={
            domain: DomainConfig(
                model_dir=str(artifact) if model_dir == "pin" else model_dir,
            )
        },
    )
    plugin = create_domain_plugin(domain, cfg)
    model = plugin.get_model()

    if domain == "economics":
        assert model._bayesian_expert is not None
        assert model._bayesian_expert.is_fitted
        assert model._bayesian_expert.model_dir == artifact / "bayesian"
    else:
        cid = "KXHIGH-26SEP16-CHI-T75"  # legacy synthetic loader probe
        result = model.predict_full(cid, plugin.get_parser().parse(cid), forecast_high_f=80.0)
        assert result["corrected_temp"] == 73.0


@pytest.mark.parametrize("domain", ["economics", "weather"])
def test_missing_registry_artifact_refuses_environment_plugin(monkeypatch, tmp_path, domain):
    monkeypatch.chdir(tmp_path)
    registry = SimpleNamespace(get_production=lambda _: None)
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda: registry)
    cfg = SibylConfig(paper_mode=True, domains={domain: DomainConfig(model_dir="@production")})
    with pytest.raises(ValueError, match="no production model is registered"):
        create_domain_plugin(domain, cfg)
