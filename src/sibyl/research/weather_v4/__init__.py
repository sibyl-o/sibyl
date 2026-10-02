"""Weather v4, Phase 1: the as-of data sources for the falsifier (FALSIFIER_PREREG rev 3, #2445).

- ``climate_day``: the LST climate day and the 10:00-local cutoff, from a station's IANA zone.
- ``nbm_text``: NBM station text bulletins (NBS TXN, NBH hourly TMP) and the landed cycle.
- ``metar``: IEM METAR readings, their precision and their as-of time.

Offline modules: nothing here fetches. Each module cites the product documentation its
semantics come from, and its tests run on REAL bytes (tests/unit/research/weather_v4/fixtures).
"""
