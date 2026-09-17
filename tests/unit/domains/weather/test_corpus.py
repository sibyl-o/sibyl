"""Synthetic source envelopes exercise real parsers/fitting; no skill evidence."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.domains.weather import corpus


def capture(url, payload, at):
    raw = json.dumps(payload).encode()
    return {
        "version": "weather_source_capture_v1",
        "url": url,
        "captured_at": at,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "body_base64": base64.b64encode(raw).decode(),
    }


def sources(day=1):
    d = datetime(2026, 6, day, tzinfo=UTC)
    run = d - timedelta(days=1)
    at = (run + timedelta(hours=5)).isoformat()
    url = (
        "https://single-runs-api.open-meteo.com/v1/forecast?latitude=41.78417"
        "&longitude=-87.75528&hourly=temperature_2m&temperature_unit=fahrenheit"
        f"&timezone=GMT&models=gfs_global&run={run:%Y-%m-%dT00:00}&forecast_days=3"
    )
    forecast = capture(
        url,
        {
            "latitude": 41.76375,
            "longitude": -87.77344,
            "utc_offset_seconds": 0,
            "timezone": "GMT",
            "hourly_units": {"time": "iso8601", "temperature_2m": "°F"},
            "hourly": {
                "time": [(run + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(72)],
                "temperature_2m": [70 + day % 3 + h % 8 for h in range(72)],
            },
        },
        at,
    )
    cid = f"KXHIGHCHI-26JUN{day:02d}-T78"
    market = {
        "ticker": cid,
        "event_ticker": cid.rsplit("-", 1)[0],
        "strike_type": "greater",
        "floor_strike": 78,
        "cap_strike": None,
        "status": "finalized",
        "result": "no",
        "expiration_value": "77.00",
        "rules_primary": f"If the highest temperature recorded at Chicago Midway, IL for June {day}, 2026, is greater than 78° according to the National Weather Service's Climatological Report (Daily), then the market resolves to Yes.",
    }
    venue = capture(
        f"https://api.elections.kalshi.com/trade-api/v2/markets/{cid}",
        {"market": market},
        (d + timedelta(days=2)).isoformat(),
    )
    uid = "b47f7129-e033-4e6d-81c9-9dd7d7ca0648"
    report = capture(
        f"https://api.weather.gov/products/{uid}",
        {
            "id": uid,
            "productCode": "CLI",
            "issuingOffice": "KLOT",
            "issuanceTime": (d + timedelta(days=1, hours=7)).isoformat(),
            "productText": f"CDUS43 KLOT {(d + timedelta(days=1)):%d}0700\nCLIMDW\n...THE CHICAGO-MIDWAY CLIMATE SUMMARY FOR JUNE {day} 2026...\nTEMPERATURE (F)\n YESTERDAY\n  MAXIMUM 77 2:56 PM\n  MINIMUM 60 6:00 AM\nPRECIPITATION (IN)\n",
        },
        (d + timedelta(days=2)).isoformat(),
    )
    return {"forecast": forecast, "report": report, "venue": venue}


def test_materialize_source_documents_and_standard_day():
    row = corpus.materialize_pair(sources())
    assert row["forecast_high_f"] == 78
    assert row["observed_high_f"] == 77
    assert row["target_date"] == "2026-06-01"
    assert row["day_start_utc"] == "2026-06-01T06:00:00+00:00"
    assert row["run_lead_hours"] == 30


@pytest.mark.parametrize(
    "mutation,match",
    [
        ("late_capture", "before"),
        ("wrong_station", "station"),
        ("intraday", "full-day"),
        ("wrong_scalar", "scalar"),
        ("missing_hour", "hour"),
        ("tampered", "hash"),
        ("wrong_product", "product"),
        ("wrong_run", "run"),
        ("wrong_location", "location"),
    ],
)
def test_refuses_unverifiable_pairs(mutation, match):
    pair = sources()
    if mutation == "late_capture":
        pair["forecast"]["captured_at"] = "2026-06-03T00:00:00+00:00"
    elif mutation == "tampered":
        pair["forecast"]["sha256"] = "0" * 64
    else:
        kind = "report" if mutation in {"wrong_station", "intraday"} else "forecast"
        if mutation in {"wrong_scalar", "wrong_product"}:
            kind = "venue"
        c = pair[kind]
        p = json.loads(base64.b64decode(c["body_base64"]))
        if mutation == "wrong_station":
            p["productText"] = p["productText"].replace("CLIMDW", "CLIORD")
        if mutation == "intraday":
            p["productText"] = p["productText"].replace("YESTERDAY", "TODAY AS OF 0500 PM")
        if mutation == "wrong_scalar":
            p["market"]["expiration_value"] = "76"
        if mutation == "wrong_product":
            p["market"]["rules_primary"] = p["market"]["rules_primary"].replace(
                "National Weather Service's Climatological Report (Daily)", "The Weather Company"
            )
        if mutation == "missing_hour":
            p["hourly"]["time"].pop(35)
            p["hourly"]["temperature_2m"].pop(35)
        if mutation == "wrong_run":
            c["url"] = c.get("url", "").replace("2026-05-31T00:00", "2026-06-02T00:00")
        if mutation == "wrong_location":
            c["url"] = c.get("url", "").replace("41.78417", "41.90000")
        pair[kind] = capture(c.get("url", ""), p, c["captured_at"])
    with pytest.raises(ValueError, match=match):
        corpus.materialize_pair(pair)


def test_corpus_duplicates_refused():
    with pytest.raises(ValueError, match="duplicate"):
        corpus.materialize_corpus(
            {"version": "weather_source_corpus_v1", "pairs": [sources(), sources()]}
        )


def test_real_bias_fit_reload_and_refuse_unbound_inputs(tmp_path):
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.contract_geometry import WeatherTarget
    from sibyl.domains.weather.model import WeatherPredictionModel

    source = {"version": "weather_source_corpus_v1", "pairs": [sources(i) for i in range(1, 11)]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(source))
    result = train_bias_from_corpus(path, tmp_path / "model", holdout_fraction=0.2)
    assert result["n_train"] == 7 and result["n_holdout"] == 2
    manifest = json.loads((tmp_path / "model/weather_target_basis.json").read_text())
    assert manifest["version"] == "weather_artifact_basis_v2"
    model = WeatherPredictionModel(model_dir=str(tmp_path / "model"))
    market = json.loads(base64.b64decode(sources()["venue"]["body_base64"]))["market"]
    target = WeatherTarget.from_market(market)
    assert model.supports_weather_target(target)
    (tmp_path / "model/corpus.json").write_text("{}")
    assert not WeatherPredictionModel(model_dir=str(tmp_path / "model")).supports_weather_target(
        target
    )


def test_model_reconstructs_source_and_refuses_fallback(tmp_path):
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.contract_geometry import clear_targets, register_market
    from sibyl.domains.weather.model import WeatherPredictionModel
    from sibyl.domains.weather.parser import WeatherContractParser

    source = {"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(source))
    train_bias_from_corpus(path, tmp_path / "model")
    model = WeatherPredictionModel(model_dir=str(tmp_path / "model"))
    pair = sources(11)
    market = json.loads(base64.b64decode(pair["venue"]["body_base64"]))["market"]
    clear_targets()
    register_market(market)
    cid = market["ticker"]
    meta = WeatherContractParser().parse(cid)
    result = model.predict_full(cid, meta, forecast_high_f=999)
    assert result["confidence"] == 0
    ctx = {"weather_forecast_capture": pair["forecast"], "forecast_high_f": 999}
    # Actual decision time is bounded explicitly for offline replay; caller may
    # not pass an asserted context timestamp to the production model.
    result = model.predict_full(cid, meta, **ctx)
    assert result["confidence"] == 0  # historical target: actual now is after report day


@pytest.mark.asyncio
async def test_capture_checks_source_and_roundtrips_bytes(tmp_path):
    import httpx

    from sibyl.domains.weather.source_capture import fetch_capture, save_capture

    pair = sources()
    source = pair["forecast"]
    raw = base64.b64decode(source["body_base64"])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=raw))
    ) as client:
        captured = await fetch_capture(source["url"], client=client)
        assert base64.b64decode(captured["body_base64"]) == raw
        path = save_capture(captured, tmp_path)
        assert corpus.source_document(json.loads(path.read_text()))["timezone"] == "GMT"
        assert save_capture(captured, tmp_path) == path
        with pytest.raises(ValueError, match="source URL"):
            await fetch_capture("http://127.0.0.1/secrets", client=client)


@pytest.mark.asyncio
async def test_verified_forecast_service_producer_to_model(tmp_path, monkeypatch):
    import httpx

    from sibyl.domains.weather import model as model_module
    from sibyl.domains.weather import source_capture
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.contract_geometry import clear_targets, register_market
    from sibyl.domains.weather.data.forecast_service import WeatherForecastService
    from sibyl.domains.weather.parser import WeatherContractParser
    from sibyl.domains.weather.plugin import WeatherDomainPlugin
    from sibyl.domains.weather.verified_forecast_service import VerifiedForecastService

    source = {"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(source))
    train_bias_from_corpus(path, tmp_path / "model")
    pair = sources(11)
    now = datetime(2026, 6, 10, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(source_capture, "datetime", Clock)
    monkeypatch.setattr(model_module, "datetime", Clock)
    from sibyl.domains.weather import verified_forecast_service

    monkeypatch.setattr(verified_forecast_service, "datetime", Clock)
    market = json.loads(base64.b64decode(pair["venue"]["body_base64"]))["market"]
    clear_targets()
    target = register_market(market)
    raw = base64.b64decode(pair["forecast"]["body_base64"])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=raw))
    ) as client:
        service = WeatherForecastService(cache_dir=tmp_path / "cache")
        plugin = WeatherDomainPlugin(model_dir=str(tmp_path / "model"), forecast_service=service)
        model = plugin.get_model()
        verified = service._verified_sources
        assert isinstance(verified, VerifiedForecastService)
        await verified.refresh(["2026-06-11"], now=now, client=client)
        metadata = WeatherContractParser().parse(target.contract_id)
        context = plugin.get_prediction_context(metadata)
        assert "weather_forecast_capture" in context
        result = model.predict_full(target.contract_id, metadata, **context)
        assert result["confidence"] > 0
        assert result["raw_forecast"] == 79
        assert result["features"]["forecast_high_f"] == 79
        assert result["features"]["sigma_f"] == result["sigma"]
        assert result["domain"] == "weather"
        assert list((tmp_path / "cache" / "verified_sources").glob("*.json"))
        # Malicious scalar/ensemble addition does not enter admitted computation.
        context["forecast_high_f"] = 1000
        assert (
            model.predict_full(target.contract_id, metadata, **context)["probability"]
            == result["probability"]
        )


def test_real_captured_sources_are_parsed_but_not_a_training_corpus():
    from dataclasses import replace

    from sibyl.domains.weather.contract_geometry import WeatherTarget

    directory = Path(__file__).parents[3] / "fixtures/weather/corpus_sources"
    documents = [json.loads(p.read_text()) for p in directory.glob("*.json")]
    report = next(c for c in documents if "api.weather.gov" in c.get("url", ""))
    forecast = next(c for c in documents if "open-meteo.com" in c.get("url", ""))
    venue = next(c for c in documents if "kalshi.com" in c.get("url", ""))
    synthetic_market = json.loads(base64.b64decode(sources()["venue"]["body_base64"]))["market"]
    target = replace(WeatherTarget.from_market(synthetic_market), target_date="2026-09-15")
    assert corpus.report_value(report, target) == 85
    with pytest.raises(ValueError, match="before"):
        corpus.materialize_forecast(
            forecast, target, decision_at=corpus.day_start(target) - timedelta(seconds=1)
        )
    with pytest.raises(ValueError, match="product"):
        corpus.materialize_pair({"forecast": forecast, "report": report, "venue": venue})


def test_fitted_parameter_tamper_cannot_be_relabelled(tmp_path):
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.model import WeatherPredictionModel

    source = {"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(source))
    output = tmp_path / "model"
    train_bias_from_corpus(path, output)
    p = output / "bias_corrections.json"
    params = json.loads(p.read_text())
    params["CHI"]["summer"]["bias_mean"] = 999
    p.write_text(json.dumps(params))
    m = output / "weather_target_basis.json"
    manifest = json.loads(m.read_text())
    manifest["artifact_sha256"]["bias_corrections.json"] = hashlib.sha256(
        p.read_bytes()
    ).hexdigest()
    m.write_text(json.dumps(manifest))
    assert WeatherPredictionModel(model_dir=str(output)).verified_source_bases() == []


def test_holdout_labels_do_not_fit_bias():
    source = {"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]}
    from sibyl.domains.weather.corpus_training import fit_corpus

    before, bases, receipt = fit_corpus(source, 0.2)
    pair = source["pairs"][-1]
    report = pair["report"]
    payload = corpus.source_document(report)
    payload["productText"] = payload["productText"].replace("MAXIMUM 77", "MAXIMUM 75")
    pair["report"] = capture(report["url"], payload, report["captured_at"])
    venue = pair["venue"]
    payload = corpus.source_document(venue)
    payload["market"]["expiration_value"] = "75"
    pair["venue"] = capture(venue["url"], payload, venue["captured_at"])
    after, after_bases, after_receipt = fit_corpus(source, 0.2)
    assert after == before and after_bases == bases
    assert after_receipt["heldout_rmse_f"] != receipt["heldout_rmse_f"]


def test_fit_purges_labels_unavailable_at_first_holdout_decision():
    from sibyl.domains.weather.corpus_training import fit_corpus

    source = {"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]}
    _, _, receipt = fit_corpus(source, 0.2)
    assert receipt["n_train"] == 7
    assert receipt["purged_label_dates"] == ["2026-06-08"]
    assert receipt["date_partitions"]["train"][-1] == "2026-06-07"


def test_cli_build_reports_real_missing_inputs_without_partial_output(
    tmp_path, monkeypatch, capsys
):
    import runpy
    import sys

    root = Path(__file__).parents[4]
    output = tmp_path / "refused.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "weather_corpus.py",
            "build",
            "--plan",
            str(root / "tests/fixtures/weather/corpus_sources/capture_plan.json"),
            "--output",
            str(output),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(root / "scripts/weather_corpus.py"), run_name="__main__")
    assert exc.value.code == 1
    assert not output.exists()
    diagnostic = json.loads(capsys.readouterr().out)
    assert diagnostic["accepted_pairs"] == 0
    assert "product" in diagnostic["errors"][0]["reason"]


def test_verified_bundle_cannot_downgrade_to_legacy_manifest(tmp_path):
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.model import WeatherPredictionModel

    source = {"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(source))
    output = tmp_path / "model"
    train_bias_from_corpus(path, output)
    p = output / "weather_target_basis.json"
    manifest = json.loads(p.read_text())
    manifest["version"] = "weather_artifact_basis_v1"
    p.write_text(json.dumps(manifest))
    assert WeatherPredictionModel(model_dir=str(output)).verified_source_bases() == []


def test_loaded_bias_is_bound_to_validated_source_replay(tmp_path, monkeypatch):
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.contract_geometry import WeatherTarget
    from sibyl.domains.weather.data.bias_correction import BiasCorrector
    from sibyl.domains.weather.model import WeatherPredictionModel

    path = tmp_path / "corpus.json"
    path.write_text(
        json.dumps({"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]})
    )
    output = tmp_path / "model"
    train_bias_from_corpus(path, output)
    bias_path = output / "bias_corrections.json"
    verified = bias_path.read_bytes()
    bad = json.loads(verified)
    bad["CHI"]["summer"]["bias_mean"] = 99
    bias_path.write_text(json.dumps(bad))
    original = BiasCorrector.load

    def swap(self, path):
        original(self, path)
        bias_path.write_bytes(verified)

    monkeypatch.setattr(BiasCorrector, "load", swap)
    model = WeatherPredictionModel(model_dir=str(output))
    market = corpus.source_document(sources()["venue"])["market"]
    target = WeatherTarget.from_market(market)
    assert model.supports_weather_target(target)
    assert (
        model._bias._biases["CHI"]["summer"].bias_mean
        == json.loads(verified)["CHI"]["summer"]["bias_mean"]
    )
    model._bias.train("CHI", [100, 101], [70, 71], "summer")
    assert not model.supports_weather_target(target)
    assert model.weather_target_memo_basis(target) == ""


def test_capture_failed_sync_never_publishes_partial_final(tmp_path, monkeypatch):
    import os

    from sibyl.domains.weather.source_capture import save_capture

    def fail(fd):
        raise OSError("forced disk sync failure")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="sync"):
        save_capture(sources()["forecast"], tmp_path)
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.asyncio
async def test_capture_service_recovers_retained_vintage_on_restart(tmp_path):
    import httpx

    from sibyl.domains.weather.corpus_training import fit_corpus
    from sibyl.domains.weather.source_capture import save_capture
    from sibyl.domains.weather.verified_forecast_service import VerifiedForecastService

    source = {"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]}
    _, bases, _ = fit_corpus(source, 0.2)
    original = sources(11)["forecast"]
    save_capture(original, tmp_path)
    restarted = VerifiedForecastService(bases, tmp_path)

    def no_network(req):
        raise AssertionError("durable original vintage should be recovered")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as client:
        await restarted.refresh(
            ["2026-06-11"], now=datetime(2026, 6, 10, 6, tzinfo=UTC), client=client
        )
    assert restarted.get("CHI", "2026-06-11") == original


@pytest.mark.asyncio
@pytest.mark.parametrize("ordinary_cache_warm", [False, True])
async def test_cold_wrapper_configures_and_fetches_verified_source(
    tmp_path, monkeypatch, ordinary_cache_warm
):
    """Actual wrapper/feeder/plugin path must work without preloading the model."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx

    from sibyl.domains.weather import model as model_module
    from sibyl.domains.weather import source_capture, verified_forecast_service
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.contract_geometry import clear_targets, register_market
    from sibyl.domains.weather.data import forecast_service
    from sibyl.domains.weather.forecast_feeder import WeatherForecastFeeder
    from sibyl.domains.weather.plugin import WeatherDomainPlugin
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper

    path = tmp_path / "corpus.json"
    path.write_text(
        json.dumps({"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]})
    )
    train_bias_from_corpus(path, tmp_path / "model")
    pair = sources(11)
    now = datetime(2026, 6, 10, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    for module in (source_capture, model_module, verified_forecast_service, forecast_service):
        monkeypatch.setattr(module, "datetime", Clock)
    clear_targets()
    target = register_market(json.loads(base64.b64decode(pair["venue"]["body_base64"]))["market"])
    raw = base64.b64decode(pair["forecast"]["body_base64"])
    requests = []

    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(200, content=raw)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        source_capture.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs),
    )
    service = forecast_service.WeatherForecastService(
        cache_dir=tmp_path / "cache", horizon_days=2, ensemble=False
    )
    forecast = SimpleNamespace(forecast_high_f=79)
    for field in ("_fetcher", "_ecmwf_fetcher", "_hrrr_fetcher"):
        setattr(service, field, SimpleNamespace(fetch_forecast=AsyncMock(return_value=forecast)))
    if ordinary_cache_warm:
        service._forecasts["CHI_2026-06-11"] = forecast
    plugin = WeatherDomainPlugin(model_dir=str(tmp_path / "model"), forecast_service=service)
    assert plugin._model is None
    assert service._verified_sources is None
    results = []

    class Child:
        async def on_cycle_start(self, positions=None):
            pass

        async def on_market_data(self, contract_id, *args):
            model = plugin.get_model()
            metadata = plugin.get_parser().parse(contract_id)
            results.append(
                model.predict_full(contract_id, metadata, **plugin.get_prediction_context(metadata))
            )
            return []

    registry = SimpleNamespace(get_plugin_by_name=lambda name: plugin)
    wrapper = WeatherStrategyWrapper(Child(), WeatherForecastFeeder(service), registry)
    await wrapper.on_cycle_start()
    await wrapper.on_market_data(target.contract_id, object())
    assert len(requests) == 2
    assert results[0]["confidence"] > 0
    assert results[0]["features"]["forecast_high_f"] == 79
    assert list((tmp_path / "cache" / "verified_sources").glob("*.json"))
