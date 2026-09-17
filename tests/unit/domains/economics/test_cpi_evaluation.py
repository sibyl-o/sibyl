"""The autopilot compares one fixed CPI cohort with proved training separation."""

import json
from dataclasses import asdict
from datetime import UTC, date, datetime

import numpy as np
import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert
from sibyl.domains.economics.data.official_releases import parse_cpi_release
from sibyl.domains.economics.data.vintage_archive import (
    VintageArchive,
    make_capture,
    request_parameters,
)
from sibyl.domains.economics.historical_context import (
    CPI_FEATURES,
    CPI_SERIES,
    CPIHistoricalContext,
)
from sibyl.domains.economics.targets import CPI_MOM_TARGET


def evaluation_fixture(tmp_path):
    releases = []
    for month, name, pub_month, pub_name, day in [
        (5, "MAY", 6, "June", 11),
        (6, "JUNE", 7, "July", 15),
        (7, "JULY", 8, "August", 12),
    ]:
        html = f"""<pre>8:30 a.m. (ET) {pub_name} {day}, 2025
        CONSUMER PRICE INDEX - {name} 2025
        The Consumer Price Index for All Urban Consumers (CPI-U) increased 0.2 percent
        on a seasonally adjusted basis in {name.title()}.</pre>"""
        releases.append(
            parse_cpi_release(
                html,
                f"https://www.bls.gov/news.release/archives/cpi_{pub_month:02d}{day:02d}2025.htm",
                2025,
                month,
            )
        )
    rows = [{**asdict(r), "published_at": r.published_at.isoformat()} for r in releases]
    (tmp_path / "releases.json").write_text(json.dumps(rows))
    archive = VintageArchive(tmp_path / "vintages")
    for vintage in (date(2025, 7, 14), date(2025, 8, 11)):
        for series in CPI_SERIES:
            raw = json.dumps(
                {
                    "realtime_start": str(vintage),
                    "realtime_end": str(vintage),
                    "units": "lin",
                    "output_type": 1,
                    "count": 1,
                    "offset": 0,
                    "observations": [
                        {
                            "date": str(vintage),
                            "value": "3.5",
                            "realtime_start": str(vintage),
                            "realtime_end": str(vintage),
                        }
                    ],
                }
            ).encode()
            archive.store(
                make_capture(
                    request_parameters(series, vintage),
                    raw,
                    captured_at=datetime(2026, 9, 17, tzinfo=UTC),
                )
            )
    history = CPIHistoricalContext(releases, archive)
    training = history.training_payload(datetime(2025, 7, 16, tzinfo=UTC))
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "version": "cpi_pit_holdout_v1",
                "original_releases": "releases.json",
                "vintage_dir": "vintages",
                "holdout_periods": [[2025, 7]],
                "thresholds": [0.1, 0.2],
            }
        )
    )
    return plan, training


def artifact(path, training, **changes):
    metadata = {
        "fit_before": training["fit_before"],
        "trained_through": training["trained_through"],
        "training_input_sha256": training["input_sha256"],
    }
    metadata.update(changes)
    expert = EconomicsBayesianExpert(
        model_type="stan_regime_switching_distributional",
        domain="economics",
        indicator="CPI",
        target_contract=CPI_MOM_TARGET,
        training_provenance="bls_original_release",
        feature_vintage="fred_point_vintage_v1",
        training_release_hashes=[
            row["proof"]["outcome_release_sha256"] for row in training["rows"]
        ],
        n_draws=4,
        feature_names=list(CPI_FEATURES),
        regime_coef_draws=[np.zeros((4, 6)), np.zeros((4, 6))],
        regime_intercept_draws=[np.full(4, 0.2), np.full(4, 0.2)],
        regime_sigma_coef_draws=[np.zeros((4, 6)), np.zeros((4, 6))],
        regime_sigma_intercept_draws=[np.full(4, -2.0), np.full(4, -2.0)],
        is_distributional=True,
        **metadata,
    )
    expert.save(path / "bayesian/per_indicator/cpi")
    return path


def test_real_posterior_common_cohort_and_training_metadata_roundtrip(tmp_path):
    from sibyl.domains.economics.evaluation import CPIEvaluationPlan

    path, training = evaluation_fixture(tmp_path)
    prod = artifact(tmp_path / "prod", training)
    candidate = artifact(tmp_path / "candidate", training)
    plan = CPIEvaluationPlan.load(path)
    a, b = plan.evaluate(prod), plan.evaluate(candidate)
    assert a["cohort_sha256"] == b["cohort_sha256"] == plan.cohort_sha256
    assert a["input_sha256"] == b["input_sha256"]
    assert a["n_events"] == b["n_events"] == 2
    assert a["oos_verified"] is True
    loaded = EconomicsBayesianExpert.load(prod / "bayesian/per_indicator/cpi")
    assert loaded.fit_before == training["fit_before"]
    assert loaded.trained_through == training["trained_through"]
    assert loaded.training_input_sha256 == training["input_sha256"]


