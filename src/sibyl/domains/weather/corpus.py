"""Offline source-backed NWS high-temperature corpus; no inferred provenance.

Captures are local audit evidence, not signed attestations. Hashes detect byte
changes; reviewers must retain the trusted capture chain. CLI full-day reports
are preliminary: only a matching finalized venue scalar selects a training label.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

from sibyl.civil import Basis, civil_day
from sibyl.domains.weather.contract_geometry import PRODUCT, WeatherTarget
from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS, forecast_location_basis


class ForecastIdentity(Protocol):
    @property
    def station(self) -> str: ...
    @property
    def city(self) -> str: ...
    @property
    def target_date(self) -> str: ...
    @property
    def product(self) -> str: ...
    @property
    def metric(self) -> str: ...


VERSION = "weather_source_corpus_v1"
PREDICTOR = "gfs_global_hourly_standard_day_v1"
# Deliberately narrow, from the captured CLIMDW product and official station.
STATIONS = {"KMDW": ("CHI", "CLIMDW", "KLOT", "CHICAGO-MIDWAY", -6)}


def instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("source time must include timezone")
    return parsed.astimezone(UTC)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def source_document(capture: dict) -> dict:
    if capture.get("version") != "weather_source_capture_v1":
        raise ValueError("unsupported capture version")
    instant(capture["captured_at"])
    raw = base64.b64decode(capture["body_base64"], validate=True)
    if len(raw) > 2_000_000 or hashlib.sha256(raw).hexdigest() != capture["sha256"]:
        raise ValueError("source hash mismatch or oversized source")
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError("source document must be an object")
    return doc


def day_start(target: ForecastIdentity) -> datetime:
    if target.station not in STATIONS or target.product != PRODUCT or target.metric != "daily_high":
        raise ValueError("unsupported station/product/metric")
    d = date.fromisoformat(target.target_date)
    offset = STATIONS[target.station][4]
    # A named report day is not a civil DST day. Midnight STANDARD time always
    # has this fixed UTC offset; the hourly interval is [start, start+24h).
    return datetime(d.year, d.month, d.day, tzinfo=UTC) - timedelta(hours=offset)


def forecast_url(city: str, run: datetime) -> str:
    lat, lon = CITY_COORDS[city]
    return (
        "https://single-runs-api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}&hourly=temperature_2m&"
        "temperature_unit=fahrenheit&timezone=GMT&models=gfs_global&"
        f"run={run.astimezone(UTC):%Y-%m-%dT%H:%M}&forecast_days=3"
    )


def materialize_forecast(capture: dict, target: ForecastIdentity, *, decision_at: datetime) -> dict:
    """Derive predictors from bytes alone, with no labels or external features."""
    start = day_start(target)
    doc = source_document(capture)
    url = urlsplit(capture["url"])
    if (
        url.scheme != "https"
        or url.netloc != "single-runs-api.open-meteo.com"
        or url.path != "/v1/forecast"
    ):
        raise ValueError("unverified original-run source")
    query = parse_qs(url.query, strict_parsing=True)
    if any(len(v) != 1 for v in query.values()):
        raise ValueError("ambiguous run request")
    q = {k: v[0] for k, v in query.items()}
    expected = {
        "hourly": "temperature_2m",
        "temperature_unit": "fahrenheit",
        "timezone": "GMT",
        "models": "gfs_global",
        "forecast_days": "3",
    }
    if set(q) != {*expected, "latitude", "longitude", "run"} or any(
        q[k] != v for k, v in expected.items()
    ):
        raise ValueError("unsupported original-run request")
    lat, lon = CITY_COORDS[target.city]
    if float(q["latitude"]) != lat or float(q["longitude"]) != lon:
        raise ValueError("forecast location does not match station request")
    # Returned cell is deliberately recorded, not relabeled as the station.
    grid_lat, grid_lon = float(doc["latitude"]), float(doc["longitude"])
    if (
        not all(math.isfinite(v) for v in (grid_lat, grid_lon))
        or abs(grid_lat - lat) > 0.25
        or abs(grid_lon - lon) > 0.25
    ):
        raise ValueError("forecast location grid outside requested station neighborhood")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T(?:00|06|12|18):00", q["run"]):
        raise ValueError("unsupported GFS run time")
    run = instant(q["run"] + "+00:00")
    captured = instant(capture["captured_at"])
    if not run <= captured <= decision_at < start:
        raise ValueError("run and capture must precede decision before report day")
    if (
        doc.get("utc_offset_seconds") != 0
        or doc.get("timezone") != "GMT"
        or doc.get("hourly_units") != {"time": "iso8601", "temperature_2m": "°F"}
    ):
        raise ValueError("forecast hour units/timezone mismatch")
    hourly = doc["hourly"]
    times, values = hourly["time"], hourly["temperature_2m"]
    if len(times) != len(values) or len(set(times)) != len(times):
        raise ValueError("forecast hour duplicates or length mismatch")
    parsed = [instant(t + "+00:00") for t in times]
    if not parsed or min(parsed) != run or parsed != sorted(parsed):
        raise ValueError("forecast hours do not begin at requested run")
    selected = []
    expected_hours = {start + timedelta(hours=h) for h in range(24)}
    found = set()
    for t, v in zip(parsed, values):
        if t in expected_hours:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError("missing/nonfinite forecast hour")
            selected.append(float(v))
            found.add(t)
    if found != expected_hours:
        raise ValueError("incomplete report-day forecast hours")
    return {
        "forecast_high_f": max(selected),
        "forecast_low_f": min(selected),
        "forecast_date": civil_day(run, Basis.INTERNAL_UTC).isoformat(),
        "run_at": run.isoformat(),
        "captured_at": captured.isoformat(),
        "day_start_utc": start.isoformat(),
        "run_lead_hours": (start - run).total_seconds() / 3600,
        "forecast_location_basis": forecast_location_basis(target.city),
        "predictor_basis": PREDICTOR,
        "grid_latitude": grid_lat,
        "grid_longitude": grid_lon,
    }


def report_value(capture: dict, target: WeatherTarget) -> int:
    doc = source_document(capture)
    url = urlsplit(capture["url"])
    if (
        url.scheme != "https"
        or url.netloc != "api.weather.gov"
        or url.path != f"/products/{doc.get('id')}"
        or url.query
    ):
        raise ValueError("unsupported report source")
    _, pil, office, name, _ = STATIONS[target.station]
    text = doc.get("productText", "")
    if (
        doc.get("productCode") != "CLI"
        or doc.get("issuingOffice") != office
        or not re.search(rf"^{pil}\s*$", text, re.M)
    ):
        raise ValueError("report station/product mismatch")
    issuance = instant(doc["issuanceTime"])
    expected_header = f"{office} {issuance:%d%H%M}"
    if expected_header not in text:
        raise ValueError("report issuance/header mismatch")
    end = day_start(target) + timedelta(days=1)
    if not end <= issuance <= instant(capture["captured_at"]):
        raise ValueError("report must be issued after full-day completion")
    # A correction may match scalar by accident. Until revision-chain support
    # exists, reject COR/CCA etc instead of silently selecting latest text.
    if re.search(r"\b(CORRECTED|CORRECTION|COR|CC[A-Z])\b", text):
        raise ValueError("report revision unsupported")
    m = re.search(
        rf"\.\.\.THE {name} CLIMATE SUMMARY FOR ([A-Z]+) (\d{{1,2}}) (\d{{4}})\.\.\.", text
    )
    if not m:
        raise ValueError("report station/date heading unsupported")
    named = datetime.strptime(" ".join(m.groups()), "%B %d %Y")
    if date(named.year, named.month, named.day).isoformat() != target.target_date:
        raise ValueError("report target date mismatch")
    section = re.search(r"TEMPERATURE \(F\)\s*\n\s*YESTERDAY\s*\n(.*?)PRECIPITATION", text, re.S)
    if not section or "AS OF" in text:
        raise ValueError("report is not a supported full-day summary")
    values = re.findall(r"^\s*MAXIMUM\s+(-?\d+)(?:\s|R)", section.group(1), re.M)
    if len(values) != 1:
        raise ValueError("missing/ambiguous report scalar")
    return int(values[0])


def materialize_pair(pair: dict) -> dict:
    venue = source_document(pair["venue"])
    market = venue["market"]
    url = urlsplit(pair["venue"]["url"])
    if (
        url.scheme != "https"
        or url.netloc != "api.elections.kalshi.com"
        or url.path != f"/trade-api/v2/markets/{market.get('ticker')}"
        or url.query
    ):
        raise ValueError("unsupported venue source")
    try:
        target = WeatherTarget.from_market(
            market, source=pair["venue"]["url"], retrieved_at=pair["venue"]["captured_at"]
        )
    except ValueError as exc:
        raise ValueError("unsupported venue product/target") from exc
    start = day_start(target)
    if market.get("status") != "finalized" or instant(
        pair["venue"]["captured_at"]
    ) < start + timedelta(days=1):
        raise ValueError("venue final scalar unavailable")
    label = report_value(pair["report"], target)
    value = float(market.get("expiration_value", "nan"))
    if (
        not math.isfinite(value)
        or value != label
        or market.get("result") != ("yes" if target.contains(value) else "no")
    ):
        raise ValueError("report scalar conflicts with final venue result")
    # Cohort decision is immediately before the report day begins. A capture
    # retrieved later cannot reconstruct that decision, even with a run= URL.
    forecast = materialize_forecast(
        pair["forecast"], target, decision_at=start - timedelta(microseconds=1)
    )
    return {
        **forecast,
        "city": target.city,
        "station": target.station,
        "target_date": target.target_date,
        "observed_high_f": label,
        "label_available_at": max(
            instant(pair[k]["captured_at"]) for k in ("report", "venue")
        ).isoformat(),
        "product": target.product,
        "metric": target.metric,
        "units": target.units,
        "geometry_version": target.version,
        "target": target.to_dict(),
        "source_sha256": {k: digest(pair[k]) for k in ("forecast", "report", "venue")},
    }


def materialize_corpus(source: dict) -> list[dict]:
    if source.get("version") != VERSION or not source.get("pairs"):
        raise ValueError("empty or unsupported source corpus")
    rows = [materialize_pair(p) for p in source["pairs"]]
    keys = [(r["station"], r["target_date"], r["metric"]) for r in rows]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate station/date/metric in source corpus")
    return sorted(rows, key=lambda r: (r["target_date"], r["station"]))
