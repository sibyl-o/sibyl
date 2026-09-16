"""Reference periods and observation times survive the economics context seam."""

import math
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from sibyl.domains.economics.data.nowcast_fetcher import NowcastData
from sibyl.domains.economics.data.official_releases import CPIRelease, OfficialReleaseProvider
from sibyl.domains.economics.features import EconomicsFeatureExtractor
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.plugin import EconomicsDomainPlugin
from sibyl.domains.economics.targets import CPI_MOM_TARGET


@pytest.mark.parametrize("kind", ["nowcast", "consensus"])
@pytest.mark.parametrize("identity", ["valid", "annual", "wrong_month", "future", "naive"])
def test_monthly_inputs_require_target_period_and_availability(kind, identity):
    stamp = datetime(2026, 9, 1, tzinfo=UTC)
    data = dict(
        estimate=0.2,
        target_contract=CPI_MOM_TARGET,
        reference_year=2026,
        reference_month=8,
        observed_at=stamp,
    )
    if identity == "annual":
        data["target_contract"] = "cpi_yoy"
    elif identity == "wrong_month":
        data["reference_month"] = 9
    elif identity == "future":
        data["observed_at"] = datetime(2026, 9, 20, tzinfo=UTC)
    elif identity == "naive":
        data["observed_at"] = datetime(2026, 9, 1)
    context = (
        {"nowcast_data": {"cpinow_mom": NowcastData(source="explicit_monthly", **data)}}
        if kind == "nowcast"
        else {"consensus_data": data}
    )
    features = EconomicsFeatureExtractor().extract(
        None, stamp, cpi_reference_period=(2026, 8), **context
    )
    key = "cpinow_mom_estimate" if kind == "nowcast" else "consensus_cpi_mom"
    assert features[key] == 0.2 if identity == "valid" else math.isnan(features[key])


@pytest.fixture
def quiet_plugin(monkeypatch):
    monkeypatch.setattr(EconomicsDomainPlugin, "_init_data_fetchers", lambda self: None)
    from sibyl.domains.shared.cross_domain_signals import CrossDomainSignalProvider

    for name in (
        "get_aggregate_earnings_surprise",
        "get_crypto_vol_spillover",
        "get_crypto_fear_greed",
        "get_aggregate_analyst_sentiment",
    ):
        monkeypatch.setattr(CrossDomainSignalProvider, name, lambda *args, **kwargs: None)
    return EconomicsDomainPlugin()


def test_plugin_requests_only_the_contracts_previous_original_cpi_release(
    quiet_plugin, monkeypatch
):
    calls = []
    prior = CPIRelease(
        2025,
        7,
        0.2,
        datetime(2025, 8, 12, 12, 30, tzinfo=UTC),
        "https://www.bls.gov/news.release/archives/cpi_08122025.htm",
        "0" * 64,
    )

    def cpi(self, year, month):
        calls.append((year, month))
        return prior

    monkeypatch.setattr(OfficialReleaseProvider, "cpi", cpi)
    meta = EconomicsContractParser().parse("KXCPI-25AUG-T0.3")
    context = quiet_plugin.get_prediction_context(meta)
    assert calls == [(2025, 7)]
    assert context["cpi_prior_release"] is prior
    result = quiet_plugin.get_model().predict_full(meta.raw_id, meta, **context)
    assert result["confidence"] > 0


def test_plugin_selects_fed_prior_for_requested_event(quiet_plugin):
    from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchData, MeetingProbabilities

    probabilities = {"H0": 0.4, "H25": 0.1, "H26": 0.05, "C25": 0.3, "C26": 0.15}
    meeting = MeetingProbabilities(
        "26DEC",
        0.4,
        0.3,
        0.15,
        0.1,
        0.45,
        0,
        event_ticker="KXFEDDECISION-26DEC",
        category_probabilities=probabilities,
    )
    quiet_plugin._fedwatch_fetcher = SimpleNamespace(
        get_fedwatch=lambda: FedWatchData(meetings=[meeting])
    )
    dec = quiet_plugin.get_prediction_context(
        EconomicsContractParser().parse("KXFEDDECISION-26DEC-C26")
    )
    sep = quiet_plugin.get_prediction_context(
        EconomicsContractParser().parse("KXFEDDECISION-26SEP-C26")
    )
    assert dec["fedwatch_categories"]["probabilities"] == probabilities
    assert "fedwatch_categories" not in sep
