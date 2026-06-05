"""Normalize Kalshi weather city codes to OpenMeteo CITY_COORDS keys.

Kalshi's compact contract IDs embed a short city code (KXHIGHNY -> "NY") that
does NOT match the airport-code keys used by CITY_COORDS ("NYC"). This maps
compact codes to canonical keys; codes already canonical pass through.

Derived from _WEATHER_SERIES in src/sibyl/cli/factory.py (sampled 2026-06-05):
  KXHIGHNY/KXLOWNY/KXRAINNY -> "NY"
  KXHIGHCH/KXLOWCH/KXRAINCH -> "CH"
  KXHIGHLA/KXLOWLA/KXRAINLA -> "LA"
  KXHIGHDC/KXLOWDC           -> "DC"
  KXHIGHMI                   -> "MI"
  KXHIGHDAL                  -> "DAL"
  KXHIGHDEN                  -> "DEN"  (canonical -- passes through)
  KXHIGHSF                   -> "SF"
  KXHIGHATL                  -> "ATL"  (canonical -- passes through)
  KXHIGHPHL                  -> "PHL"  (OMITTED -- no CITY_COORDS match)
  KXHIGHBOS                  -> "BOS"  (canonical -- passes through)
  KXHIGHSEA                  -> "SEA"  (canonical -- passes through)
  KXHIGHSTL                  -> "STL"  (canonical -- passes through)
  KXHIGHHOU                  -> "HOU"  (OMITTED -- Houston not in CITY_COORDS)

Omitted codes normalize to None (caller skips the city, fail-safe).
"""

from __future__ import annotations

from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS

# Compact Kalshi code -> CITY_COORDS canonical key.
# Codes already equal to a CITY_COORDS key (ATL, BOS, DEN, SEA, STL) pass
# through the `if c in CITY_COORDS` branch in normalize_city() and are NOT
# listed here to avoid duplicating that table.
#
# OMITTED (no matching CITY_COORDS airport code):
#   "HOU" -- Houston; CITY_COORDS has no Houston entry.
#   "PHL" -- Philadelphia; CITY_COORDS has no Philadelphia entry.
_COMPACT_TO_COORDS: dict[str, str] = {
    "NY": "NYC",  # New York City
    "CH": "CHI",  # Chicago O'Hare
    "LA": "LAX",  # Los Angeles International
    "DC": "DCA",  # Washington Reagan National
    "MI": "MIA",  # Miami International
    "DAL": "DFW",  # Dallas/Fort Worth International
    "SF": "SFO",  # San Francisco International
}


def normalize_city(code: str | None) -> str | None:
    """Return the CITY_COORDS key for a Kalshi city code, or None if unknown.

    Accepts compact Kalshi codes (e.g. "NY", "CH") as well as codes already
    in canonical CITY_COORDS form (e.g. "NYC", "ATL"). Case-insensitive.
    Returns None for codes with no known mapping (caller skips the city).
    """
    if not code:
        return None
    c = code.upper()
    if c in CITY_COORDS:
        return c
    return _COMPACT_TO_COORDS.get(c)
