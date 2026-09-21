"""Fetch observed weather data from NWS (National Weather Service) API.

NWS provides free, no-key-required daily climate reports — the settlement
source for Kalshi weather contracts.

Usage:
    fetcher = NWSFetcher()
    obs = await fetcher.fetch_observation("CHI", "2026-01-15")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import httpx

from sibyl.domains.weather.station_tz import city_timezone

logger = logging.getLogger(__name__)

NWS_BASE = "https://api.weather.gov"

# NWS observation station IDs for each Kalshi city.
# These are the primary ASOS/AWOS stations used for settlement.
CITY_STATIONS: dict[str, str] = {
    "NYC": "KNYC",
    "CHI": "KORD",
    "LAX": "KLAX",
    "DFW": "KDFW",
    "DEN": "KDEN",
    "MIA": "KMIA",
    "PHX": "KPHX",
    "SEA": "KSEA",
    "ATL": "KATL",
    "BOS": "KBOS",
    "MSP": "KMSP",
    "DTW": "KDTW",
    "STL": "KSTL",
    "SFO": "KSFO",
    "DCA": "KDCA",
}

# NWS station -> (IEM ASOS network, IEM station id) for the HISTORICAL
# fallback. The api.weather.gov observations endpoint only retains ~1 week;
# IEM (Iowa Environmental Mesonet) archives the SAME stations' ASOS/METAR
# daily summaries indefinitely, so the fallback stays channel-consistent
# (METAR-derived daily max/min at the identical station — cross-checked
# 2026-07-17: KNYC Jul-14 IEM max_tmpf=90.0 vs our live METAR-max 89.1,
# within rounding of the same physical record). Fail-closed: a station
# absent here simply has no fallback (observation stays None -> leg holds).
_IEM_NETWORKS: dict[str, tuple[str, str]] = {
    "KNYC": ("NY_ASOS", "NYC"),
    "KORD": ("IL_ASOS", "ORD"),
    "KLAX": ("CA_ASOS", "LAX"),
    "KDFW": ("TX_ASOS", "DFW"),
    "KDEN": ("CO_ASOS", "DEN"),
    "KMIA": ("FL_ASOS", "MIA"),
    "KPHX": ("AZ_ASOS", "PHX"),
    "KSEA": ("WA_ASOS", "SEA"),
    "KATL": ("GA_ASOS", "ATL"),
    "KBOS": ("MA_ASOS", "BOS"),
    "KMSP": ("MN_ASOS", "MSP"),
    "KDTW": ("MI_ASOS", "DTW"),
    "KSTL": ("MO_ASOS", "STL"),
    "KSFO": ("CA_ASOS", "SFO"),
    "KDCA": ("VA_ASOS", "DCA"),
}

_IEM_BASE = "https://mesonet.agron.iastate.edu/api/1"
# Only fall back for dates the NWS API has plausibly aged out (its observation
# retention is ~7 days); recent empty results are more likely transient.
_IEM_FALLBACK_MIN_AGE_DAYS = 5

#: How many days a READER should stay behind a station's newest CLOSED local day
#: before treating that day's observations as complete.
#:
#: This is a publication lag, and it is now the ONLY thing the trainers' skip
#: means. It used to mean two things at once. ``trainer.train_from_api`` counted
#: back from ``datetime.now(UTC).date()`` with ``range(3, ...)`` under the
#: comment "skip most recent 2 days — NWS obs may be incomplete", and
#: ``bias_trainer.train_bias`` used ``range(2, ...)`` under "NWS needs settlement
#: time". Neither anchor was a station-local day, so part of each offset was
#: silently paying for the station's UTC offset — 4h Eastern to 7h Pacific, the
#: figures measured in ``station_tz.local_day_has_closed`` — and the rest for the
#: publication lag, with nothing recording which part was which.
#:
#: ``station_tz.latest_closed_local_day`` now pays the first part structurally,
#: so this constant pays only the second. It is deliberately NOT reduced to the
#: smallest value that would work: the freshest day either trainer fetches must
#: not move NEWER than it was before this split, because a day whose observations
#: are still arriving reads as a LOWER high and a SMALLER precipitation sum,
#: which is the silencing direction #2106 was filed about.
#:
#: The property that holds at 2 is **never newer**, and it is worth stating the
#: shift exactly, because an earlier version of this comment claimed the window
#: moves "one to two days OLDER, in every zone and at every hour" and that is
#: false. Measured over 6 cities x 336 hourly instants:
#:
#:     ``train_from_api``   (old anchor ``utc_today - 3``):  0 or 1 days older
#:     ``train_bias``       (old anchor ``utc_today - 2``):  1 or 2 days older
#:
#: For ``train_from_api`` the common case is EQUAL, not older. Pinned in both
#: directions by ``TestReaderWindowsNeverMoveNewer`` — one test rejects a value
#: that would reach a newer day, another rejects any value but this one, because
#: moving it larger silently stales every training window and the "never newer"
#: property alone cannot see that.
OBSERVATION_PUBLICATION_LAG_DAYS = 2


@dataclass
class ObservationData:
    """Observed weather for a city and date (from NWS)."""

    city: str
    target_date: str
    observed_high_f: float | None
    observed_low_f: float | None
    precipitation_in: float | None
    snowfall_in: float | None
    # Observation channel provenance: "nws_api" (live METAR window) or
    # "iem_archive" (the aged-date fallback; same station, same METAR basis,
    # dailies fold in 6-hr synoptic maxima). In-process visibility + the INFO
    # log line are the audit trail; ledger-level provenance is a follow-up if
    # analysis ever needs to split the cohorts (the 2026-07 back-settlement
    # wave is also identifiable by settled_at ~2026-07-17 vs June target dates).
    source: str = "nws_api"


class NWSFetcher:
    """Fetch historical weather observations from NWS API.

    Used for:
    1. Settlement verification (what actually happened)
    2. Bias correction training (forecast vs observed residuals)
    """

    def __init__(self, *, timeout: float = 15.0) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": "(sibyl, contact@example.com)"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_observation(
        self,
        city: str,
        target_date: str,
    ) -> ObservationData:
        """Fetch observed high/low for a city and date.

        Args:
            city: Kalshi city code (e.g., "CHI").
            target_date: ISO date string (e.g., "2026-01-15").

        Returns:
            ObservationData with observed temperatures.
        """
        station = CITY_STATIONS.get(city.upper())
        if station is None:
            logger.warning("Unknown city for NWS: %s", city)
            return ObservationData(
                city=city,
                target_date=target_date,
                observed_high_f=None,
                observed_low_f=None,
                precipitation_in=None,
                snowfall_in=None,
            )

        try:
            # NWS observations endpoint.
            # The window is INTENTIONALLY wider than the local day: it must
            # fully contain [local 00:00, local 24:00) for any US station
            # offset (UTC-8 .. UTC-4), e.g. 11 PM EST = 4 AM next day UTC.
            # It therefore also spans the neighbouring days — `_parse_observations`
            # narrows the AGGREGATION back to the station-local calendar day via
            # `_local_day_features`. Do not "tighten" this window to fix a day
            # boundary; that is the aggregation's job.
            from datetime import datetime as _dt
            from datetime import timedelta

            _start = _dt.fromisoformat(target_date).replace(tzinfo=UTC) - timedelta(hours=12)
            _end = _dt.fromisoformat(target_date).replace(tzinfo=UTC) + timedelta(hours=36)
            resp = await self._client.get(
                f"{NWS_BASE}/stations/{station}/observations",
                params={
                    "start": _start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "end": _end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("NWS fetch failed for %s/%s: %s", city, target_date, exc)
            return await self._maybe_iem_fallback(
                station,
                ObservationData(
                    city=city,
                    target_date=target_date,
                    observed_high_f=None,
                    observed_low_f=None,
                    precipitation_in=None,
                    snowfall_in=None,
                ),
            )

        return await self._maybe_iem_fallback(
            station, self._parse_observations(city, target_date, data)
        )

    async def _maybe_iem_fallback(self, station: str, result: ObservationData) -> ObservationData:
        """Route an empty AGED observation through the IEM daily archive.

        Fires only when the NWS result carries no temperatures AND the target
        date is older than ``_IEM_FALLBACK_MIN_AGE_DAYS`` (the api.weather.gov
        observations endpoint retains ~1 week — an aged empty result means the
        data has rotated out, not that it never existed). Recent empties pass
        through untouched so transient NWS hiccups keep their retry semantics.
        Fail-soft: any IEM problem returns the original empty result (the leg
        holds — never guess).
        """
        if result.observed_high_f is not None or result.observed_low_f is not None:
            return result
        try:
            target = datetime.fromisoformat(result.target_date).replace(tzinfo=UTC)
        except ValueError:
            return result
        age_days = (datetime.now(UTC) - target).days
        if age_days < _IEM_FALLBACK_MIN_AGE_DAYS:
            return result
        mapping = _IEM_NETWORKS.get(station)
        if mapping is None:
            return result
        network, iem_id = mapping
        try:
            resp = await self._client.get(
                f"{_IEM_BASE}/daily.json",
                params={
                    "network": network,
                    "station": iem_id,
                    "year": target.year,
                    "month": target.month,
                },
            )
            resp.raise_for_status()
            rows = resp.json().get("data", [])
        except Exception:  # noqa: BLE001 — archive fallback is best-effort
            logger.warning(
                "IEM fallback failed for %s/%s", station, result.target_date, exc_info=True
            )
            return result
        # Kalshi target dates AND IEM daily rows are BOTH station-local calendar
        # days, so the exact string match is the correct join (no TZ conversion;
        # the legacy NWS path's UTC window is the approximation, not this).
        row = next((r for r in rows if r.get("date") == result.target_date), None)
        if row is None:
            return result

        def _num(key: str) -> float | None:
            v = row.get(key)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        high = _num("max_tmpf")
        low = _num("min_tmpf")
        if high is None and low is None:
            return result
        logger.info(
            "IEM archive fallback served %s/%s (NWS aged out): high=%s low=%s",
            station,
            result.target_date,
            high,
            low,
        )
        return ObservationData(
            city=result.city,
            target_date=result.target_date,
            # IEM max_tmpf/min_tmpf are natively Fahrenheit — the same unit as
            # this dataclass's *_f fields (the NWS path converts C->F itself).
            observed_high_f=high,
            observed_low_f=low,
            precipitation_in=_num("precip"),
            snowfall_in=_num("snow"),
            source="iem_archive",
        )

    @staticmethod
    def _local_day_features(
        city: str,
        target_date: str,
        features: list[Any],
    ) -> list[Any] | None:
        """Keep only observations whose STATION-LOCAL calendar date is the target.

        The request window is deliberately wide (-12h/+36h around the target's
        UTC midnight) so it fully covers the local day whatever the station's
        offset — but that window also spans the neighbouring days, so
        aggregating it produces a "daily high" that never happened on the
        contract's day. Narrowing happens HERE, not in the request.

        Returns ``None`` when the day cannot be delimited at all (unknown
        city timezone / unparseable target date). ``None`` and ``[]`` are both
        fail-closed for the caller; they are distinguished only for logging.
        """
        tz = city_timezone(city)
        if tz is None:
            logger.warning(
                "No station timezone for %s — refusing to aggregate a local day for %s",
                city,
                target_date,
            )
            return None
        try:
            want = date.fromisoformat(target_date)
        except ValueError:
            logger.warning("Unparseable target_date %r for %s", target_date, city)
            return None

        kept: list[Any] = []
        for feat in features:
            props = feat.get("properties", {})
            raw_ts = props.get("timestamp")
            if not isinstance(raw_ts, str):
                continue
            try:
                ts = datetime.fromisoformat(raw_ts)
            except ValueError:
                logger.debug("Unparseable observation timestamp %r for %s", raw_ts, city)
                continue
            if ts.tzinfo is None:
                # NWS always stamps an offset; a naive value can only be the
                # same UTC instant serialized without one.
                ts = ts.replace(tzinfo=UTC)
            if ts.astimezone(tz).date() == want:
                kept.append(feat)
        return kept

    @staticmethod
    def _parse_observations(
        city: str,
        target_date: str,
        data: dict[str, Any],
    ) -> ObservationData:
        """Extract high/low temperatures from NWS observation features.

        High/low are the extremes over the station's LOCAL calendar day — the
        basis Kalshi settles on — not over the wide UTC request window. An
        observation that cannot be placed on a local day (missing or
        unparseable timestamp) is dropped, and a day with no survivor yields
        all-``None`` rather than a value borrowed from a neighbouring day:
        every caller (``cli/factory.py::_resolve_outcome``, the bias/XGBoost
        trainers, the Bayesian update subscriber) treats ``None`` as
        "hold / skip this row", so absence stays honestly absent.
        """
        empty = ObservationData(
            city=city,
            target_date=target_date,
            observed_high_f=None,
            observed_low_f=None,
            precipitation_in=None,
            snowfall_in=None,
        )

        features = data.get("features", [])
        if not features:
            return empty

        local_features = NWSFetcher._local_day_features(city, target_date, features)
        if local_features is None:
            # Day could not be delimited at all — already logged with the cause.
            return empty
        if not local_features:
            # Station outage on the target day: the window has readings, none of
            # them on this local day. Holding is the honest answer.
            logger.warning(
                "No %s observation lands on local day %s (%d in window) — holding",
                city,
                target_date,
                len(features),
            )
            return empty
        features = local_features

        temps_c: list[float] = []
        for feat in features:
            props = feat.get("properties", {})
            temp_val = props.get("temperature", {})
            if isinstance(temp_val, dict):
                val = temp_val.get("value")
                if val is not None:
                    temps_c.append(float(val))

        if not temps_c:
            return empty

        high_c = max(temps_c)
        low_c = min(temps_c)

        # Parse precipitation from hourly observations (same local-day subset —
        # summing the whole window double-counts a neighbouring day's rain).
        precip_mm_total = 0.0
        snow_mm_total = 0.0
        has_precip = False
        has_snow = False
        for feat in features:
            props = feat.get("properties", {})
            # precipitationLastHour: {unitCode: "wmoUnit:mm", value: float}
            precip_val = props.get("precipitationLastHour", {})
            if isinstance(precip_val, dict):
                val = precip_val.get("value")
                if val is not None:
                    precip_mm_total += max(float(val), 0.0)
                    has_precip = True
            # snowfallLastHour: same structure
            snow_val = props.get("snowfallLastHour", {})
            if isinstance(snow_val, dict):
                val = snow_val.get("value")
                if val is not None:
                    snow_mm_total += max(float(val), 0.0)
                    has_snow = True

        precip_in = round(precip_mm_total / 25.4, 2) if has_precip else None
        snow_in = round(snow_mm_total / 25.4, 1) if has_snow else None

        return ObservationData(
            city=city,
            target_date=target_date,
            observed_high_f=round(high_c * 9 / 5 + 32, 1),
            observed_low_f=round(low_c * 9 / 5 + 32, 1),
            precipitation_in=precip_in,
            snowfall_in=snow_in,
        )