@pytest.mark.parametrize(
    "change",
    [
        {"fit_before": ""},
        {"fit_before": "2025-08-12T12:29:59+00:00"},
        {"trained_through": "2025-07-16T00:00:00+00:00"},
        {"training_input_sha256": "a" * 64},
    ],
)
def test_missing_legacy_or_overlapping_cutoff_refuses(tmp_path, change):
    from sibyl.domains.economics.evaluation import CPIEvaluationPlan

    path, training = evaluation_fixture(tmp_path)
    model = artifact(tmp_path / "model", training, **change)
    with pytest.raises(ValueError):
        CPIEvaluationPlan.load(path).evaluate(model)


def test_frozen_inputs_survive_archive_replacement_and_model_mutation(tmp_path, monkeypatch):
    from sibyl.domains.economics.evaluation import CPIEvaluationPlan
    from sibyl.domains.economics.model import EconomicsPredictionModel

    path, training = evaluation_fixture(tmp_path)
    model = artifact(tmp_path / "model", training)
    plan = CPIEvaluationPlan.load(path)
    baseline = plan.evaluate(model)
    for archived in (tmp_path / "vintages").glob("*.json"):
        archived.write_text("broken")
    original = EconomicsPredictionModel.predict_full

    def mutating(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        kwargs["macro"]["T10YIE"].loc[:, "value"] = 999
        return result

    monkeypatch.setattr(EconomicsPredictionModel, "predict_full", mutating)
    assert plan.evaluate(model) == baseline
    assert plan.evaluate(model) == baseline


def test_missing_plan_does_not_use_curated_default_events(tmp_path, monkeypatch):
    from sibyl.autopilot.retrain_loop import _run_economics_walk_forward

    monkeypatch.delenv("SIBYL_ECONOMICS_EVALUATION_PLAN", raising=False)
    assert _run_economics_walk_forward(str(tmp_path)) == {}


@pytest.mark.parametrize(
    "failure", ["none", "missing_plan", "unequal_cohort", "missing_proof", "legacy"]
)
def test_actual_autopilot_refuses_unproved_comparison(tmp_path, monkeypatch, failure):
    from sibyl.autopilot.retrain_loop import AutopilotConfig, _DomainConfig, run_once
    from sibyl.domains.economics.evaluation import CPIEvaluationPlan
    from sibyl.models.registry import ModelEntry, ModelRegistry

    path, training = evaluation_fixture(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_ECONOMICS_EVALUATION_PLAN", str(path))
    monkeypatch.setattr("sibyl.autopilot.retrain_loop._log_mlflow", lambda *a: None)
    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop._cumulative_trials_for_domain", lambda *a, **k: None
    )
    registry = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    for name, status in [("prod", "production"), ("candidate", "experimental")]:
        model_dir = artifact(
            tmp_path / name,
            training,
            **({"fit_before": ""} if failure == "legacy" and name == "candidate" else {}),
        )
        registry.register(
            ModelEntry(
                model_id=name,
                domain="economics",
                version=1,
                path=str(model_dir),
                status=status,
                trained_at="2025-07-16T00:00:00+00:00",
                registered_at="2025-07-16T00:00:00+00:00",
                n_features=6,
                metrics={},
            )
        )
    config = AutopilotConfig(audit_path=str(tmp_path / "audit.jsonl"))
    config.domains["economics"] = _DomainConfig(evaluate_newest=True)
    expected = CPIEvaluationPlan.load(path).evaluate(tmp_path / "prod")
    if failure == "missing_plan":
        monkeypatch.delenv("SIBYL_ECONOMICS_EVALUATION_PLAN")
    runner = None
    if failure in {"unequal_cohort", "missing_proof"}:

        def runner(domain, model_dir, window):
            result = dict(expected)
            if model_dir.endswith("candidate"):
                if failure == "unequal_cohort":
                    result["cohort_sha256"] = "other"
                else:
                    result.pop("oos_verified")
            return result

    outcome = run_once("economics", config, registry, backtest_runner=runner)
    assert outcome.decision == "rejected"
    assert registry.get_production("economics").model_id == "prod"
    if failure == "none":
        assert outcome.prod_metrics["oos_verified"] is True
        assert outcome.cand_metrics["input_sha256"] == expected["input_sha256"]
    else:
        assert "Backtest error" in outcome.reason


def test_actual_autopilot_bootstrap_does_not_promote(tmp_path, monkeypatch):
    from sibyl.autopilot.retrain_loop import AutopilotConfig, _DomainConfig, run_once
    from sibyl.models.registry import ModelEntry, ModelRegistry

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sibyl.autopilot.retrain_loop._log_mlflow", lambda *a: None)
    registry = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    registry.register(
        ModelEntry(
            model_id="candidate",
            domain="economics",
            version=1,
            path=str(tmp_path / "unproved"),
            status="experimental",
            trained_at="2025-01-01",
            registered_at="2025-01-01",
            n_features=6,
            metrics={"ic": 1.0},
        )
    )
    config = AutopilotConfig(audit_path=str(tmp_path / "audit.jsonl"))
    config.domains["economics"] = _DomainConfig(evaluate_newest=True)
    outcome = run_once("economics", config, registry)
    assert outcome.decision == "rejected"
    assert "bootstrap" in outcome.reason
    assert registry.get_production("economics") is None
