"""#20 (2026-08-06): the cache-file timezone-basis marker is fail-CLOSED.

The 2026-08-01 forecast-timezone fix moved every fetcher request onto the
station-local day, but cache files written before it hold UTC-day aggregates
and were structurally indistinguishable from clean ones — no field recorded
the basis, so every ``_load_cache`` failed OPEN and would serve them the
moment a TTL was disabled. New writes stamp ``tz_basis="station_local"``;
loaders refuse files without it (a refusal is only a cache miss — the fetcher
refetches on the correct basis). The ~1,230 legacy files on gmk become inert
with no data sweep.

Round-trip per fetcher (the producer AND the consumer — a marker only one
side knows about is the fail-closed-gate-without-its-producer class).
"""

from __future__ import annotations

import json

import pytest

from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher
from sibyl.domains.weather.data.ensemble_fetcher import EnsembleFetcher, EnsembleForecast
from sibyl.domains.weather.data.gem_fetcher import GEMFetcher
from sibyl.domains.weather.data.hrrr_fetcher import HRRRFetcher
from sibyl.domains.weather.data.openmeteo_fetcher import (
    ForecastData,
    OpenMeteoFetcher,
    forecast_location_basis,
)
from sibyl.domains.weather.station_tz import TZ_BASIS_STATION_LOCAL


def _forecast(city="NYC", target_date="2026-08-06"):
    return ForecastData(
        city=city,
        target_date=target_date,
        forecast_high_f=88.0,
        location_basis=forecast_location_basis(city),
    )


def _ensemble(city="NYC", target_date="2026-08-06"):
    return EnsembleForecast(
        city=city,
        target_date=target_date,
        n_members=31,
        temp_high_mean=88.0,
        location_basis=forecast_location_basis(city),
    )


@pytest.mark.parametrize(
    "make_fetcher, make_data",
    [
        (lambda d: OpenMeteoFetcher(cache_dir=d, cache_ttl_hours=9999), _forecast),
        (lambda d: ECMWFFetcher(cache_dir=d, cache_ttl_hours=9999), _forecast),
        (lambda d: HRRRFetcher(cache_dir=d, cache_ttl_hours=9999), _forecast),
        (lambda d: EnsembleFetcher(cache_dir=d, cache_ttl_hours=9999), _ensemble),
        # GEM was the FIFTH loader, caught by the panel round.
        (lambda d: GEMFetcher(cache_dir=d, cache_ttl_hours=9999), _forecast),
    ],
    ids=["openmeteo", "ecmwf", "hrrr", "ensemble", "gem"],
)
class TestCacheTzBasis:
    def test_save_then_load_round_trips_with_marker(self, tmp_path, make_fetcher, make_data):
        f = make_fetcher(tmp_path)
        data = make_data()
        f._save_cache(data)
        # The FILE carries the marker even though the in-memory object did not.
        cached_file = next(tmp_path.glob("*.json"))
        assert json.loads(cached_file.read_text())["tz_basis"] == TZ_BASIS_STATION_LOCAL
        loaded = f._load_cache(data.city, data.target_date)
        assert loaded is not None
        assert loaded.forecast_high_f == 88.0 if hasattr(loaded, "forecast_high_f") else True
        # Normalized on load: the marker is a FILE property, so a loaded object
        # equals its live-fetched twin (no phantom diff for consumers).
        assert loaded.tz_basis == ""

    def test_legacy_unmarked_file_is_refused(self, tmp_path, make_fetcher, make_data):
        """The pre-2026-08-01 shape: a valid JSON with NO tz_basis key — must
        load as a MISS, never as data (the fail-open this closes)."""
        f = make_fetcher(tmp_path)
        data = make_data()
        f._save_cache(data)
        cached_file = next(tmp_path.glob("*.json"))
        legacy = json.loads(cached_file.read_text())
        del legacy["tz_basis"]
        cached_file.write_text(json.dumps(legacy))
        assert f._load_cache(data.city, data.target_date) is None

    def test_wrong_basis_value_is_refused(self, tmp_path, make_fetcher, make_data):
        f = make_fetcher(tmp_path)
        data = make_data()
        f._save_cache(data)
        cached_file = next(tmp_path.glob("*.json"))
        payload = json.loads(cached_file.read_text())
        payload["tz_basis"] = "utc_day"
        cached_file.write_text(json.dumps(payload))
        assert f._load_cache(data.city, data.target_date) is None
