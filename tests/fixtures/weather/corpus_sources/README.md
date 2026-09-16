# Public source evidence captured 2026-09-16

These are exact raw-response envelopes written by `scripts/weather_corpus.py capture`.
The filenames hash the complete envelope; `sha256` inside each envelope hashes the
original response bytes. No source values have been edited. These three sources
**do not constitute an admissible training pair**.

| Capture filename prefix | Source | Observation |
|---|---|---|
| `afd521a8` | [NWS CLI product](https://api.weather.gov/products/b47f7129-e033-4e6d-81c9-9dd7d7ca0648) | CLIMDW, issued 2026-09-16 06:36Z, full-day September 15, high 85°F, low 68°F. Captured 22:27:18Z. |
| `56a62e2a` | [GFS original September 14 00Z run](https://single-runs-api.open-meteo.com/v1/forecast?latitude=41.78417&longitude=-87.75528&hourly=temperature_2m&temperature_unit=fahrenheit&timezone=GMT&models=gfs_global&run=2026-09-14T00%3A00&forecast_days=3) | 72 hourly values, requested KMDW coordinates; returned grid 41.76375/-87.77344. Captured September 16 22:27:19Z, **after** the September 15 decision. |
| `7c5df91a` | [Finalized September 15 venue market](https://api.elections.kalshi.com/trade-api/v2/markets/KXHIGHCHI-26SEP15-T87) | Governing source is **The Weather Company**, which cannot be replaced with an NWS label. Captured 22:28:04Z. |

`capture_plan.json` is executable negative evidence:

```sh
PYTHONPATH=src python scripts/weather_corpus.py build \
  --plan tests/fixtures/weather/corpus_sources/capture_plan.json \
  --output /tmp/weather-real-corpus.json
```

Expected: exit 1, `accepted_pairs: 0`, unsupported product, no output corpus.
The separate real-source regression confirms the NWS parser reads 85°F and the
GFS vintage fails historical availability admission. Synthetic fitting fixtures
are explicitly labeled in `test_corpus.py`; they prove wiring, never weather skill.
