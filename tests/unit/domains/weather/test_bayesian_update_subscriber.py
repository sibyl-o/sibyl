"""Tests for the weather Bayesian online-update subscriber.

Exercises the full path — predict-time forecast cache (predicted) + NWS realized
observation (observed) → conjugate (city, season) bias update — with a stubbed
fetcher and mock model so nothing touches the network.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np

from sibyl.domains.weather.bayesian_expert import WeatherBayesianExpert
from sibyl.domains.weather.bayesian_update_subscriber import (
    WeatherBayesianUpdateSubscriber,
)
from sibyl.domains.weather.data.nws_fetcher import ObservationData
from sibyl.learning.settlement_bus import SettlementEvent


def _expert() -> WeatherBayesianExpert:
    rng = np.random.default_rng(0)
    return WeatherBayesianExpert(
        model_type="brms_hierarchical_bias",
        domain="weather",
        n_draws=20,
        feature_names=["forecast_temp"],
        intercept_draws=rng.normal(0, 0.1, size=20),
        coef_draws=rng.normal(0, 0.1, size=(20, 1)),
        random_effects={},
    )


class _Parser:
    def __init__(
        self, contract_type: str = "daily_high", city: str = "CHI", target_date: str = "2026-01-15"
    ) -> None:
        self._meta = SimpleNamespace(
            contract_type=contract_type, extra={"city": city, "target_date": target_date}
        )

    def parse(self, contract_id: str):  # noqa: ANN001
        return self._meta


class _Plugin:
    def __init__(self, parser: _Parser) -> None:
        self._parser = parser

    def get_parser(self):
        return self._parser


class _Model:
    def __init__(self, cached: dict | None) -> None:
        self._cached = cached

    def get_cached_features(self, contract_id: str):  # noqa: ANN001
        return self._cached


class _Fetcher:
    def __init__(self, obs: ObservationData | None = None, raises: bool = False) -> None:
        self._obs = obs
        self._raises = raises
        self.calls = 0

    async def fetch_observation(self, city: str, target_date: str) -> ObservationData:
        self.calls += 1
        if self._raises:
            raise RuntimeError("network down")
        return self._obs


def _event(domain: str = "weather", cid: str = "KXHIGH-26JAN15-CHI-T40") -> SettlementEvent:
    return SettlementEvent(
        contract_id=cid,
        predicted_prob=0.6,
        outcome=True,
        realized_pnl_cents=0,
        side="buy",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


def _obs(high: float | None = 72.0, low: float | None = 50.0) -> ObservationData:
    return ObservationData(
        city="CHI",
        target_date="2026-01-15",
        observed_high_f=high,
        observed_low_f=low,
        precipitation_in=None,
        snowfall_in=None,
    )


def _sub(expert, *, cached, fetcher, save_dir=None, save_every=0, contract_type="daily_high"):
    return WeatherBayesianUpdateSubscriber(
        plugin=_Plugin(_Parser(contract_type=contract_type)),
        model=_Model(cached),
        expert=expert,
        fetcher=fetcher,
        save_dir=save_dir,
        save_every=save_every,
    )


class TestUpdateFires:
    def test_settlement_updates_bias(self):
        expert = _expert()
        sub = _sub(
            expert,
            cached={"forecast_temp": 68.0, "season": "winter"},
            fetcher=_Fetcher(_obs(high=72.0)),
        )
        sub.on_settlement(_event())
        # The (CHI, winter) bias posterior must have moved off its prior.
        expert.city = "CHI"
        expert.season = "winter"
        assert expert.bias_precision > 0.0
        assert expert._observation_count == 1

    def test_residual_sign(self):
        # observed 72 vs forecast 68 -> positive residual (forecast too low).
        expert = _expert()
        sub = _sub(
            expert,
            cached={"forecast_temp": 68.0, "season": "winter"},
            fetcher=_Fetcher(_obs(high=72.0)),
        )
        sub.on_settlement(_event())
        expert.city = "CHI"
        expert.season = "winter"
        assert expert.bias_mean > 0.0

    def test_daily_low_uses_low_observation(self):
        expert = _expert()
        sub = _sub(
            expert,
            cached={"forecast_temp": 55.0, "season": "winter"},
            fetcher=_Fetcher(_obs(low=50.0)),
            contract_type="daily_low",
        )
        sub.on_settlement(_event())
        assert expert._observation_count == 1


class TestNoOps:
    def test_ignores_non_weather_domain(self):
        expert = _expert()
        sub = _sub(expert, cached={"forecast_temp": 68.0}, fetcher=_Fetcher(_obs()))
        sub.on_settlement(_event(domain="nfl"))
        assert expert._observation_count == 0

    def test_non_temp_contract_type_noop(self):
        expert = _expert()
        f = _Fetcher(_obs())
        sub = _sub(expert, cached={"forecast_temp": 68.0}, fetcher=f, contract_type="precipitation")
        sub.on_settlement(_event())
        assert expert._observation_count == 0
        assert f.calls == 0  # never even fetches for a non-temp contract

    def test_cache_miss_noop(self):
        expert = _expert()
        f = _Fetcher(_obs())
        sub = _sub(expert, cached=None, fetcher=f)
        sub.on_settlement(_event())
        assert expert._observation_count == 0

    def test_observed_none_noop(self):
        expert = _expert()
        sub = _sub(expert, cached={"forecast_temp": 68.0}, fetcher=_Fetcher(_obs(high=None)))
        sub.on_settlement(_event())
        assert expert._observation_count == 0

    def test_fetch_error_is_failsoft(self):
        expert = _expert()
        sub = _sub(expert, cached={"forecast_temp": 68.0}, fetcher=_Fetcher(raises=True))
        # Must not raise.
        sub.on_settlement(_event())
        assert expert._observation_count == 0

    def test_unfitted_expert_noop(self):
        sub = _sub(
            WeatherBayesianExpert(), cached={"forecast_temp": 68.0}, fetcher=_Fetcher(_obs())
        )
        sub.on_settlement(_event())  # no crash


class TestPersistence:
    def test_persists_after_save_every(self, tmp_path):
        expert = _expert()
        sub = _sub(
            expert,
            cached={"forecast_temp": 68.0, "season": "winter"},
            fetcher=_Fetcher(_obs(high=72.0)),
            save_dir=tmp_path,
            save_every=2,
        )
        sub.on_settlement(_event())
        assert not (tmp_path / "posterior.json").exists()
        sub.on_settlement(_event())
        assert (tmp_path / "posterior.json").exists()
