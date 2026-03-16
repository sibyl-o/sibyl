"""Consensus estimate fetcher for economics indicators.

Provides consensus (market expectation) estimates for economic releases.
The surprise_z feature — (actual − consensus) / historical_std — is one of
the strongest predictors because macro markets misprice relative to consensus.

Sources:
- FRED median forecast series where available
- FMP Economic Calendar API (Financial Modeling Prep)
- Manual overrides from TOML config

Historical standard deviations are hardcoded from long-run BLS/BEA data.
These are stable over decades and don't need frequent updating.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

try:
    import httpx

    _HAS_HTTPX = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    _HAS_HTTPX = False


# Historical standard deviations of forecast errors, from academic literature.
# Used to compute surprise_z = (actual - consensus) / historical_std.
_FORECAST_ERROR_STD: dict[str, float] = {
    "CPI": 0.10,  # CPI YoY% — ~10bp typical miss
    "GDP": 0.80,  # GDP QoQ% annualized — ~80bp typical miss
    "PAYROLLS": 75.0,  # NFP thousands — ~75K typical miss
    "RATE_CUTS": 0.50,  # Rate cuts count — wide uncertainty
    "UNEMPLOYMENT": 0.10,  # Unemployment rate — ~10bp typical miss
    "PCE": 0.08,  # PCE YoY% — ~8bp typical miss
    "RETAIL": 0.30,  # Retail sales MoM% — ~30bp typical miss
    "PPI": 0.15,  # PPI YoY% — ~15bp typical miss
    "ISM_MFG": 1.5,  # ISM Manufacturing PMI — ~1.5pt typical miss
    "ISM_SVC": 1.5,  # ISM Services PMI — ~1.5pt typical miss
    "HOUSING": 50.0,  # Housing starts thousands — ~50K typical miss
    "CONSUMER_CONF": 3.0,  # Consumer confidence index — ~3pt typical miss
    "JOBLESS": 15.0,  # Initial jobless claims thousands — ~15K typical miss
    "DURABLE": 1.0,  # Durable goods orders MoM% — ~1pp typical miss
}


@dataclass(frozen=True)
class ConsensusEstimate:
    """Market consensus for an upcoming economic release."""

    indicator: str  # CPI, GDP, PAYROLLS, RATE_CUTS, etc.
    estimate: float  # Consensus point estimate
    prior_actual: float  # Previous release's actual value
    source: str = ""  # "fmp", "fred", "config"


_FMP_CALENDAR_URL = "https://financialmodelingprep.com/stable/economic-calendar"

# Indicator → FMP event name mapping
_FMP_EVENT_MAP: dict[str, list[str]] = {
    "CPI": ["CPI", "Consumer Price Index"],
    "GDP": ["GDP", "Gross Domestic Product"],
    "PAYROLLS": ["Nonfarm Payrolls", "Non-Farm Payrolls"],
    "UNEMPLOYMENT": ["Unemployment Rate"],
    "PCE": ["PCE", "Personal Consumption Expenditures"],
    "RETAIL": ["Retail Sales"],
    "PPI": ["PPI", "Producer Price Index"],
    "ISM_MFG": ["ISM Manufacturing", "ISM Manufacturing PMI"],
    "ISM_SVC": ["ISM Services", "ISM Non-Manufacturing"],
    "HOUSING": ["Housing Starts", "Building Permits"],
    "CONSUMER_CONF": ["Consumer Confidence", "Consumer Sentiment"],
    "JOBLESS": ["Initial Jobless Claims", "Jobless Claims"],
    "DURABLE": ["Durable Goods Orders"],
}


class ConsensusFetcher:
    """Fetches consensus estimates for upcoming economic releases.

    Tries FMP Economic Calendar API first (requires FMP_API_KEY),
    falls back to config-provided values.

    Parameters
    ----------
    cache_ttl_seconds:
        Cache duration (default 12 hours).
    """

    def __init__(self, cache_ttl_seconds: int = 43200) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._cache: dict[str, tuple[float, Any]] = {}

    def get_consensus(
        self,
        indicator: str,
        *,
        config_estimate: float | None = None,
        config_prior: float | None = None,
    ) -> ConsensusEstimate | None:
        """Get consensus estimate for an indicator.

        Parameters
        ----------
        indicator:
            One of CPI, GDP, PAYROLLS, RATE_CUTS, UNEMPLOYMENT, PCE, RETAIL,
            PPI, ISM_MFG, ISM_SVC, HOUSING, CONSUMER_CONF, JOBLESS, DURABLE.
        config_estimate:
            Override from TOML config (takes priority over API).
        config_prior:
            Prior actual value from config.
        """
        # Config override takes priority (user may have fresher data)
        if config_estimate is not None:
            return ConsensusEstimate(
                indicator=indicator,
                estimate=config_estimate,
                prior_actual=config_prior if config_prior is not None else 0.0,
                source="config",
            )

        # Check cache
        cached = self._check_cache(indicator)
        if cached is not None:
            return cached  # type: ignore[no-any-return]

        # Try FMP API
        result = self._fetch_fmp(indicator)
        if result is not None:
            self._set_cache(indicator, result)
            return result

        return None

    def compute_surprise_z(
        self,
        indicator: str,
        actual: float,
        consensus: float,
    ) -> float:
        """Compute standardized surprise: (actual - consensus) / historical_std."""
        std = _FORECAST_ERROR_STD.get(indicator, 1.0)
        if std <= 0:
            return 0.0
        return (actual - consensus) / std

    def compute_revision_direction(
        self,
        prior_actual: float,
        prior_consensus: float | None,
    ) -> float:
        """Direction of prior revision: +1 if revised up, -1 if down, 0 if no data."""
        if prior_consensus is None:
            return 0.0
        diff = prior_actual - prior_consensus
        if abs(diff) < 1e-6:
            return 0.0
        return 1.0 if diff > 0 else -1.0

    # -- FMP API ----------------------------------------------------------

    def _fetch_fmp(self, indicator: str) -> ConsensusEstimate | None:
        """Fetch from FMP Economic Calendar API."""
        if not _HAS_HTTPX:
            return None
        api_key = os.environ.get("FMP_API_KEY", "")
        if not api_key:
            return None

        event_names = _FMP_EVENT_MAP.get(indicator)
        if not event_names:
            return None

        try:
            resp = httpx.get(
                _FMP_CALENDAR_URL,
                params={"apikey": api_key},
                timeout=10.0,
            )
            resp.raise_for_status()
            events = resp.json()
            return self._parse_fmp_events(indicator, events, event_names)
        except Exception:
            logger.warning("FMP consensus fetch failed for %s", indicator, exc_info=True)
            return None

    @staticmethod
    def _parse_fmp_events(
        indicator: str,
        events: Any,
        event_names: list[str],
    ) -> ConsensusEstimate | None:
        """Parse FMP calendar events to find the next consensus estimate."""
        if not isinstance(events, list):
            return None

        for event in events:
            name = event.get("event", "")
            if not any(en.lower() in name.lower() for en in event_names):
                continue
            if event.get("country", "") != "US":
                continue

            estimate = event.get("estimate")
            previous = event.get("previous")
            if estimate is not None:
                return ConsensusEstimate(
                    indicator=indicator,
                    estimate=float(estimate),
                    prior_actual=float(previous) if previous is not None else 0.0,
                    source="fmp",
                )
        return None

    def fetch_historical_surprises(
        self,
        indicator: str,
        max_events: int = 6,
    ) -> list[dict[str, float | str]] | None:
        """Extract past events from FMP calendar where actual is populated.

        Returns list of dicts with keys: actual, estimate, surprise, date.
        Most recent first, up to *max_events*.
        """
        if not _HAS_HTTPX:
            return None
        api_key = os.environ.get("FMP_API_KEY", "")
        if not api_key:
            return None

        event_names = _FMP_EVENT_MAP.get(indicator)
        if not event_names:
            return None

        cache_key = f"_hist_{indicator}"
        cached = self._check_cache(cache_key)
        if cached is not None:
            return cached  # type: ignore[no-any-return]

        try:
            resp = httpx.get(
                _FMP_CALENDAR_URL,
                params={"apikey": api_key},
                timeout=10.0,
            )
            resp.raise_for_status()
            events = resp.json()
            if not isinstance(events, list):
                return None

            results: list[dict[str, float | str]] = []
            for event in events:
                name = event.get("event", "")
                if not any(en.lower() in name.lower() for en in event_names):
                    continue
                if event.get("country", "") != "US":
                    continue
                actual = event.get("actual")
                estimate = event.get("estimate")
                if actual is not None and estimate is not None:
                    try:
                        a = float(actual)
                        e = float(estimate)
                        results.append(
                            {
                                "actual": a,
                                "estimate": e,
                                "surprise": a - e,
                                "date": event.get("date", ""),
                            }
                        )
                    except (TypeError, ValueError):
                        continue
                if len(results) >= max_events:
                    break

            result = results if results else None
            if result is not None:
                self._set_cache(cache_key, result)
            return result

        except Exception:
            logger.warning(
                "FMP historical surprise fetch failed for %s",
                indicator,
                exc_info=True,
            )
            return None

    def get_surprise_persistence(self, indicator: str) -> dict[str, float | None]:
        """Compute surprise persistence features from FMP calendar history.

        Returns dict with:
        - surprise_direction: sign of most recent surprise (+1/-1/0)
        - surprise_streak: consecutive same-sign surprises (positive = streak)
        - avg_surprise_z: mean surprise z-score over last N events
        """
        result: dict[str, float | None] = {
            "surprise_direction": None,
            "surprise_streak": None,
            "avg_surprise_z": None,
        }

        history = self.fetch_historical_surprises(indicator)
        if not history:
            return result

        std = _FORECAST_ERROR_STD.get(indicator, 1.0)

        # Most recent surprise direction
        latest = history[0]
        surprise = latest["surprise"]
        if isinstance(surprise, (int, float)):
            if abs(surprise) < 1e-9:
                result["surprise_direction"] = 0.0
            else:
                result["surprise_direction"] = 1.0 if surprise > 0 else -1.0

        # Streak: consecutive same-sign surprises
        if result["surprise_direction"] is not None and result["surprise_direction"] != 0.0:
            streak = 0
            sign = result["surprise_direction"]
            for h in history:
                s = h["surprise"]
                if isinstance(s, (int, float)) and ((sign > 0 and s > 0) or (sign < 0 and s < 0)):
                    streak += 1
                else:
                    break
            result["surprise_streak"] = float(streak)

        # Average surprise z-score
        z_scores: list[float] = []
        for h in history:
            s = h["surprise"]
            if isinstance(s, (int, float)) and std > 0:
                z_scores.append(float(s) / std)
        if z_scores:
            result["avg_surprise_z"] = sum(z_scores) / len(z_scores)

        return result

    # -- Caching ----------------------------------------------------------

    def _check_cache(self, key: str) -> Any | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if time.monotonic() - ts > self._cache_ttl:
            del self._cache[key]
            return None
        return data

    def _set_cache(self, key: str, data: Any) -> None:
        self._cache[key] = (time.monotonic(), data)

    def clear_cache(self) -> None:
        self._cache.clear()

    # -- FMP Treasury rates -----------------------------------------------

    _FMP_TREASURY_URL = "https://financialmodelingprep.com/stable/treasury-rates"

    def fetch_treasury_rates(self) -> dict[str, float] | None:
        """Fetch real-time treasury rates from FMP Premium.

        Returns dict mapping maturity keys to yield values::

            {"1m": 5.34, "3m": 5.31, ..., "10y": 4.28, "30y": 4.52}

        Returns None if API unavailable or error.
        """
        cached = self._check_cache("_treasury")
        if cached is not None:
            return cached  # type: ignore[no-any-return]

        if not _HAS_HTTPX:
            return None
        api_key = os.environ.get("FMP_API_KEY", "")
        if not api_key:
            return None

        try:
            resp = httpx.get(
                self._FMP_TREASURY_URL,
                params={"apikey": api_key},
                timeout=10.0,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list) or not data:
                return None

            latest = data[0]
            result: dict[str, float] = {}
            key_map = {
                "month1": "1m",
                "month3": "3m",
                "month6": "6m",
                "year1": "1y",
                "year2": "2y",
                "year5": "5y",
                "year10": "10y",
                "year30": "30y",
            }
            for fmp_key, our_key in key_map.items():
                val = latest.get(fmp_key)
                if val is not None:
                    result[our_key] = float(val)

            if result:
                self._set_cache("_treasury", result)
                return result
            return None
        except Exception:
            logger.warning("FMP treasury fetch failed", exc_info=True)
            return None
