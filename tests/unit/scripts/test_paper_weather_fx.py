"""The ForecastEx paper runner must still price temperature contracts.

PR #2289 made `predict_full` emit a CELL of the Kalshi event partition, and refuse
(`cell_unplaceable`) any contract whose event ladder is not registered. This runner is
not a Kalshi consumer: `ForecastExWeatherScanner` synthesizes a PURE-T ladder
(`T70, T75, ... T100`, 5F apart) and prices each leg as a threshold against a hardcoded
50c. A pure-T ladder is not a partition, so the runner never registers one — and after
the change every temperature contract came back refused. The runner reads the refusal's
0.5 placeholder, computes edge = |50 - 50| = 0, and drops it: the unit went silently
dark, 0 signals and no error.

Driven through `evaluate()` itself, with only the network forecast service faked.
"""

from __future__ import annotations

import importlib.util
import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "paper_weather_fx.py"
FORECAST_HIGH_F = 78.0
FORECAST_LOW_F = 60.0
# The instant the runner's ladder is minted at. The scanner builds it from the clock with no
# forecast (`contract_generator.generate_paper_contracts`), so the ladder is SEASONAL: the
# summer one (highs T70..T100, lows T50..T75) for months 4-9, the winter one (highs
# T20..T50, lows T10..T35) otherwise. The tests below pin summer legs around a 78/60F
# forecast. Read off the live clock they passed through September and failed from
# 2026-10-01T00:00Z, so the ladder is pinned here instead.
AS_OF = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("paper_weather_fx", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeForecastService:
    """Stands in for Open-Meteo: the same forecast for every city and date."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def refresh(self, cities: list[str] | None = None) -> int:
        return 1

    def get_forecast(self, city: str, target_date: str) -> SimpleNamespace:
        return SimpleNamespace(
            forecast_high_f=FORECAST_HIGH_F,
            forecast_low_f=FORECAST_LOW_F,
            snowfall_sum_in=None,
            precip_sum_in=None,
            precip_probability_max=None,
            wind_speed_max_mph=None,
            wind_gusts_max_mph=None,
        )

    def get_ensemble(self, city: str, target_date: str) -> None:
        return None


@pytest.fixture
def trader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from sibyl.domains.weather import ladder_cache
    from sibyl.domains.weather.data import forecast_service

    ladder_cache.clear()  # the runner never registers one — prove it does not need one
    module = _load_script()
    monkeypatch.setattr(module.signal, "signal", lambda *_a, **_k: None)
    monkeypatch.setattr(forecast_service, "WeatherForecastService", _FakeForecastService)
    trader = module.ForecastExPaperTrader(
        model_dir=str(tmp_path / "no_model"),  # CDF path only: deterministic
        horizon_days=1,
        cities=["NYC"],
        checkpoint_path=str(tmp_path / "state.json"),
    )
    # The runner asks the scanner with no `as_of` (the live clock); mint at AS_OF instead.
    mint = trader._scanner.generate_candidates
    monkeypatch.setattr(
        trader._scanner,
        "generate_candidates",
        lambda **kwargs: mint(**{"as_of": AS_OF, **kwargs}),
    )
    return trader


def _ladders(candidates: list[Any]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for c in candidates:
        if c.contract_type in ("daily_high", "daily_low"):
            out.setdefault(c.contract_type, []).append(float(c.threshold))
    return {k: sorted(v) for k, v in out.items()}


def test_the_fixture_mints_the_summer_ladder_whatever_the_date(trader: Any) -> None:
    """The precondition every direction assertion below rests on, stated so a moved ladder
    fails here by name rather than as a KeyError."""
    ladders = _ladders(trader._scanner.generate_candidates(horizon_days=1))
    assert ladders == {
        "daily_high": [70.0, 75.0, 80.0, 85.0, 90.0, 95.0, 100.0],
        "daily_low": [50.0, 55.0, 60.0, 65.0, 70.0, 75.0],
    }


def test_control_an_october_instant_mints_the_winter_ladder() -> None:
    """CONTROL: why the pin exists. The same scanner at an October instant mints the winter
    ladder, which holds none of the legs the direction tests read."""
    from sibyl.domains.weather.forecastex_scanner import ForecastExWeatherScanner

    october = ForecastExWeatherScanner(cities=["NYC"]).generate_candidates(
        horizon_days=1, as_of=datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    )
    assert _ladders(october) == {
        "daily_high": [20.0, 25.0, 30.0, 35.0, 40.0, 45.0, 50.0],
        "daily_low": [10.0, 15.0, 20.0, 25.0, 30.0, 35.0],
    }


def _temperature_signals(trader: Any) -> dict[tuple[str, float], dict]:
    return {
        (s["contract_type"], float(s["threshold"])): s
        for s in trader._state["signals"]
        if s["contract_type"] in ("daily_high", "daily_low")
    }


def test_the_runner_still_prices_temperature_contracts(trader: Any) -> None:
    """The regression itself: the unit emitted zero temperature signals."""
    trader.evaluate()
    signals = _temperature_signals(trader)
    assert signals, "no temperature signal at all — the runner is dark again"


def test_a_threshold_leg_reads_the_metric_canonical_direction(trader: Any) -> None:
    """The direction the model gave a T leg before the partition change, on both metrics.

    daily_high: P(high > t). A 78F forecast puts T70 near 1 and T95 near 0.
    daily_low:  P(low < t).  A 60F forecast puts T50 near 0 and T70 near 1.
    """
    trader.evaluate()
    s = _temperature_signals(trader)
    assert s[("daily_high", 70.0)]["side"] == "yes", s[("daily_high", 70.0)]
    assert s[("daily_high", 95.0)]["side"] == "no", s[("daily_high", 95.0)]
    assert s[("daily_low", 50.0)]["side"] == "no", s[("daily_low", 50.0)]
    assert s[("daily_low", 70.0)]["side"] == "yes", s[("daily_low", 70.0)]
    highs = [s[("daily_high", t)]["model_prob"] for t in (70.0, 95.0)]
    lows = [s[("daily_low", t)]["model_prob"] for t in (50.0, 70.0)]
    assert highs[0] > highs[1], f"daily_high must fall with the strike: {highs}"
    assert lows[0] < lows[1], f"daily_low must rise with the strike: {lows}"


def test_a_refusal_is_never_a_signal(trader: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner used to rely on its hardcoded 50c market to neutralize a refusal.

    `_no_prediction` carries 0.5, and |0.5 - 50c| = 0 edge — protection by coincidence.
    A refusal whose placeholder is anything else, or a real market price, would trade.
    """
    refusal = {
        "probability": 0.95,
        "confidence": 0.9,
        "should_trade": False,
        "skip_reason": "cell_unplaceable",
    }
    monkeypatch.setattr(trader._model, "predict_full", lambda *_a, **_k: dict(refusal))
    out = trader.evaluate()
    assert trader._state["signals"] == [], "a refused prediction became a signal"
    assert out["refused"] > 0, "refusals must be counted, not silently dropped"


def test_a_cycle_that_refuses_everything_says_so(
    trader: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Going dark must be visible in the journal, not only in an empty signal list."""
    monkeypatch.setattr(
        trader._model,
        "predict_full",
        lambda *_a, **_k: {"probability": 0.5, "confidence": 0.0, "skip_reason": "x"},
    )
    with caplog.at_level(logging.WARNING, logger="paper_weather_fx"):
        trader.evaluate()
    assert any("refused" in r.getMessage() for r in caplog.records), caplog.text


def test_the_scanner_declares_threshold_geometry() -> None:
    """The geometry is a property of the contract, stamped where the contract is minted —
    not a keyword each caller has to remember (panel, round 4)."""
    from sibyl.domains.weather.forecastex_scanner import ForecastExWeatherScanner

    candidates = ForecastExWeatherScanner(cities=["NYC"]).generate_candidates(horizon_days=1)
    temps = [c for c in candidates if c.contract_type in ("daily_high", "daily_low")]
    assert temps, "the scanner produced no temperature candidates — the test drives nothing"
    assert {c.parsed.extra.get("contract_geometry") for c in temps} == {"threshold"}


def test_a_temperature_only_outage_says_so(
    trader: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The incident's actual shape: every TEMPERATURE contract refused while precipitation
    kept pricing. An every-prediction trigger logged that at INFO — the unit went dark again
    without a warning, exactly as before (all 7 panel legs, round 4)."""
    real = trader._model.predict_full

    def temperature_refuses(contract_id: str, metadata: Any, **kw: Any) -> dict:
        if metadata.contract_type in ("daily_high", "daily_low"):
            return {"probability": 0.5, "confidence": 0.0, "skip_reason": "cell_unplaceable"}
        return real(contract_id, metadata, **kw)

    monkeypatch.setattr(trader._model, "predict_full", temperature_refuses)
    with caplog.at_level(logging.WARNING, logger="paper_weather_fx"):
        trader.evaluate()
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("temperature" in m for m in warnings), warnings


def test_a_cycle_where_every_prediction_raises_says_so(
    trader: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Exceptions were logged at DEBUG and counted nowhere: an all-raise cycle reported
    `refused: 0` and read as healthy."""

    def boom(*_a: Any, **_k: Any) -> dict:
        raise RuntimeError("model file vanished")

    monkeypatch.setattr(trader._model, "predict_full", boom)
    with caplog.at_level(logging.WARNING, logger="paper_weather_fx"):
        out = trader.evaluate()
    assert out["errored"] > 0, out
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("raised" in m for m in warnings), warnings
