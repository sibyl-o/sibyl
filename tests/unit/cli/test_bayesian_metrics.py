"""Tests for `_bayesian_metrics_from_posterior` (roadmap B0).

Surfaces the LOO-ELPD that ``export_posterior_*.R`` computes via ``loo::loo``
but that the training CLI previously discarded, and centralizes the
rhat/ess naming-convention fallback. Pure helper → no R subprocess needed.
"""

from __future__ import annotations

from sibyl.cli.training import _bayesian_metrics_from_posterior


def test_extracts_loo_when_present() -> None:
    posterior = {
        "n_draws": 4000,
        "feature_names": ["a", "b", "c"],
        "diagnostics": {
            "rhat_max": 1.004,
            "ess_bulk_min": 1200,
            "loo_elpd": -123.4,
            "loo_p_eff": 8.2,
        },
    }
    m = _bayesian_metrics_from_posterior(posterior)
    assert m["max_rhat"] == 1.004
    assert m["min_ess"] == 1200
    assert m["n_draws"] == 4000
    assert m["n_features"] == 3
    assert m["converged"] is True
    assert m["loo_elpd"] == -123.4
    assert m["loo_p_eff"] == 8.2


def test_loo_absent_is_omitted_not_none() -> None:
    # A model whose export skipped loo::loo must not carry null LOO keys.
    m = _bayesian_metrics_from_posterior({"diagnostics": {"rhat_max": 1.0}})
    assert "loo_elpd" not in m
    assert "loo_p_eff" not in m


def test_legacy_brms_naming_fallback() -> None:
    m = _bayesian_metrics_from_posterior({"diagnostics": {"max_rhat": 1.05, "min_ess_bulk": 50}})
    assert m["max_rhat"] == 1.05
    assert m["min_ess"] == 50
    assert m["converged"] is False  # 1.05 > 1.01 gate


def test_missing_diagnostics_defaults() -> None:
    m = _bayesian_metrics_from_posterior({})
    assert m["max_rhat"] == float("inf")
    assert m["converged"] is False
    assert m["n_features"] == 0
    assert "loo_elpd" not in m
